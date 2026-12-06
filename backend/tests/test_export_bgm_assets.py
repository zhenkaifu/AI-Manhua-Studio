"""T3 验收：整集导出 BGM 素材上传与选择校验。

逐项钉住验收标准（全部在临时目录 + 临时 SQLite 中执行，不触网、
不写真实 ``data/`` 或 ``deliverables/``）：

1. **上传接口**：``POST /projects/{id}/audio-assets`` 落盘到
   ``data/projects/<id>/audio``（经 ``paths.projects_dir()`` / ``temp_dir()``），
   登记为 ``Asset(asset_type="bgm")``，并按服务端生成的唯一文件名保存；
   非音频 / 空文件 / 超限一律给可操作中文错误。
2. **禁止目录穿越**：``safe_media_path`` 拒绝 ``..`` 与越界路径；即使客户端
   上传名为 ``../../evil.wav`` 的文件，落盘位置仍在项目音频目录内。
3. **BGM 引用校验**：``bgm_asset_id`` 不存在 / 属于别的项目 / 不是音频 /
   文件已丢失，都在**入队前**返回 404 / 400 / 409 与中文提示，绝不静默无 BGM。
4. **参数冻结**：创建任务时把 BGM 的 id / 相对路径 / MIME / 文件大小冻结进
   快照；排队期间上游改动不会让任务漂移；冻结文件事后被删则任务失败并说明
   原因（而不是交付一份没有音乐的成片）。
5. **版本只增不改**：连续两次带 BGM 的导出新增版本，旧成片文件原样保留。
"""

from __future__ import annotations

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
from app.database.models import (
    Asset,
    Episode,
    EpisodeExport,
    GenerationJob,
    Project,
    Shot,
    ShotImage,
)
from app.providers import ffmpeg_provider as ff
from app.services import asset_service
from app.services import episode_export_service as svc

WIDTH, HEIGHT, FPS = 320, 256, 8
PREFIX = settings.api_prefix


# ------------------------------------------------------------------- 素材工具


def write_wav(path: Path, seconds: float = 0.6, freq: int = 330) -> Path:
    """写一段 44.1kHz 立体声正弦波（模拟 BGM / 配音），纯标准库。"""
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


def wav_bytes(seconds: float = 0.6, freq: int = 330) -> bytes:
    """内存中的 WAV 字节（供 multipart 上传使用）。"""
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
        temp = Path(handle.name)
    try:
        return write_wav(temp, seconds=seconds, freq=freq).read_bytes()
    finally:
        temp.unlink(missing_ok=True)


def write_png(path: Path, color: str = "orange") -> Path:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (WIDTH, HEIGHT), color).save(path, format="PNG")
    return path


# ------------------------------------------------------------------- 数据播种


def seed_episode(db, *, episode_id: str = "episode_bgm",
                 project_id: str = "project_bgm") -> dict:
    """最小可导出的一集：项目 + 剧本 + 1 个镜头 + 1 张定稿图（无配音）。"""
    db.add(Project(id=project_id, name="T3 BGM 测试项目"))
    db.commit()
    db.add(Episode(id=episode_id, project_id=project_id, episode_number=1,
                   title="BGM 测试第一集"))
    db.commit()
    shot = Shot(
        id=f"{episode_id}_shot_1", episode_id=episode_id, shot_index=1,
        duration=1, scene="街道", camera="中景", action="动作",
        dialogue="角色甲：第 1 句台词",
    )
    db.add(shot)
    db.commit()

    rel = f"projects/{project_id}/images/{shot.id}.png"
    write_png(paths.data_dir() / rel)
    asset = Asset(project_id=project_id, asset_type="shot_image",
                  file_path=rel, mime_type="image/png")
    db.add(asset)
    db.commit()
    job = GenerationJob(
        project_id=project_id, episode_id=episode_id, shot_id=shot.id,
        target_type="shot", target_id=shot.id, prompt="p", seed=1,
    )
    db.add(job)
    db.commit()
    db.add(ShotImage(shot_id=shot.id, asset_id=asset.id, generation_job_id=job.id,
                     variation_index=1, version=1, is_selected=True))
    db.commit()
    return {"project_id": project_id, "episode_id": episode_id, "shot": shot}


def add_audio_asset(db, project_id: str, *, rel: str | None = None,
                    asset_type: str = "bgm", mime: str = "audio/wav",
                    write_file: bool = True, seconds: float = 0.6) -> Asset:
    """直接入库一条音频 Asset（用于构造「文件已丢失」等边界场景）。"""
    rel_path = rel or f"projects/{project_id}/audio/seeded_{asset_type}.wav"
    if write_file:
        write_wav(paths.data_dir() / rel_path, seconds=seconds)
    asset = Asset(project_id=project_id, asset_type=asset_type,
                  file_path=rel_path, mime_type=mime)
    db.add(asset)
    db.commit()
    db.refresh(asset)
    return asset


def add_image_asset(db, project_id: str) -> Asset:
    rel = f"projects/{project_id}/images/not_audio.png"
    write_png(paths.data_dir() / rel)
    asset = Asset(project_id=project_id, asset_type="shot_image",
                  file_path=rel, mime_type="image/png")
    db.add(asset)
    db.commit()
    db.refresh(asset)
    return asset


# ------------------------------------------------------------------- fixtures


@pytest.fixture()
def deliverables(tmp_path: Path):
    """成片目录指向临时目录，绝不写真实 ``deliverables/``。"""
    with paths.use_deliverables_dir(tmp_path / "deliverables") as root:
        yield root


@pytest.fixture()
def ready_episode(db_session, deliverables):
    seeded = seed_episode(db_session)
    return seeded


# ------------------------------------------------------------------ 1. 上传


def test_audio_upload_saves_inside_project_dir_and_registers_asset(tmp_path):
    """上传的 BGM 落在 ``data/projects/<id>/audio``，并登记为可引用的 Asset。"""
    with _support.installed_guards(), _support.isolated_database() as database:
        with _support.api_client(database, output_dir=tmp_path / "output") as client:
            db = database.session()
            try:
                db.add(Project(id="project_up", name="上传项目"))
                db.commit()
            finally:
                db.close()

            payload = wav_bytes(0.5)
            response = client.post(
                f"{PREFIX}/projects/project_up/audio-assets",
                files={"file": ("我的背景音乐 (1).wav", payload, "audio/wav")},
            )
            assert response.status_code == 200, response.text
            body = response.json()
            # 字段名以真实响应为准（AudioAssetOut）
            assert body["asset_type"] == "bgm"
            assert body["mime_type"] == "audio/wav"
            assert body["file_size"] == len(payload)
            assert body["is_audio"] is True
            assert body["project_id"] == "project_up"

            # 落盘位置：data/projects/<project_id>/audio/<随机名>.wav
            rel = Path(body["file_path"])
            assert rel.parts[:3] == ("projects", "project_up", "audio")
            assert rel.suffix == ".wav"
            # 用户原始文件名不得成为落盘文件名（避免路径注入与重名覆盖）
            assert "我的背景音乐" not in rel.name
            stored = paths.data_dir() / rel
            assert stored.is_file()
            assert stored.read_bytes() == payload
            # 严格限制在隔离出来的临时媒体根目录内
            assert str(stored.resolve()).startswith(str(paths.data_dir().resolve()))

            listing = client.get(f"{PREFIX}/projects/project_up/audio-assets")
            assert listing.status_code == 200
            ids = [item["id"] for item in listing.json()]
            assert body["id"] in ids

            # 同一个文件可通过通用资产接口读回（下载校验）
            fetched = client.get(f"{PREFIX}/assets/{body['id']}/file")
            assert fetched.status_code == 200
            assert fetched.content == payload


def test_audio_upload_rejects_non_audio_empty_and_oversize(tmp_path, monkeypatch):
    """非音频 / 空文件 / 超过上限都必须给可操作中文错误，且不落盘。"""
    with _support.installed_guards(), _support.isolated_database() as database:
        with _support.api_client(database, output_dir=tmp_path / "output") as client:
            db = database.session()
            try:
                db.add(Project(id="project_rej", name="拒绝项目"))
                db.commit()
            finally:
                db.close()

            wrong_type = client.post(
                f"{PREFIX}/projects/project_rej/audio-assets",
                files={"file": ("x.png", b"\x89PNG\r\n\x1a\n", "image/png")},
            )
            assert wrong_type.status_code == 400
            assert "音频" in wrong_type.json()["detail"]

            empty = client.post(
                f"{PREFIX}/projects/project_rej/audio-assets",
                files={"file": ("x.wav", b"", "audio/wav")},
            )
            assert empty.status_code == 400
            assert "空文件" in empty.json()["detail"]

            # 上限来自配置（不硬编码在业务代码里），这里临时收紧以验证生效
            monkeypatch.setattr(settings, "max_audio_upload_bytes", 1024)
            oversize = client.post(
                f"{PREFIX}/projects/project_rej/audio-assets",
                files={"file": ("big.wav", wav_bytes(1.0), "audio/wav")},
            )
            assert oversize.status_code == 400
            assert "MB" in oversize.json()["detail"]

            # 未知项目：先校验项目存在，再谈落盘
            unknown = client.post(
                f"{PREFIX}/projects/project_missing/audio-assets",
                files={"file": ("x.wav", wav_bytes(0.2), "audio/wav")},
            )
            assert unknown.status_code == 404
            assert "项目不存在" in unknown.json()["detail"]

            # 失败的请求不得留下任何孤儿文件
            audio_dir = paths.data_dir() / "projects" / "project_rej" / "audio"
            assert not audio_dir.exists() or not any(audio_dir.iterdir())


def test_safe_media_path_blocks_traversal_and_absolute_paths(tmp_path):
    """目录穿越与绝对路径注入必须在服务层被拒绝（禁止写到项目之外）。"""
    root = paths.data_dir()
    with pytest.raises(HTTPException) as traversal:
        asset_service.safe_media_path(root, "projects", "..", "..", "etc", "passwd")
    assert traversal.value.status_code == 400
    assert "上级目录" in traversal.value.detail

    # 正常路径仍然可用，并且被归一化到 root 之内
    ok = asset_service.safe_media_path(root, "projects", "p1", "audio")
    assert str(ok).startswith(str(root.resolve()))

    # 上传时 subdir 由服务内部提供，但 project_id 来自路由：带 ../ 必须被拒
    with pytest.raises(HTTPException):
        asset_service.safe_media_path(paths.projects_dir(), "../outside", "audio")


def test_bgm_list_excludes_shot_voice_assets(db_session):
    """BGM 下拉框只列音频素材，不把逐句配音混进来。"""
    seeded = seed_episode(db_session)
    bgm = add_audio_asset(db_session, seeded["project_id"], asset_type="bgm")
    voice = add_audio_asset(
        db_session, seeded["project_id"],
        rel=f"projects/{seeded['project_id']}/voices/line1.wav",
        asset_type="shot_voice",
    )
    rows = asset_service.list_audio_assets(db_session, seeded["project_id"])
    ids = {row["id"] for row in rows}
    assert bgm.id in ids
    assert voice.id not in ids
    assert all(row["is_audio"] for row in rows)


# ------------------------------------------------- 2. BGM 引用校验（服务层）


def test_bgm_reference_must_exist_belong_to_project_and_be_audio(db_session, ready_episode):
    """不存在 / 跨项目 / 非音频 三种非法引用分别给出 404 / 404 / 400。"""
    episode = db_session.get(Episode, ready_episode["episode_id"])

    with pytest.raises(HTTPException) as missing:
        svc.resolve_bgm_asset(db_session, episode, "asset_does_not_exist")
    assert missing.value.status_code == 404
    assert "背景音乐素材不存在" in missing.value.detail

    # 别的项目的音频：即便 ID 真实存在也不允许跨项目引用
    db_session.add(Project(id="project_other", name="别的项目"))
    db_session.commit()
    foreign = add_audio_asset(db_session, "project_other")
    with pytest.raises(HTTPException) as crossed:
        svc.resolve_bgm_asset(db_session, episode, foreign.id)
    assert crossed.value.status_code == 404
    assert "不属于本项目" in crossed.value.detail

    image = add_image_asset(db_session, ready_episode["project_id"])
    with pytest.raises(HTTPException) as not_audio:
        svc.resolve_bgm_asset(db_session, episode, image.id)
    assert not_audio.value.status_code == 400
    assert "不是音频" in not_audio.value.detail

    # 留空表示「本集不要 BGM」，属于用户选择而不是异常
    assert svc.resolve_bgm_asset(db_session, episode, None) == (None, None)


def test_bgm_reference_with_missing_file_is_rejected_before_queueing(db_session, ready_episode):
    """素材记录在、文件被删 → 409 并提示重新上传，绝不静默无 BGM。"""
    asset = add_audio_asset(db_session, ready_episode["project_id"])
    (paths.data_dir() / asset.file_path).unlink()

    with pytest.raises(HTTPException) as excinfo:
        svc.create_job(db_session, ready_episode["episode_id"], bgm_asset_id=asset.id)
    assert excinfo.value.status_code == 409
    assert "已丢失" in excinfo.value.detail

    # 没有创建任何任务（入队前就拒绝）
    assert db_session.query(GenerationJob).filter(
        GenerationJob.target_type == "export"
    ).count() == 0


# ------------------------------------------------------- 3. 参数冻结与漂移


def test_create_job_freezes_bgm_snapshot(db_session, ready_episode):
    """BGM 的 id / 相对路径 / MIME / 大小必须冻结进任务快照。"""
    asset = add_audio_asset(db_session, ready_episode["project_id"])
    job_payload = svc.create_job(
        db_session, ready_episode["episode_id"],
        width=WIDTH, height=HEIGHT, fps=FPS, bgm_asset_id=asset.id, bgm_volume=0.2,
    )
    assert job_payload["has_bgm"] is True
    assert job_payload["bgm_asset_id"] == asset.id

    job = db_session.get(GenerationJob, job_payload["id"])
    config = json.loads(job.reference_override)
    assert config["bgm_asset_id"] == asset.id
    assert config["bgm_rel_path"] == asset.file_path
    assert config["bgm_mime_type"] == "audio/wav"
    assert config["bgm_file_size"] == (paths.data_dir() / asset.file_path).stat().st_size
    assert config["bgm_volume"] == pytest.approx(0.2)

    # 排队期间上游把素材改成别的类型 / 换文件：快照不受影响（不漂移）
    asset.mime_type = "audio/mpeg"
    db_session.commit()
    db_session.expire_all()
    frozen = json.loads(db_session.get(GenerationJob, job.id).reference_override)
    assert frozen["bgm_mime_type"] == "audio/wav"
    assert frozen["bgm_rel_path"] == asset.file_path


def test_run_job_fails_loudly_when_frozen_bgm_vanished(db_session, ready_episode, deliverables):
    """冻结的 BGM 在合成前被删：任务失败并给出中文原因，不产出无音乐成片。"""
    asset = add_audio_asset(db_session, ready_episode["project_id"])
    job = db_session.get(
        GenerationJob,
        svc.create_job(
            db_session, ready_episode["episode_id"],
            width=WIDTH, height=HEIGHT, fps=FPS, bgm_asset_id=asset.id,
        )["id"],
    )
    (paths.data_dir() / asset.file_path).unlink()

    svc.run_job(job.id)

    db_session.expire_all()
    failed = db_session.get(GenerationJob, job.id)
    assert failed.status == "failed"
    assert "背景音乐文件已丢失" in (failed.error_message or "")
    # 没有写入任何 EpisodeExport 版本，交付目录保持干净
    assert db_session.query(EpisodeExport).count() == 0
    episode_dir = deliverables / ready_episode["episode_id"]
    assert not episode_dir.exists() or not any(episode_dir.rglob("*.mp4"))


def test_verify_frozen_bgm_ignores_episodes_without_bgm():
    """没有选择 BGM 的任务（``bgm_rel_path`` 为空）不该被误判为异常。"""
    svc.verify_frozen_bgm({"bgm_rel_path": None})
    svc.verify_frozen_bgm({})


# ------------------------------------------------ 4. 真实合成 + 版本只增不改


def test_export_with_uploaded_bgm_completes_and_keeps_versions(
    client, deliverables, tmp_path
):
    """通过 HTTP 上传 BGM → 导出两次 → 两个版本，旧成片文件原样保留。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, episode_id="episode_ver", project_id="project_ver")
        episode_id = seeded["episode_id"]
    finally:
        db.close()

    upload = client.post(
        f"{PREFIX}/projects/project_ver/audio-assets",
        files={"file": ("bgm.wav", wav_bytes(1.0), "audio/wav")},
    )
    assert upload.status_code == 200, upload.text
    bgm_id = upload.json()["id"]

    health = client.get(
        f"{PREFIX}/episodes/{episode_id}/export/preflight?bgm_asset_id={bgm_id}"
    )
    assert health.status_code == 200
    body = health.json()
    assert body["ready"] is True
    assert body["bgm"]["ok"] is True
    assert body["bgm"]["asset_id"] == bgm_id
    assert body["bgm"]["mime_type"] == "audio/wav"

    first = client.post(
        f"{PREFIX}/episodes/{episode_id}/export",
        json={"width": WIDTH, "height": HEIGHT, "fps": FPS,
              "bgm_asset_id": bgm_id, "bgm_volume": 0.2},
    )
    assert first.status_code == 200, first.text
    first_job = first.json()["id"]
    svc.run_job(first_job)

    db = client.isolated_db.session()
    try:
        export_one = db.query(EpisodeExport).one()
        first_path = deliverables / export_one.file_path
        assert first_path.is_file()
        first_sha = first_path.read_bytes()
        info = ff.probe(first_path)
        assert info.has_video and info.has_audio
        # 冻结参数里能追溯用了哪条 BGM
        config = json.loads(export_one.config_json)
        assert config["bgm_asset_id"] == bgm_id

        second = svc.create_job(
            db, episode_id, width=WIDTH, height=HEIGHT, fps=FPS, bgm_asset_id=bgm_id
        )
        svc.run_job(second["id"])
        db.expire_all()
        exports = db.query(EpisodeExport).order_by(EpisodeExport.version).all()
        assert [item.version for item in exports] == [1, 2]
        # 旧版本文件既没被覆盖也没被删除（只增不改）
        assert first_path.is_file()
        assert first_path.read_bytes() == first_sha
        assert (deliverables / exports[1].file_path).is_file()
        assert exports[0].file_path != exports[1].file_path
    finally:
        db.close()


# --------------------------------------------------- 5. 删除保护与体检契约


def test_preflight_reports_bad_bgm_instead_of_raising(client, deliverables):
    """体检接口不因非法 BGM 报 4xx，而是把原因放进 ``bgm.ok / bgm.detail``。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, episode_id="episode_pf", project_id="project_pf")
        image = add_image_asset(db, "project_pf")
        episode_id = seeded["episode_id"]
    finally:
        db.close()

    missing = client.get(
        f"{PREFIX}/episodes/{episode_id}/export/preflight?bgm_asset_id=asset_nope"
    )
    assert missing.status_code == 200
    assert missing.json()["bgm"]["ok"] is False
    assert "背景音乐素材不存在" in missing.json()["bgm"]["detail"]

    not_audio = client.get(
        f"{PREFIX}/episodes/{episode_id}/export/preflight?bgm_asset_id={image.id}"
    )
    assert not_audio.status_code == 200
    assert not_audio.json()["bgm"]["ok"] is False
    assert "不是音频" in not_audio.json()["bgm"]["detail"]

    # 未选择 BGM：ok 为 True 且 detail 为空（属于合法选择）
    none = client.get(f"{PREFIX}/episodes/{episode_id}/export/preflight")
    assert none.status_code == 200
    assert none.json()["bgm"] == {
        "asset_id": None, "ok": True, "detail": None,
        "mime_type": None, "file_size": None,
    }


def test_bgm_used_by_running_export_cannot_be_deleted(client, deliverables):
    """进行中的导出任务引用的 BGM 不允许删除，取消后即可删除。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, episode_id="episode_del", project_id="project_del")
        episode_id = seeded["episode_id"]
    finally:
        db.close()

    upload = client.post(
        f"{PREFIX}/projects/project_del/audio-assets",
        files={"file": ("bgm.wav", wav_bytes(0.5), "audio/wav")},
    )
    bgm_id = upload.json()["id"]
    assert (paths.data_dir() / upload.json()["file_path"]).is_file()

    created = client.post(
        f"{PREFIX}/episodes/{episode_id}/export",
        json={"width": WIDTH, "height": HEIGHT, "fps": FPS, "bgm_asset_id": bgm_id},
    )
    assert created.status_code == 200, created.text

    blocked = client.delete(f"{PREFIX}/assets/{bgm_id}")
    assert blocked.status_code == 409
    assert "进行中的整集导出任务使用" in blocked.json()["detail"]
    assert (paths.data_dir() / upload.json()["file_path"]).is_file()

    client.post(f"{PREFIX}/episode-export-jobs/{created.json()['id']}/cancel")
    deleted = client.delete(f"{PREFIX}/assets/{bgm_id}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == bgm_id
    assert not (paths.data_dir() / upload.json()["file_path"]).exists()


# --------------------------- 6. 缺音镜头与合音预览（BGM 不得混进单镜预览）


def _seed_voice_shot(db, *, episode_id: str = "episode_mix",
                     project_id: str = "project_mix") -> dict:
    """给最小集补一条真实分镜视频 + 一条配音，用于合音预览。"""
    from app.database.models import ShotVideo, ShotVoice

    seeded = seed_episode(db, episode_id=episode_id, project_id=project_id)
    shot = db.query(Shot).filter(Shot.episode_id == episode_id).one()

    video_rel = f"projects/{project_id}/videos/{shot.id}.mp4"
    video_path = paths.data_dir() / video_rel
    video_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ff.ffmpeg_bin(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"color=c=blue:s={WIDTH}x{HEIGHT}:r={FPS}",
         "-t", "0.5", "-pix_fmt", "yuv420p", str(video_path)],
        check=True, capture_output=True,
    )
    video_asset = Asset(project_id=project_id, asset_type="shot_video",
                        file_path=video_rel, mime_type="video/mp4")
    db.add(video_asset)
    db.commit()
    video_job = GenerationJob(
        project_id=project_id, episode_id=episode_id, shot_id=shot.id,
        target_type="video", target_id=shot.id, prompt="motion", seed=3,
    )
    db.add(video_job)
    db.commit()
    db.add(ShotVideo(shot_id=shot.id, asset_id=video_asset.id,
                     generation_job_id=video_job.id))
    db.commit()

    voice_rel = f"projects/{project_id}/voices/{shot.id}.wav"
    write_wav(paths.data_dir() / voice_rel, seconds=0.6)
    voice_asset = Asset(project_id=project_id, asset_type="shot_voice",
                        file_path=voice_rel, mime_type="audio/wav")
    db.add(voice_asset)
    db.commit()
    voice_job = GenerationJob(
        project_id=project_id, episode_id=episode_id, shot_id=shot.id,
        target_type="voice", target_id=shot.id, prompt="台词", seed=0,
    )
    db.add(voice_job)
    db.commit()
    db.add(ShotVoice(shot_id=shot.id, asset_id=voice_asset.id,
                     generation_job_id=voice_job.id, version=1,
                     text=shot.dialogue or "", voice="zh-CN-YunxiNeural",
                     duration=0.6, is_selected=True))
    db.commit()
    return {"episode_id": episode_id, "project_id": project_id, "shot_id": shot.id}


def test_preflight_lists_missing_voice_but_keeps_bgm_verdict(client, deliverables):
    """缺配音不影响 BGM 判定，但必须同时给出缺音清单与可操作提示。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, episode_id="episode_nv", project_id="project_nv")
    finally:
        db.close()

    upload = client.post(
        f"{PREFIX}/projects/project_nv/audio-assets",
        files={"file": ("bgm.wav", wav_bytes(0.6), "audio/wav")},
    )
    assert upload.status_code == 200, upload.text
    bgm_id = upload.json()["id"]

    body = client.get(
        f"{PREFIX}/episodes/episode_nv/export/preflight?bgm_asset_id={bgm_id}"
    ).json()
    assert body["bgm"]["ok"] is True
    assert body["missing_voice_count"] == 1
    assert body["missing_voice"][0]["shot_index"] == 1
    assert "1 个镜头缺配音" in body["voice_notice"]
    assert body["missing_voice_fill"]["available"] is True


def test_export_notes_report_missing_voice_even_with_bgm(client, deliverables):
    """带 BGM 导出时，缺配音镜头仍要在成片 notes 里被点名（BGM 不能掩盖无声）。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, episode_id="episode_nv2", project_id="project_nv2")
        episode_id = seeded["episode_id"]
    finally:
        db.close()

    upload = client.post(
        f"{PREFIX}/projects/project_nv2/audio-assets",
        files={"file": ("bgm.wav", wav_bytes(0.6), "audio/wav")},
    )
    bgm_id = upload.json()["id"]

    created = client.post(
        f"{PREFIX}/episodes/{episode_id}/export",
        json={"width": WIDTH, "height": HEIGHT, "fps": FPS, "bgm_asset_id": bgm_id},
    )
    assert created.status_code == 200, created.text
    svc.run_job(created.json()["id"])

    db = client.isolated_db.session()
    try:
        export = db.query(EpisodeExport).order_by(EpisodeExport.version.desc()).first()
        assert export is not None
        notes = export.notes or ""
        assert "镜头 1" in notes and "没有可用配音" in notes
        # 生成真的成片：确实有音轨（BGM），但人声缺失已被显式说明
        info = ff.probe(deliverables / export.file_path)
        assert info.has_video and info.has_audio
    finally:
        db.close()


def test_mix_preview_excludes_bgm_and_keeps_deliverables_clean(client, deliverables):
    """合音预览只混「分镜视频 + 配音」：不掺 BGM，也不写进 deliverables/。"""
    db = client.isolated_db.session()
    try:
        seeded = _seed_voice_shot(db)
        shot_id = seeded["shot_id"]
    finally:
        db.close()

    info = client.get(f"{PREFIX}/shots/{shot_id}/mix-info").json()
    assert info["ready"] is True
    assert info["notice_about_gpu"]

    preview = client.get(f"{PREFIX}/shots/{shot_id}/mix-preview")
    assert preview.status_code == 200, preview.text
    assert b"ftyp" in preview.content[:16]

    db = client.isolated_db.session()
    try:
        # 预览不产生任何版本记录，也不改动既有资产
        assert db.query(EpisodeExport).count() == 0
        assert db.query(GenerationJob).filter(
            GenerationJob.target_type == "export"
        ).count() == 0
    finally:
        db.close()
    assert not any(Path(deliverables).rglob("*.mp4"))


# ------------------------------------------- 6. 重构回归：图片上传与路径防护


def test_image_upload_still_works_after_path_hardening(tmp_path):
    """``save_upload`` 改用 ``safe_media_path`` 后，参考图上传行为必须不变。"""
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), "red").save(buffer, format="PNG")

    with _support.installed_guards(), _support.isolated_database() as database:
        with _support.api_client(database, output_dir=tmp_path / "output") as client:
            db = database.session()
            try:
                db.add(Project(id="project_img", name="图片项目"))
                db.commit()
                from app.database.models import Character

                db.add(Character(id="character_img", project_id="project_img", name="角色"))
                db.commit()
            finally:
                db.close()

            uploaded = client.post(
                f"{PREFIX}/characters/character_img/reference-image",
                files={"file": ("ref.png", buffer.getvalue(), "image/png")},
            )
            assert uploaded.status_code == 200, uploaded.text
            body = uploaded.json()
            assert body["asset_type"] == "character_reference"
            assert body["width"] == 64 and body["height"] == 64
            stored = paths.data_dir() / body["file_path"]
            assert stored.is_file()
            assert str(stored.resolve()).startswith(str(paths.data_dir().resolve()))

            rejected = client.post(
                f"{PREFIX}/characters/character_img/reference-image",
                files={"file": ("a.wav", b"RIFF....", "audio/wav")},
            )
            assert rejected.status_code == 400
            assert "仅支持" in rejected.json()["detail"]


def test_asset_file_with_traversal_path_is_rejected(db_session):
    """库里被写入越界路径时，读取必须拒绝而不是把项目外文件交出去。"""
    seeded = seed_episode(db_session, episode_id="episode_trav", project_id="project_trav")
    evil = Asset(
        project_id=seeded["project_id"], asset_type="bgm",
        file_path="../../../etc/passwd", mime_type="audio/wav",
    )
    db_session.add(evil)
    db_session.commit()
    db_session.refresh(evil)

    with pytest.raises(HTTPException) as excinfo:
        asset_service.get_asset_file(db_session, evil.id)
    assert excinfo.value.status_code == 400
    assert "无效" in excinfo.value.detail

    # 作为 BGM 引用同样被拒（越界路径是 400，比「文件已丢失」更准确），
    # 且绝不会把项目外文件读进来当背景音乐
    episode = db_session.get(Episode, seeded["episode_id"])
    with pytest.raises(HTTPException) as bgm_error:
        svc.resolve_bgm_asset(db_session, episode, evil.id)
    assert bgm_error.value.status_code == 400
    assert "上级目录" in bgm_error.value.detail
