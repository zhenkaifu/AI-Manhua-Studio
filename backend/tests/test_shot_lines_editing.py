"""T18：单镜原地更新音频行 / 音效标签 + 读接口逐行字段 + 纯旁白可配音。

覆盖点（逐条对应 T18 的根因清单）：

1. ``PUT /shots/{id}/production`` 白名单接受 ``lines`` / ``sfx``，**原地**更新
   同一个 Shot：shot id 不变、不新增 Episode/Shot（此前只能绕道
   ``POST /projects/{pid}/episodes/import``，每次都新建一整集垃圾数据）。
2. 只提交 ``sfx`` 时绝不覆盖已落库的 ``lines``；只提交 ``lines`` 时绝不丢音效标签。
3. ``lines: []`` 是**显式清空**，与「不传」语义不同（不传 = 不改）。
4. 行内 ``voice`` 落库往返一致（此前 ``normalize_audio_lines`` 只保留
   ``{type, character, text}``，面板挑的音色保存后立刻回滚）。
5. 非法行 / 超限仍走中文 422，且超限**显式拒绝**而非静默截断。
6. ``GET /shots/{id}/voices`` 下发 ``project_id`` / ``lines`` / ``sfx_tags`` /
   实时 ``line_plan`` / 上限常量；``_job_out`` 下发冻结的 ``line_plan`` 与
   ``line_state``（逐行进度不伪造）。
7. 纯旁白镜头可以创建配音任务（``derive_dialogue`` 排除 narration，旧门槛会 400）。
8. 前后端上限口径一致：前端兜底常量必须与后端 ``MAX_SFX_TAGS`` /
   ``MAX_AUDIO_LINES`` 逐字相等。
"""

import json
import re
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.database.models import Episode, GenerationJob, Shot
from app.services import episode_service, voice_generation_service
from app.services.episode_service import (
    MAX_AUDIO_LINES,
    MAX_SFX_TAGS,
    normalize_audio_lines,
)

SHOT_BASE = {
    "duration": 6,
    "scene": "雨夜街口",
    "camera": "medium shot",
    "characters": ["林昭"],
    "action": "主角撑伞回头",
    "visual_prompt": "中国2.5D国漫风格，雨夜街口，中景",
}

WORKSPACE_JS = (
    Path(__file__).resolve().parents[2]
    / "frontend"
    / "src"
    / "components"
    / "stages"
    / "storyboardWorkspace.js"
)


def _make_project(client) -> str:
    resp = client.post("/api/v1/projects", json={"name": "T18 单镜行编辑"})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


def _import_episode(client, project_id: str, shots: list[dict], episode: int = 1) -> dict:
    resp = client.post(
        f"/api/v1/projects/{project_id}/episodes/import",
        json={"episode": episode, "title": "第一集", "summary": "测试", "shots": shots},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


MIXED_SHOTS = [
    {
        **SHOT_BASE,
        "id": 1,
        "dialogue": "林昭：你终于来了。",
        "lines": [
            {"type": "dialogue", "character": "林昭", "text": "你终于来了。"},
            {"type": "narration", "character": None, "text": "雨点砸在伞面上。"},
        ],
        "sfx": ["rain"],
    },
    {**SHOT_BASE, "id": 2, "dialogue": "沈青：谁？", "sfx": ["door"]},
]


@pytest.fixture()
def shot_pair(client):
    project_id = _make_project(client)
    episode = _import_episode(client, project_id, MIXED_SHOTS)
    return project_id, episode


def _episode_count(client, project_id: str) -> int:
    resp = client.get(f"/api/v1/projects/{project_id}/episodes")
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    return len(payload.get("episodes", payload) if isinstance(payload, dict) else payload)


# ------------------------------------------------------- 1/2/3 · 原地更新语义

def test_update_lines_is_in_place_and_keeps_shot_id(client, shot_pair):
    project_id, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    episodes_before = _episode_count(client, project_id)

    new_lines = [
        {"type": "dialogue", "character": "林昭", "text": "你终于来了。"},
        {"type": "narration", "character": None, "text": "雨更大了。"},
    ]
    resp = client.put(
        f"/api/v1/shots/{shot_id}/production",
        json={"lines": new_lines, "dialogue": "林昭：你终于来了。"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # 同一个 shot id：不存在「导入重建整集」造成的 id 漂移
    assert body["id"] == shot_id
    assert [line["text"] for line in body["lines"]] == ["你终于来了。", "雨更大了。"]
    # 不产生任何新剧集
    assert _episode_count(client, project_id) == episodes_before


def test_update_sfx_only_never_touches_lines(client, shot_pair):
    _, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    before = client.get(f"/api/v1/shots/{shot_id}/voices").json()
    assert len(before["lines"]) == 2

    resp = client.put(f"/api/v1/shots/{shot_id}/production", json={"sfx": ["rain", "door"]})
    assert resp.status_code == 200, resp.text
    after = resp.json()
    # 只改音效：台词行必须原样保留（旧实现走导入，会把未提交的行清空/覆盖）
    assert [line["text"] for line in after["lines"]] == [
        "你终于来了。",
        "雨点砸在伞面上。",
    ]
    assert after["sfx_tags"] == ["rain", "door"]


def test_update_lines_only_keeps_sfx_tags(client, shot_pair):
    _, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    resp = client.put(
        f"/api/v1/shots/{shot_id}/production",
        json={"lines": [{"type": "narration", "character": None, "text": "风停了。"}]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["sfx_tags"] == ["rain"]
    # 只剩旁白 → dialogue 展示字段不应再残留旧对白
    assert body["dialogue"] in (None, "")


def test_empty_lines_clear_keeps_author_dialogue_text(client, shot_pair, db_session):
    """``lines: []`` 清空音频行，但**绝不能**连带抹掉作者原文（展示用 dialogue）。

    旧实现会在清空时强制 ``shot.dialogue = None``，等于要求前端每次保存都回传
    dialogue 才保得住原文——这是隐性契约，本轮已删除。现在的口径：
      1. ``audio_lines_json`` 明确落成「显式清空」（空字符串），与启动回填所处理
         的「NULL 老数据」区分开，重启不会把清空回滚；
      2. ``dialogue`` 只由调度方显式传值才会变。
    """
    _, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    original_dialogue = episode["shots"][0]["dialogue"]
    assert original_dialogue, "夹具镜头必须有展示用原文，否则本用例证明不了保留语义"

    resp = client.put(f"/api/v1/shots/{shot_id}/production", json={"lines": []})
    assert resp.status_code == 200, resp.text
    assert resp.json()["dialogue"] == original_dialogue

    db_session.expire_all()
    shot = db_session.get(Shot, shot_id)
    # 显式清空标记（空字符串）已落库，且原文一字未改
    assert (shot.audio_lines_json or "") == ""
    assert shot.dialogue == original_dialogue

    # 读接口如实回传「库里就是空的」，不得伪造行 / 也不得回滚成旧行
    read = client.get(f"/api/v1/shots/{shot_id}/voices").json()
    assert read["lines"] == []


def test_empty_lines_clear_survives_startup_backfill(client, shot_pair, db_session):
    """显式清空必须扛住重启回填（回填只处理 NULL，不碰空字符串）。"""
    from app.database.migrations import migrate_shot_audio_lines

    _, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    client.put(f"/api/v1/shots/{shot_id}/production", json={"lines": []})
    migrate_shot_audio_lines()
    db_session.expire_all()
    shot = db_session.get(Shot, shot_id)
    assert (shot.audio_lines_json or "") == "", "启动迁移不得把显式清空归一化 / 回填成旧台词"
    assert shot.dialogue == episode["shots"][0]["dialogue"]
    assert client.get(f"/api/v1/shots/{shot_id}/voices").json()["lines"] == []


def test_clear_lines_with_explicit_dialogue_clears_display_field(client, shot_pair):
    """要彻底删掉台词：调用方把 dialogue 一起置空，原文才一起消失。"""
    _, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    resp = client.put(
        f"/api/v1/shots/{shot_id}/production",
        json={"lines": [], "dialogue": None},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["lines"] == []
    assert body["dialogue"] in (None, "")


def test_update_rejects_invalid_lines_with_chinese_422(client, shot_pair):
    _, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    resp = client.put(
        f"/api/v1/shots/{shot_id}/production",
        json={"lines": [{"type": "dialogue", "character": None, "text": "没说话人"}]},
    )
    assert resp.status_code == 422
    assert "说话人" in resp.json()["detail"]


def test_update_rejects_too_many_lines_without_truncating(client, shot_pair):
    _, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    too_many = [
        {"type": "narration", "character": None, "text": f"第 {i} 句"}
        for i in range(MAX_AUDIO_LINES + 1)
    ]
    resp = client.put(f"/api/v1/shots/{shot_id}/production", json={"lines": too_many})
    assert resp.status_code == 422
    assert str(MAX_AUDIO_LINES) in resp.json()["detail"]
    # 拒绝而不是截断：原记录必须完全没被改动
    current = client.get(f"/api/v1/shots/{shot_id}/voices").json()
    assert len(current["lines"]) == 2


def test_narration_only_lines_clear_stale_dialogue(client, shot_pair):
    """提交「只剩旁白」时，展示字段 dialogue 必须清空（不留过期旧对白）。

    配音 / 字幕 / 导出都按 ``dialogue`` 判断「有没有台词」，旧实现在派生结果为
    ``None`` 时跳过赋值，过期旧对白会永久留在展示字段里——等于凭空多出一句。
    口径与导入路径 ``episode_service.import_episode`` 的 ``derive_dialogue`` 一致，
    前端 ``derivedDialogue`` 用同一口径（见 storyboardWorkspace.test.mjs）。
    """
    _, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    resp = client.put(
        f"/api/v1/shots/{shot_id}/production",
        json={"lines": [{"type": "narration", "character": None, "text": "风停了。"}]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["dialogue"] in (None, "")
    # 后端纯旁白镜头仍可正常配音（T18 门槛修复），而不是被旧 dialogue 假象干扰
    job = client.post(f"/api/v1/shots/{shot_id}/generate-voice", json={})
    assert job.status_code in (200, 201), job.text


# --------------------------------------------------------------- 4 · 行内音色

def test_normalize_audio_lines_keeps_line_voice():
    lines = normalize_audio_lines(
        [
            {"type": "dialogue", "character": "林昭", "text": "走。", "voice": " zh-CN-YunxiNeural "},
            {"type": "narration", "character": None, "text": "风停了。", "voice": ""},
        ]
    )
    assert lines[0]["voice"] == "zh-CN-YunxiNeural"
    # 空音色不写该键：字段形状与旧数据保持一致
    assert "voice" not in lines[1]


def test_line_voice_round_trip_through_api(client, shot_pair):
    _, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    resp = client.put(
        f"/api/v1/shots/{shot_id}/production",
        json={
            "lines": [
                {
                    "type": "dialogue",
                    "character": "林昭",
                    "text": "你终于来了。",
                    "voice": "zh-CN-YunxiNeural",
                }
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    lines = resp.json()["lines"]
    assert lines[0]["voice"] == "zh-CN-YunxiNeural"

    read = client.get(f"/api/v1/shots/{shot_id}/voices").json()
    assert read["lines"][0]["voice"] == "zh-CN-YunxiNeural"
    # 实时逐行计划必须采信行内音色，来源标记为 line
    assert read["line_plan"][0]["voice"] == "zh-CN-YunxiNeural"
    assert read["line_plan"][0]["voice_source"] == "line"


# --------------------------------------------- 6 · 读接口逐行字段与上限下发

def test_shot_voices_exposes_context_lines_and_line_plan(client, shot_pair):
    project_id, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    payload = client.get(f"/api/v1/shots/{shot_id}/voices").json()

    assert payload["project_id"] == project_id
    assert payload["episode_id"] == episode["id"]
    assert payload["max_sfx_tags"] == MAX_SFX_TAGS
    assert payload["max_audio_lines"] == MAX_AUDIO_LINES
    assert [line["text"] for line in payload["lines"]] == ["你终于来了。", "雨点砸在伞面上。"]
    assert payload["sfx_tags"] == ["rain"]
    # 逐行音色计划：旁白行使用旁白音色来源，对白行按角色档案解析
    plan = payload["line_plan"]
    assert [row["type"] for row in plan] == ["dialogue", "narration"]
    assert plan[1]["voice_source"] == "narrator"
    assert plan[0]["voice_source"] in ("character", "global")


def test_voice_job_out_carries_frozen_line_plan(client, shot_pair):
    _, episode = shot_pair
    shot_id = episode["shots"][0]["id"]
    created = client.post(f"/api/v1/shots/{shot_id}/generate-voice", json={})
    assert created.status_code in (200, 201), created.text
    job = created.json()
    # 快照里的逐行计划原样回传（前端据此渲染每行音色，而不是自己猜）
    assert job["line_plan"] and len(job["line_plan"]) == 2
    state = job["line_state"]
    assert state["total"] == 2
    assert state["per_line_progress"] is False
    assert state["done"] == 0  # 排队中：不伪造「已完成 1/2 行」


# --------------------------------------------------- 7 · 纯旁白镜头可配音

def test_narration_only_shot_can_create_voice_job(client):
    project_id = _make_project(client)
    episode = _import_episode(
        client,
        project_id,
        [
            {
                **SHOT_BASE,
                "id": 1,
                "dialogue": "",
                "lines": [{"type": "narration", "character": None, "text": "雨夜，长街无人。"}],
            }
        ],
    )
    shot_id = episode["shots"][0]["id"]
    resp = client.post(f"/api/v1/shots/{shot_id}/generate-voice", json={})
    assert resp.status_code in (200, 201), resp.text
    body = resp.json()
    assert body["voice"]  # 用旁白音色配置解析，不退化为空
    assert body["line_plan"][0]["type"] == "narration"


def test_silent_shot_still_rejected_with_clear_message(client):
    project_id = _make_project(client)
    episode = _import_episode(client, project_id, [{**SHOT_BASE, "id": 1, "dialogue": ""}])
    shot_id = episode["shots"][0]["id"]
    resp = client.post(f"/api/v1/shots/{shot_id}/generate-voice", json={})
    assert resp.status_code == 400
    assert "旁白" in resp.json()["detail"]


def test_frozen_line_plan_reader_is_dirty_safe():
    class _Job:
        reference_override = "{not json"
        target_type = "voice"

    assert voice_generation_service.frozen_line_plan(_Job()) is None
    _Job.reference_override = json.dumps({"text": "x", "lines": [{"index": 1}]})
    assert voice_generation_service.frozen_line_plan(_Job()) == [{"index": 1}]


# ------------------------------------------ 8 · 前后端上限口径逐字一致

@pytest.mark.parametrize(
    ("js_name", "py_value"),
    [
        ("FALLBACK_MAX_SFX_TAGS", MAX_SFX_TAGS),
        ("FALLBACK_MAX_AUDIO_LINES", MAX_AUDIO_LINES),
    ],
)
def test_frontend_fallback_limits_match_backend(js_name, py_value):
    source = WORKSPACE_JS.read_text(encoding="utf-8")
    match = re.search(rf"export const {js_name} = (\d+);", source)
    assert match, f"前端缺少 {js_name} 常量（上限必须来自同一口径）"
    assert int(match.group(1)) == py_value, (
        f"{js_name} 前端={match.group(1)} 后端={py_value}：上限漂移会让用户"
        "在界面上永远保存失败"
    )


def test_voice_target_type_constants_match():
    from app.services import enums, image_generation_service
    from app.workers import generation_worker

    # 唯一来源：四个消费方必须完全一致，任何一处改值都会让配音任务的
    # line_plan 静默变成 None（前端再次只能靠猜）。
    assert enums.VOICE_TARGET_TYPE == "voice"
    assert image_generation_service.VOICE_TARGET_TYPE is enums.VOICE_TARGET_TYPE
    assert voice_generation_service.TARGET_TYPE is enums.VOICE_TARGET_TYPE
    assert generation_worker._VOICE_TARGET_TYPE is enums.VOICE_TARGET_TYPE


# --------------------------------------- 9 · 逐行状态必须显式透出失败/取消

@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_line_state_exposes_failure_instead_of_pending(status):
    plan = [{"source_index": 1, "text": "走。"}, {"source_index": 2, "text": "雨停了。"}]
    state = voice_generation_service._line_state(plan, status)
    assert state["status"] == status, "失败/取消必须原样透出，不得被折叠"
    assert state["failed"] is True
    assert state["failed_lines"] == 2
    # 关键：失败时 pending 必须为 0，否则前端会渲染「2 行待生成」掩盖异常分支
    assert state["pending"] == 0


def test_line_state_running_and_completed_are_unchanged():
    plan = [{"source_index": 1, "text": "走。"}, {"source_index": 2, "text": "雨停了。"}]
    running = voice_generation_service._line_state(plan, "running")
    assert running == {
        "total": 2, "done": 0, "pending": 2, "status": "running",
        "failed": False, "failed_lines": 0, "per_line_progress": False,
    }
    completed = voice_generation_service._line_state(plan, "completed")
    assert completed["done"] == 2 and completed["pending"] == 0
    assert completed["failed"] is False
    # 无任务（status=None）不得凭空声称完成，也不得伪造失败
    idle = voice_generation_service._line_state(plan, None)
    assert idle["status"] is None and idle["failed"] is False and idle["pending"] == 2
    assert voice_generation_service._line_state(None, None)["total"] == 0
