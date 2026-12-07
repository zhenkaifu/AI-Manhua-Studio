"""T14：分镜音频行数据模型（旁白判定 / 多角色台词 / 音效标签落库）。

覆盖点：
    * 旧格式剧本（只有 dialogue 字符串）导入 → 包装成一条 dialogue 行，行为不变；
    * 新 lines 落库 → GET 分镜接口往返一致（含多角色对白 + 旁白）；
    * narration 行（character 为空或非空）绝不进入派生 ``dialogue`` 字段；
    * 非法行（非法 type / 空 text / 非字符串项 / dialogue 缺 character）→ 中文 422；
    * 迁移后旧 Shot 记录回填为从 dialogue 派生的单行 lines、sfx_tags 空数组，
      且迁移幂等（重复执行不覆盖已有结构化音频行）。
"""

import json

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.database.models import Shot
from app.services import episode_service
from app.services.episode_service import (
    derive_dialogue,
    normalize_audio_lines,
    normalize_sfx_tags,
)

SHOT_BASE = {
    "duration": 6,
    "scene": "雨夜街口",
    "camera": "medium shot",
    "characters": ["char_01"],
    "action": "主角撑伞回头",
    "visual_prompt": "中国2.5D国漫风格，雨夜街口，中景",
}


def _make_project(client) -> str:
    resp = client.post("/api/v1/projects", json={"name": "T14 音频行项目"})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


def _import_episode(client, project_id: str, shots: list[dict]) -> dict:
    resp = client.post(
        f"/api/v1/projects/{project_id}/episodes/import",
        json={"episode": 1, "title": "第一集", "summary": "测试", "shots": shots},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# --------------------------------------------------------------- 纯函数：归一化

def test_normalize_wraps_legacy_dialogue_into_single_line():
    lines = normalize_audio_lines(None, dialogue="林清：我不会走。")
    assert lines == [{"type": "dialogue", "character": "林清", "text": "我不会走。"}]


def test_normalize_legacy_dialogue_without_speaker_prefix():
    lines = normalize_audio_lines([], dialogue="风停了。")
    assert lines == [{"type": "dialogue", "character": None, "text": "风停了。"}]


def test_normalize_empty_inputs_yield_empty_list():
    assert normalize_audio_lines(None, dialogue=None) == []
    assert normalize_audio_lines(None, dialogue="   ") == []


def test_normalize_keeps_narration_with_and_without_character():
    lines = normalize_audio_lines(
        [
            {"type": "dialogue", "character": " 林清 ", "text": " 你来了。 "},
            {"type": "narration", "character": None, "text": "雨越下越大。"},
            {"type": "Narration", "character": "沈砚", "text": "她终究还是来了。"},
        ]
    )
    assert lines == [
        {"type": "dialogue", "character": "林清", "text": "你来了。"},
        {"type": "narration", "character": None, "text": "雨越下越大。"},
        {"type": "narration", "character": "沈砚", "text": "她终究还是来了。"},
    ]


@pytest.mark.parametrize(
    "bad_line, expected_fragment",
    [
        ({"type": "dance", "character": "林清", "text": "你好"}, "非法"),
        ({"type": "dialogue", "character": "林清", "text": "   "}, "非空字符串"),
        ({"type": "dialogue", "character": "林清", "text": 123}, "非空字符串"),
        ({"type": "dialogue", "text": "没有说话人"}, "缺少 character"),
        ({"type": "dialogue", "character": 42, "text": "你好"}, "必须是字符串或 null"),
        ("raw-string", "必须是对象"),
    ],
)
def test_normalize_rejects_invalid_lines_with_chinese_error(bad_line, expected_fragment):
    with pytest.raises(HTTPException) as excinfo:
        normalize_audio_lines([bad_line])
    assert excinfo.value.status_code == 422
    assert expected_fragment in excinfo.value.detail


def test_normalize_rejects_non_list_payload():
    with pytest.raises(HTTPException) as excinfo:
        normalize_audio_lines({"type": "dialogue"})
    assert excinfo.value.status_code == 422
    assert "数组" in excinfo.value.detail


def test_derive_dialogue_excludes_narration():
    lines = [
        {"type": "narration", "character": None, "text": "雨夜。"},
        {"type": "dialogue", "character": "林清", "text": "谁在那？"},
        {"type": "dialogue", "character": "沈砚", "text": "是我。"},
        {"type": "narration", "character": "林清", "text": "他怎么会来。"},
    ]
    assert derive_dialogue(lines) == "林清：谁在那？；沈砚：是我。"
    assert derive_dialogue(lines[0:1]) is None


def test_normalize_sfx_tags_lowercases_dedupes_and_validates():
    assert normalize_sfx_tags(["Rain", " door ", "rain", ""]) == ["rain", "door"]
    assert normalize_sfx_tags(None) == []
    with pytest.raises(HTTPException) as excinfo:
        normalize_sfx_tags(["敲门声"])
    assert excinfo.value.status_code == 422
    with pytest.raises(HTTPException):
        normalize_sfx_tags(["a", "b", "c", "d"])


# --------------------------------------------------------------- 落库与接口往返

def test_legacy_dialogue_import_keeps_behavior_and_fills_lines(client):
    project_id = _make_project(client)
    payload = _import_episode(
        client,
        project_id,
        [{**SHOT_BASE, "id": 1, "dialogue": "林清：我不会走。"}],
    )
    shot = payload["shots"][0]
    # 老字段与老行为完全一致
    assert shot["dialogue"] == "林清：我不会走。"
    # 新字段：包装成一条 dialogue 行，音效为空数组
    assert shot["lines"] == [
        {"type": "dialogue", "character": "林清", "text": "我不会走。"}
    ]
    assert shot["sfx_tags"] == []

    detail = client.get(f"/api/v1/episodes/{payload['id']}")
    assert detail.status_code == 200
    assert detail.json()["shots"][0]["lines"] == shot["lines"]


def test_legacy_dialogue_is_preserved_verbatim(client):
    """旧格式（只有 dialogue）导入时展示字段必须与原文逐字一致。"""
    project_id = _make_project(client)
    original = "林清: 我不会走；沈砚: 我也不走。"
    payload = _import_episode(
        client, project_id, [{**SHOT_BASE, "id": 1, "dialogue": original}]
    )
    shot = payload["shots"][0]
    assert shot["dialogue"] == original
    # 结构化行仍按统一口径拆出说话人（供后续配音/字幕使用）
    assert shot["lines"] == [
        {"type": "dialogue", "character": "林清", "text": "我不会走；沈砚: 我也不走。"}
    ]


def test_new_lines_round_trip_and_narration_not_in_dialogue(client):
    project_id = _make_project(client)
    lines = [
        {"type": "dialogue", "character": "林清", "text": "你终于来了。"},
        {"type": "narration", "character": "林清", "text": "他等了整整十年。"},
        {"type": "dialogue", "character": "沈砚", "text": "路上积水，耽搁了。"},
        {"type": "narration", "character": None, "text": "雨声盖过了后面的话。"},
    ]
    payload = _import_episode(
        client,
        project_id,
        [
            {
                **SHOT_BASE,
                "id": 1,
                "dialogue": "占位对白应被结构化音频行覆盖",
                "lines": lines,
                "sfx": ["Rain", "footstep"],
            }
        ],
    )
    shot = payload["shots"][0]
    assert shot["lines"] == lines
    assert shot["sfx_tags"] == ["rain", "footstep"]
    # 派生 dialogue 只收对白行，旁白/内心独白一律不混入
    assert shot["dialogue"] == "林清：你终于来了。；沈砚：路上积水，耽搁了。"
    assert "他等了整整十年" not in shot["dialogue"]
    assert "雨声盖过" not in shot["dialogue"]

    detail = client.get(f"/api/v1/episodes/{payload['id']}").json()
    assert detail["shots"][0]["lines"] == lines
    assert detail["shots"][0]["sfx_tags"] == ["rain", "footstep"]


def test_narration_only_shot_has_no_dialogue(client):
    project_id = _make_project(client)
    payload = _import_episode(
        client,
        project_id,
        [
            {
                **SHOT_BASE,
                "id": 1,
                "lines": [{"type": "narration", "character": None, "text": "深夜。"}],
            }
        ],
    )
    shot = payload["shots"][0]
    assert shot["lines"] == [
        {"type": "narration", "character": None, "text": "深夜。"}
    ]
    assert shot["dialogue"] is None


def test_invalid_lines_rejected_with_422_and_no_episode_written(client):
    project_id = _make_project(client)
    resp = client.post(
        f"/api/v1/projects/{project_id}/episodes/import",
        json={
            "episode": 1,
            "title": "坏剧本",
            "shots": [
                {
                    **SHOT_BASE,
                    "id": 1,
                    "lines": [{"type": "whisper", "character": "林清", "text": "嘘"}],
                }
            ],
        },
    )
    assert resp.status_code == 422, resp.text
    assert "非法" in resp.text
    episodes = client.get(f"/api/v1/projects/{project_id}/episodes").json()
    assert [e for e in episodes if e["title"] == "坏剧本"] == []


def test_non_string_line_item_rejected_with_422(client):
    project_id = _make_project(client)
    resp = client.post(
        f"/api/v1/projects/{project_id}/episodes/import",
        json={
            "episode": 1,
            "title": "坏剧本",
            "shots": [{**SHOT_BASE, "id": 1, "lines": ["林清：你好"]}],
        },
    )
    assert resp.status_code == 422, resp.text


# --------------------------------------------------------------- 迁移与旧数据

def _insert_legacy_shot(db_session, episode_id: str, index: int, dialogue: str | None):
    shot = Shot(
        episode_id=episode_id,
        shot_index=index,
        duration=6,
        characters_json="[]",
        dialogue=dialogue,
        visual_prompt="old",
    )
    db_session.add(shot)
    db_session.commit()
    db_session.refresh(shot)
    return shot


def test_migration_backfills_legacy_shot_rows(isolated_db, db_session, client):
    project_id = _make_project(client)
    episode_id = db_session.execute(
        text(
            "SELECT id FROM episodes WHERE project_id = :pid ORDER BY created_at LIMIT 1"
        ),
        {"pid": project_id},
    ).scalar()
    if episode_id is None:
        episode_id = _import_episode(client, project_id, [{**SHOT_BASE, "id": 1}])["id"]

    with_line = _insert_legacy_shot(db_session, episode_id, 90, "林清：别回头。")
    silent = _insert_legacy_shot(db_session, episode_id, 91, None)
    # 模拟迁移前的旧库形态：两列是默认空数组，尚未回填
    with isolated_db.engine.begin() as conn:
        conn.execute(text("UPDATE shots SET audio_lines_json = '[]', sfx_tags_json = '[]'"))

    from app.database.migrations import migrate_shot_audio_lines

    db_session.expire_all()
    result = migrate_shot_audio_lines()
    assert "audio_lines_json" not in result["columns_added"]
    assert result["backfilled"] >= 1

    db_session.expire_all()
    filled = db_session.get(Shot, with_line.id)
    empty = db_session.get(Shot, silent.id)
    assert json.loads(filled.audio_lines_json) == [
        {"type": "dialogue", "character": "林清", "text": "别回头。"}
    ]
    assert json.loads(filled.sfx_tags_json) == []
    assert json.loads(empty.audio_lines_json) == []
    assert json.loads(empty.sfx_tags_json) == []
    # 派生展示字段不受影响
    assert filled.dialogue == "林清：别回头。"

    # 通过接口读取旧镜头：lines 来自回填结果
    shot_out = episode_service.get_shot_out(db_session, with_line.id)
    assert shot_out["lines"] == [
        {"type": "dialogue", "character": "林清", "text": "别回头。"}
    ]
    assert shot_out["sfx_tags"] == []


def test_migration_is_idempotent_and_preserves_new_lines(isolated_db, db_session, client):
    from app.database.migrations import migrate_shot_audio_lines

    project_id = _make_project(client)
    payload = _import_episode(
        client,
        project_id,
        [
            {
                **SHOT_BASE,
                "id": 1,
                "lines": [
                    {"type": "dialogue", "character": "林清", "text": "走。"},
                    {"type": "narration", "character": None, "text": "夜风起。"},
                ],
                "sfx": ["wind"],
            }
        ],
    )
    shot_id = payload["shots"][0]["id"]
    before = db_session.get(Shot, shot_id)
    first = migrate_shot_audio_lines()
    second = migrate_shot_audio_lines()
    assert first["columns_added"] == []
    assert second == {"columns_added": [], "table_created": False, "backfilled": 0}

    db_session.expire_all()
    after = db_session.get(Shot, shot_id)
    assert after.audio_lines_json == before.audio_lines_json
    assert json.loads(after.sfx_tags_json) == ["wind"]


def test_shot_out_tolerates_corrupt_json_columns(db_session, client):
    project_id = _make_project(client)
    payload = _import_episode(client, project_id, [{**SHOT_BASE, "id": 1}])
    shot_id = payload["shots"][0]["id"]
    db_session.get(Shot, shot_id)  # 确保行已落库
    db_session.execute(
        text("UPDATE shots SET audio_lines_json = 'not-json', sfx_tags_json = '' "
             "WHERE id = :sid"),
        {"sid": shot_id},
    )
    db_session.commit()
    db_session.expire_all()
    out = episode_service.get_shot_out(db_session, shot_id)
    assert out["lines"] == []
    assert out["sfx_tags"] == []
