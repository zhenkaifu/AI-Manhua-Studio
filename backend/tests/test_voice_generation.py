"""T3 验收：Edge-TTS 配音 Provider 与配音服务/接口闭环。

覆盖点（对应 L2 审查意见「只有 Provider 不构成可交付闭环」）：
    1. Provider 层只封装协议：参数校验、异常翻译、取消与超时，不碰数据库；
    2. services 层在创建 ``GenerationJob`` 时**冻结**台词/声音/音色/Provider 快照，
       排队期间修改分镜台词或默认声音都不影响已提交任务；
    3. 异步执行经 ``generation_worker``，合成结果落盘 + ffprobe 实测时长 +
       ``ShotVoice`` 版本只增不改；
    4. 试听不写库、不产生版本；
    5. 选版、重新生成、整集批量、取消/重试的接口行为；
    6. 声音列表在线失败时显式降级并标注 ``degraded``。

全部离线执行：不连真实 Edge-TTS、不产生云端费用、不触碰生产库。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import HTTPException

import _support
from app.core.config import settings
from app.providers.base import (
    ProviderUnavailable,
    TTSResult,
    normalize_voice_options,
)
from app.providers.tts_provider import (
    BUILTIN_ZH_VOICES,
    EdgeTTSProvider,
    builtin_voices,
    get_voice_provider,
)
from app.services import voice_generation_service as svc

#: 一个最小但结构合法的 MP3 帧头，用于断言文件真的落盘（不参与播放）。
FAKE_MP3 = b"\xff\xfb\x90\x00" + b"\x00" * 412


# --------------------------------------------------------------------- 替身

class FakeVoiceProvider:
    """配音 Provider 替身：可控音频、可控失败、记录收到的参数。"""

    name = "fake-tts"

    def __init__(self, audio: bytes = FAKE_MP3, fail: Exception | None = None,
                 voices: list[dict] | None = None) -> None:
        self.audio = audio
        self.fail = fail
        self.calls: list[dict] = []
        self.list_calls = 0
        self._voices = voices or [
            {"name": "zh-CN-YunxiNeural", "locale": "zh-CN", "gender": "Male",
             "display_name": "云希 · 男声"},
        ]

    async def list_voices(self, locale_prefix: str = "zh-"):
        self.list_calls += 1
        if self.fail:
            raise self.fail
        return [v for v in self._voices if v["locale"].startswith(locale_prefix)]

    async def synthesize(self, text, voice, rate="+0%", pitch="+0Hz",
                         volume="+0%", progress_callback=None,
                         cancel_callback=None):
        self.calls.append(
            {"text": text, "voice": voice, "rate": rate, "pitch": pitch,
             "volume": volume}
        )
        if progress_callback:
            await progress_callback("已合成 1 段字幕边界")
        if cancel_callback and cancel_callback():
            raise RuntimeError("GENERATION_CANCELLED_BY_USER")
        if self.fail:
            raise self.fail
        return TTSResult(audio=self.audio, voice=voice, chunk_count=1,
                         boundaries=[{"type": "SentenceBoundary", "text": text}])


# ------------------------------------------------------------ 数据准备辅助

def _make_shot(db, dialogue: str | None = "云希：你终于来了。", shot_index: int = 1):
    from app.database.models import Episode, Project, Shot

    project = Project(name="配音测试项目")
    db.add(project)
    db.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="第一集")
    db.add(episode)
    db.flush()
    shot = Shot(episode_id=episode.id, shot_index=shot_index, duration=4,
                dialogue=dialogue, action="推门而入")
    db.add(shot)
    db.commit()
    db.refresh(shot)
    return project, episode, shot


def _run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------- Provider 层

def test_voice_options_normalized_and_rejected():
    """参数校验绝不静默忽略：合法值规范化，非法值报中文错误。"""
    assert normalize_voice_options("+10%", "+5hz", "-3%") == ("+10%", "+5Hz", "-3%")
    assert normalize_voice_options(None, None, None) == ("+0%", "+0Hz", "+0%")
    with pytest.raises(ValueError) as exc:
        normalize_voice_options("10", "+0Hz", "+0%")
    assert "语速格式无效" in str(exc.value)
    with pytest.raises(ValueError):
        normalize_voice_options("+0%", "0Hz", "+0%")


def test_provider_rejects_empty_text_and_voice():
    """空文本/空声音在联网前就被拒绝（用真 Provider 校验其守卫逻辑）。"""
    provider = EdgeTTSProvider()
    with pytest.raises(ValueError, match="配音文本不能为空"):
        _run(provider.synthesize("   ", "zh-CN-YunxiNeural"))
    with pytest.raises(ValueError, match="必须选择配音声音"):
        _run(provider.synthesize("你好", ""))


def test_real_provider_validates_before_touching_network():
    """真正的 EdgeTTSProvider 在联网前就拒绝非法参数与空文本（离线可测）。"""
    provider = EdgeTTSProvider()
    with pytest.raises(ValueError, match="配音文本不能为空"):
        _run(provider.synthesize("", "zh-CN-YunxiNeural"))
    with pytest.raises(ValueError, match="必须选择配音声音"):
        _run(provider.synthesize("你好", "  "))
    with pytest.raises(ValueError, match="语速格式无效"):
        _run(provider.synthesize("你好", "zh-CN-YunxiNeural", rate="fast"))


def test_builtin_voice_list_is_complete_and_filterable():
    """内置清单完整（不会被截断）且按语言前缀过滤。"""
    assert len(BUILTIN_ZH_VOICES) >= 20
    names = [v["name"] for v in BUILTIN_ZH_VOICES]
    assert len(names) == len(set(names))
    assert "zh-CN-YunxiNeural" in names
    assert "zh-CN-YunjianNeural" in names
    assert "zh-CN-liaoning-XiaobeiNeural" in names
    assert "zh-TW-YunJheNeural" in names
    assert all({"name", "locale", "gender", "display_name"} <= set(v) for v in BUILTIN_ZH_VOICES)
    assert all(v["locale"].startswith("zh-HK") for v in builtin_voices("zh-HK"))
    assert builtin_voices("en-") == []


def test_provider_factory_rejects_unknown_provider():
    """未知 Provider 不静默回退到 edge-tts，而是给出可操作的中文错误。"""
    from app.core.config import Settings

    bad = Settings(tts_provider="azure-tts")
    with pytest.raises(ProviderUnavailable, match="暂不支持的配音 Provider"):
        get_voice_provider(bad)
    assert get_voice_provider(Settings(tts_provider="edge-tts")).name == "edge-tts"


def test_provider_has_no_hardcoded_credentials():
    """Provider 层不得硬编码任何凭据形态（验收要求）。"""
    source = (
        _support.BACKEND_ROOT / "app" / "providers" / "tts_provider.py"
    ).read_text(encoding="utf-8")
    lowered = source.lower()
    for marker in ("subscription_key", "x-api-key", "bearer ", "api_key=", "sk-"):
        assert marker not in lowered


# --------------------------------------------------- services：快照冻结

def test_create_job_freezes_snapshot(db_session):
    """创建任务即冻结台词/声音/音色 Provider；之后改剧本不影响已提交任务。

    这是审查意见 2 的核心：参数与版本必须由 services 层经 GenerationJob 冻结。
    """
    from app.database.models import GenerationJob, Shot

    db = db_session
    _, _, shot = _make_shot(db, dialogue="林殊：我要引你本文明的经典入体。")

    job_out = svc.create_job(db, shot.id, voice="zh-CN-YunjianNeural",
                             rate="+12%", pitch="-4hz", volume="+5%")
    job = db.get(GenerationJob, job_out["id"])
    snapshot = json.loads(job.reference_override)

    assert job.target_type == "voice"
    assert job.status == "pending"
    assert snapshot == {
        "text": "我要引你本文明的经典入体。",
        "voice": "zh-CN-YunjianNeural",
        "rate": "+12%",
        "pitch": "-4Hz",
        "volume": "+5%",
        "provider": settings.tts_provider,
    }
    assert job.prompt == "我要引你本文明的经典入体。"
    assert job.generation_model == "zh-CN-YunjianNeural"

    # 排队期间用户改了剧本台词 → 快照不变
    db.get(Shot, shot.id).dialogue = "完全不同的新台词"
    db.commit()
    assert json.loads(db.get(GenerationJob, job.id).reference_override)["text"] == \
        "我要引你本文明的经典入体。"


def test_create_job_defaults_come_from_settings(db_session, monkeypatch):
    """省略参数时使用 backend/.env 默认值，而不是硬编码在代码里。"""
    from app.database.models import GenerationJob

    monkeypatch.setattr(settings, "tts_default_voice", "zh-CN-XiaoxiaoNeural")
    monkeypatch.setattr(settings, "tts_default_rate", "-6%")
    db = db_session
    _, _, shot = _make_shot(db)

    job = db.get(GenerationJob, svc.create_job(db, shot.id)["id"])
    snapshot = json.loads(job.reference_override)
    assert snapshot["voice"] == "zh-CN-XiaoxiaoNeural"
    assert snapshot["rate"] == "-6%"


def test_create_job_rejects_missing_dialogue(db_session):
    db = db_session
    _, _, shot = _make_shot(db, dialogue="   ")
    with pytest.raises(HTTPException) as exc:
        svc.create_job(db, shot.id)
    assert exc.value.status_code == 400
    assert "没有台词" in exc.value.detail


def test_create_job_rejects_concurrent_job(db_session):
    db = db_session
    _, _, shot = _make_shot(db)
    svc.create_job(db, shot.id)
    with pytest.raises(HTTPException) as exc:
        svc.create_job(db, shot.id)
    assert exc.value.status_code == 409


def test_create_job_reports_invalid_rate(db_session):
    db = db_session
    _, _, shot = _make_shot(db)
    with pytest.raises(HTTPException) as exc:
        svc.create_job(db, shot.id, rate="slow")
    assert exc.value.status_code == 400
    assert "语速格式无效" in exc.value.detail


# -------------------------------------------------- services：异步执行与版本

def test_create_job_rejects_unknown_provider_before_queueing(db_session):
    """Provider 配置写错时，建任务阶段就返回中文 503，而不是留下假「排队中」。"""
    from app.database.models import GenerationJob

    db = db_session
    _, _, shot = _make_shot(db)
    with pytest.raises(HTTPException) as exc:
        svc.create_job(db, shot.id, provider_name="azure-tts")
    assert exc.value.status_code == 503
    assert "暂不支持的配音 Provider" in exc.value.detail
    # 关键：失败时不得留下任何任务记录（否则前端会一直显示排队中）
    assert db.query(GenerationJob).filter(GenerationJob.target_type == "voice").count() == 0


def test_run_job_saves_mp3_and_measures_duration(db_session):
    """worker 执行：落盘 MP3、写 ShotVoice、ffprobe 实测时长（无 ffprobe 时为 None）。"""
    from app.database.models import Asset, GenerationJob, ShotVoice

    db = db_session
    _, _, shot = _make_shot(db)
    job_id = svc.create_job(db, shot.id)["id"]
    provider = FakeVoiceProvider()

    # worker 内部用 SessionLocal 新开会话，这里临时把它指向同一个隔离库
    _run(svc.run_job(job_id, provider))

    db.expire_all()
    job = db.get(GenerationJob, job_id)
    voice = db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).one()

    assert job.status == "completed"
    assert job.progress == 100
    assert job.result_asset_id == voice.asset_id
    assert voice.version == 1
    assert voice.text == "你终于来了。"
    assert voice.voice == settings.tts_default_voice
    assert voice.provider == "edge-tts"
    # 时长要么是 ffprobe 实测值，要么为 None（绝不猜测）
    assert voice.duration is None or voice.duration > 0
    assert voice.is_selected is True  # 首个版本自动成为当前版本

    path, mime = svc.get_voice_file(db, voice.id)
    assert path.read_bytes() == FAKE_MP3
    assert mime == "audio/mpeg"
    assert db.get(Asset, voice.asset_id).asset_type == "shot_voice"

    assert provider.calls[0]["text"] == "你终于来了。"
    assert provider.calls[0]["voice"] == settings.tts_default_voice


def test_regenerate_appends_version_and_keeps_selected(db_session):
    """重新生成只新增版本，已选定稿不被静默覆盖（只增不改）。"""
    from app.database.models import ShotVoice

    db = db_session
    _, _, shot = _make_shot(db)

    first_job = svc.create_job(db, shot.id, voice="zh-CN-YunxiNeural")["id"]
    _run(svc.run_job(first_job, FakeVoiceProvider()))
    db.expire_all()
    v1 = db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).one()
    db.expire_all()
    svc.select_voice(db, v1.id)

    second_job = svc.create_job(db, shot.id, voice="zh-CN-XiaoxiaoNeural")["id"]
    _run(svc.run_job(second_job, FakeVoiceProvider()))
    db.expire_all()

    versions = (
        db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id)
        .order_by(ShotVoice.version).all()
    )
    assert [v.version for v in versions] == [1, 2]
    assert [v.is_selected for v in versions] == [True, False]
    # 用户选定的第 1 版仍然是最终版本，第 2 版只是新增候选
    detail = svc.list_shot_voices(db, shot.id)
    assert detail["selected_voice_id"] == v1.id
    assert len(detail["voices"]) == 2


def test_select_voice_is_unique_per_shot(db_session):
    from app.database.models import ShotVoice

    db = db_session
    _, _, shot = _make_shot(db)
    ids = []
    for voice in ("zh-CN-YunxiNeural", "zh-CN-XiaoxiaoNeural"):
        job_id = svc.create_job(db, shot.id, voice=voice)["id"]
        _run(svc.run_job(job_id, FakeVoiceProvider()))
        db.expire_all()
        ids.append(
            db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id)
            .order_by(ShotVoice.version.desc()).first().id
        )

    svc.select_voice(db, ids[1])
    rows = db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).all()
    assert [r.is_selected for r in sorted(rows, key=lambda r: r.version)] == [False, True]
    assert svc.select_voice(db, ids[0])["is_selected"] is True
    assert db.query(ShotVoice).filter(
        ShotVoice.shot_id == shot.id, ShotVoice.is_selected.is_(True)
    ).count() == 1


def test_run_job_failure_marks_failed_with_chinese_message(db_session):
    """Provider 不可用 → 任务失败且错误可读，不吞异常也不假装成功。"""
    from app.database.models import GenerationJob, ShotVoice

    db = db_session
    _, _, shot = _make_shot(db)
    job_id = svc.create_job(db, shot.id)["id"]
    _run(svc.run_job(job_id, FakeVoiceProvider(
        fail=ProviderUnavailable("Edge-TTS 合成超时，请检查网络后重新生成配音")
    )))

    db.expire_all()
    job = db.get(GenerationJob, job_id)
    assert job.status == "failed"
    assert "超时" in job.error_message
    assert db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).count() == 0
    # 失败任务可重试，且不产生悬空版本
    svc.retry_job(db, job_id)
    assert db.get(GenerationJob, job_id).status == "pending"


def test_cancelled_job_is_not_marked_failed(db_session):
    """用户取消 → cancelled，而不是 failed（无需自动重试）。"""
    from app.database.models import GenerationJob

    db = db_session
    _, _, shot = _make_shot(db)
    job_id = svc.create_job(db, shot.id)["id"]
    svc.cancel_job(db, job_id)
    _run(svc.run_job(job_id, FakeVoiceProvider()))

    db.expire_all()
    job = db.get(GenerationJob, job_id)
    assert job.status == "cancelled"
    assert job.error_message is None


def test_cancel_callback_aborts_running_job(db_session):
    """运行中被取消：Provider 收到取消信号并抛标记，任务落成 cancelled。"""
    from app.database.models import GenerationJob, ShotVoice

    db = db_session
    _, _, shot = _make_shot(db)
    job_id = svc.create_job(db, shot.id)["id"]

    class CancellingProvider(FakeVoiceProvider):
        async def synthesize(self, text, voice, rate="+0%", pitch="+0Hz",
                             volume="+0%", progress_callback=None,
                             cancel_callback=None):
            # 模拟合成中途用户点了停止
            db.query(GenerationJob).filter(GenerationJob.id == job_id).update(
                {"status": "cancelled"}
            )
            db.commit()
            assert cancel_callback() is True
            raise RuntimeError("GENERATION_CANCELLED_BY_USER")

    _run(svc.run_job(job_id, CancellingProvider()))
    db.expire_all()
    assert db.get(GenerationJob, job_id).status == "cancelled"
    assert db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).count() == 0


# ---------------------------------------------------------- 试听（不落库）

def test_preview_does_not_touch_database(db_session):
    """试听只返回字节：不写 GenerationJob、不产生版本。"""
    from app.database.models import GenerationJob, ShotVoice

    db = db_session
    _, _, shot = _make_shot(db, dialogue="鹰钩鼻考官：开始吧。规则你知道。")
    audio, voice = _run(svc.preview(
        db, shot_id=shot.id, voice="zh-CN-YunjianNeural", provider=FakeVoiceProvider()
    ))

    assert audio == FAKE_MP3
    assert voice == "zh-CN-YunjianNeural"
    assert db.query(GenerationJob).count() == 0
    assert db.query(ShotVoice).count() == 0


def test_preview_truncates_only_preview_text(db_session, monkeypatch):
    """试听按配置截断；正式配音的完整台词不受影响（不丢作者原文）。"""
    db = db_session
    long_line = "这是一段很长的台词。" * 20
    _, _, shot = _make_shot(db, dialogue=long_line)
    monkeypatch.setattr(settings, "tts_preview_max_chars", 40)

    seen: list[str] = []

    class RecordingProvider(FakeVoiceProvider):
        async def synthesize(self, text, voice, rate="+0%", pitch="+0Hz",
                             volume="+0%", progress_callback=None,
                             cancel_callback=None):
            seen.append(text)
            return await super().synthesize(
                text, voice, rate, pitch, volume, progress_callback, cancel_callback
            )

    _run(svc.preview(db, shot_id=shot.id, provider=RecordingProvider()))
    assert len(seen[0]) == 40

    # 正式配音用完整台词
    job_id = svc.create_job(db, shot.id)["id"]
    _run(svc.run_job(job_id, RecordingProvider()))
    assert seen[-1] == long_line


def test_preview_rejects_shot_without_dialogue(db_session):
    db = db_session
    _, _, shot = _make_shot(db, dialogue=None)
    with pytest.raises(HTTPException) as exc:
        _run(svc.preview(db, shot_id=shot.id))
    assert exc.value.status_code == 400


# ------------------------------------------------------- 声音列表降级

def test_voice_list_falls_back_with_explicit_notice():
    """在线失败必须显式标注 degraded，不得把内置清单伪装成实时结果。"""
    result = _run(svc.list_voices(provider=FakeVoiceProvider(
        fail=ProviderUnavailable("网络不可达")
    )))
    assert result["degraded"] is True
    assert result["source"] == "builtin"
    assert "网络不可达" in result["notice"]
    assert len(result["voices"]) == len(builtin_voices("zh-"))

    ok = _run(svc.list_voices(provider=FakeVoiceProvider()))
    assert ok["degraded"] is False
    assert ok["source"] == "remote"


# ------------------------------------------------------------- 整集批量

def test_episode_batch_skips_shots_without_dialogue(db_session):
    from app.database.models import Episode, GenerationJob, Shot

    db = db_session
    project, episode, shot = _make_shot(db, dialogue="第一句台词")
    silent = Shot(episode_id=episode.id, shot_index=2, duration=3, dialogue=None)
    db.add(silent)
    db.commit()

    out = svc.create_jobs_for_episode(db, episode.id)
    assert len(out["created"]) == 1
    assert len(out["skipped"]) == 1
    assert out["skipped"][0]["shot_id"] == silent.id
    assert "没有台词" in out["skipped"][0]["reason"]
    assert db.query(GenerationJob).filter(
        GenerationJob.target_type == "voice"
    ).count() == 1


def test_episode_voices_overview_totals_selected_duration(db_session):
    db = db_session
    project, episode, shot = _make_shot(db)
    job_id = svc.create_job(db, shot.id)["id"]
    _run(svc.run_job(job_id, FakeVoiceProvider()))
    db.expire_all()

    overview = svc.episode_voices(db, episode.id)
    assert overview["title"] == "第一集"
    assert len(overview["shots"]) == 1
    item = overview["shots"][0]
    assert item["has_dialogue"] is True
    assert item["speaker"] == "云希"
    assert item["default_text"] == "你终于来了。"
    assert item["selected_voice_id"] == item["voices"][0]["id"]


# ------------------------------------------------------------------ HTTP 层

@pytest.fixture()
def voice_client(client, monkeypatch):
    """TestClient + 把 service 的 Provider 换成替身（HTTP 层不连真实 Edge-TTS）。"""
    from app.services import voice_generation_service as service

    fake = FakeVoiceProvider()
    monkeypatch.setattr(service, "get_voice_provider", lambda *a, **k: fake)
    client.voice_provider = fake  # type: ignore[attr-defined]
    return client


def _seed_episode(client) -> dict:
    from app.database.models import Episode, Project, Shot

    db = client.isolated_db.session()
    try:
        project = Project(name="HTTP 配音项目")
        db.add(project)
        db.flush()
        episode = Episode(project_id=project.id, episode_number=1, title="第一集")
        db.add(episode)
        db.flush()
        shot = Shot(episode_id=episode.id, shot_index=1, duration=4,
                    dialogue="司仪：下一位，华夏区，林殊。")
        db.add(shot)
        db.commit()
        return {"project_id": project.id, "episode_id": episode.id, "shot_id": shot.id}
    finally:
        db.close()


def test_http_voice_endpoints_roundtrip(voice_client):
    """声音清单 → 试听 → 生成 → 查版本 → 选版 全链路可用（不阻塞、不越界）。"""
    ids = _seed_episode(voice_client)
    prefix = settings.api_prefix

    voices = voice_client.get(f"{prefix}/voice-voices")
    assert voices.status_code == 200, voices.text
    assert voices.json()["degraded"] is False

    preview = voice_client.post(
        f"{prefix}/shots/{ids['shot_id']}/voice-preview",
        json={"voice": "zh-CN-YunxiNeural"},
    )
    assert preview.status_code == 200, preview.text
    assert preview.headers["content-type"] == "audio/mpeg"
    assert preview.content == FAKE_MP3

    created = voice_client.post(
        f"{prefix}/shots/{ids['shot_id']}/generate-voice", json={"rate": "+8%"}
    )
    assert created.status_code == 200, created.text
    assert created.json()["status"] == "pending"

    # 队列在测试里是替身，手动执行 worker
    _run(svc.run_job(created.json()["id"], voice_client.voice_provider))

    listed = voice_client.get(f"{prefix}/shots/{ids['shot_id']}/voices")
    assert listed.status_code == 200
    body = listed.json()
    assert body["speaker"] == "司仪"
    assert len(body["voices"]) == 1
    voice_id = body["voices"][0]["id"]

    audio = voice_client.get(f"{prefix}/voices/{voice_id}/file")
    assert audio.status_code == 200
    assert audio.headers["content-type"] == "audio/mpeg"

    selected = voice_client.post(f"{prefix}/voices/{voice_id}/select")
    assert selected.status_code == 200
    assert selected.json()["is_selected"] is True


def test_http_voice_config_never_leaks_credentials(voice_client):
    body = voice_client.get(f"{settings.api_prefix}/voice-config").json()
    assert body["requires_credential"] is False
    assert "proxy" not in body
    assert all("key" not in k.lower() or k == "requires_credential" for k in body)
    assert "sk-" not in json.dumps(body)


def test_http_regenerate_voice_creates_new_version(voice_client):
    ids = _seed_episode(voice_client)
    prefix = settings.api_prefix
    for _ in range(2):
        resp = voice_client.post(f"{prefix}/shots/{ids['shot_id']}/regenerate-voice", json={})
        assert resp.status_code == 200, resp.text
        _run(svc.run_job(resp.json()["id"], voice_client.voice_provider))
    versions = voice_client.get(f"{prefix}/shots/{ids['shot_id']}/voices").json()["voices"]
    assert [v["version"] for v in versions] == [1, 2]


def test_http_voice_job_cancel_and_retry(voice_client):
    ids = _seed_episode(voice_client)
    prefix = settings.api_prefix
    job_id = voice_client.post(
        f"{prefix}/shots/{ids['shot_id']}/generate-voice", json={}
    ).json()["id"]

    cancelled = voice_client.post(f"{prefix}/voice-jobs/{job_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    retried = voice_client.post(f"{prefix}/voice-jobs/{job_id}/retry")
    assert retried.status_code == 200
    assert retried.json()["status"] == "pending"


def test_worker_routes_voice_jobs_without_comfyui():
    """worker 必须把 voice 任务分给配音服务，且不启动 ComfyUI。"""
    import inspect

    from app.workers import generation_worker

    source = inspect.getsource(generation_worker)
    assert "voice_generation_service.run_job" in source
    assert "_VOICE_TARGET_TYPE" in source
    # 配音任务不计入「需要 ComfyUI 的活动任务」，否则空闲时会误关/误启 ComfyUI
    assert "GenerationJob.target_type != _VOICE_TARGET_TYPE" in source
