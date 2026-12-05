"""T1 验收：配音时长探测、写回与「配音时长同步至镜头时长」API。

覆盖点（对应 T1 验收标准与 L2 审查意见）：
    1. 时长探测**复用** ``app/providers/ffmpeg_provider``，services 层不再自建
       子进程调用；探测失败返回 ``None`` 而不是猜测；
    2. 配音任务完成后把 ffprobe 实测时长写回 ``ShotVoice.duration``，
       并在任务阶段文案里如实展示（不伪造百分比）；
    3. ``/shots/{id}/voice-timing``、``/episodes/{id}/voice-timing``、
       ``/shots/{id}/voices``、``/episodes/{id}/voices`` 都返回
       ``voice_duration`` / ``suggested_duration`` / ``duration_delta``；
    4. 时长同步默认只预览，``apply=true`` 才写回；幂等；有下游产物时标记复核；
    5. 排队中的 ``GenerationJob`` 快照不受时长同步影响（任务不漂移）。

全部测试依托 conftest 的 ``db_session`` / ``client`` fixture：
临时 SQLite + 临时媒体根目录，不连真实 ``data/``、不访问网络、不拉起 ComfyUI。
"""

from __future__ import annotations

import asyncio
import io
import json
import wave

import pytest

from app.core import paths
from app.core.config import settings
from app.database.models import (
    Asset,
    GenerationJob,
    Shot,
    ShotImage,
    ShotVoice,
)
from app.providers import ffmpeg_provider as ff
from app.providers.base import TTSResult
from app.services import voice_generation_service as svc

#: 配音音频固定 1.25 秒，便于断言「建议时长 = 1.25 + 尾部停顿」。
VOICE_SECONDS = 1.25


def _wav_bytes(seconds: float, freq: int = 440) -> bytes:
    """生成一段 ffprobe 能读出真实时长的 WAV 字节（纯标准库）。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(44100)
        frames = int(44100 * seconds)
        handle.writeframes(b"\x00\x00" * frames)
    return buffer.getvalue()


class MeasuredVoiceProvider:
    """TTS 替身：产出可被 ffprobe 读出真实时长的 WAV（不是伪字节）。"""

    name = "fake-tts"

    def __init__(self, seconds: float = VOICE_SECONDS) -> None:
        self.seconds = seconds
        self.calls: list[dict] = []

    async def list_voices(self, locale_prefix: str = "zh-"):
        return [{"name": "zh-CN-YunxiNeural", "locale": "zh-CN", "gender": "Male",
                 "display_name": "云希 · 男声"}]

    async def synthesize(self, text, voice, rate="+0%", pitch="+0Hz",
                         volume="+0%", progress_callback=None,
                         cancel_callback=None):
        self.calls.append({"text": text, "voice": voice})
        if progress_callback:
            await progress_callback("已合成全部字幕边界")
        return TTSResult(audio=_wav_bytes(self.seconds), voice=voice,
                         audio_format="wav", chunk_count=1,
                         boundaries=[{"type": "SentenceBoundary", "text": text}])


def _run(coro):
    return asyncio.run(coro)


def _make_episode(db, dialogues: list[str | None], durations: list[int]):
    """建一个项目 + 一集 + 若干镜头，返回 (project, episode, shots)。"""
    from app.database.models import Episode, Project

    project = Project(name="配音时长同步项目")
    db.add(project)
    db.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="第一集")
    db.add(episode)
    db.flush()
    shots = []
    for index, (dialogue, duration) in enumerate(zip(dialogues, durations), 1):
        shot = Shot(
            episode_id=episode.id, shot_index=index, duration=duration,
            dialogue=dialogue, action="推门而入", scene="雨夜长街",
        )
        db.add(shot)
        shots.append(shot)
    db.commit()
    for shot in shots:
        db.refresh(shot)
    return project, episode, shots


def _job_id(created) -> str:
    """从 ``create_job`` 的返回值里取出任务 ID。

    ``create_job`` 的对外契约是任务 ID 字符串（``create_jobs_for_episode``
    依赖它拼 ``created`` 列表）。这里兼容 dict 形态，并对异常类型直接报错，
    避免 ``["id"]`` 作用在 str 上退化成单个字符、把错误引向无关的 SQLAlchemy
    主键报错。
    """
    if isinstance(created, dict):
        return str(created["id"])
    if isinstance(created, str):
        return created
    raise AssertionError(f"create_job 返回类型异常：{type(created)!r}")


def _generate_voice(db, shot_id: str, provider=None) -> tuple[ShotVoice, GenerationJob]:
    """建任务 + 驱动 worker，返回（配音版本, 任务）。"""
    job_id = _job_id(svc.create_job(db, shot_id))
    _run(svc.run_job(job_id, provider or MeasuredVoiceProvider()))
    db.expire_all()
    voice = db.query(ShotVoice).filter(ShotVoice.shot_id == shot_id).one()
    return voice, db.get(GenerationJob, job_id)


# ------------------------------------------------------------------ 探测层

def test_provider_probe_duration_measures_real_audio(tmp_path):
    """provider 探测能力读得出真实时长，探测失败返回 None 且不抛异常。"""
    audio = tmp_path / "voice.wav"
    audio.write_bytes(_wav_bytes(1.5))
    assert ff.probe_duration(audio) == pytest.approx(1.5, abs=0.05)

    info, reason = ff.probe_media(audio)
    assert info is not None and info.has_audio is True
    assert reason is None

    # 缺失文件 / 非媒体文件：返回 None，并把中文原因交回调用方
    missing_info, missing_reason = ff.probe_media(tmp_path / "nope.wav")
    assert missing_info is None and "不存在" in (missing_reason or "")
    garbage_info, garbage_reason = ff.probe_media(__file__)
    assert garbage_info is None and garbage_reason


def test_service_delegates_probe_to_provider(monkeypatch, tmp_path):
    """services 层不得自建 ffprobe 子进程：必须复用 provider 的探测能力。"""
    import inspect

    source = inspect.getsource(svc)
    assert "subprocess" not in source
    assert "shutil.which" not in source

    calls: list[object] = []

    def fake_probe(target):
        calls.append(target)
        return 2.5

    monkeypatch.setattr(ff, "probe_duration", fake_probe)
    audio = tmp_path / "x.mp3"
    audio.write_bytes(b"\x00")
    assert svc.ffprobe_duration(audio) == 2.5
    assert calls == [audio]


# ------------------------------------------------------- 时长写回与阶段文案

def test_run_job_writes_measured_duration(db_session):
    """配音完成后 ffprobe 实测时长被写入 ShotVoice，并在任务文案里如实展示。"""
    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])

    voice, job = _generate_voice(db, shots[0].id)

    assert job.status == "completed"
    assert voice.duration == pytest.approx(VOICE_SECONDS, abs=0.05)
    assert f"{voice.duration:.2f}" in (job.progress_message or "")
    # 进度只来自真实完成状态，不伪造中间百分比
    assert job.progress == 100

    # 音频真的落在临时媒体根目录（不是真实 data/）
    asset = db.get(Asset, voice.asset_id)
    on_disk = paths.data_dir() / asset.file_path
    assert on_disk.is_file()
    assert str(paths.data_dir()) in str(on_disk.resolve())


def test_run_job_keeps_duration_none_when_probe_fails(db_session, monkeypatch):
    """ffprobe 不可用时时长写 None（绝不猜测），任务仍然成功完成。"""
    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])
    monkeypatch.setattr(ff, "probe_duration", lambda path: None)

    voice, job = _generate_voice(db, shots[0].id)

    assert job.status == "completed"
    assert voice.duration is None
    assert "ffprobe" in (job.progress_message or "")


# -------------------------------------------------------------- 时长计算

def test_shot_timing_math_and_tolerance():
    """建议时长 = 实测时长 + 尾部停顿；差值正数代表镜头需要拉长。"""

    class FakeShot:
        id = "shot_x"
        shot_index = 3
        duration = 2

    class FakeVoice:
        id = "voice_x"
        version = 1
        duration = 1.25
        is_selected = True

    timing = svc.shot_timing(FakeShot(), FakeVoice())
    assert timing["voice_duration"] == 1.25
    assert timing["suggested_duration"] == pytest.approx(
        1.25 + svc.VOICE_TAIL_PADDING, abs=1e-3
    )
    # 镜头时长是整数列：对齐判断以「实际会写入的整数」为准
    assert timing["suggested_shot_duration"] == 2
    assert timing["duration_delta"] == 0
    assert timing["needs_sync"] is False

    # 台词明显比剧本长时，差值必须为正（提示拉长镜头）
    class LongVoice(FakeVoice):
        duration = 6.25

    grow = svc.shot_timing(FakeShot(), LongVoice())
    assert grow["suggested_shot_duration"] == 7
    assert grow["duration_delta"] == 5
    assert grow["needs_sync"] is True

    # 没有配音时全部为 None，不做任何估算
    empty = svc.shot_timing(FakeShot(), None)
    assert empty["voice_duration"] is None
    assert empty["suggested_duration"] is None
    assert empty["suggested_shot_duration"] is None
    assert empty["duration_delta"] is None
    assert empty["needs_sync"] is False


def test_suggested_duration_rounds_half_up_never_truncates():
    """建议时长必须向上进位：宁可镜头长 1 秒，也不切断台词。

    Python 内建 ``round`` 是银行家舍入（``round(2.5) == 2``），会把 2.5 秒
    的台词压进 2 秒镜头，直接导致成片丢字。这里逐点锁定正确行为。
    """
    assert svc._suggest_shot_duration(2.5) == 3
    assert svc._suggest_shot_duration(1.5) == 2
    assert svc._suggest_shot_duration(2.49) == 2
    assert svc._suggest_shot_duration(0.2) == 1   # 最少 1 秒，不写 0
    assert svc._suggest_shot_duration(None) is None


def test_preview_row_explains_why_it_did_not_write(db_session):
    """预览未落库时必须给出原因文案，前端逐镜列表不能出现空原因行。"""
    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])
    _generate_voice(db, shots[0].id)
    db.expire_all()

    preview = svc.sync_shot_duration(db, shots[0].id, dry_run=True)
    assert preview["applied"] is False
    reason = preview["skipped_reason"] or ""
    assert "预览未写入" in reason
    assert "4 秒" in reason and f'{preview["new_duration"]} 秒' in reason
    # 文案是解释，不是落库：数据库里仍是作者原值
    assert db.get(Shot, shots[0].id).duration == 4


def test_voice_file_container_follows_provider_audio_format(db_session):
    """落盘扩展名与 MIME 跟随 Provider 的 audio_format，而不是写死 mp3。

    本测试的替身 Provider 产出标准 WAV；若服务层写死 ``.mp3`` /
    ``audio/mpeg``，ffprobe 实测出的时长就会与声明格式不一致。
    """
    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])
    voice, _job = _generate_voice(db, shots[0].id)
    db.expire_all()

    asset = db.get(Asset, voice.asset_id)
    assert asset.file_path.endswith(".wav")
    assert asset.mime_type == "audio/wav"

    path, mime = svc.get_voice_file(db, voice.id)
    assert path.suffix == ".wav"
    assert mime == "audio/wav"
    # 音频仍然只落在临时媒体根目录
    assert str(paths.data_dir()) in str(path.resolve())


def test_audio_container_mapping_is_defensive():
    """容器映射对大小写/带点/未知格式都必须给出确定结果，不抛异常。"""
    assert svc.audio_container("wav") == (".wav", "audio/wav")
    assert svc.audio_container("MP3") == (".mp3", "audio/mpeg")
    assert svc.audio_container(".ogg") == (".ogg", "audio/ogg")
    # 未知或缺失时沿用历史兜底（Edge-TTS 默认 mp3），绝不返回空扩展名
    assert svc.audio_container(None) == (".mp3", "audio/mpeg")
    assert svc.audio_container("weird-codec") == (".mp3", "audio/mpeg")


# --------------------------------------------------------- service 查询字段

def test_shot_and_episode_voices_expose_timing_fields(db_session):
    """两个总览接口都返回 voice_duration / suggested_duration / duration_delta。"""
    db = db_session
    _, episode, shots = _make_episode(
        db, ["林昭：这条街我走过一千次。", "苏晚：你终于肯回来了。"], [2, 8]
    )
    _generate_voice(db, shots[0].id)
    db.expire_all()

    detail = svc.list_shot_voices(db, shots[0].id)
    assert detail["voice_duration"] == pytest.approx(VOICE_SECONDS, abs=0.05)
    assert detail["suggested_duration"] == pytest.approx(
        VOICE_SECONDS + svc.VOICE_TAIL_PADDING, abs=0.05
    )
    # 1.25 + 0.35 = 1.6 秒 → 取整 2 秒，与剧本 2 秒一致，无需同步
    assert detail["suggested_shot_duration"] == 2
    assert detail["duration_delta"] == 0
    assert detail["needs_sync"] is False
    assert detail["timing"]["shot_id"] == shots[0].id
    assert detail["timing"]["voice_is_selected"] is True

    overview = svc.episode_voices(db, episode.id)
    first, second = overview["shots"]
    assert first["voice_duration"] == pytest.approx(VOICE_SECONDS, abs=0.05)
    assert second["voice_duration"] is None
    assert second["suggested_duration"] is None
    assert overview["voiced_count"] == 1
    # 第一镜 1.6 秒建议 vs 2 秒剧本 → 已对齐；第二镜没有配音 → 不计入
    assert overview["needs_sync_count"] == 0
    assert overview["suggested_total_duration"] == pytest.approx(
        VOICE_SECONDS + svc.VOICE_TAIL_PADDING, abs=0.05
    )
    # shot_total_duration 与 suggested_total_duration 同口径：只统计已配音镜头
    assert overview["shot_total_duration"] == 2
    # 整集总时长口径（含无配音镜头）= 2 + 8，单独字段，前端不得混用
    assert overview["episode_total_duration"] == 10
    assert overview["timing_tolerance"] == svc.DURATION_SYNC_TOLERANCE


def test_shot_timing_overview_notice_when_no_voice(db_session):
    """没有配音时必须给出可操作提示，而不是显示 0 秒冒充真实时长。"""
    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])

    timing = svc.shot_timing_overview(db, shots[0].id)
    assert timing["voice_duration"] is None
    assert timing["notice"] and "先生成配音" in timing["notice"]
    assert timing["voice_tail_padding"] == svc.VOICE_TAIL_PADDING


# ------------------------------------------------------------- 同步写回逻辑

def test_sync_shot_duration_preview_then_apply(db_session):
    """默认只预览不落库；``apply`` 后才改写镜头时长，且二次同步幂等。"""
    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])
    _generate_voice(db, shots[0].id)
    db.expire_all()

    expected = max(1, round(VOICE_SECONDS + svc.VOICE_TAIL_PADDING))

    preview = svc.sync_shot_duration(db, shots[0].id, dry_run=True)
    assert preview["dry_run"] is True
    assert preview["applied"] is False
    assert preview["new_duration"] == expected
    assert db.get(Shot, shots[0].id).duration == 4  # 预览绝不落库

    applied = svc.sync_shot_duration(db, shots[0].id, dry_run=False)
    assert applied["applied"] is True
    assert applied["previous_duration"] == 4
    assert db.get(Shot, shots[0].id).duration == expected
    assert applied["timing"]["needs_sync"] is False

    # 幂等：再同步一次不应再产生变更
    again = svc.sync_shot_duration(db, shots[0].id, dry_run=False)
    assert again["applied"] is False
    assert "已一致" in (again["skipped_reason"] or "")
    assert db.get(Shot, shots[0].id).duration == expected


def test_sync_shot_duration_marks_downstream_outdated(db_session):
    """已有图片产物时改写时长必须标记「下游需复核」，而不是静默改剧本。"""
    db = db_session
    project, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])
    voice, _job = _generate_voice(db, shots[0].id)
    db.expire_all()

    asset = Asset(project_id=project.id, asset_type="shot_image",
                  file_path="projects/p/shot.png", mime_type="image/png")
    db.add(asset)
    db.flush()
    db.add(ShotImage(shot_id=shots[0].id, asset_id=asset.id,
                     generation_job_id=voice.generation_job_id,
                     variation_index=1, version=1, is_selected=True))
    db.commit()
    db.expire_all()

    result = svc.sync_shot_duration(db, shots[0].id, dry_run=False)
    assert result["applied"] is True
    assert result["marked_outdated"] is True
    assert db.get(Shot, shots[0].id).production_outdated is True


def test_sync_shot_duration_requires_voice(db_session):
    """没有配音时同步被明确跳过并给出原因，不会把镜头时长改成 0。"""
    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])

    result = svc.sync_shot_duration(db, shots[0].id, dry_run=False)
    assert result["applied"] is False
    assert "实测配音时长" in (result["skipped_reason"] or "")
    assert db.get(Shot, shots[0].id).duration == 4


def test_sync_episode_durations_reports_each_shot(db_session):
    """整集同步逐镜给出结果：有配音的应用、没配音的跳过并说明原因。"""
    db = db_session
    _, episode, shots = _make_episode(
        db, ["林昭：这条街我走过一千次。", "苏晚：你终于肯回来了。", None], [2, 2, 2]
    )
    # 2.45 秒音频 + 0.35 秒尾部停顿 → 取整 3 秒，确实大于剧本 2 秒，
    # 这样「应用 / 跳过」两条分支才都会真实执行到。
    grown = 2.45
    _generate_voice(db, shots[0].id, MeasuredVoiceProvider(grown))
    db.expire_all()

    preview = svc.sync_episode_durations(db, episode.id, dry_run=True)
    assert preview["applied_count"] == 0
    assert preview["dry_run"] is True
    assert len(preview["shots"]) == 3
    assert all(item["skipped_reason"] for item in preview["shots"])

    applied = svc.sync_episode_durations(db, episode.id, dry_run=False)
    assert applied["applied_shot_ids"] == [shots[0].id]
    assert applied["applied_count"] == 1
    assert applied["skipped_count"] == 2
    db.expire_all()
    assert db.get(Shot, shots[0].id).duration == 3
    # 没有配音的镜头保持作者原值，绝不改成 0
    assert db.get(Shot, shots[1].id).duration == 2


# ------------------------------------------------------------- 快照不漂移

def test_pending_job_snapshot_unaffected_by_duration_sync(db_session):
    """排队中的配音任务使用冻结快照：同步镜头时长不会让任务漂移。"""
    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [2])

    job_id = _job_id(
        svc.create_job(db, shots[0].id, voice="zh-CN-YunxiNeural", rate="+10%")
    )
    before = json.loads(db.get(GenerationJob, job_id).reference_override)

    # 排队期间：改镜头时长 + 改台词，然后同步
    shot = db.get(Shot, shots[0].id)
    shot.duration = 9
    db.commit()
    svc.sync_shot_duration(db, shots[0].id, dry_run=False)

    after = json.loads(db.get(GenerationJob, job_id).reference_override)
    assert after == before
    assert after["text"] == "这条街我走过一千次。"
    assert after["voice"] == "zh-CN-YunxiNeural"
    assert after["rate"] == "+10%"


# ------------------------------------------------------------------ HTTP 层

@pytest.fixture()
def timing_client(client, monkeypatch):
    """TestClient + Provider 替身；后台 worker 由测试手动驱动（conftest 已替身）。"""
    from app.services import voice_generation_service as service

    fake = MeasuredVoiceProvider()
    monkeypatch.setattr(service, "get_voice_provider", lambda *a, **k: fake)
    client.voice_provider = fake  # type: ignore[attr-defined]
    return client


def _seed_via_api(client) -> dict:
    from app.database.models import Episode, Project, Shot

    db = client.isolated_db.session()
    try:
        project = Project(name="HTTP 时长同步项目")
        db.add(project)
        db.flush()
        episode = Episode(project_id=project.id, episode_number=1, title="第一集")
        db.add(episode)
        db.flush()
        first = Shot(episode_id=episode.id, shot_index=1, duration=2,
                     dialogue="司仪：下一位，华夏区，林殊。")
        second = Shot(episode_id=episode.id, shot_index=2, duration=6,
                      dialogue="林殊：我愿引经典入体。")
        db.add_all([first, second])
        db.commit()
        return {
            "episode_id": episode.id,
            "shot_id": first.id,
            "other_shot_id": second.id,
        }
    finally:
        db.close()


def test_http_voice_timing_endpoints(timing_client):
    """接口契约：实测时长、建议时长、差值齐全，且默认预览不落库。"""
    ids = _seed_via_api(timing_client)
    prefix = settings.api_prefix

    # 实测配音 2.45 秒 (+0.35 秒尾部停顿 → 建议 3 秒) 确实长于剧本 2 秒。
    # 若沿用默认 1.25 秒（→ 2 秒）则「已一致」，预览与应用都会变成空操作，
    # 「apply 真的写库」这条断言就测不到东西。
    grown = 2.45
    timing_client.voice_provider.seconds = grown

    # 未配音：字段为 null 并带可操作提示（不显示 0 秒）
    empty = timing_client.get(f"{prefix}/shots/{ids['shot_id']}/voice-timing")
    assert empty.status_code == 200, empty.text
    empty_body = empty.json()
    assert empty_body["voice_duration"] is None
    assert empty_body["suggested_duration"] is None
    assert empty_body["needs_sync"] is False
    assert empty_body["notice"]

    # 生成配音 → 手动驱动 worker（真实 ffprobe 实测 WAV 时长）
    created = timing_client.post(
        f"{prefix}/shots/{ids['shot_id']}/generate-voice", json={}
    )
    assert created.status_code == 200, created.text
    _run(svc.run_job(created.json()["id"], timing_client.voice_provider))

    timing = timing_client.get(f"{prefix}/shots/{ids['shot_id']}/voice-timing")
    assert timing.status_code == 200, timing.text
    body = timing.json()
    assert body["voice_duration"] == pytest.approx(grown, abs=0.05)
    assert body["suggested_duration"] == pytest.approx(
        grown + svc.VOICE_TAIL_PADDING, abs=0.05
    )
    # 差值按「真正会写入 Shot.duration 的整数」计算：2.8 秒 → 3 秒，比剧本 2 秒长 1 秒
    assert body["suggested_shot_duration"] == 3
    assert body["duration_delta"] == 1
    assert body["needs_sync"] is True
    assert body["voice_is_selected"] is True

    # 整集总览：逐镜字段 + 汇总
    episode_timing = timing_client.get(
        f"{prefix}/episodes/{ids['episode_id']}/voice-timing"
    )
    assert episode_timing.status_code == 200, episode_timing.text
    ep_body = episode_timing.json()
    assert ep_body["voiced_count"] == 1
    # 第 1 镜建议 3 秒 > 剧本 2 秒 → 有 1 个镜头需要同步；第 2 镜无配音不计入
    assert ep_body["needs_sync_count"] == 1
    assert ep_body["shot_total_duration"] == 2
    assert ep_body["episode_total_duration"] == 8
    assert [item["shot_id"] for item in ep_body["shots"]] == [
        ids["shot_id"], ids["other_shot_id"]
    ]

    # 已有版本接口同样带时长字段（前端无需额外请求）
    listed = timing_client.get(f"{prefix}/shots/{ids['shot_id']}/voices").json()
    assert listed["voice_duration"] == pytest.approx(grown, abs=0.05)
    overview = timing_client.get(
        f"{prefix}/episodes/{ids['episode_id']}/voices"
    ).json()
    assert overview["shots"][0]["suggested_duration"] is not None

    # 默认预览：接口返回将改成多少，但数据库里的镜头时长不变
    preview = timing_client.post(
        f"{prefix}/shots/{ids['shot_id']}/voice-duration/sync"
    )
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()
    assert preview_body["dry_run"] is True
    assert preview_body["applied"] is False
    assert preview_body["new_duration"] == 3
    assert "预览未写入" in (preview_body["skipped_reason"] or "")
    db = timing_client.isolated_db.session()
    try:
        assert db.get(Shot, ids["shot_id"]).duration == 2
    finally:
        db.close()

    # 显式 apply 才落库
    applied = timing_client.post(
        f"{prefix}/shots/{ids['shot_id']}/voice-duration/sync?apply=true"
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["applied"] is True
    db = timing_client.isolated_db.session()
    try:
        assert db.get(Shot, ids["shot_id"]).duration == preview_body["new_duration"]
    finally:
        db.close()


def test_http_episode_sync_and_unknown_shot(timing_client):
    """整集同步接口可用；不存在的分镜返回中文 404。"""
    ids = _seed_via_api(timing_client)
    prefix = settings.api_prefix

    # 用 2.45 秒音频驱动（→ 建议 3 秒），确保第 1 镜真的需要同步
    timing_client.voice_provider.seconds = 2.45
    created = timing_client.post(
        f"{prefix}/shots/{ids['shot_id']}/generate-voice", json={}
    )
    _run(svc.run_job(created.json()["id"], timing_client.voice_provider))

    synced = timing_client.post(
        f"{prefix}/episodes/{ids['episode_id']}/voice-duration/sync?apply=true"
    )
    assert synced.status_code == 200, synced.text
    body = synced.json()
    assert body["applied_shot_ids"] == [ids["shot_id"]]
    assert body["skipped_count"] == 1
    assert body["dry_run"] is False

    missing = timing_client.get(f"{prefix}/shots/shot_missing/voice-timing")
    assert missing.status_code == 404
    assert "分镜不存在" in missing.json()["detail"]

    missing_sync = timing_client.post(
        f"{prefix}/shots/shot_missing/voice-duration/sync"
    )
    assert missing_sync.status_code == 404


# ------------------------------------------- 先配音 → 同步时长 → 再定长生成视频
#
# 覆盖 T2 验收：视频任务必须严格按「定稿配音实测时长 → 回写 Shot.duration →
# 按写回后的时长定长」的顺序建任务；没有实测时长时给出显式中文原因，
# 毫无依据（既无配音、剧本时长也空）时直接 409，绝不用默认值糊过去。
# 视频生成的 worker 在快照缺失/自相矛盾时必须失败，不得回退到别的秒数。

def _select_image(db, shot) -> ShotImage:
    """给镜头挂一张定稿图片，让 ``create_job`` 能通过「先选图」前置校验。"""
    from app.database.models import Episode

    row = db.get(Shot, shot.id)
    project_id = db.get(Episode, row.episode_id).project_id
    asset = Asset(project_id=project_id, asset_type="shot_image",
                  file_path="projects/p/shot.png", mime_type="image/png")
    db.add(asset)
    db.flush()
    # shot_images.generation_job_id 是 NOT NULL：图片必须挂在一个真实任务上
    job = GenerationJob(
        project_id=project_id, episode_id=row.episode_id, shot_id=shot.id,
        target_type="shot", target_id=shot.id, prompt="定稿图片", seed=1,
    )
    db.add(job)
    db.flush()
    image = ShotImage(shot_id=shot.id, asset_id=asset.id,
                      generation_job_id=job.id,
                      variation_index=1, version=1, is_selected=True)
    db.add(image)
    db.commit()
    db.refresh(image)
    return image


def _video_snapshot(job: GenerationJob) -> dict:
    return json.loads(job.reference_override or "{}")


def test_frame_plan_returns_real_quantized_duration():
    """帧数必须是 8n+1，且 actual_duration 如实反映量化后的真实时长。"""
    from app.services import video_generation_service as vs

    plan = vs.frame_plan(3, 8)
    assert plan["frames"] % 8 == 1
    assert plan["frames"] >= 9
    assert plan["fps"] == 8
    assert plan["duration"] == 3.0
    assert plan["actual_duration"] == pytest.approx(plan["frames"] / 8, abs=1e-3)

    # 极短时长不能算出 0 帧
    tiny = vs.frame_plan(0.2, 8)
    assert tiny["frames"] == 9


def test_create_job_syncs_shot_duration_from_final_voice_first(db_session):
    """铁律：实测配音时长先回写 Shot.duration，任务快照再按写回值定长。"""
    from app.services import video_generation_service as vs

    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])
    shot = shots[0]
    _select_image(db, shot)
    # 定稿配音 2.45 秒 → 建议 2.8 秒 → 取整写回 3 秒
    _generate_voice(db, shot.id, MeasuredVoiceProvider(seconds=2.45))
    db.expire_all()
    assert db.get(Shot, shot.id).duration == 4  # 生成视频前尚未同步

    created = vs.create_job(db, shot.id, "推镜", "模糊", None, 512, 288, None, 8, 8)
    db.expire_all()

    synced = db.get(Shot, shot.id).duration
    assert synced == 3, "必须先按定稿配音实测时长回写剧本时长"
    assert created["duration_synced"] is True
    assert created["duration_source"] == vs.DURATION_SOURCE_VOICE
    assert created["duration_source_label"] == "定稿配音实测时长"
    assert created["duration"] == float(synced), "视频时长必须等于同步后的镜头时长"

    job = db.get(GenerationJob, created["id"])
    snapshot = _video_snapshot(job)
    assert snapshot["duration"] == float(synced)
    assert snapshot["duration_source"] == vs.DURATION_SOURCE_VOICE
    assert snapshot["voice_duration"] == pytest.approx(2.45, abs=1e-3)
    # 快照里的 frames / fps / duration 必须自洽，成片时长才解释得通
    assert snapshot["frames"] % 8 == 1
    assert snapshot["actual_duration"] == pytest.approx(
        snapshot["frames"] / snapshot["fps"], abs=1e-3
    )


def test_resolve_video_duration_prefers_voice_and_reports_script_delta(db_session):
    """请求的秒数与配音实测不一致时，以配音为准并给出中文说明。"""
    from app.services import video_generation_service as vs

    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])
    shot = shots[0]
    _generate_voice(db, shot.id, MeasuredVoiceProvider(seconds=2.45))
    db.expire_all()

    voice = vs._final_voice(db, shot.id)
    timing = vs.resolve_video_duration(db, shot, voice, requested=8)
    assert timing["source"] == vs.DURATION_SOURCE_VOICE
    assert timing["duration"] == 3.0
    assert timing["script_duration"] == 4
    assert timing["synced"] is True
    assert "不一致" in (timing["notice"] or "")
    assert "8.00 秒" in (timing["notice"] or "")


def test_create_job_never_falls_back_to_default_duration_without_voice(db_session):
    """缺配音且剧本有长度：显式降级为剧本时长，并如实记录中文原因。"""
    from app.services import video_generation_service as vs

    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])
    shot = shots[0]
    _select_image(db, shot)

    created = vs.create_job(db, shot.id, "推镜", "模糊", None, 512, 288, None, 8, 8)

    assert created["duration_source"] == vs.DURATION_SOURCE_SCRIPT
    assert created["duration"] == 4.0
    assert created["duration_synced"] is False
    reason = created["duration_skipped_reason"] or ""
    assert "还没有定稿配音" in reason
    # 既有契约不能被覆盖：voice_notice 仍是体检提示
    assert "还没有配音" in (created["voice_notice"] or "")
    # 「为什么没按配音定长」必须另有出口，两条信息都不能丢
    assert created["voice_duration_notice"] == reason


def test_create_job_uses_explicit_request_when_voice_missing(db_session):
    """作者显式请求秒数且无配音：来源标 request，并说明没有实测时长。"""
    from app.services import video_generation_service as vs

    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])
    shot = shots[0]
    _select_image(db, shot)

    created = vs.create_job(db, shot.id, "推镜", "模糊", None, 512, 288, 5, 8, 8)
    assert created["duration_source"] == vs.DURATION_SOURCE_REQUEST
    assert created["duration"] == 5.0
    assert "请求的 5.00 秒" in (created["duration_skipped_reason"] or "")


def test_create_job_rejects_shot_without_any_duration_source(db_session):
    """既无配音实测时长、剧本时长也空 → 409，绝不猜默认 3 秒。"""
    from fastapi import HTTPException

    from app.services import video_generation_service as vs

    db = db_session
    _, _, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [0])
    shot = shots[0]
    _select_image(db, shot)

    with pytest.raises(HTTPException) as excinfo:
        vs.create_job(db, shot.id, "推镜", "模糊", None, 512, 288, None, 8, 8)
    assert excinfo.value.status_code == 409
    assert "无法确定视频长度" in excinfo.value.detail
    # 失败时不得留下任何任务
    assert db.query(GenerationJob).filter(
        GenerationJob.target_type == "video"
    ).count() == 0


def test_silent_shot_with_script_duration_is_not_an_error(db_session):
    """无台词镜头（本就无需配音）按剧本时长定长，不应报错。"""
    from app.services import video_generation_service as vs

    db = db_session
    _, _, shots = _make_episode(db, [None], [5])
    shot = shots[0]
    _select_image(db, shot)

    created = vs.create_job(db, shot.id, "推镜", "模糊", None, 512, 288, None, 8, 8)
    assert created["duration_source"] == vs.DURATION_SOURCE_SCRIPT
    assert created["duration"] == 5.0
    assert "没有台词" in (created["duration_skipped_reason"] or "")


def test_episode_videos_reports_duration_sync_state(db_session):
    """整集面板：同步前逐镜标注 needs_duration_sync，同步后归零。"""
    from app.services import video_generation_service as vs

    db = db_session
    _, episode, shots = _make_episode(
        db, ["林昭：这条街我走过一千次。", "林昭：我不信命。"], [4, 4]
    )
    _generate_voice(db, shots[0].id, MeasuredVoiceProvider(seconds=2.45))
    db.expire_all()

    body = vs.episode_videos(db, episode.id)
    by_index = {row["shot_index"]: row for row in body["shots"]}

    pending = by_index[1]
    assert pending["voice_duration"] == pytest.approx(2.45, abs=1e-3)
    assert pending["suggested_shot_duration"] == 3
    assert pending["needs_duration_sync"] is True
    assert pending["duration_source"] == vs.DURATION_SOURCE_VOICE
    assert "同步时长" in (pending["duration_sync_notice"] or "")

    # 第 2 镜没有配音：不得凭空给出建议时长，也不得报「待同步」
    empty = by_index[2]
    assert empty["suggested_shot_duration"] is None
    assert empty["needs_duration_sync"] is False
    assert empty["duration_sync_notice"] is None

    svc.sync_shot_duration(db, shots[0].id, dry_run=False)
    db.expire_all()
    after = {row["shot_index"]: row for row in vs.episode_videos(db, episode.id)["shots"]}
    assert after[1]["needs_duration_sync"] is False
    assert after[1]["duration_sync_notice"] is None


def test_create_jobs_for_episode_summarises_duration_sync(db_session):
    """整集建任务：逐镜说明哪些按配音实测定长、哪些降级及原因。"""
    from app.services import video_generation_service as vs

    db = db_session
    _, episode, shots = _make_episode(
        db, ["林昭：这条街我走过一千次。", "林昭：我不信命。"], [4, 4]
    )
    for shot in shots:
        _select_image(db, shot)
    _generate_voice(db, shots[0].id, MeasuredVoiceProvider(seconds=2.45))
    db.expire_all()

    body = vs.create_jobs_for_episode(
        db, episode.id, motion_prompt="推镜", negative_prompt="模糊",
        seed=None, width=512, height=288, duration=None, fps=8, steps=8,
    )
    assert len(body["created"]) == 2
    assert body["duration_synced_shot_ids"] == [shots[0].id]
    assert body["duration_synced_count"] == 1
    assert body["duration_unsynced_shot_count"] == 1
    assert "还没有定稿配音" in body["duration_unsynced_reasons"][0]

    db.expire_all()
    assert db.get(Shot, shots[0].id).duration == 3
    assert db.get(Shot, shots[1].id).duration == 4  # 无配音 → 原样保留剧本时长


def test_video_run_job_rejects_snapshot_without_duration(db_session):
    """快照缺 duration 时必须失败并给出可操作中文提示，绝不回退默认秒数。"""
    from app.services import video_generation_service as vs

    db = db_session
    _, episode, shots = _make_episode(db, ["林昭：这条街我走过一千次。"], [4])
    shot = shots[0]
    image = _select_image(db, shot)

    job = GenerationJob(
        project_id=episode.project_id, episode_id=episode.id, shot_id=shot.id,
        target_type="video", target_id=shot.id, status="pending", prompt="推镜",
        negative_prompt="模糊", width=512, height=288, steps=8, seed=1,
        reference_override=json.dumps({
            "source_asset_id": image.asset_id, "frames": 25, "fps": 8,
        }),
    )
    db.add(job)
    db.commit()

    class _Provider:  # pragma: no cover - 不应被调用
        async def generate(self, *a, **k):  # noqa: D401
            raise AssertionError("快照校验失败时不得调用 Provider")

    with pytest.raises(RuntimeError) as excinfo:
        _run(vs.run_job(job.id, _Provider()))
    assert "缺少冻结时长" in str(excinfo.value)
