"""T5 验收：一集短剧本的端到端闭环（文本 → 配音 → 分镜 → 整集 MP4 导出）。

为什么需要这一条测试：
    T1a–T4 分别证明了「配置基线 / ComfyUI 地址配置化 / Edge-TTS 配音 /
    FFmpeg 整集导出」各自可用，但它们**从未在同一条链路上串起来跑过**。
    T5 的验收标准明确要求「用 1 集短测试剧本跑通文本→配音→分镜→整集 MP4
    导出」，因此这里按真实 HTTP 顺序把五个阶段串起来，并断言每一步的
    真实产物（数据库记录 + 落盘字节），而不是只断言接口返回 200。

链路（严格使用后端真实端点，前端 api.js 调的就是这些路径）：
    1. POST /projects                                   建项目（文本入口）
    2. POST /projects/{id}/episodes/generate             文本 → AI 分镜（LLM 替身）
    3. GET  /episodes/{id}/voices                        整集配音总览（前端面板数据源）
    4. POST /episodes/{id}/generate-voices               整集配音入队（TTS 替身）
    5. POST /voices/{vid}/select + GET /shots/{sid}/voices  选定最终配音
    6. POST /episodes/{id}/export/preflight              导出体检
    7. POST /episodes/{id}/export                        整集导出入队（真实 ffmpeg）
    8. GET  /episode-export-jobs/{id}                    真实阶段 / 真实百分比
    9. GET  /episodes/{id}/exports + /episode-exports/{id}/file  成片与下载
   10. POST /episode-export-jobs/{id}/cancel|retry       取消 / 重试（只增不改）

安全边界：
    * 数据库、``data/``、``deliverables/`` 全部指向 ``tmp_path``；
    * LLM / TTS / ComfyUI 全部是可控替身，不连外网、不产生费用；
    * 唯一真实执行的外部程序是本机 ``ffmpeg``——它正是被测目标本身；
    * 不调用任何付费 API，跳过 ComfyUI 生图（用本地写出的定稿图代替）。
"""

from __future__ import annotations

import asyncio
import math
import struct
import wave
from pathlib import Path
from unittest import mock

import pytest

import _support
from app.core import paths
from app.core.config import settings
from app.database.models import (
    Asset,
    EpisodeExport,
    GenerationJob,
    Shot,
    ShotImage,
    ShotVoice,
)
from app.providers.base import TTSResult
from app.providers import ffmpeg_provider as ff
from app.services import episode_export_service, voice_generation_service
from app.services import episode_service

#: 测试画幅：满足接口最小尺寸（ge=256），同时让真实编码足够快。
WIDTH, HEIGHT, FPS = 320, 256, 8

#: 短测试剧本用的台词（会完整进入配音、字幕与成片）。
SHOT_SCRIPTS = [
    {
        "id": 1,
        "duration": 2,
        "scene": "雨夜长街",
        "camera": "wide shot",
        "characters": ["林昭"],
        "action": "林昭撑伞走过积水，霓虹倒影碎在脚下。",
        "dialogue": "林昭：这条街，我走过一千次。",
        "visual_prompt": "rainy neon street, lone figure with umbrella, cinematic",
    },
    {
        "id": 2,
        "duration": 2,
        "scene": "巷口",
        "camera": "close-up",
        "characters": ["林昭", "苏晚"],
        "action": "苏晚从巷口探出身，雨水顺着发梢滴落。",
        "dialogue": "苏晚：你终于肯回来了。",
        "visual_prompt": "close-up of woman in alley, wet hair, warm rim light",
    },
]


# --------------------------------------------------------------------- 替身


class EndToEndVoiceProvider:
    """TTS 替身：产出可被 ffprobe 读出时长的真实 WAV（不是假字节）。

    为什么必须给真实音频：整集导出的镜头时长会按配音实际长度拉长，
    如果返回伪字节，``ffprobe_duration`` 会得到 ``None``，测试就覆盖不到
    「配音真实进入成片」这条关键链路。
    """

    name = "fake-tts"

    def __init__(self, seconds: float = 0.9) -> None:
        self.seconds = seconds
        self.calls: list[dict] = []

    async def list_voices(self, locale_prefix: str = "zh-"):
        return [
            {"name": "zh-CN-YunxiNeural", "locale": "zh-CN", "gender": "Male",
             "display_name": "云希 · 男声 · 清朗少年"},
            {"name": "zh-CN-XiaoxiaoNeural", "locale": "zh-CN", "gender": "Female",
             "display_name": "晓晓 · 女声 · 温暖旁白"},
        ]

    async def synthesize(self, text, voice, rate="+0%", pitch="+0Hz",
                         volume="+0%", progress_callback=None,
                         cancel_callback=None):
        self.calls.append({"text": text, "voice": voice})
        if progress_callback:
            await progress_callback("已合成全部字幕边界")
        if cancel_callback and cancel_callback():
            raise RuntimeError("GENERATION_CANCELLED_BY_USER")
        return TTSResult(
            audio=_sine_wav_bytes(self.seconds),
            voice=voice,
            chunk_count=1,
            boundaries=[{"type": "SentenceBoundary", "text": text}],
        )


def _sine_wav_bytes(seconds: float, freq: int = 440) -> bytes:
    """生成一段 44.1kHz 单声道正弦波 WAV 字节（纯标准库）。"""
    import io

    buffer = io.BytesIO()
    total = int(44100 * seconds)
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(44100)
        handle.writeframes(
            b"".join(
                struct.pack("<h", int(9000 * math.sin(2 * math.pi * freq * i / 44100)))
                for i in range(total)
            )
        )
    return buffer.getvalue()


def add_selected_image(db, shot, *, project_id: str, color: str = "steelblue"):
    """插入一条「人工定稿」分镜图：真实 PNG + 真实 GenerationJob 外键。

    ``shot_images.generation_job_id`` 在生产库与迁移后都是 NOT NULL，
    所以这里必须补一条最小的图片任务记录，不能直接写 ``None``。
    """
    rel = f"projects/{project_id}/images/{shot.id}.png"
    write_png(paths.data_dir() / rel, color)
    asset = Asset(
        project_id=project_id, asset_type="shot_image", file_path=rel,
        mime_type="image/png", width=WIDTH, height=HEIGHT,
    )
    db.add(asset)
    db.commit()
    job = GenerationJob(
        project_id=project_id, episode_id=shot.episode_id, shot_id=shot.id,
        target_type="shot", target_id=shot.id, prompt="t5 fixture", seed=1,
        status="completed", progress=100,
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


def write_png(path: Path, color: str = "steelblue") -> Path:
    """写一张纯色 PNG 当作「人工定稿分镜图」（不调用 ComfyUI）。"""
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (WIDTH, HEIGHT), color).save(path, format="PNG")
    return path


# ----------------------------------------------------------------- fixtures


@pytest.fixture()
def e2e_env(tmp_path: Path):
    """把 deliverables 指向临时目录，并替换 TTS Provider 为可控替身。"""
    provider = EndToEndVoiceProvider()
    with paths.use_deliverables_dir(tmp_path / "deliverables"):
        with mock.patch.object(
            voice_generation_service,
            "get_voice_provider",
            lambda *a, **kw: provider,
        ), mock.patch.object(
            _support.Path, "write_text", _support.Path.write_text
        ):
            yield provider


def _run(coro):
    return asyncio.run(coro)


def _drive_voice_jobs(db_path, provider) -> None:
    """同步驱动 worker 的配音分支（生产由 generation_worker 调用同一函数）。"""
    from app.database.connection import SessionLocal

    db = SessionLocal()
    try:
        job_ids = [
            row[0]
            for row in db.query(GenerationJob.id)
            .filter(GenerationJob.target_type == "voice",
                    GenerationJob.status.in_(["pending", "running"]))
            .all()
        ]
    finally:
        db.close()

    for job_id in job_ids:
        _run(voice_generation_service.run_job(job_id, provider))


# --------------------------------------------------------------- 完整链路


def test_full_pipeline_text_to_episode_mp4(client, e2e_env, tmp_path):
    """一集短剧本跑完 文本 → 配音 → 分镜 → 整集 MP4 导出 的真实闭环。"""
    provider = e2e_env
    prefix = settings.api_prefix
    db = client.isolated_db.session()
    try:
        # ---------------------------------------------------------- 1. 项目
        created = client.post(f"{prefix}/projects", json={"name": "T5 端到端测试项目"})
        assert created.status_code in (200, 201), created.text
        project_id = created.json()["id"]

        # ---------------------------------------------- 2. 文本 → AI 分镜
        # LLM 替身返回符合 EpisodeImport 的最小结构（不连 DeepSeek）
        client.fake_llm.return_value = {
            "episode": 1,
            "title": "雨夜归人",
            "summary": "林昭回到旧街，与苏晚重逢。",
            "shots": SHOT_SCRIPTS,
        }
        gen = client.post(
            f"{prefix}/projects/{project_id}/episodes/generate",
            json={"novel": "雨夜，林昭撑着伞回到旧街。苏晚在巷口等他。"},
        )
        assert gen.status_code == 200, gen.text
        episode = gen.json()
        episode_id = episode["id"]
        assert episode["shot_count"] == 2

        shots = (
            db.query(Shot).filter(Shot.episode_id == episode_id)
            .order_by(Shot.shot_index).all()
        )
        assert [s.shot_index for s in shots] == [1, 2]
        # 台词必须完整保留（不静默截断作者原文）
        assert shots[0].dialogue == "林昭：这条街，我走过一千次。"

        # ------------------------------------------- 3. 整集配音总览（前端数据源）
        overview = client.get(f"{prefix}/episodes/{episode_id}/voices")
        assert overview.status_code == 200, overview.text
        body = overview.json()
        assert body["title"] == "雨夜归人"
        assert len(body["shots"]) == 2
        assert all(item["has_dialogue"] for item in body["shots"])
        assert all(item["voices"] == [] for item in body["shots"])
        assert body["selected_total_duration"] == 0

        # ------------------------------------------------ 4. 整集批量配音入队
        voice_config = client.get(f"{prefix}/voice-config")
        assert voice_config.status_code == 200
        assert "api_key" not in voice_config.text.lower()

        batch = client.post(
            f"{prefix}/episodes/{episode_id}/generate-voices",
            json={"voice": "zh-CN-YunxiNeural", "rate": "+5%"},
        )
        assert batch.status_code == 200, batch.text
        batch_body = batch.json()
        assert len(batch_body["created"]) == 2
        assert batch_body["skipped"] == []
        # 任务刚创建时必须是「排队中」，前端据此显示阶段而不是伪造百分比
        assert all(job["status"] == "pending" for job in batch_body["created"])
        assert all(job["progress"] == 0 for job in batch_body["created"])

        # 运行前：总览里能看到逐镜 active_job（前端轮询依据）
        pending_overview = client.get(f"{prefix}/episodes/{episode_id}/voices").json()
        assert all(item["active_job"] for item in pending_overview["shots"])
        assert {
            item["active_job"]["status"] for item in pending_overview["shots"]
        } == {"pending"}

        # ----------------------------- 5. 执行配音（生产由 worker 异步完成）
        _drive_voice_jobs(client.isolated_db.path, provider)
        assert len(provider.calls) == 2
        # 冻结快照里的音色参数必须真的送到 Provider
        assert all(call["voice"] == "zh-CN-YunxiNeural" for call in provider.calls)

        db.expire_all()
        voices = db.query(ShotVoice).order_by(ShotVoice.shot_id).all()
        assert len(voices) == 2
        # 第一个版本自动成为选定版本（只增不改的起点）
        assert all(v.is_selected for v in voices)
        assert all(v.duration and v.duration > 0 for v in voices)

        # 声音文件真的落盘且不是空文件
        for voice in voices:
            asset = db.get(Asset, voice.asset_id)
            path = paths.data_dir() / asset.file_path
            assert path.is_file() and path.stat().st_size > 1000

        # 完成后：配音任务状态为 completed，且不再有 active_job
        done_overview = client.get(f"{prefix}/episodes/{episode_id}/voices").json()
        assert all(item["active_job"] is None for item in done_overview["shots"])
        assert done_overview["selected_total_duration"] > 0

        # ------------------------- 6. 重新生成追加版本（不覆盖已选定稿）
        first_voice = voices[0]
        regen = client.post(f"{prefix}/shots/{first_voice.shot_id}/regenerate-voice")
        assert regen.status_code == 200, regen.text
        assert regen.json()["status"] == "pending"
        _drive_voice_jobs(client.isolated_db.path, provider)

        db.expire_all()
        versions = (
            db.query(ShotVoice)
            .filter(ShotVoice.shot_id == first_voice.shot_id)
            .order_by(ShotVoice.version).all()
        )
        assert [v.version for v in versions] == [1, 2]
        # 旧版本仍然存在，选定标记没有被静默改写
        assert versions[0].id == first_voice.id
        assert versions[0].is_selected is True
        assert versions[1].is_selected is False

        # 显式选定新版本
        selected = client.post(f"{prefix}/voices/{versions[1].id}/select")
        assert selected.status_code == 200, selected.text
        db.expire_all()
        assert db.get(ShotVoice, versions[0].id).is_selected is False
        assert db.get(ShotVoice, versions[1].id).is_selected is True

        # -------------------------------- 7. 分镜定稿图（不调用 ComfyUI）
        for index, shot in enumerate(shots):
            add_selected_image(
                db, shot, project_id=project_id,
                color="steelblue" if index == 0 else "indianred",
            )

        # ------------------------------------------------ 8. 导出前体检
        preflight = client.get(
            f"{prefix}/episodes/{episode_id}/export/preflight"
        )
        assert preflight.status_code == 200, preflight.text
        health = preflight.json()
        assert health["ffmpeg"]["available"] is True
        assert health["ready"] is True
        assert health["shot_count"] == 2
        assert health["voice_count"] == 2
        assert health["missing"] == []
        # 没有分镜视频时，必须显式说明降级为定稿图定格
        assert any("定稿图片定格" in note for note in health["notes"])

        # ------------------------------------------------ 9. 提交整集导出
        created_export = client.post(
            f"{prefix}/episodes/{episode_id}/export",
            json={
                "width": WIDTH, "height": HEIGHT, "fps": FPS,
                "subtitle_mode": "burned", "prefer_video": True,
            },
        )
        assert created_export.status_code == 200, created_export.text
        job_payload = created_export.json()
        assert job_payload["target_type"] == "export"
        assert job_payload["status"] == "pending"
        assert job_payload["shot_count"] == 2
        job_id = job_payload["id"]

        # 并发保护：同一集不允许并排的第二个导出任务
        conflict = client.post(f"{prefix}/episodes/{episode_id}/export", json={})
        assert conflict.status_code == 409

        # --------------------------- 10. 真实执行 ffmpeg 合成（worker 同一入口）
        episode_export_service.run_job(job_id)

        finished = client.get(f"{prefix}/episode-export-jobs/{job_id}")
        assert finished.status_code == 200
        final_job = finished.json()
        assert final_job["status"] == "completed", final_job
        assert final_job["progress"] == 100
        assert final_job["export_id"], final_job
        assert "整集导出完成" in final_job["progress_message"]

        # ------------------------------- 11. 成片记录与真实 MP4 字节
        listing = client.get(f"{prefix}/episodes/{episode_id}/exports")
        assert listing.status_code == 200
        listing_body = listing.json()
        assert listing_body["export_count"] == 1
        assert listing_body["latest_version"] == 1
        assert listing_body["active_job"] is None

        export = listing_body["exports"][0]
        assert export["version"] == 1
        assert export["mime_type"] == "video/mp4"
        assert export["width"] == WIDTH and export["height"] == HEIGHT
        # 成片时长 = 两镜剧本时长之和（配音 0.9 秒 + 0.35 尾部 < 2 秒剧本时长）
        assert export["duration"] >= 3.5
        assert export["file_size"] and export["file_size"] > 1000
        # 没有视频，两镜都是定稿图定格 → 降级说明必须写进记录
        assert "定稿图片定格" in (export["notes"] or "")
        assert len(export["shot_manifest"]) == 2
        assert all(item["source_kind"] == "image" for item in export["shot_manifest"])
        # 每镜都冻结了实际使用的配音版本
        assert all(item["voice_version"] for item in export["shot_manifest"])

        download = client.get(f"{prefix}/episode-exports/{export['id']}/file")
        assert download.status_code == 200
        data = download.content
        assert len(data) == export["file_size"]
        # MP4 容器签名：ftyp box 位于前 12 字节内
        assert b"ftyp" in data[:12]

        # 烧录字幕模式下同时保留外挂 SRT（字体缺失时自动降级也必须留档）
        if export["subtitle_path"]:
            srt = client.get(f"{prefix}/episode-exports/{export['id']}/subtitle")
            assert srt.status_code == 200
            text = srt.content.decode("utf-8")
            assert "这条街" in text and "你终于肯回来了" in text

        # --------------------------- 12. 再次导出新增版本，旧版本完全不被动
        second = client.post(
            f"{prefix}/episodes/{episode_id}/export",
            json={"width": WIDTH, "height": HEIGHT, "fps": FPS,
                  "subtitle_mode": "off"},
        )
        assert second.status_code == 200, second.text
        second_job_id = second.json()["id"]
        episode_export_service.run_job(second_job_id)

        two_versions = client.get(f"{prefix}/episodes/{episode_id}/exports").json()
        assert two_versions["export_count"] == 2
        assert two_versions["latest_version"] == 2
        assert [item["version"] for item in two_versions["exports"]] == [2, 1]

        db.expire_all()
        first_export = db.get(EpisodeExport, export["id"])
        assert first_export is not None
        first_file = paths.deliverables_dir() / first_export.file_path
        assert first_file.is_file(), "第二次导出绝不能删除或覆盖第一版成片"
        # 历史配音与图片记录同样原样保留
        assert db.query(ShotVoice).count() == 3
        assert db.query(ShotImage).count() == 2
    finally:
        db.close()


def test_export_cancel_and_retry_keep_versions(client, e2e_env):
    """排队中取消 → 重试：状态真实流转，且不会伪造出成片版本。"""
    prefix = settings.api_prefix
    db = client.isolated_db.session()
    try:
        created = client.post(f"{prefix}/projects", json={"name": "T5 取消重试项目"})
        project_id = created.json()["id"]
        client.fake_llm.return_value = {
            "episode": 1, "title": "取消重试集", "summary": "",
            "shots": SHOT_SCRIPTS[:1],
        }
        episode_id = client.post(
            f"{prefix}/projects/{project_id}/episodes/generate",
            json={"novel": "测试取消与重试的短剧本。"},
        ).json()["id"]

        shot = db.query(Shot).filter(Shot.episode_id == episode_id).first()
        add_selected_image(db, shot, project_id=project_id)

        job = client.post(
            f"{prefix}/episodes/{episode_id}/export",
            json={"width": WIDTH, "height": HEIGHT, "fps": FPS},
        ).json()

        cancelled = client.post(f"{prefix}/episode-export-jobs/{job['id']}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        # 取消不产生成片
        assert client.get(f"{prefix}/episodes/{episode_id}/exports").json()["export_count"] == 0

        retried = client.post(f"{prefix}/episode-export-jobs/{job['id']}/retry")
        assert retried.status_code == 200
        assert retried.json()["status"] == "pending"
        # 排队中的任务不允许再次重试（状态机真实约束）：只有失败/取消可重试 → 400，
        # 且必须给出可操作的中文原因，而不是静默成功。
        again = client.post(f"{prefix}/episode-export-jobs/{job['id']}/retry")
        assert again.status_code == 400
        assert "只有失败或已取消的导出任务可以重试" in again.json()["detail"]
        # 被拒绝的重试不得改动任务状态或伪造进度
        unchanged = client.get(f"{prefix}/episode-export-jobs/{job['id']}").json()
        assert unchanged["status"] == "pending"
        assert unchanged["attempts"] == 0

        # 未知任务必须给出可操作中文错误
        missing = client.get(f"{prefix}/episode-export-jobs/job_missing")
        assert missing.status_code == 404
        assert "导出任务不存在" in missing.json()["detail"]
    finally:
        db.close()


def test_episode_short_script_keeps_full_dialogue(client, e2e_env):
    """短剧本的台词在分镜、配音快照与字幕里都必须完整保留（不截断）。"""
    prefix = settings.api_prefix
    long_line = "林昭：" + "我把这条街上的每一盏灯都记下来了，" * 3 + "所以才敢回来。"
    db = client.isolated_db.session()
    try:
        project_id = client.post(
            f"{prefix}/projects", json={"name": "T5 长台词项目"}
        ).json()["id"]
        client.fake_llm.return_value = {
            "episode": 1, "title": "长台词集", "summary": "",
            "shots": [{**SHOT_SCRIPTS[0], "dialogue": long_line}],
        }
        episode_id = client.post(
            f"{prefix}/projects/{project_id}/episodes/generate",
            json={"novel": "长台词短剧本。"},
        ).json()["id"]

        shot = db.query(Shot).filter(Shot.episode_id == episode_id).first()
        assert shot.dialogue == long_line

        job = client.post(
            f"{prefix}/shots/{shot.id}/generate-voice", json={}
        ).json()
        # 送去合成的 prompt = 去掉说话人前缀后的完整台词正文：
        # 只剥离「角色名：」这一层结构化前缀，正文一个字都不许少。
        expected_spoken = long_line.split("：", 1)[1]
        assert job["prompt"] == expected_spoken
        # 正文长度与原文一致（排除截断），且分镜原文仍是完整带前缀的版本
        assert len(job["prompt"]) == len(long_line) - len("林昭：")
        assert db.get(Shot, shot.id).dialogue == long_line
    finally:
        db.close()
