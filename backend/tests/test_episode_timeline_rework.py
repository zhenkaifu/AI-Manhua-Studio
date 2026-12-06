"""T5 验收：成片时间轴逐镜明细、单镜局部重做与片段缓存快速重合片。

对应验收标准三条，逐条钉死：

1. ``GET /api/v1/episodes/{episode_id}/timeline`` 返回按时间轴排序的逐镜明细：
   ``start_time`` / ``end_time``、图片/视频/配音预览 URL、台词、显式降级标签
   ``degradations``、``changed_since_export`` 与逐动作 ``blockers``；
2. ``POST /api/v1/shots/{shot_id}/rework`` 支持 ``image`` / ``video`` / ``voice`` /
   ``duration`` 定向重做；前置条件不满足（无台词重配音、无定稿图重生视频、
   任务或导出运行中）直接返回**中文** ``HTTP 400/409``；
3. 片段缓存与快速重合片：``fast_recompose=true`` 与
   ``POST /api/v1/episodes/{episode_id}/fast-recompose`` 让未变更镜头直接复用
   缓存片段 MP4，只重渲染变更镜头，生成**不可变**新版本 ``vN+1``，
   并记录 ``reused_shot_count`` / ``rerendered_shot_count``。

设计取舍（为什么这样断言）：
    * 时间轴的 ``start_time`` / ``end_time`` 必须与字幕/拼接**同一套口径**，
      所以除了形状断言，还把它和 ``build_manifest`` 的累计时长、成片实测时长
      三方对齐——只断言「字段存在」会放过「时间轴和成片对不上」这类真缺陷；
    * 降级标签用枚举值断言（不是中文正则），它是给前端做条件渲染的机器可读契约；
    * 前置条件失败一律断言**状态码 + 中文关键词 + 不是英文堆栈**，
      防止把 ``KeyError``/``TypeError`` 之类的 500 当成「拦截成功」；
    * 缓存复用是「提速」而非「换内容」：因此既要断言 ``reused_shot_count``，
      也要断言命中缓存的那一镜**画面内容（像素）与上一版一致**，
      以及被改动的镜头内容确实变了——否则「命中但复用了旧画面」会静默出片；
    * ``v1`` / ``v2`` 并存且旧文件字节不变，是「只增不改」的硬底线。

全部在临时 SQLite + 临时媒体根 + 临时 deliverables 中执行：不触碰真实
``data/``、``deliverables/``、``temp/``，不连任何外部服务（ffmpeg 是本机子进程，
属于被测目标本身）。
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
    ShotVideo,
    ShotVoice,
)
from app.providers import ffmpeg_provider as ff
from app.services import episode_export_service as svc

#: 测试画幅：满足接口约定最小尺寸（ge=256），同时让真实 ffmpeg 编码足够快。
WIDTH, HEIGHT, FPS = 320, 256, 8

PREFIX = settings.api_prefix


# ------------------------------------------------------------------- 素材工具


def write_png(path: Path, color: str = "orange") -> Path:
    """写一张纯色 PNG（分镜定稿图）；纯色便于后面比较「画面是否真的变了」。"""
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
    """用本机 ffmpeg 生成极短分镜视频（模拟 ShotVideo 的真实素材）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ff.ffmpeg_bin(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"color=c={color}:s={WIDTH}x{HEIGHT}:r={FPS}",
         "-t", f"{seconds:.3f}", "-pix_fmt", "yuv420p", str(path)],
        capture_output=True, check=True,
    )
    return path


def dominant_color(path: Path, *, at: float = 0.15) -> tuple[int, int, int]:
    """解码成片在 ``at`` 秒处的帧并返回其平均颜色。

    这是「复用缓存真的复用了同一段画面」的客观证据：不靠时间戳、不靠文件名，
    只靠像素。用 ffmpeg 输出单帧原始 RGB，纯标准库解析，避免额外依赖。
    """
    raw = subprocess.run(
        [ff.ffmpeg_bin(), "-nostdin", "-hide_banner", "-loglevel", "error",
         "-ss", f"{at:.3f}", "-i", str(path),
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    ).stdout
    if not raw:
        return (0, 0, 0)
    total = len(raw) // 3
    return (
        round(sum(raw[0::3]) / total),
        round(sum(raw[1::3]) / total),
        round(sum(raw[2::3]) / total),
    )


# ------------------------------------------------------------------- 数据播种


def seed_episode(
    db,
    *,
    shot_count: int = 2,
    duration: int = 1,
    episode_id: str = "episode_t5",
    project_id: str = "project_t5",
) -> dict:
    """最小可合成的一集：项目 + 剧本 + 分镜（不含任何素材）。

    连接开启了 ``PRAGMA foreign_keys=ON``（与生产一致），幂等 unit of work 不会
    自动按外键拓扑排序，因此父行必须先 commit 再插子行。
    """
    project = Project(id=project_id, name="T5 测试项目")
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


def add_selected_image(db, shot, *, project_id: str, color: str = "orange",
                       version: int = 1) -> ShotImage:
    """为镜头登记一张**定稿图**；``color`` 变化可模拟「重新选了一张图」。"""
    rel = f"projects/{project_id}/images/{shot.id}_v{version}.png"
    write_png(paths.data_dir() / rel, color)
    asset = add_asset(db, rel, project_id=project_id, asset_type="shot_image",
                     mime="image/png")
    job = GenerationJob(
        project_id=project_id, episode_id=shot.episode_id, shot_id=shot.id,
        target_type="shot", target_id=shot.id, prompt="p", seed=1,
        status="completed", progress=100,
    )
    db.add(job)
    db.commit()
    image = ShotImage(
        shot_id=shot.id, asset_id=asset.id, generation_job_id=job.id,
        variation_index=1, version=version, is_selected=True,
    )
    db.add(image)
    db.commit()
    db.refresh(image)
    return image


def add_voice(db, shot, *, project_id: str, seconds: float = 0.8,
              selected: bool = True, version: int = 1,
              freq: int = 440) -> ShotVoice:
    """为镜头登记一版配音；``freq`` 变化可模拟「重新配了一版音」。"""
    rel = f"projects/{project_id}/voices/{shot.id}_v{version}_{freq}.wav"
    write_wav(paths.data_dir() / rel, seconds, freq=freq)
    asset = add_asset(db, rel, project_id=project_id, asset_type="shot_voice",
                     mime="audio/wav")
    job = GenerationJob(
        project_id=project_id, episode_id=shot.episode_id, shot_id=shot.id,
        target_type="voice", target_id=shot.id, prompt="台词", seed=0,
        status="completed", progress=100,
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


def add_video(db, shot, *, project_id: str, seconds: float = 0.8,
              color: str = "blue") -> ShotVideo:
    rel = f"projects/{project_id}/videos/{shot.id}_{color}.mp4"
    write_mp4(paths.data_dir() / rel, seconds, color=color)
    asset = add_asset(db, rel, project_id=project_id, asset_type="shot_video",
                     mime="video/mp4")
    job = GenerationJob(
        project_id=project_id, episode_id=shot.episode_id, shot_id=shot.id,
        target_type="video", target_id=shot.id, prompt="motion", seed=2,
        status="completed", progress=100,
    )
    db.add(job)
    db.commit()
    video = ShotVideo(shot_id=shot.id, asset_id=asset.id, generation_job_id=job.id)
    db.add(video)
    db.commit()
    db.refresh(video)
    return video


# ------------------------------------------------------------------- fixtures


@pytest.fixture()
def deliverables(tmp_path: Path):
    """把成片交付目录指向临时目录，绝不写真实 ``deliverables/``。"""
    with paths.use_deliverables_dir(tmp_path / "deliverables") as root:
        yield root


@pytest.fixture()
def ready_episode(db_session, deliverables):
    """一集两镜：第 1 镜有分镜视频（蓝色），第 2 镜只有定稿图（橙色）；两镜都有配音。"""
    seeded = seed_episode(db_session, shot_count=2, duration=1)
    add_video(db_session, seeded["shots"][0], project_id=seeded["project"].id)
    add_selected_image(db_session, seeded["shots"][1], project_id=seeded["project"].id)
    for shot in seeded["shots"]:
        add_voice(db_session, shot, project_id=seeded["project"].id, seconds=0.4)
    return seeded


def start_job(db, episode_id: str, **kwargs) -> GenerationJob:
    """创建导出任务并返回其 ORM 记录（测试中 worker 是替身，任务停在 pending）。"""
    payload = svc.create_job(
        db, episode_id, width=WIDTH, height=HEIGHT, fps=FPS, **kwargs
    )
    job = db.get(GenerationJob, payload["id"])
    assert job is not None
    return job


def export_episode(db, episode_id: str, **kwargs) -> EpisodeExport:
    """完整导出一次并返回最新 ``EpisodeExport``（真实跑 ffmpeg）。"""
    job = start_job(db, episode_id, **kwargs)
    svc.run_job(job.id)
    db.expire_all()
    current = db.get(GenerationJob, job.id)
    assert current.status == "completed", current.error_message
    return (
        db.query(EpisodeExport)
        .filter(EpisodeExport.episode_id == episode_id)
        .order_by(EpisodeExport.version.desc())
        .first()
    )


# =================================================================== 1. 时间轴


def test_timeline_returns_ordered_shots_with_cumulative_start_end(
    db_session, ready_episode, deliverables
):
    """验收 1（核心）：逐镜明细按 ``shot_index`` 排序，起止时间是累计且连续的。

    时间轴如果只是「按镜头均分」或「各自 0 起算」，前端点时间轴就会跳到错误
    画面，因此这里同时断言：顺序、累计连续性、末镜收尾 == 总时长。
    """
    timeline = svc.get_episode_timeline(db_session, ready_episode["episode"].id)

    assert timeline["episode_id"] == ready_episode["episode"].id
    assert timeline["episode_title"] == "测试第一集"
    assert timeline["shot_count"] == 2
    assert len(timeline["shots"]) == 2

    shots = timeline["shots"]
    # 顺序严格按剧本镜头号（不是按数据库 id 或创建时间）
    assert [item["shot_index"] for item in shots] == [1, 2]

    # 起点 0、逐镜首尾相接、末镜 end == 整集总时长（字幕/拼接同一口径）
    assert shots[0]["start_time"] == pytest.approx(0.0)
    for previous, current in zip(shots, shots[1:]):
        assert current["start_time"] == pytest.approx(previous["end_time"]), (
            "时间轴出现空洞或重叠：上一镜结束点必须等于下一镜起点"
        )
    assert shots[-1]["end_time"] == pytest.approx(timeline["total_duration"], abs=1e-3)

    for item in shots:
        assert item["end_time"] > item["start_time"], "每个镜头必须有正的时长"
        assert item["segment_duration"] == pytest.approx(
            item["end_time"] - item["start_time"], abs=1e-3
        )


def test_timeline_exposes_preview_urls_dialogue_and_queryable_paths(
    client, deliverables, ready_episode
):
    """验收 1：图片/视频/配音预览 URL 必须真实可播（不能只是拼接出来的死链接）。

    只断言「字段非空」会放过「URL 拼错 → 前端 404 黑屏」这种真缺陷，
    所以这里用 HTTP 客户端真的把它们取一遍。
    """
    episode_id = ready_episode["episode"].id
    response = client.get(f"{PREFIX}/episodes/{episode_id}/timeline")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["shot_count"] == 2
    first, second = body["shots"]

    # 第 1 镜用了分镜视频（视频优先），第 2 镜退到定稿图定格
    assert first["source_kind"] == "video"
    assert second["source_kind"] == "image"

    # 台词原样返回，且字幕行保留说话人
    assert "第 1 句台词" in first["dialogue"]
    assert "第 1 句台词" in first["subtitle"]

    # 预览 URL：视频镜有 video_url，图片兜底镜有 image_url，两镜都有 voice_url
    assert first["video_url"], "有分镜视频的镜头必须给出视频预览地址"
    assert second["image_url"], "用定稿图定格时必须给出图片预览地址"
    for item in body["shots"]:
        assert item["voice_url"], "有配音的镜头必须给出配音预览地址"
        for key in ("image_url", "video_url", "voice_url"):
            assert item[key] is None or item[key].startswith(PREFIX), (
                f"{key} 必须是可通过 API 取到的地址，实际为 {item[key]!r}"
            )

    # 真的能取到字节：证明确实可播，而不是一个「看起来像 URL」的字符串
    for url, expected_magic in (
        (first["video_url"], b"ftyp"),
        (second["image_url"], b"\x89PNG"),
        (first["voice_url"], b"RIFF"),
    ):
        fetched = client.get(url)
        assert fetched.status_code == 200, f"{url} 取不到素材：{fetched.text}"
        # MP4 的 ftyp box 前还有 4 字节长度字段，所以用 "in" 而不是 startswith
        assert expected_magic in fetched.content[:32], (
            f"{url} 返回的不是预期媒体内容，头部字节为 {fetched.content[:24]!r}"
        )

    # 时间轴是纯读接口：不建任务、不写版本
    db = client.isolated_db.session()
    try:
        assert db.query(GenerationJob).filter(
            GenerationJob.target_type == svc.TARGET_TYPE
        ).count() == 0
        assert db.query(EpisodeExport).count() == 0
    finally:
        db.close()


def test_timeline_reports_explicit_degradations_as_enum_values(
    db_session, deliverables
):
    """验收 1：``degradations`` 是**枚举**标签，覆盖全部五类显式降级。

    前端要按标签做条件渲染，所以这里断言取值来自 ``DEGRADATION_*`` 常量集合，
    而不是中文自由文本；同时断言「无台词」不会被误报成「缺配音」。
    """
    seeded = seed_episode(db_session, shot_count=4, duration=1)
    shots = seeded["shots"]
    project_id = seeded["project"].id

    # 镜 1：视频 + 选定配音（无降级）
    add_video(db_session, shots[0], project_id=project_id)
    add_voice(db_session, shots[0], project_id=project_id, seconds=0.4)
    # 镜 2：只有定稿图 + 配音比剧本长（仍为 1 秒，但配音 1.4s 会拉长）
    add_selected_image(db_session, shots[1], project_id=project_id)
    add_voice(db_session, shots[1], project_id=project_id, seconds=1.4)
    # 镜 3：未选定配音（回退最新版本）
    add_selected_image(db_session, shots[2], project_id=project_id)
    add_voice(db_session, shots[2], project_id=project_id, seconds=0.4,
              selected=False, version=3)
    # 镜 4：无台词（本来就无需配音）
    add_selected_image(db_session, shots[3], project_id=project_id)
    shots[3].dialogue = ""
    db_session.commit()

    timeline = svc.get_episode_timeline(db_session, seeded["episode"].id)
    by_index = {item["shot_index"]: item for item in timeline["shots"]}

    known = set(svc.DEGRADATION_LABELS)
    for item in timeline["shots"]:
        assert set(item["degradations"]) <= known, (
            f"出现了未登记的降级标签：{set(item['degradations']) - known}"
        )
        # 每个枚举值都必须配一条中文说明，前端不需要自己维护翻译
        assert len(item["degradation_labels"]) == len(item["degradations"])

    # 镜 1：视频 + 选定配音 + 时长刚好 → 不应有任何降级
    assert by_index[1]["degradations"] == []

    # 镜 2：定稿图定格 + 配音超长被拉长
    assert svc.DEGRADATION_STILL_IMAGE in by_index[2]["degradations"]
    assert svc.DEGRADATION_VOICE_EXTENDED in by_index[2]["degradations"]
    assert by_index[2]["end_time"] > by_index[2]["start_time"] + 1.0, (
        "配音比剧本长时，时间轴必须反映被拉长后的片段时长"
    )

    # 镜 3：未选定稿 → 回退标记（明确告知用的不是选定版本）
    assert svc.DEGRADATION_VOICE_FALLBACK in by_index[3]["degradations"]

    # 镜 4：无台词 → silent_no_dialogue，绝不误报成缺配音
    assert svc.DEGRADATION_SILENT_SCRIPT in by_index[4]["degradations"]
    assert svc.DEGRADATION_SILENT_MISSING not in by_index[4]["degradations"]

    # 整集层面也有汇总，前端顶部横幅可直接读
    assert timeline["degradations"][svc.DEGRADATION_STILL_IMAGE] == 3
    assert timeline["degradation_labels"][svc.DEGRADATION_STILL_IMAGE]


def test_timeline_reports_missing_voice_as_degradation_not_as_blocker(
    db_session, deliverables
):
    """有台词但缺配音 → ``silent_missing_voice``（合法降级，不阻断导出）。"""
    seeded = seed_episode(db_session, shot_count=1, duration=1)
    add_selected_image(db_session, seeded["shots"][0], project_id=seeded["project"].id)

    timeline = svc.get_episode_timeline(db_session, seeded["episode"].id)
    entry = timeline["shots"][0]
    # 该镜只有定稿图（没有分镜视频），因此「定格」与「缺配音」两条降级同时成立，
    # 两条都必须如实出现——少报任何一条都会让产物缺陷无法自解释。
    assert svc.DEGRADATION_SILENT_MISSING in entry["degradations"]
    assert svc.DEGRADATION_STILL_IMAGE in entry["degradations"]
    assert svc.DEGRADATION_SILENT_SCRIPT not in entry["degradations"]
    assert entry["voice_url"] is None, "没有配音时绝不能编造一个配音地址"
    assert entry["dialogue"], "台词仍要如实返回，作者要靠它判断补配哪一句"


def test_timeline_changed_since_export_is_none_before_any_export(
    db_session, ready_episode, deliverables
):
    """验收 1：还没有成片时 ``changed_since_export`` 是 ``None``（没有可比对基准）。

    绝不能返回 ``False``——那会让前端显示「无改动，可快速重合片」，
    而实际上根本没有可复用的成片。
    """
    timeline = svc.get_episode_timeline(db_session, ready_episode["episode"].id)

    assert timeline["exported_version"] is None
    assert timeline["exported_export_id"] is None
    assert timeline["exported_file_url"] is None
    for item in timeline["shots"]:
        assert item["changed_since_export"] is None, (
            "没有历史成片时必须返回 null，而不是被当成「未改动」"
        )
        assert item["changed_fields"] == []
        assert item["exported_version"] is None

    # 没有成片时快速重合片不可用，且必须给出可操作原因
    assert timeline["fast_recompose"]["available"] is False
    assert timeline["fast_recompose"]["reason"]
    assert "导出" in timeline["fast_recompose"]["reason"]
    assert timeline["fast_recompose"]["expected_reused_count"] == 0


def test_timeline_changed_since_export_compares_against_latest_export(
    db_session, ready_episode, deliverables
):
    """验收 1（核心）：与**最新**成片比对，只把真正变过的镜头标成 changed。"""
    seeded = ready_episode
    export = export_episode(db_session, seeded["episode"].id)
    assert export.version == 1

    # 刚导出完：所有镜头都与成片一致
    timeline = svc.get_episode_timeline(db_session, seeded["episode"].id)
    assert timeline["exported_version"] == 1
    assert [item["changed_since_export"] for item in timeline["shots"]] == [False, False]
    assert timeline["changed_shot_count"] == 0
    assert timeline["changed_shot_ids"] == []
    assert timeline["fast_recompose"]["available"] is True
    assert timeline["fast_recompose"]["expected_rerendered_count"] == 0
    assert timeline["fast_recompose"]["expected_reused_count"] == 2

    # 只给第 2 镜换一张新定稿图（旧版本记录保留，只增不改）
    second = seeded["shots"][1]
    add_selected_image(db_session, second, project_id=seeded["project"].id,
                       color="green", version=2)
    db_session.query(ShotImage).filter(
        ShotImage.shot_id == second.id, ShotImage.version == 1
    ).update({"is_selected": False})
    db_session.commit()

    timeline = svc.get_episode_timeline(db_session, seeded["episode"].id)
    by_index = {item["shot_index"]: item for item in timeline["shots"]}
    assert by_index[1]["changed_since_export"] is False, (
        "没动过的镜头不得被误标成已改动（否则快速重合片退化成全量重渲染）"
    )
    assert by_index[2]["changed_since_export"] is True
    # 变更字段名要能解释「为什么算改了」，而不是一句笼统的 true
    assert "asset_id" in by_index[2]["changed_fields"]
    assert timeline["changed_shot_ids"] == [second.id]
    assert timeline["changed_shot_count"] == 1
    assert timeline["fast_recompose"]["expected_reused_count"] == 1
    assert timeline["fast_recompose"]["expected_rerendered_count"] == 1


def test_timeline_blockers_explain_each_action_with_actionable_chinese(
    db_session, deliverables
):
    """验收 1：``blockers`` 逐动作给出「能不能点 / 为什么不能点」（杜绝死按钮）。"""
    seeded = seed_episode(db_session, shot_count=2, duration=1)
    # 镜 1：无素材、无台词；镜 2：有定稿图 + 有台词
    seeded["shots"][0].dialogue = ""
    db_session.commit()
    add_selected_image(db_session, seeded["shots"][1], project_id=seeded["project"].id)

    timeline = svc.get_episode_timeline(db_session, seeded["episode"].id)
    by_index = {item["shot_index"]: item for item in timeline["shots"]}

    for item in timeline["shots"]:
        actions = [blocker["action"] for blocker in item["blockers"]]
        assert actions == ["image", "video", "voice", "duration"], (
            "四个动作必须都给出可用性，缺一个前端就只能瞎猜"
        )
        for blocker in item["blockers"]:
            assert isinstance(blocker["ready"], bool)
            assert blocker["label"], "每个动作都要有中文标签"
            if blocker["ready"]:
                assert blocker["reason"] is None
            else:
                assert blocker["reason"], "不可用时必须说明原因，否则就是死按钮"
                assert "镜头" in blocker["reason"] or "导出" in blocker["reason"]

    # 镜 1：没有台词 → 配音不可用；没有定稿图 → 视频不可用
    no_voice = {b["action"]: b for b in by_index[1]["blockers"]}
    assert no_voice["voice"]["ready"] is False
    assert "没有台词" in no_voice["voice"]["reason"]
    assert no_voice["video"]["ready"] is False
    assert "定稿图片" in no_voice["video"]["reason"]

    # 镜 2：有图有台词 → 配音/视频/时长都可用
    second = {b["action"]: b for b in by_index[2]["blockers"]}
    assert second["voice"]["ready"] is True
    assert second["video"]["ready"] is True
    assert second["duration"]["ready"] is True

    # 整集维度统计：前端据此决定是否显示「有 N 个镜头不能重做」
    assert timeline["blocked_action_counts"]["voice"] == 1


def test_timeline_blocks_all_actions_while_export_is_running(
    db_session, ready_episode, deliverables
):
    """验收 1：整集导出进行中时，所有重做动作必须被标注为不可用并给出原因。"""
    job = start_job(db_session, ready_episode["episode"].id)

    timeline = svc.get_episode_timeline(db_session, ready_episode["episode"].id)
    assert timeline["active_export_job"] is not None
    assert timeline["active_export_job"]["id"] == job.id
    assert timeline["fast_recompose"]["available"] is False
    assert "正在整集导出" in timeline["fast_recompose"]["reason"]

    for item in timeline["shots"]:
        for blocker in item["blockers"]:
            assert blocker["ready"] is False, (
                f"导出进行中不允许 {blocker['action']} 重做"
            )
            # 阻塞原因必须可操作：要么指出导出进行中，要么指出更根本的素材前置
            # （例如「还没有定稿图片」——这种镜头本来也不能生视频）。
            assert blocker["reason"], "不可用必须给原因，否则就是死按钮"
            assert ("导出" in blocker["reason"]
                    or "定稿图片" in blocker["reason"]
                    or "没有台词" in blocker["reason"])


def test_timeline_marks_shot_level_active_job_and_blocks_rework(
    db_session, ready_episode, deliverables
):
    """验收 1：逐镜 ``active_job`` 暴露进行中任务，且该镜重做被阻塞。"""
    shot = ready_episode["shots"][0]
    job = GenerationJob(
        project_id=ready_episode["project"].id, episode_id=shot.episode_id,
        shot_id=shot.id, target_type="video", target_id=shot.id,
        prompt="motion", seed=1, status="running", progress=42,
        progress_message="正在生成视频",
    )
    db_session.add(job)
    db_session.commit()

    timeline = svc.get_episode_timeline(db_session, ready_episode["episode"].id)
    by_index = {item["shot_index"]: item for item in timeline["shots"]}
    entry = by_index[1]
    assert entry["active_job"]["id"] == job.id
    assert entry["active_job"]["target_type"] == "video"
    assert entry["active_job"]["progress"] == 42
    assert entry["active_job"]["kind_label"]

    blocked = {b["action"]: b for b in entry["blockers"]}
    assert blocked["image"]["ready"] is False
    assert "进行中" in blocked["image"]["reason"]
    # 没任务的镜头不受影响
    assert by_index[2]["active_job"] is None


def test_timeline_marks_material_missing_shot_without_fabricating_times(
    db_session, deliverables
):
    """零素材镜头：如实标记 ``material_missing``，时间轴不下结论（None）。"""
    seeded = seed_episode(db_session, shot_count=2, duration=1)
    add_video(db_session, seeded["shots"][0], project_id=seeded["project"].id)

    timeline = svc.get_episode_timeline(db_session, seeded["episode"].id)
    by_index = {item["shot_index"]: item for item in timeline["shots"]}

    assert by_index[1]["material_missing"] is False
    assert by_index[1]["start_time"] == pytest.approx(0.0)

    missing = by_index[2]
    assert missing["material_missing"] is True
    assert missing["missing_reason"], "必须说明为什么这一镜还不能合成"
    reason = missing["missing_reason"]
    assert "分镜视频" in reason or "定稿图片" in reason, (
        f"缺素材原因必须说清缺的是什么，实际为 {reason!r}"
    )
    assert missing["start_time"] is None and missing["end_time"] is None, (
        "没有素材的镜头绝不能编造一个时间区间"
    )
    assert [item["shot_index"] for item in timeline["missing"]] == [2]


def test_timeline_404_for_unknown_episode(db_session):
    with pytest.raises(HTTPException) as excinfo:
        svc.get_episode_timeline(db_session, "episode_not_exists")
    assert excinfo.value.status_code == 404
    assert "剧集不存在" in excinfo.value.detail


def test_http_timeline_query_prefer_video_switch(client, deliverables, ready_episode):
    """验收 1：``prefer_video=false`` 时全部改用定稿图（便于对比），并如实标注。"""
    episode_id = ready_episode["episode"].id

    video_first = client.get(f"{PREFIX}/episodes/{episode_id}/timeline").json()
    assert video_first["prefer_video"] is True
    assert video_first["shots"][0]["source_kind"] == "video"

    image_only = client.get(
        f"{PREFIX}/episodes/{episode_id}/timeline", params={"prefer_video": "false"}
    )
    assert image_only.status_code == 200, image_only.text
    body = image_only.json()
    assert body["prefer_video"] is False
    # 第 1 镜有定稿图吗？没有 —— 此时它必须变成 missing，绝不静默沿用视频
    assert body["shots"][0]["material_missing"] is True
    assert body["shots"][0]["source_kind"] is None


# =================================================================== 2. 单镜重做


def test_rework_duration_updates_integer_duration_and_marks_downstream(
    db_session, ready_episode, deliverables
):
    """验收 2：``duration`` 动作写回**整数**秒，并把下游标记为需复核。"""
    shot = ready_episode["shots"][0]
    before = int(shot.duration)

    result = svc.rework_shot(db_session, shot.id, "duration", duration=4)

    assert result["applied"] is True
    assert result["action"] == "duration"
    assert result["action_label"] == svc.REWORK_ACTIONS["duration"]
    assert result["previous_duration"] == before
    assert result["duration"] == 4
    assert isinstance(result["duration"], int)
    assert result["job"] is None, "改时长是纯整数编辑，不该建生成任务"

    db_session.expire_all()
    refreshed = db_session.get(Shot, shot.id)
    assert refreshed.duration == 4
    # 已有图片/视频产物 → 必须标记需复核，不能让作者以为老视频还匹配新时长
    assert refreshed.production_outdated is True
    assert "需复核" in result["notice"] or "复核" in result["notice"]


def test_rework_duration_warns_when_voice_longer_than_new_duration(
    db_session, deliverables
):
    """改时长后若配音更长，必须预告「导出时会被拉长」而不是悄悄截断人声。"""
    seeded = seed_episode(db_session, shot_count=1, duration=4)
    shot = seeded["shots"][0]
    add_selected_image(db_session, shot, project_id=seeded["project"].id)
    add_voice(db_session, shot, project_id=seeded["project"].id, seconds=3.0)

    result = svc.rework_shot(db_session, shot.id, "duration", duration=1)
    assert result["duration"] == 1
    assert "拉长" in result["notice"], (
        "配音 3 秒而镜头改成 1 秒时必须显式预告会拉长，否则作者以为台词被砍了"
    )


@pytest.mark.parametrize("value", [0, -1, 601, 99999])
def test_rework_duration_rejects_out_of_range_with_chinese_400(
    db_session, ready_episode, deliverables, value
):
    """验收 2：时长越界 → 中文 400，且**库里时长不变**（绝不写脏数据）。"""
    shot = ready_episode["shots"][0]
    original = int(shot.duration)

    with pytest.raises(HTTPException) as excinfo:
        svc.rework_shot(db_session, shot.id, "duration", duration=value)

    assert excinfo.value.status_code == 400
    detail = str(excinfo.value.detail)
    assert "时长" in detail and "1" in detail and "600" in detail
    assert detail.isascii() is False, "错误信息必须是中文，不能是英文堆栈"

    db_session.expire_all()
    assert db_session.get(Shot, shot.id).duration == original


def test_rework_duration_requires_explicit_value(db_session, ready_episode, deliverables):
    """验收 2：不传 duration → 400，绝不静默沿用旧时长假装成功。"""
    with pytest.raises(HTTPException) as excinfo:
        svc.rework_shot(db_session, ready_episode["shots"][0].id, "duration")
    assert excinfo.value.status_code == 400
    assert "duration" in str(excinfo.value.detail)


def test_rework_voice_without_dialogue_is_chinese_400(
    db_session, ready_episode, deliverables
):
    """验收 2（核心）：无台词重配音 → 中文 400，且不建任何任务。"""
    shot = ready_episode["shots"][0]
    shot.dialogue = ""
    db_session.commit()
    jobs_before = db_session.query(GenerationJob).count()

    with pytest.raises(HTTPException) as excinfo:
        svc.rework_shot(db_session, shot.id, "voice")

    assert excinfo.value.status_code == 400
    detail = str(excinfo.value.detail)
    assert "没有台词" in detail
    assert "配音" in detail
    assert db_session.query(GenerationJob).count() == jobs_before, (
        "前置条件不满足时绝不能留下一条空任务"
    )


def test_rework_voice_with_explicit_text_is_allowed_for_silent_shot(
    db_session, ready_episode, deliverables, monkeypatch
):
    """显式给了文本的无台词镜头可以配音（有可朗读内容，不是静默放行）。"""
    enqueued: list[str] = []
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", lambda job_id: enqueued.append(job_id)
    )
    shot = ready_episode["shots"][0]
    shot.dialogue = ""
    db_session.commit()

    result = svc.rework_shot(
        db_session, shot.id, "voice", text="旁白：风起了", voice="zh-CN-YunxiNeural"
    )

    assert result["applied"] is True
    assert result["action"] == "voice"
    job = db_session.get(GenerationJob, result["job"]["id"])
    assert job is not None and job.target_type == "voice"
    assert job.target_id == shot.id
    assert job.prompt == "旁白：风起了"
    assert result["job"]["id"] in enqueued, "重做必须真的把任务入队，否则就是死按钮"


def test_rework_video_without_selected_image_is_chinese_409(
    db_session, deliverables
):
    """验收 2（核心）：无定稿图重生视频 → 中文 409（视频是图生视频）。"""
    seeded = seed_episode(db_session, shot_count=1, duration=1)
    shot = seeded["shots"][0]
    jobs_before = db_session.query(GenerationJob).count()

    with pytest.raises(HTTPException) as excinfo:
        svc.rework_shot(db_session, shot.id, "video", motion_prompt="推镜")

    assert excinfo.value.status_code == 409
    detail = str(excinfo.value.detail)
    assert "定稿图片" in detail
    assert "图生视频" in detail or "定稿图" in detail
    assert db_session.query(GenerationJob).count() == jobs_before


def test_rework_video_creates_job_when_image_exists(
    db_session, ready_episode, deliverables, monkeypatch
):
    """有定稿图时重做视频要真的建视频任务（并冻结时长与档位来源）。"""
    enqueued: list[str] = []
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", lambda job_id: enqueued.append(job_id)
    )
    # 必须挑「有定稿图」的那一镜（镜 2）：镜 1 已是视频镜，没有定稿图可选。
    shot = ready_episode["shots"][1]

    result = svc.rework_shot(
        db_session, shot.id, "video", motion_prompt="缓慢推近", fps=FPS
    )

    assert result["applied"] is True
    assert result["action"] == "video"
    job = db_session.get(GenerationJob, result["job"]["id"])
    assert job.target_type == "video"
    assert job.target_id == shot.id
    assert result["job"]["id"] in enqueued
    # 快照里必须能回溯时长出处（绝不用默认值糊弄）
    snapshot = json.loads(job.reference_override)
    assert snapshot.get("duration_source")
    assert snapshot.get("source_asset_id")


def test_rework_image_creates_job_and_freezes_prompt(
    db_session, ready_episode, deliverables, monkeypatch
):
    """``image`` 动作走生图服务建任务（版本只增不改），Prompt 被冻结。"""
    enqueued: list[str] = []
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", lambda job_id: enqueued.append(job_id)
    )
    shot = ready_episode["shots"][0]
    images_before = db_session.query(ShotImage).count()

    result = svc.rework_shot(
        db_session, shot.id, "image",
        prompt="雨夜霓虹街道，中景", negative_prompt="模糊", seed=12345,
        width=512, height=288,
    )

    assert result["applied"] is True
    assert result["action"] == "image"
    job = db_session.get(GenerationJob, result["job"]["id"])
    assert job.target_type == "shot"
    assert "雨夜霓虹街道" in job.prompt
    assert job.seed == 12345
    assert result["job"]["id"] in enqueued
    # 只增不改：既有的定稿图记录一个都不能少
    assert db_session.query(ShotImage).count() == images_before


def test_rework_unknown_action_is_chinese_400(db_session, ready_episode, deliverables):
    """未知动作 → 中文 400 并列出可选值，而不是静默什么都不做。"""
    with pytest.raises(HTTPException) as excinfo:
        svc.rework_shot(db_session, ready_episode["shots"][0].id, "resize")

    assert excinfo.value.status_code == 400
    detail = str(excinfo.value.detail)
    assert "不支持的重做动作" in detail
    for action in svc.REWORK_ACTIONS:
        assert action in detail


def test_rework_404_for_unknown_shot(db_session):
    with pytest.raises(HTTPException) as excinfo:
        svc.rework_shot(db_session, "shot_not_exists", "duration", duration=2)
    assert excinfo.value.status_code == 404
    assert "分镜不存在" in excinfo.value.detail


def test_rework_is_blocked_while_export_running(db_session, ready_episode, deliverables):
    """验收 2（核心）：整集导出运行中 → 409，任何动作都不许改素材。"""
    job = start_job(db_session, ready_episode["episode"].id)
    shot = ready_episode["shots"][0]
    original = int(shot.duration)

    with pytest.raises(HTTPException) as excinfo:
        svc.rework_shot(db_session, shot.id, "duration", duration=9)

    assert excinfo.value.status_code == 409
    detail = str(excinfo.value.detail)
    assert "正在整集导出" in detail
    assert "导出" in detail

    db_session.expire_all()
    assert db_session.get(Shot, shot.id).duration == original
    assert db_session.get(GenerationJob, job.id).status == "pending", (
        "重做被拒不得影响进行中的导出任务"
    )


def test_rework_is_blocked_when_shot_has_running_job(
    db_session, ready_episode, deliverables, monkeypatch
):
    """该镜已有进行中任务 → 409，绝不并行再建一个（避免状态脏写）。"""
    enqueued: list[str] = []
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", lambda job_id: enqueued.append(job_id)
    )
    shot = ready_episode["shots"][0]
    running = GenerationJob(
        project_id=ready_episode["project"].id, episode_id=shot.episode_id,
        shot_id=shot.id, target_type="voice", target_id=shot.id,
        prompt="台词", seed=0, status="running", progress=30,
    )
    db_session.add(running)
    db_session.commit()

    with pytest.raises(HTTPException) as excinfo:
        svc.rework_shot(db_session, shot.id, "voice")

    assert excinfo.value.status_code == 409
    assert "进行中" in str(excinfo.value.detail)
    assert not enqueued, "被拒的重做不得入队任何任务"


def test_http_rework_contract_and_error_status_codes(client, deliverables, ready_episode):
    """验收 2：HTTP 层字段与状态码契约（含中文错误体，绝不是 500 英文堆栈）。"""
    shot = ready_episode["shots"][0]

    # 正常：改时长
    ok = client.post(
        f"{PREFIX}/shots/{shot.id}/rework", json={"action": "duration", "duration": 3}
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["shot_id"] == shot.id
    assert body["action"] == "duration"
    assert body["applied"] is True
    assert body["duration"] == 3
    assert body["shot"]["duration"] == 3

    # 越界：Pydantic 拦截（422 属于参数层，同样不是 500）
    bad = client.post(
        f"{PREFIX}/shots/{shot.id}/rework", json={"action": "duration", "duration": 0}
    )
    assert bad.status_code in (400, 422), bad.text
    assert bad.status_code != 500
    assert "Traceback" not in bad.text

    # 未知动作：服务层 400 + 中文
    unknown = client.post(
        f"{PREFIX}/shots/{shot.id}/rework", json={"action": "crop"}
    )
    assert unknown.status_code == 400, unknown.text
    assert "不支持的重做动作" in unknown.json()["detail"]

    # 不存在镜头：404
    missing = client.post(
        f"{PREFIX}/shots/shot_nope/rework", json={"action": "duration", "duration": 2}
    )
    assert missing.status_code == 404, missing.text
    assert "分镜不存在" in missing.json()["detail"]


def test_http_rework_video_without_image_returns_409_chinese(
    client, deliverables
):
    """验收 2（HTTP）：无定稿图重生视频必须是 409 + 中文可操作提示。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, shot_count=1, duration=1)
        shot_id = seeded["shots"][0].id
    finally:
        db.close()

    response = client.post(
        f"{PREFIX}/shots/{shot_id}/rework",
        json={"action": "video", "motion_prompt": "推镜"},
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "定稿图片" in detail
    assert "Traceback" not in detail


# ============================================== 3. 片段缓存与快速重合片


def test_run_job_populates_segment_cache_under_temp_scope(
    db_session, ready_episode, deliverables
):
    """首次导出就把每镜片段写进 ``temp/`` 下的片段缓存（供后续快速重合片复用）。"""
    export_episode(db_session, ready_episode["episode"].id)

    cache_root = paths.temp_dir() / svc.SEGMENT_CACHE_DIR / ready_episode["episode"].id
    assert cache_root.is_dir(), f"片段缓存目录未创建：{cache_root}"
    cached = sorted(cache_root.glob("*.mp4"))
    assert len(cached) == 2, f"两个镜头应各留一份缓存片段，实际 {len(cached)}"

    # 缓存片段必须是**可探测的真实视频**（坏文件不得留在缓存里冒充命中）
    for path in cached:
        info = ff.probe(path)
        assert info.has_video
        assert ff.probe_duration(path) > 0

    # 缓存键命名不含 shot_id（同内容不同镜头应共享），是内容指纹
    for path in cached:
        assert path.stem.isalnum() and len(path.stem) >= 16


def test_segment_cache_key_is_pure_and_changes_with_content(db_session, deliverables):
    """缓存键是**纯函数**：内容/参数/首尾淡入任一变化都必须换键。"""
    seeded = seed_episode(db_session, shot_count=2, duration=1)
    add_selected_image(db_session, seeded["shots"][0], project_id=seeded["project"].id)
    add_voice(db_session, seeded["shots"][0], project_id=seeded["project"].id,
              seconds=0.4)

    manifest = svc.build_manifest(db_session, seeded["episode"])
    spec = manifest["shots"][0]
    config = {
        "width": WIDTH, "height": HEIGHT, "fps": FPS, "crf": "23", "preset": "fast",
        "audio_bitrate": "128k", "bgm_volume": 0.18, "fade_seconds": 0.4,
        "subtitle_mode": "burned", "bgm_rel_path": None,
    }

    first = svc._segment_cache_key(spec, config, index=0, last=False)
    # 幂等：同样的输入不得产生不同的键
    assert first == svc._segment_cache_key(spec, config, index=0, last=False)
    assert isinstance(first, str) and len(first) >= 16

    # 首帧淡入 / 末帧淡出不同 → 必须换键
    assert first != svc._segment_cache_key(spec, config, index=1, last=False)
    assert first != svc._segment_cache_key(spec, config, index=0, last=True)

    # 编码参数变化 → 必须换键（否则会把旧画幅的片段拼进新成片）
    for key, value in (("width", WIDTH + 2), ("fps", FPS + 2), ("crf", "18")):
        changed = {**config, key: value}
        assert first != svc._segment_cache_key(spec, changed, index=0, last=False), (
            f"{key} 变化后缓存键没变，会复用错画面"
        )

    # 素材内容变化 → 必须换键
    add_selected_image(db_session, seeded["shots"][0], project_id=seeded["project"].id,
                       color="purple", version=2)
    db_session.query(ShotImage).filter(
        ShotImage.shot_id == seeded["shots"][0].id, ShotImage.version == 1
    ).update({"is_selected": False})
    db_session.commit()
    new_spec = svc.build_manifest(db_session, seeded["episode"])["shots"][0]
    assert new_spec["asset_id"] != spec["asset_id"]
    assert first != svc._segment_cache_key(new_spec, config, index=0, last=False)


def test_segment_cache_key_ignores_shot_id(db_session, deliverables):
    """两个镜头素材与参数完全一致时应命中**同一**键（缓存可跨镜头复用）。"""
    seeded = seed_episode(db_session, shot_count=2, duration=1)
    project_id = seeded["project"].id
    # 两镜用同一份图片/配音文件内容（不同资产记录，内容相同）
    shared_rel = f"projects/{project_id}/images/shared.png"
    write_png(paths.data_dir() / shared_rel, "orange")
    shared_voice = f"projects/{project_id}/voices/shared.wav"
    write_wav(paths.data_dir() / shared_voice, 0.4)
    # 字幕文本参与缓存键，因此两镜台词必须一致，否则本来就不该共享片段。
    for shot in seeded["shots"]:
        shot.dialogue = "角色甲：同一句台词"
    db_session.commit()
    for shot in seeded["shots"]:
        image_asset = add_asset(db_session, shared_rel, project_id=project_id,
                                asset_type="shot_image", mime="image/png")
        voice_asset = add_asset(db_session, shared_voice, project_id=project_id,
                                asset_type="shot_voice", mime="audio/wav")
        job = GenerationJob(
            project_id=project_id, episode_id=shot.episode_id, shot_id=shot.id,
            target_type="shot", target_id=shot.id, prompt="p", seed=1,
        )
        db_session.add(job)
        db_session.commit()
        db_session.add(ShotImage(shot_id=shot.id, asset_id=image_asset.id,
                                 generation_job_id=job.id, variation_index=1,
                                 version=1, is_selected=True))
        db_session.add(ShotVoice(shot_id=shot.id, asset_id=voice_asset.id,
                                 generation_job_id=job.id, version=1,
                                 text=shot.dialogue, duration=0.4, is_selected=True))
        db_session.commit()

    specs = svc.build_manifest(db_session, seeded["episode"])["shots"]
    config = {
        "width": WIDTH, "height": HEIGHT, "fps": FPS, "crf": "23", "preset": "fast",
        "audio_bitrate": "128k", "bgm_volume": 0.18, "fade_seconds": 0.0,
        "subtitle_mode": "off", "bgm_rel_path": None,
    }
    keys = [
        svc._segment_cache_key(spec, config, index=0, last=False)
        for spec in specs
    ]
    assert keys[0] == keys[1], (
        "素材内容与参数完全一致的镜头必须共享缓存键，否则缓存命中率被人为压低"
    )


def test_fast_recompose_reuses_unchanged_shot_and_rerenders_changed_one(
    db_session, ready_episode, deliverables
):
    """验收 3（核心）：只重渲染变更镜头，记录 reused / rerendered 计数，v1/v2 并存。"""
    seeded = ready_episode
    episode_id = seeded["episode"].id
    first = export_episode(db_session, episode_id)
    assert first.version == 1
    first_path = deliverables / first.file_path
    first_bytes = first_path.read_bytes()
    first_digest = __import__("hashlib").sha256(first_bytes).hexdigest()

    # 只改第 2 镜：换一张新定稿图（只增不改：v1 图记录保留但取消选中）
    second = seeded["shots"][1]
    add_selected_image(db_session, second, project_id=seeded["project"].id,
                       color="green", version=2)
    db_session.query(ShotImage).filter(
        ShotImage.shot_id == second.id, ShotImage.version == 1
    ).update({"is_selected": False})
    db_session.commit()

    # 快速重合片：沿用 v1 冻结参数
    payload = svc.fast_recompose(db_session, episode_id)
    assert payload["fast_recompose"] is True
    assert payload["base_version"] == 1
    assert payload["base_export_id"] == first.id
    assert payload["notice"]

    job = db_session.get(GenerationJob, payload["id"])
    snapshot = json.loads(job.reference_override)
    assert snapshot["fast_recompose"] is True, "开关必须冻结进快照，worker 只认快照"
    # 沿用上一版参数而不是当前全局配置
    assert snapshot["width"] == WIDTH and snapshot["fps"] == FPS

    svc.run_job(job.id)
    db_session.expire_all()

    completed = db_session.get(GenerationJob, job.id)
    assert completed.status == "completed", completed.error_message

    exports = (
        db_session.query(EpisodeExport)
        .filter(EpisodeExport.episode_id == episode_id)
        .order_by(EpisodeExport.version)
        .all()
    )
    assert [item.version for item in exports] == [1, 2], "快速重合片必须新增 v2 而不是覆盖 v1"
    assert exports[1].generation_job_id == job.id

    config = json.loads(exports[1].config_json)
    assert config["fast_recompose"] is True
    assert config["reused_shot_count"] == 1, (
        f"未变更的第 1 镜应复用缓存，实际 reused={config['reused_shot_count']}"
    )
    assert config["rerendered_shot_count"] == 1, (
        f"只改了第 2 镜，应只重渲染 1 个，实际 rerendered={config['rerendered_shot_count']}"
    )
    # 复用统计必须自解释了：成片 notes 里写明「为什么这次快」
    assert "快速重合片" in (exports[1].notes or "")
    assert "复用" in (exports[1].notes or "")
    assert "复用 1 镜 / 重渲染 1 镜" in (completed.progress_message or "")

    # 只增不改：v1 成片字节完全不变，文件仍在
    assert first_path.is_file()
    assert __import__("hashlib").sha256(first_path.read_bytes()).hexdigest() == first_digest

    # 逐镜清单里带 cache_key 与 reused_from_cache，事后可核对每一镜的来源
    manifest = json.loads(exports[1].shot_manifest_json)
    assert [item["reused_from_cache"] for item in manifest] == [True, False]
    assert all(item["cache_key"] for item in manifest)

    # 内容核验：复用那一镜画面仍是蓝色（旧素材），重渲染那一镜变成绿色（新素材）
    v2_path = deliverables / exports[1].file_path
    first_frame = dominant_color(v2_path, at=0.2)
    second_frame = dominant_color(v2_path, at=1.2)
    assert first_frame[2] > first_frame[0] + 40, (
        f"第 1 镜复用缓存后应仍是蓝色画面，实际 {first_frame}"
    )
    assert second_frame[1] > second_frame[0] + 40, (
        f"第 2 镜换了绿色定稿图，重渲染后画面应变绿，实际 {second_frame}"
    )


def test_fast_recompose_without_any_export_is_chinese_409(
    db_session, ready_episode, deliverables
):
    """验收 3：没有任何成片时快速重合片 → 409 中文提示先完整导出。"""
    with pytest.raises(HTTPException) as excinfo:
        svc.fast_recompose(db_session, ready_episode["episode"].id)

    assert excinfo.value.status_code == 409
    detail = str(excinfo.value.detail)
    assert "还没有任何导出版本" in detail
    assert "导出" in detail
    assert db_session.query(GenerationJob).filter(
        GenerationJob.target_type == svc.TARGET_TYPE
    ).count() == 0, "被拒的快速重合片不得留下任务"


def test_fast_recompose_404_for_unknown_episode(db_session):
    with pytest.raises(HTTPException) as excinfo:
        svc.fast_recompose(db_session, "episode_not_exists")
    assert excinfo.value.status_code == 404
    assert "剧集不存在" in excinfo.value.detail


def test_fast_recompose_rejected_while_export_running(
    db_session, ready_episode, deliverables
):
    """导出进行中不得再起一个快速重合片（同一集只能有一个导出任务）。"""
    export_episode(db_session, ready_episode["episode"].id)
    running = start_job(db_session, ready_episode["episode"].id)

    with pytest.raises(HTTPException) as excinfo:
        svc.fast_recompose(db_session, ready_episode["episode"].id)

    assert excinfo.value.status_code == 409
    assert "进行中的导出任务" in str(excinfo.value.detail)
    assert db_session.get(GenerationJob, running.id).status == "pending"


def test_fast_recompose_rejects_corrupted_cache_and_rerenders(
    db_session, ready_episode, deliverables
):
    """缓存片段被写坏（截断）时必须重渲染，绝不把坏片段拼进成片。"""
    episode_id = ready_episode["episode"].id
    export_episode(db_session, episode_id)

    cache_root = paths.temp_dir() / svc.SEGMENT_CACHE_DIR / episode_id
    cached = sorted(cache_root.glob("*.mp4"))
    assert len(cached) == 2
    for path in cached:
        path.write_bytes(b"not a real mp4")

    payload = svc.fast_recompose(db_session, episode_id)
    job = db_session.get(GenerationJob, payload["id"])
    svc.run_job(job.id)
    db_session.expire_all()

    completed = db_session.get(GenerationJob, job.id)
    assert completed.status == "completed", completed.error_message
    latest = (
        db_session.query(EpisodeExport)
        .filter(EpisodeExport.episode_id == episode_id)
        .order_by(EpisodeExport.version.desc())
        .first()
    )
    config = json.loads(latest.config_json)
    assert config["reused_shot_count"] == 0, "坏缓存不得被当成命中"
    assert config["rerendered_shot_count"] == 2
    # 成片仍然完整可播
    info = ff.probe(deliverables / latest.file_path)
    assert info.has_video and info.duration > 0


def test_fast_recompose_with_no_changes_reuses_everything(
    db_session, ready_episode, deliverables
):
    """什么都没改时快速重合片应全部复用缓存（0 个重渲染）。"""
    episode_id = ready_episode["episode"].id
    export_episode(db_session, episode_id)

    payload = svc.fast_recompose(db_session, episode_id)
    job = db_session.get(GenerationJob, payload["id"])
    svc.run_job(job.id)
    db_session.expire_all()

    completed = db_session.get(GenerationJob, job.id)
    assert completed.status == "completed", completed.error_message
    latest = (
        db_session.query(EpisodeExport)
        .filter(EpisodeExport.episode_id == episode_id)
        .order_by(EpisodeExport.version.desc())
        .first()
    )
    assert latest.version == 2
    config = json.loads(latest.config_json)
    assert config["reused_shot_count"] == 2
    assert config["rerendered_shot_count"] == 0
    # 成片仍完整（复用不是「不拼了」）
    info = ff.probe(deliverables / latest.file_path)
    assert info.has_video and info.has_audio
    assert info.duration > 0


def test_create_job_fast_recompose_flag_is_frozen_and_drives_reuse(
    db_session, ready_episode, deliverables
):
    """验收 3：``fast_recompose=true`` 从 ``create_job`` 入口也能驱动缓存复用。"""
    episode_id = ready_episode["episode"].id
    export_episode(db_session, episode_id)

    job = start_job(db_session, episode_id, fast_recompose=True)
    snapshot = json.loads(job.reference_override)
    assert snapshot["fast_recompose"] is True

    svc.run_job(job.id)
    db_session.expire_all()
    assert db_session.get(GenerationJob, job.id).status == "completed"

    latest = (
        db_session.query(EpisodeExport)
        .filter(EpisodeExport.episode_id == episode_id)
        .order_by(EpisodeExport.version.desc())
        .first()
    )
    config = json.loads(latest.config_json)
    assert config["reused_shot_count"] == 2
    assert config["rerendered_shot_count"] == 0

    # 对照：不带 fast_recompose 时必须全部重渲染（开关真的有作用，不是死配置）
    plain = start_job(db_session, episode_id)
    svc.run_job(plain.id)
    db_session.expire_all()
    latest = (
        db_session.query(EpisodeExport)
        .filter(EpisodeExport.episode_id == episode_id)
        .order_by(EpisodeExport.version.desc())
        .first()
    )
    plain_config = json.loads(latest.config_json)
    assert plain_config["fast_recompose"] is False
    assert plain_config["reused_shot_count"] == 0
    assert plain_config["rerendered_shot_count"] == 2


def test_http_fast_recompose_end_to_end_with_timeline_changed_ids(
    client, deliverables
):
    """验收 3（HTTP 端到端）：改一镜 → 时间轴指出变更 → fast-recompose 复用其余镜头。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, shot_count=2, duration=1)
        add_video(db, seeded["shots"][0], project_id=seeded["project"].id)
        add_selected_image(db, seeded["shots"][1], project_id=seeded["project"].id)
        for shot in seeded["shots"]:
            add_voice(db, shot, project_id=seeded["project"].id, seconds=0.4)
        episode_id = seeded["episode"].id
        second_id = seeded["shots"][1].id
        # 必须在会话关闭前取出主键：关闭后 ORM 实例处于 detached 状态，
        # 再访问 ``seeded["project"].id`` 会因属性过期而抛 DetachedInstanceError。
        project_id = seeded["project"].id
    finally:
        db.close()

    # 1) 首次完整导出（走 HTTP 建任务，再同步执行 worker 逻辑）
    created = client.post(
        f"{PREFIX}/episodes/{episode_id}/export",
        json={"width": WIDTH, "height": HEIGHT, "fps": FPS},
    )
    assert created.status_code == 200, created.text
    svc.run_job(created.json()["id"])

    listing = client.get(f"{PREFIX}/episodes/{episode_id}/exports").json()
    assert listing["export_count"] == 1
    assert listing["latest_version"] == 1

    # 2) 时间轴：没有变更，快速重合片可用
    timeline = client.get(f"{PREFIX}/episodes/{episode_id}/timeline").json()
    assert timeline["exported_version"] == 1
    assert timeline["changed_shot_count"] == 0
    assert timeline["fast_recompose"]["available"] is True

    # 3) 只改第 2 镜的定稿图
    db = client.isolated_db.session()
    try:
        shot = db.get(Shot, second_id)
        add_selected_image(db, shot, project_id=project_id,
                           color="green", version=2)
        db.query(ShotImage).filter(
            ShotImage.shot_id == second_id, ShotImage.version == 1
        ).update({"is_selected": False})
        db.commit()
    finally:
        db.close()

    timeline = client.get(f"{PREFIX}/episodes/{episode_id}/timeline").json()
    assert timeline["changed_shot_ids"] == [second_id]
    assert timeline["fast_recompose"]["expected_reused_count"] == 1
    assert timeline["fast_recompose"]["expected_rerendered_count"] == 1

    # 4) 快速重合片：HTTP 建任务 → 执行 → 新增 v2
    recompose = client.post(f"{PREFIX}/episodes/{episode_id}/fast-recompose", json={})
    assert recompose.status_code == 200, recompose.text
    payload = recompose.json()
    assert payload["fast_recompose"] is True
    assert payload["base_version"] == 1
    svc.run_job(payload["id"])

    listing = client.get(f"{PREFIX}/episodes/{episode_id}/exports").json()
    assert listing["export_count"] == 2
    assert [item["version"] for item in listing["exports"]] == [2, 1]
    v2 = listing["exports"][0]
    assert v2["config"]["reused_shot_count"] == 1
    assert v2["config"]["rerendered_shot_count"] == 1
    assert v2["config"]["fast_recompose"] is True

    # 两版成片都能下载（旧版本从未被覆盖）
    for item in listing["exports"]:
        download = client.get(item["file_url"])
        assert download.status_code == 200
        assert b"ftyp" in download.content[:16]


def test_http_fast_recompose_409_before_first_export(client, deliverables):
    """验收 3（HTTP）：没有成片时 fast-recompose 返回 409 + 中文提示。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, shot_count=1, duration=1)
        add_selected_image(db, seeded["shots"][0], project_id=seeded["project"].id)
        episode_id = seeded["episode"].id
    finally:
        db.close()

    response = client.post(f"{PREFIX}/episodes/{episode_id}/fast-recompose", json={})
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "还没有任何导出版本" in detail
    assert "Traceback" not in detail

    missing = client.post(f"{PREFIX}/episodes/no_such_episode/fast-recompose", json={})
    assert missing.status_code == 404
    assert "剧集不存在" in missing.json()["detail"]


def test_rework_then_fast_recompose_produces_new_version_with_voice_change(
    db_session, ready_episode, deliverables
):
    """端到端：单镜重配音 → 快速重合片 → v2 只重渲染该镜且人声真的换了。"""
    seeded = ready_episode
    episode_id = seeded["episode"].id
    export_episode(db_session, episode_id)

    shot = seeded["shots"][0]
    # 换一版配音（不同频率，内容不同 → 缓存键必须变）
    add_voice(db_session, shot, project_id=seeded["project"].id, seconds=0.4,
              version=2, freq=880)
    db_session.query(ShotVoice).filter(
        ShotVoice.shot_id == shot.id, ShotVoice.version == 1
    ).update({"is_selected": False})
    db_session.commit()

    timeline = svc.get_episode_timeline(db_session, episode_id)
    by_index = {item["shot_index"]: item for item in timeline["shots"]}
    assert by_index[1]["changed_since_export"] is True
    assert "voice_id" in by_index[1]["changed_fields"]
    assert by_index[2]["changed_since_export"] is False

    payload = svc.fast_recompose(db_session, episode_id)
    svc.run_job(payload["id"])
    db_session.expire_all()

    latest = (
        db_session.query(EpisodeExport)
        .filter(EpisodeExport.episode_id == episode_id)
        .order_by(EpisodeExport.version.desc())
        .first()
    )
    assert latest.version == 2
    config = json.loads(latest.config_json)
    assert config["reused_shot_count"] == 1
    assert config["rerendered_shot_count"] == 1

    manifest = json.loads(latest.shot_manifest_json)
    # 冻结清单里第 1 镜应当是新配音版本
    assert manifest[0]["voice_version"] == 2, (
        "重配音后快速重合片必须用上新版本配音，而不是复用旧片段蒙混过去"
    )
    info = ff.probe(deliverables / latest.file_path)
    assert info.has_audio and info.has_video


def test_clear_segment_cache_removes_only_that_episode(
    db_session, ready_episode, deliverables
):
    """缓存清理是「按集」的，不误伤其它集；不存在时如实返回 False。"""
    export_episode(db_session, ready_episode["episode"].id)
    cache_root = paths.temp_dir() / svc.SEGMENT_CACHE_DIR / ready_episode["episode"].id
    assert cache_root.is_dir()

    assert svc.clear_segment_cache(ready_episode["episode"].id) is True
    assert not cache_root.exists()
    assert svc.clear_segment_cache(ready_episode["episode"].id) is False
    # 清缓存不影响已交付成片
    assert db_session.query(EpisodeExport).count() == 1


def test_export_cache_lives_in_temp_scope_not_deliverables(
    db_session, ready_episode, deliverables
):
    """缓存必须落在 temp 作用域；deliverables 里只能有正经成片。"""
    export_episode(db_session, ready_episode["episode"].id)

    cache_root = (paths.temp_dir() / svc.SEGMENT_CACHE_DIR).resolve()
    assert paths.temp_dir().resolve() in cache_root.parents

    # deliverables 下只应有 vN/episode.mp4（+ 可选 srt），绝不能有片段缓存
    for path in Path(deliverables).rglob("*"):
        if path.is_file():
            assert path.name in ("episode.mp4", "episode.srt"), (
                f"deliverables 里出现了非成片文件：{path}"
            )


# ---------------------------------------------------------------------- 隔离


def test_all_media_and_cache_stayed_inside_temporary_roots(isolated_db, deliverables):
    """护栏自检：媒体根、临时根、交付根都在临时目录内，绝不污染真实 data/。"""
    assert Path(_support.PROTECTED_DB_PATH) != isolated_db.path
    assert isolated_db.path.parent.resolve() in isolated_db.path.resolve().parents
    assert paths.data_dir() == isolated_db.media_root
    assert paths.temp_dir().resolve().is_relative_to(paths.data_dir().resolve())
    assert Path(deliverables).is_absolute()
    # 生产常量不得被值拷贝后绕过（业务层必须走 get_storage/路径函数）
    assert paths.DATA_DIR != paths.data_dir() or paths.DATA_DIR.resolve() != (
        _support.PROTECTED_DB_PATH.parent.parent / "data"
    ).resolve()


# ============================================ 4. 回归：图 + 视频共存的真实镜头


def test_timeline_keeps_image_and_video_when_shot_has_both(
    db_session, deliverables, monkeypatch
):
    """回归（核心阻断）：同时有定稿图与分镜视频的镜头必须两项都可见且都可重做。

    真实使用中「先在图像阶段定稿 → 再图生视频」是最常见路径，因此「图 + 视频
    共存」才是常态。旧实现在 ``build_manifest`` 里只在没有视频时才查定稿图，
    于是这类镜头在时间轴里丢掉 ``image_url`` / ``image_asset_id``，
    ``get_episode_timeline`` 再从 ``source_kind`` 反推 ``has_image`` → False，
    把「重做分镜视频」错误锁死并给出「请先选图」的虚假提示。
    """
    seeded = seed_episode(db_session, shot_count=1, duration=1)
    shot = seeded["shots"][0]
    project_id = seeded["project"].id
    # 真实顺序：先定稿图，再据此生成分镜视频
    add_selected_image(db_session, shot, project_id=project_id, color="orange")
    add_video(db_session, shot, project_id=project_id, color="blue")
    add_voice(db_session, shot, project_id=project_id, seconds=0.4)

    manifest = svc.build_manifest(db_session, seeded["episode"])
    spec = manifest["shots"][0]
    assert spec["source_kind"] == "video", "成片仍应优先用分镜视频渲染"
    assert spec["has_image"] is True and spec["has_video"] is True
    assert spec["image_url"] and spec["image_asset_id"], (
        "已有定稿图的镜头必须给出图片预览地址，否则前端无法预览/无法重做视频"
    )
    assert spec["video_url"] and spec["video_asset_id"]

    timeline = svc.get_episode_timeline(db_session, seeded["episode"].id)
    entry = timeline["shots"][0]
    assert entry["source_kind"] == "video"
    assert entry["image_url"] and entry["image_asset_id"]
    assert entry["video_url"] and entry["video_asset_id"]
    assert entry["has_image"] is True and entry["has_video"] is True

    blocked = {b["action"]: b for b in entry["blockers"]}
    assert blocked["video"]["ready"] is True, (
        "图 + 视频共存的镜头必须可以重做分镜视频"
    )
    assert blocked["video"]["reason"] is None
    assert blocked["image"]["ready"] is True
    assert blocked["voice"]["ready"] is True
    assert blocked["duration"]["ready"] is True
    # 有定稿图时绝不能出现「请先选图」这种与事实相反的提示
    assert all("定稿图片" not in (b["reason"] or "") for b in entry["blockers"])

    # 视频重做也必须真的能建出任务（前置条件通过 = 不是死按钮）
    enqueued: list[str] = []
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", lambda job_id: enqueued.append(job_id)
    )
    result = svc.rework_shot(
        db_session, shot.id, "video", motion_prompt="缓慢推近", fps=FPS
    )
    assert result["applied"] is True and result["action"] == "video"
    assert result["job"]["id"] in enqueued
    snapshot = json.loads(
        db_session.get(GenerationJob, result["job"]["id"]).reference_override
    )
    assert snapshot["source_asset_id"], "视频必须真的基于已定稿的那张图"


def test_timeline_prefer_video_false_keeps_video_preview_of_shot_with_both(
    client, deliverables
):
    """``prefer_video=false`` 只改渲染主源，不得把视频预览与 has_video 抹掉。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_episode(db, shot_count=1, duration=1, episode_id="episode_both")
        shot = seeded["shots"][0]
        add_selected_image(db, shot, project_id=seeded["project"].id, color="orange")
        add_video(db, shot, project_id=seeded["project"].id, color="blue")
        add_voice(db, shot, project_id=seeded["project"].id, seconds=0.4)
        episode_id = seeded["episode"].id
    finally:
        db.close()

    body = client.get(
        f"{PREFIX}/episodes/{episode_id}/timeline", params={"prefer_video": "false"}
    ).json()
    entry = body["shots"][0]
    assert entry["source_kind"] == "image"
    assert entry["video_url"], "只是不用它渲染，不代表没有视频（预览仍要能给）"
    assert entry["has_video"] is True
    assert "已有分镜视频" in " ".join(body["notes"]), (
        "降级说明必须如实写「本次按仅用定稿图导出」，不能谎称没有分镜视频"
    )


def test_blockers_point_to_unified_rework_endpoint(
    db_session, ready_episode, deliverables
):
    """回归：四个动作的 ``url`` 统一指向 ``/shots/{id}/rework``。

    旧实现把 image / video 指到 ``/shots/{id}/generate`` 与 ``/generate-video``，
    那两个端点没有「整集导出运行中」的保护，前端照着 blockers.url 调用就能
    绕过 rework_shot 的 409，与时间轴的结论自相矛盾。
    """
    shot = ready_episode["shots"][0]
    timeline = svc.get_episode_timeline(db_session, ready_episode["episode"].id)
    entry = {item["shot_id"]: item for item in timeline["shots"]}[shot.id]

    expected = f"{PREFIX}/shots/{shot.id}/rework"
    for blocker in entry["blockers"]:
        assert blocker["url"] == expected, (
            f"{blocker['action']} 的 url 必须指向受保护的 /rework，"
            f"实际为 {blocker['url']!r}"
        )


def test_rework_blocks_cross_type_running_job_with_chinese_409(
    db_session, ready_episode, deliverables, monkeypatch
):
    """回归：任意类型的进行中任务都要拦（不能只在同类型服务内部判）。

    「正在重生成定稿图」时调 ``action=video`` 旧实现会被放行：视频会基于一张
    即将被替换的定稿图渲染，且与时间轴 blockers（该镜被阻塞）自相矛盾。
    """
    enqueued: list[str] = []
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", lambda job_id: enqueued.append(job_id)
    )
    shot = ready_episode["shots"][1]  # 有定稿图的镜头，video 前置本身满足
    running = GenerationJob(
        project_id=ready_episode["project"].id, episode_id=shot.episode_id,
        shot_id=shot.id, target_type="shot", target_id=shot.id,
        prompt="重新生成定稿图", seed=1, status="running", progress=55,
        progress_message="正在生成定稿图",
    )
    db_session.add(running)
    db_session.commit()
    jobs_before = db_session.query(GenerationJob).count()

    for action, extra in (
        ("video", {"motion_prompt": "推镜", "fps": FPS}),
        ("voice", {}),
        ("duration", {"duration": 3}),
        ("image", {"prompt": "雨夜霓虹"}),
    ):
        with pytest.raises(HTTPException) as excinfo:
            svc.rework_shot(db_session, shot.id, action, **extra)
        assert excinfo.value.status_code == 409, (
            f"action={action} 在有进行中定稿图任务时必须 409"
        )
        detail = str(excinfo.value.detail)
        assert detail.isascii() is False, "必须是中文错误"
        assert "进行中" in detail
        assert "图片生成" in detail

    assert db_session.query(GenerationJob).count() == jobs_before, (
        "被拒的重做绝不能留下任何新任务"
    )
    assert not enqueued
    # 改时长被拒后库里时长不能变（不能先写再报错）
    db_session.expire_all()
    assert int(db_session.get(Shot, shot.id).duration) == int(shot.duration)


def test_timeline_and_rework_agree_on_cross_type_blocking(
    db_session, ready_episode, deliverables
):
    """时间轴 blockers 与 rework_shot 的结论必须一致（同一个业务规则两处落地）。"""
    shot = ready_episode["shots"][1]
    running = GenerationJob(
        project_id=ready_episode["project"].id, episode_id=shot.episode_id,
        shot_id=shot.id, target_type="video", target_id=shot.id,
        prompt="motion", seed=2, status="running", progress=20,
    )
    db_session.add(running)
    db_session.commit()

    timeline = svc.get_episode_timeline(db_session, ready_episode["episode"].id)
    entry = {item["shot_id"]: item for item in timeline["shots"]}[shot.id]
    assert all(b["ready"] is False for b in entry["blockers"])

    for action, extra in (
        ("image", {"prompt": "雨夜"}),
        ("voice", {}),
        ("duration", {"duration": 2}),
    ):
        with pytest.raises(HTTPException) as excinfo:
            svc.rework_shot(db_session, shot.id, action, **extra)
        assert excinfo.value.status_code == 409
        assert "进行中" in str(excinfo.value.detail)


def test_rework_video_defaults_follow_profile_instead_of_hardcoded_local(db_session):
    """回归：``action=video`` 缺省规格必须来自档位（cloud_hq ≠ 512/288/8/8）。"""
    seeded = seed_episode(db_session, shot_count=1, duration=1)
    shot = seeded["shots"][0]
    add_selected_image(db_session, shot, project_id=seeded["project"].id)

    local = svc._video_generation_defaults()
    assert (local["width"], local["height"], local["fps"], local["steps"]) == (
        512, 288, 8, 8,
    ), "默认档行为必须零变化"
    assert local["profile_id"] == "local_dev"
    assert local["source_label"]

    cloud = svc._video_generation_defaults("cloud_hq")
    assert (cloud["width"], cloud["height"]) == (1280, 720)
    assert cloud["fps"] == 24
    assert cloud["steps"] == 20
    assert cloud["profile_id"] == "cloud_hq"

    # 不存在的档位：中文 400，绝不静默退回默认档
    with pytest.raises(HTTPException) as excinfo:
        svc._video_generation_defaults("不存在的档位")
    assert excinfo.value.status_code == 400
    assert "未知的算力/模型 Profile" in str(excinfo.value.detail)

    # 回执必须说清本次规格出处（可回溯，不靠猜）
    result = svc.rework_shot(
        db_session, shot.id, "video", motion_prompt="推镜", profile_id="cloud_hq"
    )
    assert result["video_defaults"]["profile_id"] == "cloud_hq"
    assert result["video_defaults"]["steps"] == 20
    assert "1280x720" in result["notice"]
    job = db_session.get(GenerationJob, result["job"]["id"])
    job_config = json.loads(job.reference_override)
    assert (job.width, job.height) == (1280, 720), (
        "建出来的视频任务必须真的按云端档规格，而不是 512/288/8/8"
    )
    assert job_config["fps"] == 24
    assert job.steps == 20
    # 档位必须整份冻结进任务快照（排队期切档不得让规格漂移）
    assert job_config["profile_snapshot"]["name"] == "cloud_hq"
    assert job_config["profile_snapshot"]["video_steps"] == 20

    # 同一镜头只允许一个进行中任务：先把上一条标记完成，才能验证下一次缺省值
    job.status = "completed"
    db_session.commit()

    # 显式参数仍然优先于档位默认值
    explicit = svc.rework_shot(
        db_session, shot.id, "video", motion_prompt="推镜",
        profile_id="cloud_hq", width=640, height=480, fps=12, steps=10,
    )
    job2 = db_session.get(GenerationJob, explicit["job"]["id"])
    assert (job2.width, job2.height) == (640, 480)
    assert json.loads(job2.reference_override)["fps"] == 12
    assert job2.steps == 10
    # 请求步数覆盖档位默认值时，两者都要留在快照里（不静默截断也不静默改档）
    assert json.loads(job2.reference_override)["profile_snapshot"][
        "video_steps_declared"
    ] == 20


def test_timeline_fast_recompose_unavailable_when_material_missing(
    db_session, deliverables
):
    """回归：``manifest.missing`` 非空时快速重合片必须不可用并给中文原因。"""
    seeded = seed_episode(db_session, shot_count=2, duration=1)
    episode_id = seeded["episode"].id
    add_video(db_session, seeded["shots"][0], project_id=seeded["project"].id)
    add_selected_image(db_session, seeded["shots"][1], project_id=seeded["project"].id)
    for shot in seeded["shots"]:
        add_voice(db_session, shot, project_id=seeded["project"].id, seconds=0.4)

    # 先真实导出一版（此时不缺素材）
    export = export_episode(db_session, episode_id)
    assert export.version == 1
    assert svc.get_episode_timeline(db_session, episode_id)["fast_recompose"][
        "available"
    ] is True

    # 镜 2 的定稿图事后丢失（文件/记录被清掉，真实运维里很常见）
    db_session.query(ShotImage).filter(
        ShotImage.shot_id == seeded["shots"][1].id
    ).delete()
    db_session.commit()

    timeline = svc.get_episode_timeline(db_session, episode_id)
    assert timeline["exported_version"] == 1
    assert timeline["missing"], "缺素材必须如实列出"
    assert timeline["fast_recompose"]["available"] is False
    reason = timeline["fast_recompose"]["reason"]
    assert reason and reason.isascii() is False
    assert "缺少画面素材" in reason
    assert "定稿图" in reason or "分镜视频" in reason


def test_export_and_timeline_keep_both_previews_for_shot_with_image_and_video(
    db_session, deliverables
):
    """端到端（真实 ffmpeg）：图 + 视频共存的镜头在**成片快照**与时间轴里都保留两种预览。

    只断言接口里有字段是不够的：``EpisodeExport.shot_manifest_json`` 是事后核对
    「成片里那一镜用的哪一版素材」的唯一凭据，如果那里丢了 ``image_asset_id``，
    作者就永远无法回溯「这条视频是哪张定稿图生的」，也无法据此重生视频。
    """
    seeded = seed_episode(db_session, shot_count=1, duration=1)
    episode_id = seeded["episode"].id
    shot = seeded["shots"][0]
    project_id = seeded["project"].id
    add_selected_image(db_session, shot, project_id=project_id, color="orange")
    add_video(db_session, shot, project_id=project_id, color="blue")
    add_voice(db_session, shot, project_id=project_id, seconds=0.4)

    export = export_episode(db_session, episode_id)
    assert export.version == 1
    frozen = json.loads(export.shot_manifest_json)
    assert frozen[0]["source_kind"] == "video"
    assert frozen[0]["image_asset_id"], (
        "成片快照必须记录该镜用的定稿图，否则无法回溯也无法重生视频"
    )
    assert frozen[0]["video_asset_id"]
    assert frozen[0]["image_url"] and frozen[0]["video_url"]

    # 刚导出完：无变更、快速重合片可用且可全部复用
    timeline = svc.get_episode_timeline(db_session, episode_id)
    entry = timeline["shots"][0]
    assert entry["changed_since_export"] is False
    assert entry["has_image"] is True and entry["has_video"] is True
    assert timeline["fast_recompose"]["available"] is True
    assert timeline["fast_recompose"]["expected_reused_count"] == 1

    # 换一张定稿图：该镜仍用分镜视频渲染，成片画面**没变**，因此不得被标成
    # 「已改动」（否则快速重合片会被无谓地打成全量重渲染）。
    add_selected_image(db_session, shot, project_id=project_id, color="green",
                       version=2)
    db_session.query(ShotImage).filter(
        ShotImage.shot_id == shot.id, ShotImage.version == 1
    ).update({"is_selected": False})
    db_session.commit()

    timeline = svc.get_episode_timeline(db_session, episode_id)
    assert timeline["shots"][0]["image_asset_id"] != frozen[0]["image_asset_id"], (
        "预览必须跟着换成新定稿图（否则作者看不到自己刚选的图）"
    )
    assert timeline["shots"][0]["changed_since_export"] is False, (
        "只换定稿图、成片仍用原分镜视频时，画面并没有变——如实报未改动"
    )
    assert timeline["changed_shot_ids"] == []

    # 真正换掉分镜视频才是「画面变更」：此时必须标出，且只重渲染这一镜
    add_video(db_session, shot, project_id=project_id, color="red")
    db_session.commit()

    timeline = svc.get_episode_timeline(db_session, episode_id)
    assert timeline["shots"][0]["changed_since_export"] is True
    assert timeline["changed_shot_ids"] == [shot.id]

    payload = svc.fast_recompose(db_session, episode_id)
    svc.run_job(payload["id"])
    db_session.expire_all()

    versions = sorted(
        item.version
        for item in db_session.query(EpisodeExport)
        .filter(EpisodeExport.episode_id == episode_id).all()
    )
    assert versions == [1, 2], "新版本必须只增不改，旧成片原样保留"
    second = (
        db_session.query(EpisodeExport)
        .filter(EpisodeExport.episode_id == episode_id, EpisodeExport.version == 2)
        .one()
    )
    config = json.loads(second.config_json)
    assert config["reused_shot_count"] == 0
    assert config["rerendered_shot_count"] == 1
    assert ff.probe(deliverables / second.file_path).has_video
