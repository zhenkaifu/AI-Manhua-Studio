"""T2 验收：角色默认音色（Edge-TTS）与「先配音后生视频」校验。

覆盖点：
    1. **安全迁移**：旧库（无 ``default_voice`` 列）升级只加列，
       既有角色数据（``voice_style``、``appearance`` 等）一字不改；重复执行幂等；
    2. **角色 CRUD**：创建/更新/读取都能读写 ``default_voice``，空值归一为
       ``None``（= 跟随全局默认），非法格式返回可操作中文 400；
    3. **音色回退**：分镜配音省略 ``voice`` 时，按「台词说话人角色的
       ``default_voice`` → backend/.env 全局默认」回退；显式指定优先；
       说话人无法唯一确定时不猜测（回退全局默认并给出中文原因）；
    4. **快照冻结**：回退得到的音色被冻结进 ``GenerationJob.reference_override``，
       排队期间修改角色档案/台词都不会让任务漂移；
    5. **先配音后生视频**：缺定稿配音**不阻断**视频任务，但返回可操作中文提示，
       且状态被冻结进视频任务快照；已有定稿配音时状态为 ``ready``。

全部依托 conftest 的 ``db_session`` / ``client`` fixture：临时 SQLite + 临时媒体
根目录，不连真实 ``data/database/manhua.db``、不访问网络、不拉起 ComfyUI。
"""

from __future__ import annotations

import asyncio
import io
import json
import wave

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.core.config import settings
from app.database import migrations
from app.database.models import (
    Character,
    Episode,
    GenerationJob,
    Project,
    Shot,
    ShotEntityLink,
    ShotImage,
    ShotVoice,
    Asset,
)
from app.providers.base import TTSResult
from app.services import character_service, video_generation_service
from app.services import voice_generation_service as svc
from app.schemas.character import CharacterCreate, CharacterUpdate

#: 配音音频固定 1.25 秒的 WAV：ffprobe 能读出**真实**时长，
#: 因此可以断言「定稿配音已就绪（ready）」而不是靠猜。
VOICE_SECONDS = 1.25


def _wav_bytes(seconds: float = VOICE_SECONDS, freq: int = 440) -> bytes:
    """生成一段 ffprobe 能读出真实时长的 WAV 字节（纯标准库，不联网）。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(44100)
        handle.writeframes(b"\x00\x00" * int(44100 * seconds))
    return buffer.getvalue()


FAKE_WAV = _wav_bytes()

CHARACTER_VOICE = "zh-CN-YunjianNeural"
OTHER_VOICE = "zh-CN-XiaoxiaoNeural"


# --------------------------------------------------------------------- 替身

class FakeVoiceProvider:
    """配音 Provider 替身：记录收到的音色，返回可控音频字节。"""

    name = "fake-tts"

    def __init__(self, fail: Exception | None = None) -> None:
        self.calls: list[dict] = []
        self.fail = fail

    async def list_voices(self, locale_prefix: str = "zh-"):
        return [
            {"name": CHARACTER_VOICE, "locale": "zh-CN", "gender": "Male",
             "display_name": "云健 · 男声"},
            {"name": OTHER_VOICE, "locale": "zh-CN", "gender": "Female",
             "display_name": "晓晓 · 女声"},
        ]

    async def synthesize(self, text, voice, rate="+0%", pitch="+0Hz",
                         volume="+0%", progress_callback=None,
                         cancel_callback=None):
        self.calls.append({"text": text, "voice": voice})
        if progress_callback:
            await progress_callback("已合成 1 段字幕边界")
        if self.fail:
            raise self.fail
        # 返回可被 ffprobe 实测时长的 WAV，使「定稿配音」状态可被真实判定
        return TTSResult(audio=FAKE_WAV, voice=voice, audio_format="wav",
                         chunk_count=1, boundaries=[])


def _run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------ 数据准备辅助

def _make_project(db, name: str = "角色音色项目") -> Project:
    project = Project(name=name)
    db.add(project)
    db.flush()
    return project


def _make_episode(db, project: Project, title: str = "第一集") -> Episode:
    episode = Episode(project_id=project.id, episode_number=1, title=title)
    db.add(episode)
    db.flush()
    return episode


def _make_shot(db, episode: Episode, dialogue: str | None,
               shot_index: int = 1, duration: int = 4) -> Shot:
    shot = Shot(episode_id=episode.id, shot_index=shot_index, duration=duration,
                dialogue=dialogue, action="推门而入", scene="雨夜长街")
    db.add(shot)
    db.flush()
    return shot


def _make_character(db, project: Project, name: str,
                    default_voice: str | None = None,
                    aliases: list[str] | None = None) -> Character:
    character = Character(
        project_id=project.id, name=name,
        aliases=json.dumps(aliases or [], ensure_ascii=False),
        default_voice=default_voice, status="draft",
    )
    db.add(character)
    db.flush()
    return character


def _link(db, shot: Shot, character: Character) -> None:
    db.add(ShotEntityLink(
        shot_id=shot.id, entity_type="character", entity_id=character.id,
        mention_text=character.name, match_method="exact", confidence=1.0,
        status="linked",
    ))
    db.flush()


def _snapshot_of(db, job_id: str) -> dict:
    return json.loads(db.get(GenerationJob, job_id).reference_override)


# =====================================================================
# 1. 迁移安全：老库升级不破坏已有数据
# =====================================================================

def test_migration_adds_column_without_touching_existing_rows(isolated_db):
    """旧库（无 default_voice 列）升级：只加列，既有角色数据原样保留。

    这是验收标准里「含安全的数据库迁移，不破坏已有数据」的直接证明：
    先手工造一个「旧版 characters 表」，写入作者已填的角色，再跑迁移。
    """
    engine = isolated_db.engine
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS characters"))
        # 故意模拟旧版表结构：没有 default_voice
        conn.execute(text(
            "CREATE TABLE characters ("
            "id VARCHAR(64) NOT NULL PRIMARY KEY, "
            "project_id VARCHAR(64) NOT NULL, "
            "name VARCHAR(255) NOT NULL, "
            "aliases TEXT NOT NULL DEFAULT '[]', "
            "voice_style VARCHAR(255), "
            "appearance TEXT, "
            "status VARCHAR(20) NOT NULL DEFAULT 'draft', "
            "created_at DATETIME NOT NULL, "
            "updated_at DATETIME NOT NULL)"
        ))
        conn.execute(text(
            "INSERT INTO characters (id, project_id, name, aliases, voice_style, "
            "appearance, status, created_at, updated_at) "
            "VALUES ('char_old', 'proj_old', '林昭', '[\"林公子\"]', "
            "'低沉沙哑的青年音', '黑色长发，剑眉', 'approved', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))

    result = migrations.migrate_character_default_voice()
    assert result["columns_added"] == ["characters.default_voice"]
    assert result["table_created"] is False

    with engine.connect() as conn:
        columns = {r[1] for r in conn.execute(text("PRAGMA table_info(characters)"))}
        assert "default_voice" in columns
        row = conn.execute(text(
            "SELECT name, aliases, voice_style, appearance, status, default_voice "
            "FROM characters WHERE id = 'char_old'"
        )).one()
    # 既有数据一字未改，新列为 NULL（表示跟随全局默认，不猜测音色）
    assert row[0] == "林昭"
    assert json.loads(row[1]) == ["林公子"]
    assert row[2] == "低沉沙哑的青年音"
    assert row[3] == "黑色长发，剑眉"
    assert row[4] == "approved"
    assert row[5] is None


def test_migration_is_idempotent(isolated_db):
    """重复执行只返回空 columns_added，不会重复加列或重建表。"""
    first = migrations.migrate_character_default_voice()
    second = migrations.migrate_character_default_voice()
    assert second == {"columns_added": [], "table_created": False}
    # 整个迁移链重复跑也保持幂等
    chain = isolated_db.migrate()
    assert set(chain) >= {"migrate_character_default_voice"}
    assert first["table_created"] in (True, False)


def test_migration_part_of_production_lifespan():
    """迁移必须被真实 lifespan 调用，而不是「写了但没接线」。"""
    import inspect

    import main

    source = inspect.getsource(main.lifespan)
    assert "migrate_character_default_voice" in source


# =====================================================================
# 2. 角色 CRUD：读写默认音色
# =====================================================================

def test_character_crud_roundtrip_default_voice(db_session):
    db = db_session
    project = _make_project(db)
    db.commit()

    created = character_service.create_character(
        db, project.id,
        CharacterCreate(name="林昭", default_voice=f" {CHARACTER_VOICE} "),
    )
    assert created["default_voice"] == CHARACTER_VOICE

    # 读取（列表 + 单条）
    listed = character_service.list_characters(db, project.id)
    assert [c["default_voice"] for c in listed] == [CHARACTER_VOICE]
    assert character_service.get_character_out(db, created["id"])["default_voice"] == \
        CHARACTER_VOICE
    assert character_service.default_voice_of(db, created["id"]) == CHARACTER_VOICE

    # 更新
    updated = character_service.update_character(
        db, created["id"], CharacterUpdate(default_voice=OTHER_VOICE)
    )
    assert updated["default_voice"] == OTHER_VOICE
    assert db.get(Character, created["id"]).default_voice == OTHER_VOICE

    # 清空 => None（跟随全局默认），而不是空字符串
    cleared = character_service.update_character(
        db, created["id"], CharacterUpdate(default_voice="")
    )
    assert cleared["default_voice"] is None
    assert character_service.default_voice_of(db, created["id"]) is None

    # 未设置/角色不存在时不猜测
    assert character_service.default_voice_of(db, None) is None
    assert character_service.default_voice_of(db, "char_missing") is None


def test_character_default_voice_rejects_bad_format(db_session):
    """非法音色名返回可操作中文 400，且不落库任何半成品角色。"""
    db = db_session
    project = _make_project(db)
    db.commit()

    with pytest.raises(HTTPException) as exc:
        character_service.create_character(
            db, project.id, CharacterCreate(name="林昭", default_voice="男声一号")
        )
    assert exc.value.status_code == 400
    assert "音色名格式无效" in exc.value.detail
    assert db.query(Character).filter(Character.project_id == project.id).count() == 0

    ok = character_service.create_character(
        db, project.id, CharacterCreate(name="林昭")
    )
    # 带空格的音色名不是合法 ShortName（空格也找不到任何真实音色）
    with pytest.raises(HTTPException) as update_exc:
        character_service.update_character(
            db, ok["id"], CharacterUpdate(default_voice="zh-CN-Yunxi Neural")
        )
    assert update_exc.value.status_code == 400
    # 更新失败不破坏原值
    assert db.get(Character, ok["id"]).default_voice is None


def test_http_character_endpoints_read_write_default_voice(client):
    """HTTP 层：POST/PUT/GET 都能读写 default_voice（验收要求 CRUD 支持）。"""
    prefix = settings.api_prefix
    project = client.post(f"{prefix}/projects", json={"name": "角色音色 HTTP"}).json()

    created = client.post(
        f"{prefix}/projects/{project['id']}/characters",
        json={"name": "林昭", "default_voice": CHARACTER_VOICE},
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["default_voice"] == CHARACTER_VOICE
    assert body["voice_style"] is None  # 原有字段不受影响

    listed = client.get(f"{prefix}/projects/{project['id']}/characters")
    assert listed.status_code == 200
    assert listed.json()[0]["default_voice"] == CHARACTER_VOICE

    fetched = client.get(f"{prefix}/characters/{body['id']}")
    assert fetched.json()["default_voice"] == CHARACTER_VOICE

    updated = client.put(
        f"{prefix}/characters/{body['id']}", json={"default_voice": OTHER_VOICE}
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["default_voice"] == OTHER_VOICE

    # 非法格式：可操作中文错误，不是 pydantic 英文报错
    bad = client.put(
        f"{prefix}/characters/{body['id']}", json={"default_voice": "随便写的声音"}
    )
    assert bad.status_code == 400, bad.text
    assert "音色名格式无效" in bad.json()["detail"]

    # 清空后读取为 null
    cleared = client.put(f"{prefix}/characters/{body['id']}", json={"default_voice": ""})
    assert cleared.status_code == 200
    assert cleared.json()["default_voice"] is None


# =====================================================================
# 3. 音色回退：显式 → 角色默认 → 全局默认
# =====================================================================

def test_fallback_uses_character_default_voice(db_session):
    """省略 voice → 用台词说话人角色的 default_voice。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot = _make_shot(db, episode, dialogue="林昭：这条街我走过一千次。")
    _make_character(db, project, "林昭", default_voice=CHARACTER_VOICE)
    db.commit()

    resolution = svc.resolve_shot_voice(db, shot)
    assert resolution["voice"] == CHARACTER_VOICE
    assert resolution["source"] == svc.VOICE_SOURCE_CHARACTER
    assert resolution["character_name"] == "林昭"
    assert CHARACTER_VOICE in (resolution["notice"] or "")


def test_fallback_matches_character_alias(db_session):
    """台词用别名（林公子）说话也能匹配到角色默认音色。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot = _make_shot(db, episode, dialogue="林公子：谁敢拦我？")
    _make_character(db, project, "林昭", default_voice=CHARACTER_VOICE,
                    aliases=["林公子", "昭哥"])
    db.commit()

    assert svc.resolve_shot_voice(db, shot)["voice"] == CHARACTER_VOICE


def test_fallback_uses_linked_character_when_dialogue_has_no_speaker(db_session):
    """台词无说话人前缀时，分镜只关联一个角色 → 用该角色的默认音色。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot = _make_shot(db, episode, dialogue="这条街我走过一千次。")
    character = _make_character(db, project, "林昭", default_voice=CHARACTER_VOICE)
    _link(db, shot, character)
    db.commit()

    resolution = svc.resolve_shot_voice(db, shot)
    assert resolution["voice"] == CHARACTER_VOICE
    assert resolution["source"] == svc.VOICE_SOURCE_CHARACTER


def test_fallback_does_not_guess_between_multiple_characters(db_session):
    """多个关联角色且无说话人 → 不猜，回退全局默认并明确说明原因。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot = _make_shot(db, episode, dialogue="这条街我走过一千次。")
    _link(db, shot, _make_character(db, project, "林昭", default_voice=CHARACTER_VOICE))
    _link(db, shot, _make_character(db, project, "苏晚", default_voice=OTHER_VOICE))
    db.commit()

    resolution = svc.resolve_shot_voice(db, shot)
    assert resolution["voice"] == settings.tts_default_voice
    assert resolution["source"] == svc.VOICE_SOURCE_GLOBAL
    assert "多个角色" in (resolution["notice"] or "")


def test_explicit_voice_wins_over_character_default(db_session):
    """显式传入 voice 时绝不覆盖用户选择（角色默认音色只是回退来源）。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot = _make_shot(db, episode, dialogue="林昭：这条街我走过一千次。")
    _make_character(db, project, "林昭", default_voice=CHARACTER_VOICE)
    db.commit()

    resolution = svc.resolve_shot_voice(db, shot, voice=OTHER_VOICE)
    assert resolution["voice"] == OTHER_VOICE
    assert resolution["source"] == svc.VOICE_SOURCE_EXPLICIT
    # 仍如实报告角色身份的默认音色，便于界面展示「本可用 A，但你选了 B」
    assert resolution["character_default_voice"] == CHARACTER_VOICE


def test_fallback_without_character_uses_global_default(db_session):
    """完全没有角色档案 → 全局默认音色，且不带多余的错误提示。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot = _make_shot(db, episode, dialogue="旁白：雨夜。")
    db.commit()

    resolution = svc.resolve_shot_voice(db, shot)
    assert resolution["voice"] == settings.tts_default_voice
    assert resolution["source"] == svc.VOICE_SOURCE_GLOBAL
    assert "旁白" in (resolution["notice"] or "")


def test_character_without_default_voice_falls_back_with_actionable_notice(db_session):
    """角色存在但没设默认音色 → 全局默认 + 提示「可为 TA 指定专属音色」。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot = _make_shot(db, episode, dialogue="林昭：这条街我走过一千次。")
    _make_character(db, project, "林昭", default_voice=None)
    db.commit()

    resolution = svc.resolve_shot_voice(db, shot)
    assert resolution["voice"] == settings.tts_default_voice
    assert resolution["source"] == svc.VOICE_SOURCE_GLOBAL
    notice = resolution["notice"] or ""
    assert "还没有设置默认音色" in notice
    assert "角色档案" in notice


# =====================================================================
# 4. 回退结果的快照冻结（含排队期漂移）
# =====================================================================

def test_create_job_freezes_character_default_voice_snapshot(db_session):
    """未显式指定 voice 时，回退到的角色音色被冻结进任务快照。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot = _make_shot(db, episode, dialogue="林昭：这条街我走过一千次。")
    character = _make_character(db, project, "林昭", default_voice=CHARACTER_VOICE)
    db.commit()

    created = svc.create_job(db, shot.id)
    job = db.get(GenerationJob, created["id"])
    snapshot = json.loads(job.reference_override)

    # 快照仍然是固定的 6 键结构（既有契约不变），但音色来自角色默认
    assert set(snapshot) == {"text", "voice", "rate", "pitch", "volume", "provider"}
    assert snapshot["voice"] == CHARACTER_VOICE
    assert snapshot["text"] == "这条街我走过一千次。"
    assert job.generation_model == CHARACTER_VOICE
    # 接口返回额外告知来源，便于前端展示「声音由角色档案决定」
    assert created["voice"] == CHARACTER_VOICE
    assert created["voice_source"] == svc.VOICE_SOURCE_CHARACTER
    assert created["voice_character_name"] == "林昭"

    # ---- 排队期间的两次漂移尝试都不影响已提交任务 ----
    character.default_voice = OTHER_VOICE      # 作者改了角色档案
    shot.dialogue = "完全不同的新台词"          # 作者改了台词
    db.commit()

    after = _snapshot_of(db, job.id)
    assert after == snapshot
    assert after["voice"] == CHARACTER_VOICE


def test_worker_uses_frozen_character_voice(db_session):
    """worker 真正送进 TTS 的是快照里的角色音色（不是运行时的当前档案）。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot = _make_shot(db, episode, dialogue="林昭：这条街我走过一千次。")
    character = _make_character(db, project, "林昭", default_voice=CHARACTER_VOICE)
    db.flush()

    job_id = svc.create_job(db, shot.id)["id"]
    # 排队期间角色改音色
    character.default_voice = OTHER_VOICE
    db.commit()

    provider = FakeVoiceProvider()
    _run(svc.run_job(job_id, provider))

    db.expire_all()
    assert provider.calls[-1]["voice"] == CHARACTER_VOICE
    voice = db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).one()
    assert voice.voice == CHARACTER_VOICE
    # 真实 WAV 可被 ffprobe 实测：时长必须被写回（不是 None、也不是猜测值）
    assert voice.duration == pytest.approx(VOICE_SECONDS, abs=0.1)


def test_preview_uses_same_fallback_chain(db_session):
    """试听与正式配音用同一回退链，避免「听完再生成却换了声音」。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot = _make_shot(db, episode, dialogue="林昭：这条街我走过一千次。")
    _make_character(db, project, "林昭", default_voice=CHARACTER_VOICE)
    db.commit()

    provider = FakeVoiceProvider()
    audio, used = _run(svc.preview(db, shot_id=shot.id, provider=provider))
    assert audio == FAKE_WAV
    assert used == CHARACTER_VOICE
    assert provider.calls[-1]["voice"] == CHARACTER_VOICE


def test_list_shot_voices_exposes_recommended_voice(db_session):
    """查询接口返回推荐音色与来源，前端下拉可默认选中角色音色。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot = _make_shot(db, episode, dialogue="林昭：这条街我走过一千次。")
    _make_character(db, project, "林昭", default_voice=CHARACTER_VOICE)
    db.commit()

    detail = svc.list_shot_voices(db, shot.id)
    assert detail["recommended_voice"] == CHARACTER_VOICE
    assert detail["recommended_voice_source"] == svc.VOICE_SOURCE_CHARACTER
    assert detail["character_name"] == "林昭"
    assert detail["global_default_voice" if "global_default_voice" in detail
           else "default_voice"] == settings.tts_default_voice

    overview = svc.episode_voices(db, episode.id)
    assert overview["shots"][0]["recommended_voice"] == CHARACTER_VOICE


def test_http_voice_resolution_endpoint(client):
    """HTTP：/shots/{id}/voice-resolution 只读返回解析结果，不创建任务。"""
    prefix = settings.api_prefix
    project = client.post(f"{prefix}/projects", json={"name": "解析音色"}).json()
    episode = client.post(
        f"{prefix}/projects/{project['id']}/episodes/import",
        json={
            "episode": 1, "title": "第一集",
            "shots": [
                {"id": 1, "duration": 4, "dialogue": "林昭：这条街我走过一千次。"}
            ],
        },
    ).json()
    shot = episode["shots"][0]
    character = client.post(
        f"{prefix}/projects/{project['id']}/characters",
        json={"name": "林昭", "default_voice": CHARACTER_VOICE},
    ).json()
    assert character["default_voice"] == CHARACTER_VOICE

    resolved = client.get(f"{prefix}/shots/{shot['id']}/voice-resolution")
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()
    assert body["voice"] == CHARACTER_VOICE
    assert body["source"] == svc.VOICE_SOURCE_CHARACTER
    assert body["character_name"] == "林昭"

    db = client.isolated_db.session()
    try:
        # 纯读接口：不得产生任何配音任务
        assert db.query(GenerationJob).filter(
            GenerationJob.target_type == "voice"
        ).count() == 0
    finally:
        db.close()


# =====================================================================
# 5. 先配音后生视频：不阻断但明确降级
# =====================================================================

def _ready_shot(db, project, episode, *, dialogue="林昭：这条街我走过一千次。",
                shot_index=1) -> tuple[Shot, ShotImage]:
    """建一个「已选图」的镜头（视频生成的唯一硬性前置）。"""
    shot = _make_shot(db, episode, dialogue=dialogue, shot_index=shot_index)
    asset = Asset(project_id=project.id, asset_type="shot_image",
                  file_path=f"projects/{project.id}/shots/{shot.id}.png",
                  mime_type="image/png", width=1024, height=576)
    db.add(asset)
    db.flush()
    job = GenerationJob(
        project_id=project.id, episode_id=episode.id, shot_id=shot.id,
        target_type="shot", target_id=shot.id, prompt="p", seed=1,
        width=1024, height=576, steps=4, variations=1, status="completed",
        progress=100,
    )
    db.add(job)
    db.flush()
    image = ShotImage(shot_id=shot.id, asset_id=asset.id,
                      generation_job_id=job.id, variation_index=0,
                      version=1, is_selected=True)
    db.add(image)
    db.flush()
    return shot, image


def _video_params(**overrides) -> dict:
    params = {
        "motion_prompt": video_generation_service.DEFAULT_MOTION_PROMPT,
        "negative_prompt": video_generation_service.DEFAULT_NEGATIVE_PROMPT,
        "seed": 7, "width": 512, "height": 288,
        "duration": None, "fps": 8, "steps": 8,
    }
    params.update(overrides)
    return params


def test_video_job_not_blocked_but_warns_when_voice_missing(db_session, monkeypatch):
    """缺配音**不阻断**视频任务，但返回可操作中文提示且状态冻结进快照。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot, _image = _ready_shot(db, project, episode)
    db.commit()

    enqueued: list[str] = []
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", lambda job_id: enqueued.append(job_id)
    )

    created = video_generation_service.create_job(db, shot.id, **_video_params())
    job = db.get(GenerationJob, created["id"])

    # 任务照常创建并入队（不阻断）
    assert job.status == "pending"
    assert created["voice_status"] == video_generation_service.VOICE_STATUS_MISSING
    assert enqueued == [job.id]

    notice = created["voice_notice"] or ""
    assert "还没有配音" in notice
    assert "建议" in notice and "无人声" in notice

    # 状态冻结进视频任务快照：排队期间补配音也不会让任务语义漂移
    snapshot = json.loads(job.reference_override)
    assert snapshot["voice_status"] == video_generation_service.VOICE_STATUS_MISSING
    assert snapshot["voice_asset_voice_id"] is None
    assert snapshot["voice_version"] is None
    assert "还没有配音" in (snapshot["voice_notice"] or "")


def test_video_job_reports_ready_when_voice_is_final(db_session, monkeypatch):
    """已有定稿配音：状态 ready、时长来自 ffprobe 实测、无降级提示。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot, _image = _ready_shot(db, project, episode)
    db.commit()

    monkeypatch.setattr("app.workers.generation_worker.enqueue", lambda job_id: None)

    # 走真实配音链路（替身 Provider），让 ShotVoice 成为定稿
    voice_job_id = svc.create_job(db, shot.id)["id"]
    _run(svc.run_job(voice_job_id, FakeVoiceProvider()))
    db.expire_all()

    created = video_generation_service.create_job(db, shot.id, **_video_params())
    assert created["voice_status"] == video_generation_service.VOICE_STATUS_READY
    assert created["voice_notice"] is None

    snapshot = json.loads(
        db.get(GenerationJob, created["id"]).reference_override
    )
    assert snapshot["voice_status"] == video_generation_service.VOICE_STATUS_READY
    assert snapshot["voice_version"] == 1
    assert snapshot["voice_asset_voice_id"] is not None


def test_video_warns_when_voice_exists_but_not_selected(db_session, monkeypatch):
    """有候选配音但没定稿：提示「请先设为最终配音」，不阻断。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    shot, _image = _ready_shot(db, project, episode)
    db.commit()

    monkeypatch.setattr("app.workers.generation_worker.enqueue", lambda job_id: None)
    voice_job_id = svc.create_job(db, shot.id)["id"]
    _run(svc.run_job(voice_job_id, FakeVoiceProvider()))
    db.expire_all()
    # 取消定稿（模拟作者换版本 / 未选定状态）
    db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).update(
        {"is_selected": False}
    )
    db.commit()

    created = video_generation_service.create_job(db, shot.id, **_video_params())
    assert created["voice_status"] == video_generation_service.VOICE_STATUS_MISSING
    notice = created["voice_notice"] or ""
    assert "尚未定稿" in notice
    assert "设为最终配音" in notice


def test_video_check_api_does_not_create_job(client):
    """体检接口只读：返回状态与建议时长，但不产生视频任务。"""
    prefix = settings.api_prefix
    project = client.post(f"{prefix}/projects", json={"name": "视频体检"}).json()
    episode = client.post(
        f"{prefix}/projects/{project['id']}/episodes/import",
        json={
            "episode": 1, "title": "第一集",
            "shots": [
                {"id": 1, "duration": 4, "dialogue": "林昭：这条街我走过一千次。"}
            ],
        },
    ).json()
    shot = episode["shots"][0]

    check = client.get(f"{prefix}/shots/{shot['id']}/video-voice-check")
    assert check.status_code == 200, check.text
    body = check.json()
    assert body["status"] == video_generation_service.VOICE_STATUS_MISSING
    assert body["blocking"] is False
    assert body["voice_duration"] is None
    assert body["suggested_duration"] is None  # 无实测时长时绝不估算
    assert "还没有配音" in (body["notice"] or "")

    db = client.isolated_db.session()
    try:
        assert db.query(GenerationJob).filter(
            GenerationJob.target_type == "video"
        ).count() == 0
    finally:
        db.close()


def test_episode_videos_reports_voice_state_per_shot(db_session):
    """整集视频总览逐镜带配音状态与建议时长，供面板展示降级提示。"""
    db = db_session
    project = _make_project(db)
    episode = _make_episode(db, project)
    voiced, _ = _ready_shot(db, project, episode, shot_index=1)
    silent_shot = _make_shot(db, episode, dialogue=None, shot_index=2)
    db.commit()

    voice_job_id = svc.create_job(db, voiced.id)["id"]
    _run(svc.run_job(voice_job_id, FakeVoiceProvider()))
    db.expire_all()

    overview = video_generation_service.episode_videos(db, episode.id)
    by_index = {item["shot_index"]: item for item in overview["shots"]}
    assert by_index[1]["voice_status"] == video_generation_service.VOICE_STATUS_READY
    assert by_index[1]["voice_duration"] is not None
    assert by_index[1]["suggested_duration"] == pytest.approx(
        by_index[1]["voice_duration"] + video_generation_service.VOICE_TAIL_PADDING,
        abs=1e-3,
    )
    # 无台词镜头是 silent，而不是被误报成「缺配音」
    assert by_index[2]["voice_status"] == video_generation_service.VOICE_STATUS_SILENT
    assert by_index[2]["voice_id"] is None
    assert by_index[2]["suggested_duration"] is None
