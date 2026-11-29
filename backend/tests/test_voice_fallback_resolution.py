"""T2 回归：音色回退的「文案真实性」与「整集解析不再 N+1」。

这两个 bug 都是在 T2 落地后由审查发现的，都**不会**让既有用例变红，
因此单独用回归用例钉死：

    1. **文案真实性**（frontend truthfulness 纪律的延伸）：
       用户显式指定 ``voice`` 时，``notice`` 绝不能声称「已使用全局默认音色」。
       旧实现把「为什么没匹配到角色」的诊断字符串和「最终用了哪个音色」
       混成一句，导致返回 ``voice=用户选的`` 却提示「已使用全局默认音色」，
       作者会以为自己选的声音没生效。

    2. **整集解析的查询复杂度**：
       ``episode_voices`` 曾对每个分镜重新查询「项目 + 全部角色 + 全部关联」，
       30 个镜头实测 152 条 SQL。改为一次性预取索引后，T2 相关查询数与
       镜头数无关（恒为 3 条）。

全部走 conftest 的 ``db_session`` fixture：临时 SQLite + 临时媒体根目录，
不连 ``data/database/manhua.db``、不访问网络、不拉起 ComfyUI。
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import event

from app.core.config import settings
from app.database.models import (
    Character,
    Episode,
    Project,
    Shot,
    ShotEntityLink,
)
from app.services import voice_generation_service as svc

CHARACTER_VOICE = "zh-CN-YunjianNeural"
CHOSEN_VOICE = "zh-CN-XiaoxiaoNeural"


# ------------------------------------------------------------------ 数据准备

def _project(db, name: str = "回退回归") -> Project:
    project = Project(name=name)
    db.add(project)
    db.flush()
    return project


def _episode(db, project: Project) -> Episode:
    episode = Episode(project_id=project.id, episode_number=1, title="第一集")
    db.add(episode)
    db.flush()
    return episode


def _shot(db, episode: Episode, dialogue: str | None, index: int = 1) -> Shot:
    shot = Shot(
        episode_id=episode.id, shot_index=index, duration=4,
        dialogue=dialogue, action="推门而入", scene="雨夜长街",
    )
    db.add(shot)
    db.flush()
    return shot


def _character(db, project: Project, name: str, default_voice: str | None) -> Character:
    character = Character(
        project_id=project.id, name=name, aliases="[]",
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


# =====================================================================
# 回归 1：显式指定音色时，说明文案不得与事实相反
# =====================================================================

def test_explicit_voice_notice_never_claims_global_default(db_session):
    """显式 voice + 说话人无角色档案：文案应说明「按你的选择」，不能说用了全局默认。"""
    db = db_session
    project = _project(db)
    episode = _episode(db, project)
    shot = _shot(db, episode, "旁白：雨夜长街，无人。")
    db.commit()

    resolution = svc.resolve_shot_voice(db, shot, voice=CHOSEN_VOICE)

    assert resolution["voice"] == CHOSEN_VOICE
    assert resolution["source"] == svc.VOICE_SOURCE_EXPLICIT
    notice = resolution["notice"] or ""
    # 核心断言：不得声称用了全局默认音色（那与 return 的 voice 直接矛盾）
    assert "全局默认" not in notice
    # 但仍要如实说明「为什么没走角色音色」以及「实际用的是你选的」
    assert "旁白" in notice
    assert CHOSEN_VOICE in notice
    # 诊断原因单独留存，供前端以「提示」而非「已降级」的语气展示
    assert "旁白" in (resolution["notice_reason"] or "")


def test_explicit_voice_with_multiple_characters_is_not_misleading(db_session):
    """多个关联角色 + 显式 voice：仍不得声称使用了全局默认音色。"""
    db = db_session
    project = _project(db)
    episode = _episode(db, project)
    shot = _shot(db, episode, "走吧，别回头。")
    _link(db, shot, _character(db, project, "林昭", CHARACTER_VOICE))
    _link(db, shot, _character(db, project, "苏晚", CHARACTER_VOICE))
    db.commit()

    resolution = svc.resolve_shot_voice(db, shot, voice=CHOSEN_VOICE)

    assert resolution["voice"] == CHOSEN_VOICE
    assert resolution["source"] == svc.VOICE_SOURCE_EXPLICIT
    notice = resolution["notice"] or ""
    assert "全局默认" not in notice
    assert "多个角色" in notice and CHOSEN_VOICE in notice


def test_explicit_voice_with_matching_character_has_no_noise_notice(db_session):
    """说话人匹配到角色且用户显式选声：不需要任何回退说明（避免噪音）。"""
    db = db_session
    project = _project(db)
    episode = _episode(db, project)
    shot = _shot(db, episode, "林昭：这条街我走过一千次。")
    _character(db, project, "林昭", CHARACTER_VOICE)
    db.commit()

    resolution = svc.resolve_shot_voice(db, shot, voice=CHOSEN_VOICE)
    assert resolution["voice"] == CHOSEN_VOICE
    assert resolution["source"] == svc.VOICE_SOURCE_EXPLICIT
    assert resolution["notice"] is None
    # 仍如实报告该角色本来的默认音色，便于界面提示「本可用 A，但你选了 B」
    assert resolution["character_default_voice"] == CHARACTER_VOICE


def test_implicit_resolution_notice_still_explains_fallback(db_session):
    """未指定 voice 时，回退说明必须保留（不能因为修 bug 把提示一起删掉）。"""
    db = db_session
    project = _project(db)
    episode = _episode(db, project)

    unmatched = _shot(db, episode, "旁白：雨夜。", index=1)
    no_default = _shot(db, episode, "林昭：走。", index=2)
    _character(db, project, "林昭", None)
    db.commit()

    global_fallback = svc.resolve_shot_voice(db, unmatched)
    assert global_fallback["voice"] == settings.tts_default_voice
    assert global_fallback["source"] == svc.VOICE_SOURCE_GLOBAL
    assert "全局默认音色" in (global_fallback["notice"] or "")
    assert "旁白" in (global_fallback["notice"] or "")

    character_fallback = svc.resolve_shot_voice(db, no_default)
    assert character_fallback["source"] == svc.VOICE_SOURCE_GLOBAL
    assert "还没有设置默认音色" in (character_fallback["notice"] or "")
    assert "角色档案" in (character_fallback["notice"] or "")


def test_create_job_snapshot_matches_explicit_notice(db_session, monkeypatch):
    """任务快照里的音色，必须与返回文案所描述的音色一致。"""
    db = db_session
    project = _project(db)
    episode = _episode(db, project)
    shot = _shot(db, episode, "旁白：雨夜。")
    db.commit()
    monkeypatch.setattr("app.workers.generation_worker.enqueue", lambda job_id: None)

    created = svc.create_job(db, shot.id, voice=CHOSEN_VOICE)

    assert created["voice"] == CHOSEN_VOICE
    assert created["voice_source"] == svc.VOICE_SOURCE_EXPLICIT
    assert "全局默认" not in (created["voice_notice"] or "")
    from app.database.models import GenerationJob
    snapshot = json.loads(db.get(GenerationJob, created["id"]).reference_override)
    assert snapshot["voice"] == CHOSEN_VOICE


# =====================================================================
# 回归 2：整集解析不得逐镜重复查库（N+1）
# =====================================================================

def _count_queries(engine, fn) -> list[str]:
    """执行 ``fn`` 并返回其发出的全部 SQL 语句（用于断言查询量）。"""
    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    return statements


def _seed_episode(db, shot_count: int) -> Episode:
    project = _project(db)
    episode = _episode(db, project)
    characters = [
        _character(db, project, f"角色{i}", CHARACTER_VOICE) for i in range(5)
    ]
    for index in range(shot_count):
        shot = _shot(
            db, episode, f"角色{index % 5}：第 {index} 句台词。", index=index + 1
        )
        _link(db, shot, characters[index % 5])
    db.commit()
    return episode


def _speaker_queries(statements: list[str]) -> int:
    """统计「说话人判定」相关查询数（角色表 / 关联表 / 剧集表）。"""
    return sum(
        1
        for sql in statements
        if "FROM characters" in sql
        or "shot_entity_links" in sql
        or "FROM episodes" in sql
    )


def test_episode_voices_speaker_queries_do_not_grow_with_shot_count(isolated_db):
    """10 镜与 40 镜的「说话人判定」查询数必须相同（预取索引的收益）。"""
    with isolated_db.session_ctx() as db:
        small = _seed_episode(db, 10)
        small_statements = _count_queries(
            isolated_db.engine, lambda: svc.episode_voices(db, small.id)
        )

    with isolated_db.session_ctx() as db:
        large = _seed_episode(db, 40)
        large_statements = _count_queries(
            isolated_db.engine, lambda: svc.episode_voices(db, large.id)
        )

    small_queries = _speaker_queries(small_statements)
    large_queries = _speaker_queries(large_statements)
    assert small_queries == large_queries, (
        f"说话人判定查询数随镜头数增长（10 镜 {small_queries} 条、"
        f"40 镜 {large_queries} 条），说明又退回了逐镜重复查库"
    )
    # 上限写死为常数：项目 + 角色清单 + 关联清单各一条
    assert large_queries <= 5, f"整集解析发出 {large_queries} 条判定查询，疑似 N+1"


def test_episode_voices_recommendations_still_correct_after_prefetch(db_session):
    """预取索引不得改变判定结果：每镜仍解析到正确角色与音色。"""
    db = db_session
    episode = _seed_episode(db, 12)

    overview = svc.episode_voices(db, episode.id)

    assert len(overview["shots"]) == 12
    for item in overview["shots"]:
        # 种子数据按 0 基索引分配角色，shot_index 从 1 开始
        expected_name = f"角色{(item['shot_index'] - 1) % 5}"
        assert item["character_name"] == expected_name
        assert item["recommended_voice"] == CHARACTER_VOICE
        assert item["recommended_voice_source"] == svc.VOICE_SOURCE_CHARACTER
        assert item["voice_notice"] == (
            f"已使用角色「{expected_name}」的默认音色 {CHARACTER_VOICE}"
        )


def test_prefetched_index_matches_per_shot_resolution(db_session):
    """整集索引与单镜自建索引的结果必须逐字段一致（两条路径不许分叉）。"""
    db = db_session
    episode = _seed_episode(db, 6)
    index = svc._speaker_index_for_episode(db, episode)
    shots = (
        db.query(Shot).filter(Shot.episode_id == episode.id)
        .order_by(Shot.shot_index).all()
    )

    for shot in shots:
        via_index = svc.resolve_shot_voice(db, shot, index=index)
        via_shot = svc.resolve_shot_voice(db, shot)
        assert via_index == via_shot, f"镜头 {shot.shot_index} 两条解析路径结果不一致"


def test_speaker_index_scoped_to_episode_project(db_session):
    """索引不得跨项目匹配：同名的另一个项目角色不能被借用音色。"""
    db = db_session
    episode = _seed_episode(db, 1)
    other_project = _project(db, "另一个项目")
    _character(db, other_project, "路人甲", "zh-CN-YunzeNeural")
    shot = _shot(db, episode, "路人甲：借个火。", index=99)
    db.commit()

    resolution = svc.resolve_shot_voice(db, shot)
    assert resolution["character_id"] is None
    assert resolution["source"] == svc.VOICE_SOURCE_GLOBAL
    assert resolution["voice"] == settings.tts_default_voice


def test_speaker_character_public_helper_still_works(db_session):
    """``speaker_character`` 作为公开辅助函数保持可用（避免重构破坏调用方）。"""
    db = db_session
    project = _project(db)
    episode = _episode(db, project)
    shot = _shot(db, episode, "林昭：这条街我走过一千次。")
    character = _character(db, project, "林昭", CHARACTER_VOICE)
    db.commit()

    matched, reason = svc.speaker_character(db, shot)
    assert matched is not None and matched.id == character.id
    assert reason is None

    # 诊断原因里不得再出现「已使用全局默认音色」这类结论性表述
    unmatched = _shot(db, episode, "旁白：雨夜。", index=2)
    db.commit()
    matched2, reason2 = svc.speaker_character(db, unmatched)
    assert matched2 is None
    assert "全局默认" not in (reason2 or "")
