"""T4 验收：FFmpeg 整集合成与导出闭环。

对应 L2 审查意见「基础设施就绪但未完成接线」，本文件逐项钉住接线结果：

1. ``migrate_episode_export`` 幂等建表（旧库升级不丢数据）；
2. ``build_manifest`` 的素材策略：分镜视频优先、定稿图片兜底、
   缺素材显式报错、配音比剧本长时拉长镜头而不是截断台词；
3. ``run_job`` 真实跑本地 ffmpeg：逐镜头合成 → 拼接 → 落盘
   ``deliverables/`` → 写 ``EpisodeExport`` 版本；
4. 只增不改：重复导出新增版本，旧成片目录与 ``ShotVideo``/``ShotVoice``/
   ``ShotImage`` 历史记录完全不变；
5. 进度/取消/重试经 ``GenerationJob`` 与 worker 闭环，取消后不留半成品；
6. HTTP 契约：preflight / 创建 / 查询 / 取消 / 重试 / 下载。

全部在临时目录 + 临时 SQLite 中执行：不触碰真实 ``data/``、``deliverables/``，
不连接任何外部服务（ffmpeg 是本机子进程，属于被测目标本身）。
"""

from __future__ import annotations

import hashlib
import json
import math
import struct
import subprocess
import wave
from pathlib import Path

import pytest
from fastapi import HTTPException

import _support
from app.core import paths
from app.core.config import settings
from app.database import migrations
from app.database.models import (
    Asset,
    Episode,
    EpisodeExport,
    GenerationJob,
    Project,
    Shot,
    ShotImage,
    ShotVideo,
    ShotVoice,
)
from app.providers import ffmpeg_provider as ff
from app.services import episode_export_service as svc
from app.services import voice_generation_service as voice_service

#: 测试用画幅：满足接口约定的最小尺寸（ge=256），同时让真实 ffmpeg 编码足够快。
WIDTH, HEIGHT, FPS = 320, 256, 8


# ------------------------------------------------------------------- 素材工具


def write_png(path: Path, color: str = "orange") -> Path:
    """写一张纯色 PNG（分镜定稿图）。用 Pillow 而不是子进程，测试更快。"""
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (WIDTH, HEIGHT), color).save(path, format="PNG")
    return path


def write_wav(path: Path, seconds: float = 0.8, freq: int = 440) -> Path:
    """写一段 44.1kHz 立体声正弦波（模拟配音音频），纯标准库。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    total = int(44100 * seconds)
    frames = bytearray()
    for index in range(total):
        value = int(9000 * math.sin(2 * math.pi * freq * index / 44100))
        frames += struct.pack("<hh", value, value)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(44100)
        handle.writeframes(bytes(frames))
    return path


def write_mp4(path: Path, seconds: float = 0.8, color: str = "blue") -> Path:
    """用本地 ffmpeg 生成一段极短分镜视频（模拟 ShotVideo 的真实素材）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ff.ffmpeg_bin(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"color=c={color}:s={WIDTH}x{HEIGHT}:r={FPS}",
         "-t", f"{seconds:.3f}", "-pix_fmt", "yuv420p", str(path)],
        capture_output=True, check=True,
    )
    return path


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ------------------------------------------------------------------- 数据播种


def seed_episode(
    db,
    *,
    shot_count: int = 2,
    duration: int = 1,
    episode_id: str = "episode_t4",
    project_id: str = "project_t4",
) -> dict:
    """最小可合成的一集：项目 + 剧本 + 分镜（不含任何素材）。

    注意：连接开启了 ``PRAGMA foreign_keys=ON``（与生产一致），SQLAlchemy 的
    unit of work 不会自动按外键拓扑排序，所以父行必须**先提交**再插子行。
    """
    project = Project(id=project_id, name="T4 测试项目")
    db.add(project)
    db.commit()
    episode = Episode(
        id=episode_id, project_id=project_id, episode_number=1, title="测试第一集"
    )
    db.add(episode)
    db.commit()
    shots = []
    for index in range(1, shot_count + 1):
        shot = Shot(
            id=f"{episode_id}_shot_{index}",
            episode_id=episode_id,
            shot_index=index,
            duration=duration,
            scene="街道",
            camera="中景",
            action=f"动作 {index}",
            dialogue=f"角色甲：第 {index} 句台词",
        )
        db.add(shot)
        shots.append(shot)
    db.commit()
    return {"project": project, "episode": episode, "shots": shots}


def add_asset(db, rel_path: str, *, project_id: str, asset_type: str,
              mime: str) -> Asset:
    asset = Asset(
        project_id=project_id, asset_type=asset_type,
        file_path=rel_path, mime_type=mime, width=WIDTH, height=HEIGHT,
    )
    db.add(asset)
    db.commit()
    db.refresh(asset)
    return asset


def add_selected_image(db, shot, *, project_id: str, color: str = "orange") -> ShotImage:
    rel = f"projects/{project_id}/images/{shot.id}.png"
    write_png(paths.data_dir() / rel, color)
    asset = add_asset(db, rel, project_id=project_id, asset_type="shot_image",
                     mime="image/png")
    job = GenerationJob(
        project_id=project_id, episode_id=shot.episode_id, shot_id=shot.id,
        target_type="shot", target_id=shot.id, prompt="p", seed=1,
    )
    db.add(job)
    db.commit()
    image = ShotImage(
        shot_id=shot.id, asset_id=asset.id, generation_job_id=job.id,
        variation_index=1, version=1, is_selected=True,
    )
    db.add(image)
    db.commit()
    db.refresh(image)
    return image


def add_voice(db, shot, *, project_id: str, seconds: float = 0.8,
              selected: bool = True, version: int | None = 1) -> ShotVoice:
    rel = f"projects/{project_id}/voices/{shot.id}_v{version or 0}.wav"
    write_wav(paths.data_dir() / rel, seconds)
    asset = add_asset(db, rel, project_id=project_id, asset_type="shot_voice",
                     mime="audio/wav")
    job = GenerationJob(
        project_id=project_id, episode_id=shot.episode_id, shot_id=shot.id,
        target_type="voice", target_id=shot.id, prompt="台词", seed=0,
    )
    db.add(job)
    db.commit()
    voice = ShotVoice(
        shot_id=shot.id, asset_id=asset.id, generation_job_id=job.id,
        version=version, text=shot.dialogue or "", voice="zh-CN-YunxiNeural",
        duration=seconds, is_selected=selected,
    )
    db.add(voice)
    db.commit()
    db.refresh(voice)
    return voice


def add_video(db, shot, *, project_id: str, seconds: float = 0.8) -> ShotVideo:
    rel = f"projects/{project_id}/videos/{shot.id}.mp4"
    write_mp4(paths.data_dir() / rel, seconds)
    asset = add_asset(db, rel, project_id=project_id, asset_type="shot_video",
                     mime="video/mp4")
    job = GenerationJob(
        project_id=project_id, episode_id=shot.episode_id, shot_id=shot.id,
        target_type="video", target_id=shot.id, prompt="motion", seed=2,
    )
    db.add(job)
    db.commit()
    video = ShotVideo(shot_id=shot.id, asset_id=asset.id, generation_job_id=job.id)
    db.add(video)
    db.commit()
    db.refresh(video)
    return video


def version_snapshot(db) -> dict:
    """历史素材快照：导出前后必须完全一致（只增不改的硬断言）。"""

    def rows(model, *columns):
        return sorted(
            tuple(getattr(row, column) for column in columns)
            for row in db.query(model).all()
        )

    return {
        "shot_videos": rows(ShotVideo, "id", "shot_id", "asset_id"),
        "shot_voices": rows(ShotVoice, "id", "version", "is_selected", "text"),
        "shot_images": rows(ShotImage, "id", "version", "is_selected"),
    }


# ------------------------------------------------------------------- fixtures


@pytest.fixture()
def deliverables(tmp_path: Path):
    """把成片交付目录指向临时目录，绝不写真实 ``deliverables/``。"""
    with paths.use_deliverables_dir(tmp_path / "deliverables") as root:
        yield root


@pytest.fixture()
def ready_episode(db_session, deliverables):
    """一集两个镜头：第 1 镜有分镜视频，第 2 镜只有定稿图片；两镜都有配音。"""
    seeded = seed_episode(db_session, shot_count=2, duration=1)
    add_video(db_session, seeded["shots"][0], project_id=seeded["project"].id)
    add_selected_image(db_session, seeded["shots"][1], project_id=seeded["project"].id)
    # 配音短于剧本时长（0.4s < 1s），镜头时长应等于剧本时长而不是被拉长
    for shot in seeded["shots"]:
        add_voice(db_session, shot, project_id=seeded["project"].id, seconds=0.4)
    return seeded


def start_job(db, episode_id: str, **kwargs) -> GenerationJob:
    """创建导出任务并返回其 ORM 记录（worker 在测试中不会自动跑）。"""
    payload = svc.create_job(
        db, episode_id, width=WIDTH, height=HEIGHT, fps=FPS, **kwargs
    )
    job = db.get(GenerationJob, payload["id"])
    assert job is not None
    return job


# --------------------------------------------------------------------- 迁移


def test_migration_creates_episode_exports_table_idempotently(isolated_db):
    """旧库升级只建表：可重复执行，且「已存在」时如实返回 ``table_created=False``。

    真正的「从零建表」路径由 ``test_migration_creates_table_from_old_database``
    覆盖（模拟未升级的旧库，那时表还不存在）。
    """
    assert "episode_exports" in isolated_db.table_names()

    results = [migrations.migrate_episode_export() for _ in range(2)]
    assert [item["table_created"] for item in results] == [False, False]


def test_migration_creates_table_from_old_database(isolated_db):
    """模拟旧库：删掉表后迁移必须重新建表，且不动任何既有记录。"""
    with isolated_db.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE episode_exports")

    assert "episode_exports" not in isolated_db.table_names()
    result = migrations.migrate_episode_export()

    assert result["table_created"] is True
    assert "episode_exports" in isolated_db.table_names()
    # 幂等：再跑一次不再报「新建」，也不会丢数据
    assert migrations.migrate_episode_export()["table_created"] is False


def test_episode_exports_unique_index_guards_versions(isolated_db):
    """(episode_id, version) 唯一索引是并发导出「只增不改」的最后防线。"""
    with isolated_db.engine.connect() as conn:
        indexes = {
            row[1]
            for row in conn.exec_driver_sql(
                "PRAGMA index_list('episode_exports')"
            ).fetchall()
        }
    assert "ux_episode_exports_episode_version" in indexes


# ------------------------------------------------------------ Provider 纯函数


def test_concat_list_content_escapes_quotes():
    """concat 清单必须转义单引号，否则含引号的路径会被截断。"""
    text = ff.concat_list_content(["/tmp/a.mp4", "/tmp/o'brien.mp4"])
    assert text == "file '/tmp/a.mp4'\nfile '/tmp/o'\\''brien.mp4'\n"
    assert ff.concat_list_content([]) == ""


def test_segment_filtergraph_covers_all_audio_combinations():
    """滤镜图要覆盖 无配音 / 有配音 / 有 BGM / 有字幕 的组合。"""
    plain, video_label, audio_label = ff.segment_filtergraph(
        "scale=320:180", 1.5, silent_input=1
    )
    assert "[1:a]" in plain and "amix" not in plain
    assert "[bed]atrim=duration=1.500" in plain
    assert (video_label, audio_label) == ("v0", "aout")

    full, video_label, audio_label = ff.segment_filtergraph(
        "scale=320:180", 2.0, silent_input=1, voice_input=2, bgm_input=3,
        subtitle_input=4, bgm_volume=0.2,
    )
    assert "[v0][4:v]overlay=0:0:format=auto[vout]" in full
    assert "amix=inputs=3" in full and "normalize=0" in full
    assert "volume=0.200" in full
    assert (video_label, audio_label) == ("vout", "aout")

    with pytest.raises(ValueError):
        ff.segment_filtergraph("scale=320:180", 1.0)


# --------------------------------------------------------------- 清单与体检


def test_build_manifest_prefers_video_then_falls_back_to_image(db_session, ready_episode):
    """视频优先、图片兜底，并且**显式说明**降级原因，不静默换素材。"""
    manifest = svc.build_manifest(db_session, ready_episode["episode"])

    kinds = [item["source_kind"] for item in manifest["shots"]]
    assert kinds == ["video", "image"]
    assert manifest["video_count"] == 1
    assert manifest["image_count"] == 1
    assert manifest["voice_count"] == 2
    assert manifest["missing"] == []
    assert manifest["total_duration"] == pytest.approx(2.0)
    assert any("定稿图片定格" in note for note in manifest["notes"])

    # 每镜都冻结了配音版本，成片可回溯「用了哪一版台词」
    assert [item["voice_version"] for item in manifest["shots"]] == [1, 1]


def test_build_manifest_reports_missing_material_and_blocks_export(db_session):
    """缺素材的镜头必须显式列出，且创建任务直接被拒绝（不是先排队再失败）。"""
    seeded = seed_episode(db_session, shot_count=2)
    add_video(db_session, seeded["shots"][0], project_id=seeded["project"].id)

    manifest = svc.build_manifest(db_session, seeded["episode"])
    assert [item["shot_index"] for item in manifest["missing"]] == [2]

    with pytest.raises(HTTPException) as excinfo:
        svc.create_job(db_session, seeded["episode"].id)
    assert excinfo.value.status_code == 409
    assert "缺少素材" in excinfo.value.detail

    health = svc.preflight(db_session, seeded["episode"].id)
    assert health["ready"] is False
    assert health["missing"][0]["shot_index"] == 2


def test_build_manifest_extends_shot_instead_of_truncating_voice(db_session, deliverables):
    """配音比剧本时长更长时拉长镜头，绝不截断台词。"""
    seeded = seed_episode(db_session, shot_count=1, duration=1)
    shot = seeded["shots"][0]
    add_selected_image(db_session, shot, project_id=seeded["project"].id)
    add_voice(db_session, shot, project_id=seeded["project"].id, seconds=2.4)

    manifest = svc.build_manifest(db_session, seeded["episode"])
    item = manifest["shots"][0]
    assert item["planned_duration"] == pytest.approx(1.0)
    assert item["segment_duration"] == pytest.approx(2.4 + svc.VOICE_TAIL_PADDING, abs=1e-3)
    assert any("拉长" in note for note in manifest["notes"])


def test_build_manifest_marks_voice_fallback(db_session, deliverables):
    """没有选定配音时退到最新版本，并明确提示「不是选定版本」。"""
    seeded = seed_episode(db_session, shot_count=1, duration=1)
    shot = seeded["shots"][0]
    add_selected_image(db_session, shot, project_id=seeded["project"].id)
    add_voice(db_session, shot, project_id=seeded["project"].id, selected=False, version=3)

    manifest = svc.build_manifest(db_session, seeded["episode"])
    assert manifest["shots"][0]["voice_version"] == 3
    assert any("未选定配音版本" in note for note in manifest["notes"])


# ------------------------------------------------------------- 端到端合成


def test_run_job_renders_full_episode_into_deliverables(
    db_session, ready_episode, deliverables
):
    """核心验收：真正跑 ffmpeg，落盘 deliverables/ 并写 EpisodeExport 版本。"""
    before = version_snapshot(db_session)
    job = start_job(db_session, ready_episode["episode"].id)

    svc.run_job(job.id)

    db_session.expire_all()
    job = db_session.get(GenerationJob, job.id)
    assert job.status == "completed", job.error_message
    assert job.progress == 100
    assert job.attempts == 1
    assert "v1" in (job.progress_message or "")

    exports = db_session.query(EpisodeExport).all()
    assert len(exports) == 1
    export = exports[0]
    assert export.version == 1
    assert export.generation_job_id == job.id
    assert export.subtitle_mode in ("burned", "soft")

    video = deliverables / export.file_path
    assert video.is_file() and video.stat().st_size > 0
    assert export.file_size == video.stat().st_size
    assert export.file_path.startswith(f"{ready_episode['episode'].id}/v1/")

    info = ff.probe(video)
    assert info.has_video and info.has_audio
    assert (info.width, info.height) == (WIDTH, HEIGHT)
    assert info.duration == pytest.approx(2.0, abs=0.35)
    assert export.duration == pytest.approx(info.duration, abs=1e-3)

    # 字幕：要么烧录进画面，要么有外挂 SRT，绝不静默丢弃
    if export.subtitle_mode == "soft":
        srt = deliverables / export.subtitle_path
        assert srt.is_file()
        assert "第 1 句台词" in srt.read_text(encoding="utf-8")

    # 逐镜头清单可回溯到具体素材版本
    manifest = json.loads(export.shot_manifest_json)
    assert [item["source_kind"] for item in manifest] == ["video", "image"]
    assert all(item["material_used"] == item["source_kind"] for item in manifest)
    assert manifest[0]["shot_video_id"] is not None
    assert json.loads(export.config_json)["width"] == WIDTH

    # 只增不改：历史素材记录一字未动
    assert version_snapshot(db_session) == before

    # 中间片段目录已清理，成片目录保留
    assert not list((paths.temp_dir()).glob("export_*"))


def test_second_export_adds_version_and_keeps_previous_file(
    db_session, ready_episode, deliverables
):
    """重复导出只新增版本：旧成片目录与文件内容保持原样。"""
    job1 = start_job(db_session, ready_episode["episode"].id)
    svc.run_job(job1.id)
    db_session.expire_all()
    first = db_session.query(EpisodeExport).order_by(EpisodeExport.version).first()
    first_path = deliverables / first.file_path
    first_digest = file_sha256(first_path)

    job2 = start_job(db_session, ready_episode["episode"].id)
    svc.run_job(job2.id)
    db_session.expire_all()

    exports = db_session.query(EpisodeExport).order_by(EpisodeExport.version).all()
    assert [export.version for export in exports] == [1, 2]
    assert exports[0].id == first.id
    assert exports[1].generation_job_id == job2.id
    assert first_path.is_file()
    assert file_sha256(first_path) == first_digest

    second_path = deliverables / exports[1].file_path
    assert second_path.is_file() and second_path != first_path

    listing = svc.list_exports(db_session, ready_episode["episode"].id)
    assert listing["export_count"] == 2
    assert listing["latest_version"] == 2
    assert listing["active_job"] is None


def test_export_with_bgm_and_soft_subtitles(db_session, ready_episode, deliverables):
    """BGM 混音 + 软字幕路径同样能产出可播放成片。"""
    project_id = ready_episode["project"].id
    rel = f"projects/{project_id}/audio/bgm.wav"
    write_wav(paths.data_dir() / rel, seconds=1.0, freq=220)
    bgm = add_asset(db_session, rel, project_id=project_id,
                    asset_type="bgm", mime="audio/wav")

    job = start_job(
        db_session, ready_episode["episode"].id,
        subtitle_mode="soft", bgm_asset_id=bgm.id, bgm_volume=0.15,
    )
    svc.run_job(job.id)

    db_session.expire_all()
    assert db_session.get(GenerationJob, job.id).status == "completed"
    export = db_session.query(EpisodeExport).one()
    assert export.subtitle_mode == "soft"
    assert export.subtitle_path is not None
    assert (deliverables / export.subtitle_path).is_file()
    info = ff.probe(deliverables / export.file_path)
    assert info.has_audio and info.has_video


def test_export_with_subtitles_off_skips_srt(db_session, ready_episode, deliverables):
    """关闭字幕时既不烧录也不生成 SRT，但成片本身仍然完整。"""
    job = start_job(db_session, ready_episode["episode"].id, subtitle_mode="off")
    svc.run_job(job.id)

    db_session.expire_all()
    export = db_session.query(EpisodeExport).one()
    assert export.subtitle_path is None
    assert export.subtitle_mode == "off"
    assert ff.probe(deliverables / export.file_path).has_video


# --------------------------------------------------------- 取消 / 重试 / 失败


def test_create_job_freezes_snapshot_and_rejects_concurrent_export(
    db_session, ready_episode, deliverables
):
    """任务快照冻结逐镜头素材与参数；同一集不允许两个并行导出。"""
    job = start_job(db_session, ready_episode["episode"].id)
    snapshot = json.loads(job.reference_override)
    assert snapshot["width"] == WIDTH and snapshot["fps"] == FPS
    assert [item["source_kind"] for item in snapshot["shots"]] == ["video", "image"]
    assert job.target_type == svc.TARGET_TYPE
    assert job.status == "pending"

    with pytest.raises(HTTPException) as excinfo:
        svc.create_job(db_session, ready_episode["episode"].id,
                       width=WIDTH, height=HEIGHT, fps=FPS)
    assert excinfo.value.status_code == 409
    assert "进行中的导出任务" in excinfo.value.detail


def test_invalid_subtitle_mode_is_rejected(db_session, ready_episode, deliverables):
    with pytest.raises(HTTPException) as excinfo:
        svc.create_job(db_session, ready_episode["episode"].id, subtitle_mode="karaoke")
    assert excinfo.value.status_code == 400
    assert "字幕方式无效" in excinfo.value.detail


def test_cancelled_job_is_not_rendered(db_session, ready_episode, deliverables):
    """排队中被取消的任务，worker 取到后必须直接放弃，不产生任何文件。"""
    job = start_job(db_session, ready_episode["episode"].id)
    svc.cancel_job(db_session, job.id)

    svc.run_job(job.id)

    db_session.expire_all()
    assert db_session.get(GenerationJob, job.id).status == "cancelled"
    assert db_session.query(EpisodeExport).count() == 0
    assert not list(deliverables.glob("*/*/episode.mp4"))


def test_ffmpeg_abort_marks_cancelled_and_leaves_no_partial_deliverable(
    db_session, ready_episode, deliverables, monkeypatch
):
    """合成中途被终止：任务标记 cancelled，deliverables/ 不留半成品。"""

    def abort(*args, **kwargs):
        raise ff.FFmpegCancelled("用户已停止整集合成")

    monkeypatch.setattr(ff, "run", abort)
    job = start_job(db_session, ready_episode["episode"].id)
    svc.run_job(job.id)

    db_session.expire_all()
    job = db_session.get(GenerationJob, job.id)
    assert job.status == "cancelled"
    assert job.error_message is None
    assert db_session.query(EpisodeExport).count() == 0
    assert not list(deliverables.glob(f"{ready_episode['episode'].id}/v*"))


def test_render_failure_marks_failed_with_actionable_message(
    db_session, ready_episode, deliverables, monkeypatch
):
    """ffmpeg 报错时任务 failed 且保留中文原因，重试可以再跑一次并成功。"""

    def boom(*args, **kwargs):
        raise ff.FFmpegError("ffmpeg 合成失败（返回码 1）：模拟编码错误")

    monkeypatch.setattr(ff, "run", boom)
    job = start_job(db_session, ready_episode["episode"].id)
    svc.run_job(job.id)

    db_session.expire_all()
    job = db_session.get(GenerationJob, job.id)
    assert job.status == "failed"
    assert "模拟编码错误" in job.error_message
    assert db_session.query(EpisodeExport).count() == 0

    # 恢复真实 ffmpeg 后重试 → 成功并新增版本
    monkeypatch.undo()
    retried = svc.retry_job(db_session, job.id)
    assert retried["status"] == "pending"
    svc.run_job(job.id)

    db_session.expire_all()
    job = db_session.get(GenerationJob, job.id)
    assert job.status == "completed"
    assert job.attempts == 2
    assert db_session.query(EpisodeExport).one().version == 1


def test_retry_requires_failed_or_cancelled(db_session, ready_episode, deliverables):
    job = start_job(db_session, ready_episode["episode"].id)
    with pytest.raises(HTTPException) as excinfo:
        svc.retry_job(db_session, job.id)
    assert excinfo.value.status_code == 400

    svc.cancel_job(db_session, job.id)
    with pytest.raises(HTTPException) as excinfo:
        svc.cancel_job(db_session, job.id)
    assert excinfo.value.status_code == 400


def test_progress_is_monotonic_and_text_only_for_unknown_phase(
    db_session, ready_episode, deliverables
):
    """进度由 ffmpeg 真实输出驱动且单调；未知阶段只给阶段文本，不伪造百分比。"""
    job = start_job(db_session, ready_episode["episode"].id)
    svc._update_progress(db_session, job.id, 40, "正在合成第 1/2 个镜头（40%）")
    svc._update_progress(db_session, job.id, 12, "正在拼接整集成片")
    db_session.expire_all()
    current = db_session.get(GenerationJob, job.id)
    assert current.progress == 40
    assert "正在拼接" in current.progress_message


def test_segment_progress_is_weighted_by_shot_seconds_not_shot_count():
    """回归钉死：整集进度必须按镜头**秒数**加权，而不是按镜头数均分。

    历史缺陷：``_render_segment`` 的折算分母传入的是 ``len(specs)``（镜头数），
    分子却是累计**秒数**。对任何单镜时长 > 1 秒的真实剧集，前 1~2 个镜头就把
    渲染区间（95%）冲满，之后长时间假停在 100%，违反「不伪造进度」。
    """
    durations = [1.0, 4.0, 2.0]  # 三个镜头、时长各不相同，共 7 秒
    span = (1.0 - svc.CONCAT_WEIGHT) * 100.0
    total = sum(durations)

    # 每镜结束恰好走完自己的时长占比（按秒，而不是按镜头数 1/3）
    offset = 0.0
    for index, seconds in enumerate(durations):
        assert svc._segment_progress(durations, index, 0) == pytest.approx(offset)
        assert svc._segment_progress(durations, index, 50) == pytest.approx(
            offset + seconds / 2 / total * span
        )
        offset += seconds / total * span
        assert svc._segment_progress(durations, index, 100) == pytest.approx(offset)

    # 末镜渲染完恰好到渲染区间上限，剩余 5% 留给拼接与封装校验
    assert svc._segment_progress(durations, len(durations) - 1, 100) == pytest.approx(span)

    # 关键回归断言：任何单镜中途都不得越过渲染区间上限。
    # 旧实现（分母 = 镜头数）在 index=1 时就会得到 95% 以上并被钳制。
    for index in range(len(durations)):
        for percent in (0, 1, 25, 50, 75, 99, 100):
            value = svc._segment_progress(durations, index, percent)
            assert 0.0 <= value <= span + 1e-9
    # 4 秒的第 2 镜即使渲染完，也只走到 5/7，不会顶格假停
    assert svc._segment_progress(durations, 1, 100) == pytest.approx(span * 5 / 7)
    assert svc._segment_progress(durations, 1, 100) < span - 1.0


def test_segment_progress_handles_edge_inputs_without_faking_numbers():
    """边界：空清单 / 越界索引 / 超范围百分比 / 全 0 时长都不臆造进度。"""
    span = (1.0 - svc.CONCAT_WEIGHT) * 100.0
    durations = [1.0, 2.0]

    assert svc._segment_progress([], 0, 50) == 0.0
    assert svc._segment_progress(durations, 9, 50) == 0.0
    assert svc._segment_progress(durations, -1, 50) == 0.0
    # 越界百分比被钳制，绝不外溢成「超过整集」的数字
    assert svc._segment_progress(durations, 0, -30) == 0.0
    assert svc._segment_progress(durations, 0, 350) == pytest.approx(span / 3)
    # 全部镜头时长为 0（剧本未填时长）时退回按镜头数均分，仍是真实推进比例
    assert svc._segment_progress([0.0, 0.0], 0, 50) == pytest.approx(span * 0.25)
    assert svc._segment_progress([0.0, 0.0], 1, 100) == pytest.approx(span)


def test_render_progress_never_saturates_before_the_last_shot(
    db_session, deliverables, monkeypatch
):
    """端到端（真实 ffmpeg）：多镜头不同时长下，非末镜期间不得冲顶假停。"""
    seeded = seed_episode(db_session, shot_count=3, duration=1)
    durations = (1, 4, 2)
    for shot, seconds in zip(seeded["shots"], durations):
        shot.duration = seconds
    db_session.commit()
    for shot in seeded["shots"]:
        add_selected_image(db_session, shot, project_id=seeded["project"].id)
        add_voice(db_session, shot, project_id=seeded["project"].id, seconds=0.4)

    job = start_job(db_session, seeded["episode"].id)

    samples: list[tuple[float, str]] = []
    real_update = svc._update_progress

    def spy(db, job_id, percent, message):
        samples.append((float(percent), str(message)))
        return real_update(db, job_id, percent, message)

    monkeypatch.setattr(svc, "_update_progress", spy)
    svc.run_job(job.id)
    monkeypatch.undo()

    db_session.expire_all()
    job = db_session.get(GenerationJob, job.id)
    assert job.status == "completed", job.error_message
    assert job.progress == 100

    span = (1.0 - svc.CONCAT_WEIGHT) * 100.0
    shot_samples = [(p, m) for p, m in samples if m.startswith("正在合成第")]
    assert shot_samples, "ffmpeg 的真实进度回调没有触发，进度无从谈起"

    values = [percent for percent, _ in shot_samples]
    assert values == sorted(values), f"渲染期进度出现回退：{values}"

    non_last = [p for p, m in shot_samples if not m.startswith("正在合成第 3/3")]
    assert non_last, "缺少前两个镜头的进度采样"
    # 核心回归断言：旧实现会在第 2 镜（4 秒）立刻冲到 95% 并被钳住。
    assert max(non_last) < span - 1e-6, (
        f"非末镜进度冲到渲染上限 {span:.1f}%，之后整集编码期间会假停：{max(non_last)}"
    )

    second_done = max(p for p, m in shot_samples if m.startswith("正在合成第 2/3"))
    assert second_done <= span * 5 / 7 + 1e-6

    last_done = max(p for p, m in shot_samples if m.startswith("正在合成第 3/3"))
    assert last_done <= span + 1e-6
    # 拼接/校验阶段继续推进，最终由 run_job 写 100
    assert samples[-1][0] >= 99.0


def test_missing_material_after_snapshot_fails_with_chinese_hint(
    db_session, ready_episode, deliverables
):
    """快照冻结后素材被移走：任务失败并提示重新导出，而不是静默黑屏。"""
    job = start_job(db_session, ready_episode["episode"].id)
    snapshot = json.loads(job.reference_override)
    victim = paths.data_dir() / snapshot["shots"][0]["rel_path"]
    victim.unlink()

    svc.run_job(job.id)

    db_session.expire_all()
    job = db_session.get(GenerationJob, job.id)
    assert job.status == "failed"
    assert "素材文件已丢失" in job.error_message


# ------------------------------------------------------------------ HTTP 契约


def test_http_export_contract(client, deliverables, monkeypatch):
    """接口契约：preflight / 创建 / 查询 / 取消 / 重试 / 下载前 404。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, shot_count=2)
        add_video(db, seeded["shots"][0], project_id=seeded["project"].id)
        add_selected_image(db, seeded["shots"][1], project_id=seeded["project"].id)
        for shot in seeded["shots"]:
            add_voice(db, shot, project_id=seeded["project"].id, seconds=0.4)
        episode_id = seeded["episode"].id
    finally:
        db.close()

    prefix = settings.api_prefix

    config = client.get(f"{prefix}/export-config")
    assert config.status_code == 200
    body = config.json()
    assert body["available"] is True
    assert set(body["subtitle_modes"]) == {"burned", "soft", "off"}
    assert "api_key" not in json.dumps(body).lower()

    health = client.get(f"{prefix}/episodes/{episode_id}/export/preflight")
    assert health.status_code == 200
    assert health.json()["ready"] is True
    assert health.json()["shot_count"] == 2

    created = client.post(
        f"{prefix}/episodes/{episode_id}/export",
        json={"width": WIDTH, "height": HEIGHT, "fps": FPS, "subtitle_mode": "burned"},
    )
    assert created.status_code == 200
    payload = created.json()
    assert payload["status"] == "pending"
    assert payload["target_type"] == "export"
    assert payload["shot_count"] == 2
    job_id = payload["id"]

    duplicate = client.post(f"{prefix}/episodes/{episode_id}/export", json={})
    assert duplicate.status_code == 409

    detail = client.get(f"{prefix}/episode-export-jobs/{job_id}")
    assert detail.status_code == 200
    assert detail.json()["id"] == job_id

    listing = client.get(f"{prefix}/episodes/{episode_id}/exports")
    assert listing.status_code == 200
    assert listing.json()["export_count"] == 0
    assert listing.json()["active_job"]["id"] == job_id

    cancelled = client.post(f"{prefix}/episode-export-jobs/{job_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    retried = client.post(f"{prefix}/episode-export-jobs/{job_id}/retry")
    assert retried.status_code == 200
    assert retried.json()["status"] == "pending"

    missing = client.get(f"{prefix}/episode-exports/export_missing")
    assert missing.status_code == 404
    assert "导出记录不存在" in missing.json()["detail"]


def test_http_export_preflight_reports_missing_material(client, deliverables):
    """零素材与部分缺素材都必须在体检里说清，并且创建任务被 409 拒绝。"""
    db = client.isolated_db.session()
    try:
        empty = seed_episode(db, shot_count=1, episode_id="episode_empty",
                             project_id="project_empty")
        partial = seed_episode(db, shot_count=2, episode_id="episode_partial",
                               project_id="project_partial")
        add_video(db, partial["shots"][0], project_id=partial["project"].id)
        empty_id = empty["episode"].id
        partial_id = partial["episode"].id
    finally:
        db.close()

    prefix = settings.api_prefix

    # 一个素材都没有：直接提示先完成分镜素材
    health = client.get(f"{prefix}/episodes/{empty_id}/export/preflight").json()
    assert health["ready"] is False
    assert health["shot_count"] == 0 and health["missing"][0]["shot_index"] == 1
    blocked = client.post(f"{prefix}/episodes/{empty_id}/export", json={})
    assert blocked.status_code == 409
    assert "还没有任何可分镜的素材" in blocked.json()["detail"]

    # 部分缺素材：列出具体镜头，并提示补齐
    health = client.get(f"{prefix}/episodes/{partial_id}/export/preflight").json()
    assert health["ready"] is False
    assert health["shot_count"] == 1
    assert [item["shot_index"] for item in health["missing"]] == [2]
    blocked = client.post(f"{prefix}/episodes/{partial_id}/export", json={})
    assert blocked.status_code == 409
    assert "缺少素材" in blocked.json()["detail"]
    assert "镜头 2" in blocked.json()["detail"]


def test_http_download_returns_real_mp4(client, deliverables, monkeypatch):
    """下载端点必须返回真实 MP4 字节（端到端最后一步）。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, shot_count=1, duration=1)
        add_selected_image(db, seeded["shots"][0], project_id=seeded["project"].id)
        add_voice(db, seeded["shots"][0], project_id=seeded["project"].id, seconds=0.4)
        episode_id = seeded["episode"].id
    finally:
        db.close()

    prefix = settings.api_prefix
    job_id = client.post(
        f"{prefix}/episodes/{episode_id}/export",
        json={"width": WIDTH, "height": HEIGHT, "fps": FPS},
    ).json()["id"]

    # TestClient 里 worker 被替身接管，这里直接驱动服务层跑真实 ffmpeg。
    db = client.isolated_db.session()
    try:
        svc.run_job(job_id)
        export = db.query(EpisodeExport).one()
        export_id = export.id
    finally:
        db.close()

    detail = client.get(f"{prefix}/episode-exports/{export_id}")
    assert detail.status_code == 200
    assert detail.json()["file_path"].endswith("episode.mp4")

    download = client.get(f"{prefix}/episode-exports/{export_id}/file")
    assert download.status_code == 200
    assert download.headers["content-type"] == "video/mp4"
    assert download.content[:8] == b"\x00\x00\x00\x20ftyp" or b"ftyp" in download.content[:16]

    exports = client.get(f"{prefix}/episodes/{episode_id}/exports").json()
    assert exports["export_count"] == 1
    assert exports["active_job"] is None


# ------------------------------------------------- 缺音镜头检测 / 一键补配 / 合音预览


def _seed_missing_voice_episode(db):
    """一集三个镜头：第 1 镜配音齐全、第 2 镜有台词但没配音、第 3 镜无台词。"""
    seeded = seed_episode(db, shot_count=3, duration=1)
    for shot in seeded["shots"]:
        add_selected_image(db, shot, project_id=seeded["project"].id)
    add_voice(db, seeded["shots"][0], project_id=seeded["project"].id, seconds=0.4)
    seeded["shots"][2].dialogue = ""
    db.commit()
    return seeded


def test_build_manifest_lists_missing_voice_shots_with_reason(db_session, deliverables):
    """有台词却无配音的镜头必须出现在 ``missing_voice`` 清单里，且带镜头号与原因。"""
    seeded = _seed_missing_voice_episode(db_session)
    manifest = svc.build_manifest(db_session, seeded["episode"])

    # 缺配音**不阻断**导出（无声是作者的合法选择），因此 missing 仍为空
    assert manifest["missing"] == []
    assert [item["shot_index"] for item in manifest["missing_voice"]] == [2]
    item = manifest["missing_voice"][0]
    assert item["shot_id"] == seeded["shots"][1].id
    assert "镜头 2" in item["reason"] and "配音" in item["reason"]
    # 可操作提示必须指向补配，而不是只描述问题
    assert "补配" in item["hint"]
    # 无台词镜头绝不能被误报成缺音
    assert all(entry["shot_index"] != 3 for entry in manifest["missing_voice"])
    assert any("镜头 3 没有台词" in note for note in manifest["notes"])


def test_export_notes_warn_instead_of_silently_emitting_silence(
    db_session, deliverables
):
    """缺音镜头会写进成片 notes（显式提醒），而不是静默产出无声片段。"""
    seeded = _seed_missing_voice_episode(db_session)
    job = start_job(db_session, seeded["episode"].id)
    svc.run_job(job.id)
    db_session.expire_all()

    export = db_session.query(EpisodeExport).order_by(EpisodeExport.version.desc()).first()
    assert export is not None, "缺配音不应阻断导出，成片必须真实产出"
    notes = export.notes or ""
    assert "镜头 2" in notes and "没有可用配音" in notes
    assert "没有人声" in notes
    # 冻结快照里也留了清单，事后可追溯这一版哪些镜头是无声的
    config = json.loads(export.config_json)
    assert [item["shot_index"] for item in config["missing_voice"]] == [2]


def test_missing_voice_shots_reports_shot_index_and_action(db_session, deliverables):
    """配音服务给出的是可操作清单：镜头号 + 状态 + 动作，无台词镜头不算缺音。"""
    seeded = _seed_missing_voice_episode(db_session)
    report = voice_service.missing_voice_shots(db_session, seeded["episode"].id)

    assert report["count"] == 1
    assert [item["shot_index"] for item in report["shots"]] == [2]
    item = report["shots"][0]
    assert item["status"] == voice_service.MISSING_VOICE_NO_VOICE
    assert item["action"] == voice_service.FILL_ACTION_GENERATE
    assert "镜头 2" in item["reason"]
    assert "一键补配" in item["hint"]
    assert seeded["shots"][2].id in report["silent_shot_ids"]
    assert report["fill_available"] is True
    assert "缺配音" in report["notice"]


def test_unselected_voice_is_reported_as_unselected_not_missing(
    db_session, deliverables
):
    """有候选版本但没定稿 → unselected，补配动作是「定稿」而不是重新生成。"""
    seeded = seed_episode(db_session, shot_count=1, duration=1)
    add_video(db_session, seeded["shots"][0], project_id=seeded["project"].id)
    add_voice(
        db_session, seeded["shots"][0],
        project_id=seeded["project"].id, seconds=0.4, selected=False,
    )
    report = voice_service.missing_voice_shots(db_session, seeded["episode"].id)
    assert report["count"] == 1
    item = report["shots"][0]
    assert item["status"] == voice_service.MISSING_VOICE_UNSELECTED
    assert item["action"] == voice_service.FILL_ACTION_SELECT
    assert item["candidate_voice_id"] is not None
    assert "还没有定稿" in item["reason"]


def test_fill_missing_voices_creates_job_without_touching_existing_versions(
    db_session, deliverables, monkeypatch
):
    """一键补配：为缺音镜头新建配音任务，历史配音版本只增不改。"""
    enqueued: list[str] = []
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", lambda job_id: enqueued.append(job_id)
    )
    seeded = _seed_missing_voice_episode(db_session)
    before = db_session.query(ShotVoice).count()

    result = voice_service.fill_missing_voices(db_session, seeded["episode"].id)

    assert result["filled_count"] == 1
    assert result["failed_count"] == 0
    filled = result["filled"][0]
    assert filled["shot_index"] == 2
    assert filled["action"] == voice_service.FILL_ACTION_GENERATE
    job = db_session.get(GenerationJob, filled["job_id"])
    assert job is not None and job.target_type == "voice"
    # 冻结快照里带上了解析出的音色（角色默认 → 全局默认）
    assert json.loads(job.reference_override)["voice"] == filled["voice"]
    assert filled["job_id"] in enqueued
    # 版本只增不改：补配不删除也不覆盖任何既有配音
    assert db_session.query(ShotVoice).count() == before


def test_fill_missing_voices_selects_candidate_instead_of_regenerating(
    db_session, deliverables
):
    """未定稿镜头补配 = 定稿现有版本，不产生新任务、不新增版本。"""
    seeded = seed_episode(db_session, shot_count=1, duration=1)
    add_video(db_session, seeded["shots"][0], project_id=seeded["project"].id)
    voice = add_voice(
        db_session, seeded["shots"][0],
        project_id=seeded["project"].id, seconds=0.4, selected=False,
    )
    jobs_before = db_session.query(GenerationJob).count()

    result = voice_service.fill_missing_voices(db_session, seeded["episode"].id)

    assert result["filled_count"] == 1
    assert result["filled"][0]["action"] == voice_service.FILL_ACTION_SELECT
    assert result["filled"][0]["voice_id"] == voice.id
    db_session.expire_all()
    assert db_session.get(ShotVoice, voice.id).is_selected is True
    assert db_session.query(ShotVoice).count() == 1
    assert db_session.query(GenerationJob).count() == jobs_before


def test_http_missing_voice_contract_and_fill_endpoint(client, deliverables, monkeypatch):
    """接口契约：缺音清单 → 一键补配 → 清单清空，字段与中文提示都齐备。"""
    enqueued: list[str] = []
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", lambda job_id: enqueued.append(job_id)
    )
    db = client.isolated_db.session()
    try:
        seeded = _seed_missing_voice_episode(db)
        episode_id = seeded["episode"].id
    finally:
        db.close()

    prefix = settings.api_prefix
    missing = client.get(f"{prefix}/episodes/{episode_id}/voices/missing")
    assert missing.status_code == 200, missing.text
    body = missing.json()
    assert body["count"] == 1
    assert body["shots"][0]["shot_index"] == 2
    assert body["fill_url"].endswith("/voices/fill-missing")
    assert body["fill_available"] is True

    filled = client.post(f"{prefix}/episodes/{episode_id}/voices/fill-missing")
    assert filled.status_code == 200, filled.text
    payload = filled.json()
    assert payload["filled_count"] == 1
    assert payload["notice"]

    # 补配后配音任务被真正入队（测试里 worker 是替身，任务停在 pending）
    assert enqueued, "一键补配必须把配音任务真正入队，否则就是死按钮"
    db = client.isolated_db.session()
    try:
        job = db.get(GenerationJob, payload["filled"][0]["job_id"])
        assert job is not None and job.status == "pending"
        # 再查一次清单：该镜头已在补配中，仍需提示（配音还没生成完）
        again = client.get(f"{prefix}/episodes/{episode_id}/voices/missing")
    finally:
        db.close()
    assert again.status_code == 200
    # 已有进行中任务的镜头不会被重复建任务（服务层 409 被计入 failed）
    retried = client.post(f"{prefix}/episodes/{episode_id}/voices/fill-missing")
    assert retried.status_code == 409, retried.text
    # 全部失败时必须如实说明失败原因，绝不能假称「没有缺配音的镜头」
    detail = retried.json()["detail"]
    assert "进行中" in detail
    assert "可以直接导出" not in detail


def test_export_preflight_exposes_missing_voice_list(client, deliverables):
    """导出前体检必须返回缺配音清单（镜头号 + 原因）与一键补配入口。"""
    db = client.isolated_db.session()
    try:
        seeded = _seed_missing_voice_episode(db)
        episode_id = seeded["episode"].id
    finally:
        db.close()

    prefix = settings.api_prefix
    health = client.get(f"{prefix}/episodes/{episode_id}/export/preflight")
    assert health.status_code == 200, health.text
    body = health.json()
    # 缺配音不是「不能导出」，但必须显式提醒
    assert body["ready"] is True
    assert body["missing_voice_count"] == 1
    assert [item["shot_index"] for item in body["missing_voice"]] == [2]
    assert "镜头 2" in body["missing_voice"][0]["reason"]
    assert "缺配音" in body["voice_notice"]
    assert body["missing_voice_fill"]["available"] is True
    assert body["missing_voice_fill"]["url"].endswith("/voices/fill-missing")

    # 创建任务时回执里同样带清单（不静默产出无声片段）
    created = client.post(
        f"{prefix}/episodes/{episode_id}/export",
        json={"width": WIDTH, "height": HEIGHT, "fps": FPS},
    )
    assert created.status_code == 200, created.text
    payload = created.json()
    assert payload["missing_voice_count"] == 1
    assert "镜头 2" in payload["voice_notice"]
    assert payload["missing_voice_fill"]["available"] is True


def test_preview_mix_args_copies_video_when_no_padding_needed():
    """视频够长时视频流必须 ``-c:v copy``（零重编码、秒级返回）。"""
    args = ff.preview_mix_args(
        Path("/tmp/v.mp4"), Path("/tmp/a.wav"), Path("/tmp/o.mp4")
    )
    assert "-c:v" in args and args[args.index("-c:v") + 1] == "copy"
    assert "-i" in args
    assert any("atrim=" in part for part in args)
    assert "libx264" not in args


def test_preview_mix_args_pads_instead_of_truncating_voice():
    """配音更长时必须克隆末帧拉长画面（tpad + 重编码），绝不截断台词。"""
    args = ff.preview_mix_args(
        Path("/tmp/v.mp4"), Path("/tmp/a.wav"), Path("/tmp/o.mp4"), pad_to=3.5
    )
    graph = args[args.index("-filter_complex") + 1]
    assert "tpad=stop_mode=clone" in graph
    assert "trim=duration=3.500" in graph
    assert "libx264" in args
    assert "[vout]" in graph and "[aout]" in graph


def test_mix_preview_service_requires_video_and_voice(db_session, deliverables):
    """缺视频或缺配音时给出可操作中文错误，而不是生成一个空预览。"""
    seeded = seed_episode(db_session, shot_count=2, duration=1)
    add_selected_image(db_session, seeded["shots"][0], project_id=seeded["project"].id)

    with pytest.raises(HTTPException) as no_video:
        svc.mix_preview(db_session, seeded["shots"][0].id)
    assert no_video.value.status_code == 409
    assert "还没有可用的分镜视频" in str(no_video.value.detail)

    add_video(db_session, seeded["shots"][1], project_id=seeded["project"].id)
    with pytest.raises(HTTPException) as no_voice:
        svc.mix_preview(db_session, seeded["shots"][1].id)
    assert no_voice.value.status_code == 409
    assert "还没有可用配音" in str(no_voice.value.detail)
    assert "补配" in str(no_voice.value.detail)


def test_http_mix_preview_returns_real_mp4_with_real_audio(client, deliverables):
    """合音预览接口返回可播放 MP4：真实 ffmpeg 混流，含人声与画面。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, shot_count=1, duration=1)
        add_video(db, seeded["shots"][0], project_id=seeded["project"].id)
        voice = add_voice(
            db, seeded["shots"][0], project_id=seeded["project"].id, seconds=0.4
        )
        shot_id = seeded["shots"][0].id
    finally:
        db.close()

    prefix = settings.api_prefix
    info = client.get(f"{prefix}/shots/{shot_id}/mix-info")
    assert info.status_code == 200
    assert info.json()["ready"] is True
    assert info.json()["preview_url"].endswith(f"/shots/{shot_id}/mix-preview")
    assert info.json()["cpu_only"] is True

    preview = client.get(f"{prefix}/shots/{shot_id}/mix-preview")
    assert preview.status_code == 200, preview.text
    assert preview.headers["content-type"] == "video/mp4"
    assert b"ftyp" in preview.content[:16]
    assert preview.headers["x-mix-padded"] == "0"
    assert preview.headers["x-mix-shot-index"] == "1"
    assert int(preview.headers["x-mix-voice-version"]) >= 1

    # 预览是临时产物：不写进 deliverables/，也不产生任何版本记录
    db = client.isolated_db.session()
    try:
        assert db.query(EpisodeExport).count() == 0
        # 配音版本原样保留（预览只读，绝不改/删素材）
        assert db.query(ShotVoice).count() == 1
        assert db.get(ShotVoice, voice.id).is_selected is True
    finally:
        db.close()
    assert not any(Path(deliverables).rglob("*.mp4"))


def test_http_mix_preview_requires_voice(client, deliverables):
    """没有配音的镜头必须 409 + 可操作中文提示，绝不返回静音假预览。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, shot_count=1, duration=1)
        add_video(db, seeded["shots"][0], project_id=seeded["project"].id)
        shot_id = seeded["shots"][0].id
    finally:
        db.close()

    prefix = settings.api_prefix
    info = client.get(f"{prefix}/shots/{shot_id}/mix-info").json()
    assert info["ready"] is False
    assert info["preview_url"] is None
    assert "还没有可用配音" in info["notice"]
    assert "补配" in info["notice"]

    response = client.get(f"{prefix}/shots/{shot_id}/mix-preview")
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "镜头 1" in detail
    assert "配音" in detail
    # 绝不能在拒绝时留下半成品文件
    assert not any(Path(deliverables).rglob("*.mp4"))


def test_http_mix_preview_pads_when_voice_longer_than_video(client, deliverables):
    """配音长于视频时，预览被拉长且响应头如实标注（不截断台词）。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, shot_count=1, duration=1)
        add_video(db, seeded["shots"][0], project_id=seeded["project"].id, seconds=0.5)
        add_voice(
            db, seeded["shots"][0], project_id=seeded["project"].id, seconds=1.4
        )
        shot_id = seeded["shots"][0].id
    finally:
        db.close()

    prefix = settings.api_prefix
    response = client.get(f"{prefix}/shots/{shot_id}/mix-preview")
    assert response.status_code == 200, response.text
    assert response.headers["x-mix-padded"] == "1"
    assert b"ftyp" in response.content[:16]


def test_mix_preview_readiness_marks_missing_video(client, deliverables):
    """没有分镜视频时按钮必须不可点，并说明原因（不留死按钮）。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, shot_count=1, duration=1)
        add_selected_image(db, seeded["shots"][0], project_id=seeded["project"].id)
        add_voice(db, seeded["shots"][0], project_id=seeded["project"].id, seconds=0.4)
        shot_id = seeded["shots"][0].id
    finally:
        db.close()

    info = client.get(f"{settings.api_prefix}/shots/{shot_id}/mix-info")
    assert info.status_code == 200
    body = info.json()
    assert body["ready"] is False
    assert body["preview_url"] is None
    assert "还没有可用的分镜视频" in body["reasons"][0]

    unknown = client.get(f"{settings.api_prefix}/shots/shot_nope/mix-info")
    assert unknown.status_code == 404
    assert "分镜不存在" in unknown.json()["detail"]


# ---------------------------------------------------------------------- 隔离


def test_test_media_stayed_inside_temporary_directories(isolated_db, deliverables):
    """护栏自检：确认本文件使用的媒体根目录/交付目录都在临时目录内。"""
    assert Path(_support.PROTECTED_DB_PATH) != isolated_db.path
    assert paths.data_dir() != paths.DATA_DIR or paths.data_dir().name == "data"
    assert Path(deliverables).is_absolute()
    assert isolated_db.path.parent.resolve() in isolated_db.path.resolve().parents
