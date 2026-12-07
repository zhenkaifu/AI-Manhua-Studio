"""T15 验收：逐行多角色与旁白配音生成。

覆盖点：
    1. ``build_line_plan`` 逐行解析音色：对白 → 角色默认音色，带 character 的
       旁白（内心独白）→ 该角色音色，纯旁白 → 新增的旁白音色配置；
    2. 无法解析角色时回退全局默认音色，并在该行记 ``fallback_reason``（显式降级）；
    3. 旁白音色配置缺失时退回旁白默认常量并标记来源，绝不返回空串；
    4. 建任务时行计划被冻结进 ``GenerationJob`` 快照，执行期不回读最新角色音色；
    5. 逐行合成经 ffmpeg 拼接（行间固定 0.3s 静音），``ShotVoice.duration``
       等于拼接后实测总时长，``lines_json`` 记录每行明细；
    6. 没有结构化 lines 的旧镜头继续走整段合成路径（``lines_json == "[]"``）；
    7. ``shot_voices.lines_json`` 迁移幂等。

全部离线执行：TTS 用替身（真实 wav 片段），ffmpeg 只用本机已装的二进制做
重采样/拼接/探测；不连 Edge-TTS、不产生任何云端费用。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import wave
from pathlib import Path

import pytest

import _support
from app.core import profiles
from app.core.config import DEFAULT_NARRATOR_VOICE, DEFAULT_TTS_VOICE, settings
from app.providers.base import TTSResult
from app.services import voice_generation_service as svc

FFMPEG = shutil.which("ffmpeg") or shutil.which("ffmpeg", path=settings.ffmpeg_bin)
requires_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="需要本机 ffmpeg/ffprobe 真实拼接与时长探测",
)

#: 每行合成音色的标识（断言「谁用了哪个声音」时一眼可读）。
CHAR_A_VOICE = "zh-CN-YunjianNeural"
CHAR_B_VOICE = "zh-CN-YunxiNeural"


def _tone_wav(path: Path, seconds: float, rate: int = 24000) -> bytes:
    """用 ffmpeg 生成一段真实的正弦波 wav（时长精确可控）。

    真实音频而非假字节：只有真文件才能让 ffprobe 测出时长、让 concat
    解复用器真正拼接——用假字节会让「拼接总时长」的断言变成自欺欺人。
    """
    subprocess.run(
        [
            FFMPEG, "-nostdin", "-hide_banner", "-y",
            "-f", "lavfi",
            "-i", f"sine=frequency=440:sample_rate={rate}",
            "-t", f"{seconds:.3f}",
            "-c:a", "pcm_s16le",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    with wave.open(str(path), "rb") as handle:
        assert handle.getnframes() > 0
    return path.read_bytes()


class LineFakeProvider:
    """逐行 TTS 替身：每行返回一段固定时长的真实 wav，并记录收到的音色。"""

    name = "fake-tts"

    def __init__(self, tmp_path: Path, seconds: float = 0.5) -> None:
        self.tmp_path = tmp_path
        self.seconds = seconds
        self.calls: list[dict] = []
        self._cache: dict[float, bytes] = {}

    async def list_voices(self, locale_prefix: str = "zh-"):
        return []

    async def synthesize(self, text, voice, rate="+0%", pitch="+0Hz",
                         volume="+0%", progress_callback=None,
                         cancel_callback=None):
        self.calls.append({"text": text, "voice": voice})
        if cancel_callback and cancel_callback():
            raise RuntimeError("GENERATION_CANCELLED_BY_USER")
        if self.seconds not in self._cache:
            target = self.tmp_path / f"tone_{len(self._cache)}.wav"
            self._cache[self.seconds] = _tone_wav(target, self.seconds)
        return TTSResult(
            audio=self._cache[self.seconds], voice=voice, audio_format="wav",
            chunk_count=1, boundaries=[{"type": "SentenceBoundary", "text": text}],
        )


# ------------------------------------------------------------- 数据准备

def _shot_with_lines(db, lines, *, dialogue="", characters=None, duration=6):
    """建项目/剧集/角色/镜头，并把结构化音频行写进 ``audio_lines_json``。"""
    from app.database.models import Character, Episode, Project, Shot

    project = Project(name="T15 逐行配音")
    db.add(project)
    db.flush()
    for name, voice in (characters or {}).items():
        db.add(
            Character(project_id=project.id, name=name, default_voice=voice)
        )
    episode = Episode(project_id=project.id, episode_number=1, title="第一集")
    db.add(episode)
    db.flush()
    shot = Shot(
        episode_id=episode.id,
        shot_index=1,
        duration=duration,
        dialogue=dialogue,
        action="推门而入",
        audio_lines_json=json.dumps(lines, ensure_ascii=False),
    )
    db.add(shot)
    db.commit()
    db.refresh(shot)
    return shot


def _run(coro):
    return asyncio.run(coro)


# ------------------------------------------------- 1. 行计划音色解析（纯读）

def test_line_plan_resolves_character_narrator_and_fallbacks(db_session):
    """多角色对白 + 内心独白 + 纯旁白 + 无档案角色，逐行音色与降级原因都要如实。"""
    db = db_session
    shot = _shot_with_lines(
        db,
        [
            {"type": "dialogue", "character": "林昭", "text": "你终于来了。"},
            {"type": "narration", "character": "林昭", "text": "他握紧了刀。"},
            {"type": "narration", "character": None, "text": "雨还在下。"},
            {"type": "dialogue", "character": "路人甲", "text": "站住！"},
        ],
        dialogue="林昭：你终于来了。；路人甲：站住！",
        characters={"林昭": CHAR_A_VOICE, "苏晚": CHAR_B_VOICE},
    )

    plan = svc.build_line_plan(db, shot)

    assert plan is not None and len(plan) == 4
    assert [item["index"] for item in plan] == [1, 2, 3, 4]
    # 对白 → 说话人角色默认音色
    assert plan[0]["type"] == "dialogue"
    assert plan[0]["voice"] == CHAR_A_VOICE
    assert plan[0]["voice_source"] == svc.VOICE_SOURCE_CHARACTER
    assert plan[0]["fallback_reason"] is None
    # 内心独白（narration 带 character）→ 该角色音色
    assert plan[1]["type"] == "narration"
    assert plan[1]["voice"] == CHAR_A_VOICE
    assert plan[1]["voice_source"] == svc.VOICE_SOURCE_CHARACTER
    # 纯旁白（character 为空）→ 旁白音色配置
    assert plan[2]["type"] == "narration"
    assert plan[2]["character"] is None
    assert plan[2]["voice"] == settings.narrator_voice
    assert plan[2]["voice_source"] == svc.VOICE_SOURCE_NARRATOR
    # 说话人无角色档案 → 回退全局默认并记录原因（显式降级，不阻断）
    assert plan[3]["voice"] == DEFAULT_TTS_VOICE
    assert plan[3]["voice_source"] == svc.VOICE_SOURCE_GLOBAL
    assert "路人甲" in plan[3]["fallback_reason"]
    # 计划必须可直接 JSON 序列化（要冻结进 GenerationJob 快照）
    assert json.loads(json.dumps(plan, ensure_ascii=False)) == plan
    # 只读：不产生任何版本
    from app.database.models import ShotVoice

    assert db.query(ShotVoice).count() == 0


def test_line_plan_without_character_dialogue_records_fallback(db_session):
    """对白行没写说话人时无法匹配角色，必须显式记录降级原因。"""
    db = db_session
    shot = _shot_with_lines(
        db, [{"type": "dialogue", "character": None, "text": "谁在那里？"}]
    )
    plan = svc.build_line_plan(db, shot)
    assert plan[0]["voice"] == DEFAULT_TTS_VOICE
    assert plan[0]["fallback_reason"]


def test_character_without_default_voice_falls_back_explicitly(db_session):
    """角色档案存在但没设默认音色：回退全局默认，并写明是「没设置」而非「没档案」。"""
    db = db_session
    shot = _shot_with_lines(
        db,
        [{"type": "dialogue", "character": "苏晚", "text": "走吧。"}],
        characters={"苏晚": None},
    )
    plan = svc.build_line_plan(db, shot)
    assert plan[0]["voice"] == DEFAULT_TTS_VOICE
    assert "还没有设置默认音色" in plan[0]["fallback_reason"]


def test_explicit_voice_wins_over_every_line(db_session):
    """用户显式指定音色时全部行都用它（包含旁白行），且不计为降级。"""
    db = db_session
    shot = _shot_with_lines(
        db,
        [
            {"type": "dialogue", "character": "林昭", "text": "走。"},
            {"type": "narration", "character": None, "text": "风起。"},
        ],
        characters={"林昭": CHAR_A_VOICE},
    )
    plan = svc.build_line_plan(db, shot, voice="zh-CN-XiaoyiNeural")
    assert {item["voice"] for item in plan} == {"zh-CN-XiaoyiNeural"}
    assert {item["voice_source"] for item in plan} == {svc.VOICE_SOURCE_EXPLICIT}
    assert all(item["fallback_reason"] is None for item in plan)


def test_line_plan_is_none_for_legacy_dialogue_shot(db_session):
    """没有结构化 lines 的旧镜头返回 None —— 必须继续走整段合成路径。"""
    from app.database.models import Episode, Project, Shot

    db = db_session
    project = Project(name="旧剧本")
    db.add(project)
    db.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="第一集")
    db.add(episode)
    db.flush()
    shot = Shot(episode_id=episode.id, shot_index=1, duration=4, dialogue="林昭：你来了。")
    db.add(shot)
    db.commit()
    db.refresh(shot)

    assert svc.shot_audio_lines(shot) == []
    assert svc.build_line_plan(db, shot) is None


def test_narrator_voice_config_and_profile_override():
    """旁白音色：配置项默认值 + Profile 覆盖 + 快照冻结三处口径一致。"""
    assert settings.narrator_voice == DEFAULT_NARRATOR_VOICE
    # 默认档不覆盖 → 跟随配置
    local = profiles.freeze_profile_snapshot("local_dev")
    assert local["narrator_voice"] == settings.narrator_voice
    assert local["narrator_voice_source"] == "settings"
    # 云端档显式覆盖 → 快照里是确定音色，来源可追溯
    cloud = profiles.freeze_profile_snapshot("cloud_hq")
    assert cloud["narrator_voice"] and cloud["narrator_voice"] != settings.narrator_voice
    assert cloud["narrator_voice_source"] == "profile"
    # 空配置也绝不返回空串（空音色会让 TTS 悄悄换声）
    assert svc.narrator_voice({"narrator_voice": ""})


# --------------------------------------------- 2. 建任务冻结行计划

def test_create_job_freezes_line_plan_into_snapshot(db_session):
    """建任务时行计划完整冻结；排队期改角色音色不影响已冻结的计划。"""
    from app.database.models import Character, GenerationJob

    db = db_session
    shot = _shot_with_lines(
        db,
        [
            {"type": "dialogue", "character": "林昭", "text": "你终于来了。"},
            {"type": "narration", "character": None, "text": "雨还在下。"},
        ],
        dialogue="林昭：你终于来了。",
        characters={"林昭": CHAR_A_VOICE},
    )

    created = svc.create_job(db, shot.id)
    assert len(created["line_plan"]) == 2

    db.expire_all()
    job = db.get(GenerationJob, created["id"])
    config = json.loads(job.reference_override)
    assert config["lines"] == created["line_plan"]
    assert [item["voice"] for item in config["lines"]] == [
        CHAR_A_VOICE, settings.narrator_voice
    ]
    # 排队期间把角色音色改掉（模拟「执行期回读最新配置」的场景）
    character = db.query(Character).filter(Character.name == "林昭").one()
    character.default_voice = "zh-CN-XiaoyiNeural"
    db.commit()
    db.expire_all()
    job = db.get(GenerationJob, created["id"])
    frozen = json.loads(job.reference_override)["lines"]
    assert frozen[0]["voice"] == CHAR_A_VOICE  # 快照未被动摇
    assert frozen[0]["fallback_reason"] is None


def test_legacy_shot_job_snapshot_has_no_lines(db_session):
    """旧镜头（只有 dialogue）冻结快照时不写 lines 键，执行期必走整段合成。"""
    from app.database.models import Episode, GenerationJob, Project, Shot

    db = db_session
    project = Project(name="旧剧本")
    db.add(project)
    db.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="第一集")
    db.add(episode)
    db.flush()
    shot = Shot(episode_id=episode.id, shot_index=1, duration=4, dialogue="林昭：你来了。")
    db.add(shot)
    db.commit()
    db.refresh(shot)

    created = svc.create_job(db, shot.id)
    assert created["line_plan"] is None
    db.expire_all()
    config = json.loads(db.get(GenerationJob, created["id"]).reference_override)
    assert "lines" not in config
    assert config["text"] == "你来了。"


# ------------------------------------- 3. 逐行合成 + 拼接 + 落库（真实 ffmpeg）

@requires_ffmpeg
def test_run_job_concatenates_lines_with_gaps_and_stores_detail(db_session, tmp_path):
    """多角色对白 + 旁白一次生成完整配音轨：逐行音色正确、总时长=各行+间隙。"""
    from app.database.models import ShotVoice

    db = db_session
    shot = _shot_with_lines(
        db,
        [
            {"type": "dialogue", "character": "林昭", "text": "你终于来了。"},
            {"type": "dialogue", "character": "苏晚", "text": "嗯，等很久了。"},
            {"type": "narration", "character": None, "text": "雨还在下。"},
            {"type": "dialogue", "character": "路人甲", "text": "站住！"},
        ],
        dialogue="林昭：你终于来了。；苏晚：嗯，等很久了。",
        characters={"林昭": CHAR_A_VOICE, "苏晚": CHAR_B_VOICE},
    )

    job_id = svc.create_job(db, shot.id)["id"]
    provider = LineFakeProvider(tmp_path, seconds=0.5)
    _run(svc.run_job(job_id, provider))

    db.expire_all()
    voice = db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).one()
    lines = svc.voice_lines(voice)

    assert voice.version == 1
    # 逐行音色：两个角色各用各的、旁白用 narrator_voice、无档案行回退并记录
    assert [call["voice"] for call in provider.calls] == [
        CHAR_A_VOICE, CHAR_B_VOICE, settings.narrator_voice, DEFAULT_TTS_VOICE,
    ]
    assert [item["text"] for item in lines] == [
        "你终于来了。", "嗯，等很久了。", "雨还在下。", "站住！",
    ]
    assert [item["character"] for item in lines] == ["林昭", "苏晚", None, "路人甲"]
    assert lines[2]["voice"] == settings.narrator_voice
    assert lines[3]["fallback_reason"] and "路人甲" in lines[3]["fallback_reason"]
    assert all(item["duration"] and item["duration"] > 0.4 for item in lines)

    # 拼接总时长 = Σ各行实测 + (n-1) × 0.3s 间隙
    expected = sum(item["duration"] for item in lines) + 3 * svc.VOICE_LINE_GAP_SECONDS
    assert voice.duration == pytest.approx(expected, abs=0.05)
    # 落盘音频本身就是拼接后的整轨
    path, mime = svc.get_voice_file(db, voice.id)
    assert path.exists() and mime == "audio/wav"
    assert svc.ffprobe_duration(path) == pytest.approx(voice.duration, abs=0.05)

    # 镜头时长同步以拼接后总时长为准
    timing = svc.shot_timing(shot, voice)
    assert timing["voice_duration"] == pytest.approx(voice.duration)
    # 取整口径与 _suggest_shot_duration 一致（显式向上进位，不用银行家舍入）
    assert timing["suggested_shot_duration"] == int(
        voice.duration + svc.VOICE_TAIL_PADDING + 0.5
    )


@requires_ffmpeg
def test_run_job_uses_frozen_plan_not_latest_character_voice(db_session, tmp_path):
    """快照冻结后改角色音色，执行期仍用冻结的行计划（不回读最新配置）。"""
    from app.database.models import Character, ShotVoice

    db = db_session
    shot = _shot_with_lines(
        db,
        [{"type": "dialogue", "character": "林昭", "text": "你终于来了。"}],
        dialogue="林昭：你终于来了。",
        characters={"林昭": CHAR_A_VOICE},
    )
    job_id = svc.create_job(db, shot.id)["id"]

    character = db.query(Character).filter(Character.name == "林昭").one()
    character.default_voice = "zh-CN-XiaoyiNeural"
    db.commit()

    provider = LineFakeProvider(tmp_path, seconds=0.4)
    _run(svc.run_job(job_id, provider))
    assert provider.calls[0]["voice"] == CHAR_A_VOICE

    db.expire_all()
    voice = db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).one()
    assert svc.voice_lines(voice)[0]["voice"] == CHAR_A_VOICE


@requires_ffmpeg
def test_legacy_dialogue_shot_keeps_whole_text_path(db_session, tmp_path):
    """旧镜头走原有整段合成：只调用一次 TTS，lines_json 为空数组（零回归）。"""
    from app.database.models import Episode, Project, Shot, ShotVoice

    db = db_session
    project = Project(name="旧剧本")
    db.add(project)
    db.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="第一集")
    db.add(episode)
    db.flush()
    shot = Shot(episode_id=episode.id, shot_index=1, duration=4, dialogue="林昭：你来了。")
    db.add(shot)
    db.commit()
    db.refresh(shot)

    job_id = svc.create_job(db, shot.id)["id"]
    provider = LineFakeProvider(tmp_path, seconds=0.4)
    _run(svc.run_job(job_id, provider))

    assert len(provider.calls) == 1
    assert provider.calls[0]["text"] == "你来了。"
    db.expire_all()
    voice = db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).one()
    assert voice.lines_json == "[]"
    out = svc._voice_out(db, voice)
    assert out["lines"] == [] and out["line_count"] == 0


@requires_ffmpeg
def test_shot_voice_out_and_episode_overview_expose_lines(db_session, tmp_path):
    """接口字段只增不改：/voices 与整集总览都能看到逐行音色与降级原因。"""
    from app.database.models import Episode

    db = db_session
    shot = _shot_with_lines(
        db,
        [
            {"type": "dialogue", "character": "林昭", "text": "你终于来了。"},
            {"type": "dialogue", "character": "路人甲", "text": "站住！"},
        ],
        dialogue="林昭：你终于来了。；路人甲：站住！",
        characters={"林昭": CHAR_A_VOICE},
    )
    job_id = svc.create_job(db, shot.id)["id"]
    _run(svc.run_job(job_id, LineFakeProvider(tmp_path, seconds=0.4)))

    db.expire_all()
    shot_out = svc.list_shot_voices(db, shot.id)
    latest = shot_out["voices"][0]
    assert [item["voice"] for item in latest["lines"]] == [
        CHAR_A_VOICE, DEFAULT_TTS_VOICE
    ]
    assert latest["fallback_count"] == 1
    # 既有字段保持原样
    for key in ("id", "shot_id", "version", "text", "voice", "duration", "is_selected"):
        assert key in latest

    episode = db.get(Episode, shot.episode_id)
    overview = svc.episode_voices(db, episode.id)
    item = overview["shots"][0]
    assert item["voices"][0]["line_count"] == 2
    assert item["voices"][0]["lines"][1]["fallback_reason"]


def test_voice_lines_tolerates_corrupt_json(db_session):
    """脏 lines_json 不得把读接口打成 500，一律按空明细处理。"""
    from app.database.models import ShotVoice

    db = db_session
    shot = _shot_with_lines(db, [{"type": "narration", "text": "风起。"}])
    voice = ShotVoice(
        shot_id=shot.id, asset_id="asset-x", generation_job_id="job-x",
        version=1, text="风起。", voice=DEFAULT_TTS_VOICE, lines_json="{not json",
    )
    assert svc.voice_lines(voice) == []


# ------------------------------------------------------- 4. 迁移幂等

def test_migration_adds_lines_json_idempotently(isolated_db):
    """迁移：新库已有列时返回空；重复执行为幂等；结果包含列名说明。"""
    from app.database import migrations

    first = migrations.migrate_shot_voice_lines()
    second = migrations.migrate_shot_voice_lines()
    assert first["columns_added"] == [] and first["table_created"] is False
    assert second == first
    assert "migrate_shot_voice_lines" in migrations.MIGRATION_SEQUENCE


# =====================================================================
# 5. T15 复核补齐：配置接线、容器契约、拼接参数、行号对齐、取消与迁移
# =====================================================================

def test_review_profile_overrides_only_write_back_real_override(monkeypatch):
    """Profile 未覆盖旁白音色时**不得**把折算值回写 Settings（否则盖掉作者配置）。

    这是本轮复核点名的注释/实现不一致：注释说「覆盖了才写回」，实现却无条件
    回写。测试用非默认的 ``NARRATOR_VOICE`` 复现「作者配置被 Profile 缺省值
    覆盖」的现场，并锁定两种档位的差异行为。
    """
    monkeypatch.setattr(settings, "narrator_voice", "zh-CN-YunyangNeural", raising=False)

    local_overrides = profiles.profile_settings_overrides("local_dev")
    cloud_overrides = profiles.profile_settings_overrides("cloud_hq")

    # local_dev 的 narrator_voice 留空 = 跟随配置 → **不写回**该字段，
    # 于是叠加在当前 Settings 上时作者的环境变量配置存活下来。
    assert "narrator_voice" not in local_overrides
    built_local = settings.model_copy(update=local_overrides)
    assert built_local.narrator_voice == "zh-CN-YunyangNeural"
    # cloud_hq 显式覆盖 → 写回 Profile 指定的音色（覆盖作者的配置，这是有意为之）
    assert cloud_overrides["narrator_voice"] == "zh-CN-YunjianNeural"
    assert settings.model_copy(update=cloud_overrides).narrator_voice == (
        "zh-CN-YunjianNeural"
    )

    # 但**快照**必须永远是折算后的确定值（执行期读快照，不读配置）
    assert profiles.freeze_profile_snapshot("local_dev")["narrator_voice"] == (
        "zh-CN-YunyangNeural"
    )
    assert profiles.freeze_profile_snapshot("local_dev")["narrator_voice_source"] == "settings"


def test_review_frozen_plan_carries_narrator_voice_for_offline_execution(db_session, monkeypatch):
    """快照里必须冻住旁白音色本身：执行期不回读配置，改配置也不影响已排队任务。"""
    monkeypatch.setattr(settings, "narrator_voice", "zh-CN-XiaoyiNeural", raising=False)
    db = db_session
    shot = _shot_with_lines(
        db,
        [
            {"type": "dialogue", "character": "林昭", "text": "你终于来了。"},
            {"type": "narration", "character": None, "text": "雨还在下。"},
            {"type": "narration", "character": "林昭", "text": "（为什么是他。）"},
        ],
        dialogue="林昭：你终于来了。",
        characters={"林昭": CHAR_A_VOICE},
    )
    plan = svc.build_line_plan(db, shot)
    # 纯旁白 → 旁白音色；带 character 的旁白（内心独白）→ 该角色音色
    assert [item["voice"] for item in plan] == [
        CHAR_A_VOICE, "zh-CN-XiaoyiNeural", CHAR_A_VOICE,
    ]
    assert [item["voice_source"] for item in plan] == [
        "character", "narrator", "character",
    ]
    assert all(item["fallback_reason"] is None for item in plan)


def test_review_line_runtime_container_is_known():
    """逐行拼接产物的容器常量的扩展名/MIME 与 ``audio_container`` 口径一致。"""
    from app.services.voice_generation_service import AUDIO_FORMATS

    suffix, mime = svc.audio_container(svc.LINE_RUNTIME_CONTAINER)
    assert suffix == f".{svc.LINE_RUNTIME_CONTAINER}"
    assert mime and mime.startswith("audio/")
    assert svc.LINE_RUNTIME_CONTAINER in AUDIO_FORMATS
    # 逐行路径的默认输出后缀由同一个常量派生，改常量会同步改变后缀
    assert svc.svc_concat_suffix() == suffix


def test_review_silence_and_line_audio_share_exact_params(tmp_path, monkeypatch):
    """行间静音与逐行音频的参数必须完全一致，否则 concat ``-c copy`` 会错乱。"""
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append([str(part) for part in args])
        return ""

    monkeypatch.setattr(svc.ffmpeg_provider, "run", fake_run)
    svc._silence_path(tmp_path)
    svc._normalize_line_audio(tmp_path / "in.mp3", tmp_path / "out.wav")

    silence_args, line_args = calls
    # 两者都必须是 48kHz / 单声道 / pcm_s16le
    assert "-ar" in silence_args and "-ar" in line_args
    assert silence_args[silence_args.index("-ar") + 1] == str(svc.LINE_SILENCE_SAMPLE_RATE)
    assert line_args[line_args.index("-ar") + 1] == str(svc.LINE_SILENCE_SAMPLE_RATE)
    assert silence_args[silence_args.index("-ac") + 1] == "1"
    assert line_args[line_args.index("-ac") + 1] == "1"
    assert silence_args[silence_args.index("-c:a") + 1] == "pcm_s16le"
    assert line_args[line_args.index("-c:a") + 1] == "pcm_s16le"
    # 静音时长必须是冻结的 0.3s
    assert silence_args[silence_args.index("-t") + 1] == f"{svc.VOICE_LINE_GAP_SECONDS:.3f}"
    assert svc.VOICE_LINE_GAP_SECONDS == 0.3


def test_review_concat_uses_provider_concat_list(tmp_path, monkeypatch):
    """拼接必须复用 ``ffmpeg_provider.concat_list_content`` + ``run``（不自建清单格式）。"""
    seen: dict = {}

    def fake_run(args, **kwargs):
        seen["args"] = [str(part) for part in args]
        (tmp_path / "merged.wav").write_bytes(b"RIFF")
        return ""

    monkeypatch.setattr(svc.ffmpeg_provider, "run", fake_run)
    pieces = [tmp_path / "a.wav", tmp_path / "b.wav"]
    out = svc._concat_lines(pieces, tmp_path)

    assert out.name == "merged.wav"
    # 清单文本必须**逐字**由 Provider 的纯函数生成（不自建一套清单格式）
    list_path = tmp_path / "concat.txt"
    assert list_path.read_text(encoding="utf-8") == (
        svc.ffmpeg_provider.concat_list_content(pieces)
    )
    assert "a.wav" in list_path.read_text(encoding="utf-8")
    assert "b.wav" in list_path.read_text(encoding="utf-8")
    # ffmpeg 参数确实是 concat 解复用器 + 无损拷贝 + 这份清单
    assert seen["args"][:3] == ["-f", "concat", "-safe"]
    assert seen["args"][3] == "0"
    assert seen["args"][4] == "-i"
    assert seen["args"][5] == str(list_path)
    assert tuple(seen["args"][6:8]) == tuple(svc.LINE_CONCAT_ARGS)


@requires_ffmpeg
def test_review_line_index_follows_frozen_plan(db_session, tmp_path):
    """落库行号取快照里冻结的 index，而不是 enumerate 顺序号（避免与用户看到的行错位）。"""
    from app.database.models import ShotVoice

    db = db_session
    shot = _shot_with_lines(
        db,
        [
            {"type": "dialogue", "character": "林昭", "text": "你终于来了。"},
            {"type": "narration", "character": None, "text": "雨还在下。"},
        ],
        dialogue="林昭：你终于来了。",
        characters={"林昭": CHAR_A_VOICE},
    )
    created = svc.create_job(db, shot.id)
    from app.database.models import GenerationJob

    job = db.get(GenerationJob, created["id"])
    config = json.loads(job.reference_override)
    # 模拟快照里 index 被重排（例如手工整理过行计划）
    config["lines"][1]["index"] = 7
    job.reference_override = json.dumps(config, ensure_ascii=False)
    db.commit()

    _run(svc.run_job(job.id, LineFakeProvider(tmp_path, seconds=0.3)))
    db.expire_all()
    voice = db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).one()
    assert [item["index"] for item in svc.voice_lines(voice)] == [1, 7]


@requires_ffmpeg
def test_review_cancel_during_lines_yields_cancelled(db_session, tmp_path):
    """逐行阶段取消：任务落成 cancelled 且不生成配音版本（沿用 GenerationCancelled）。"""
    from app.database.models import GenerationJob, ShotVoice

    db = db_session
    shot = _shot_with_lines(
        db,
        [
            {"type": "dialogue", "character": "林昭", "text": "第一句。"},
            {"type": "dialogue", "character": "林昭", "text": "第二句。"},
        ],
        dialogue="林昭：第一句。",
        characters={"林昭": CHAR_A_VOICE},
    )
    job_id = svc.create_job(db, shot.id)["id"]

    provider = LineFakeProvider(tmp_path, seconds=0.3)
    original = provider.synthesize
    state = {"calls": 0}

    async def cancel_after_first(*args, **kwargs):
        state["calls"] += 1
        result = await original(*args, **kwargs)
        if state["calls"] == 1:
            job = db.get(GenerationJob, job_id)
            job.status = "cancelled"
            db.commit()
            db.expire_all()
        return result

    provider.synthesize = cancel_after_first
    _run(svc.run_job(job_id, provider))

    db.expire_all()
    job = db.get(GenerationJob, job_id)
    assert job.status == "cancelled"
    assert state["calls"] == 1  # 第二行之前就停下了，没有继续花钱合成
    assert db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).count() == 0


def test_review_migration_actually_adds_column(isolated_db):
    """在**真实缺列**的表上跑迁移：必须加列、回填 ``'[]'``、重跑幂等。"""
    from sqlalchemy import text as sql_text

    from app.database import migrations

    with migrations.engine.begin() as conn:
        conn.execute(sql_text("DROP TABLE IF EXISTS shot_voices"))
        conn.execute(sql_text(
            "CREATE TABLE shot_voices ("
            " id VARCHAR(64) PRIMARY KEY, shot_id VARCHAR(64),"
            " asset_id VARCHAR(64), generation_job_id VARCHAR(64),"
            " version INTEGER, text TEXT, voice VARCHAR(100),"
            " provider VARCHAR(30), rate VARCHAR(20), pitch VARCHAR(20),"
            " volume VARCHAR(20), duration FLOAT, is_selected BOOLEAN,"
            " created_at DATETIME)"
        ))
        conn.execute(sql_text(
            "INSERT INTO shot_voices (id, shot_id, version, text)"
            " VALUES ('v-old', 's-1', 1, '旧整段配音')"
        ))

    first = migrations.migrate_shot_voice_lines()
    assert "shot_voices.lines_json" in first["columns_added"]
    assert first["table_created"] is False and first["already_exists"] is False
    assert first["null_rows"] == 0

    with migrations.engine.connect() as conn:
        columns = {r[1] for r in conn.execute(sql_text("PRAGMA table_info(shot_voices)"))}
        assert "lines_json" in columns
        # 历史版本走的是整段合成：空数组就是事实，绝不猜测性回填
        assert conn.execute(sql_text(
            "SELECT lines_json FROM shot_voices WHERE id = 'v-old'"
        )).scalar() == "[]"

    second = migrations.migrate_shot_voice_lines()
    assert second["columns_added"] == [] and second["already_exists"] is True
    with migrations.engine.connect() as conn:
        assert len([r for r in conn.execute(sql_text("PRAGMA table_info(shot_voices)"))]) == len(columns)
