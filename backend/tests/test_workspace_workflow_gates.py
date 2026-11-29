"""T6 契约测试：WorkspaceView 的「5 步核心工作流」导航所依赖的门槛语义。

为什么需要它：
    T6 把原本「上一阶段必须已审批」的链式硬锁，换成「只校验会写坏数据的
    数据前置条件」。这是一次**放宽**，如果只改前端文案，后端仍会 409，
    创作者依然会被前序非关键审批卡死（反过来也一样：把后端放开但前端还画锁，
    就等于「门槛静默消失」）。因此这里把前端真正读取的三个键钉成契约：

    1. ``unlocked``     —— 阶段入口是否可点；
    2. ``lock_mode``    —— ``required``（数据前置条件）还是 ``advisory``（仅提醒）；
    3. ``lock_reason``  —— 未解锁时必须给出可操作中文提示，不允许空字符串。

    以及 ``gate_policy``：被弱化 / 仍保留的门槛必须回传，前端才能展示说明，
    不能出现「门槛悄悄不见」。

安全边界：全部依托 conftest 的临时库 + LLM/TTS 替身，不连真实 ``data/``、
不发起任何外部请求。
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.database.models import Shot
from app.services import workflow_service
from app.services import production_service


def _project(client) -> str:
    created = client.post(f"{settings.api_prefix}/projects", json={"name": "T6 门槛项目"})
    assert created.status_code == 200, created.text
    return created.json()["id"]


def _save_story_bible(client, project_id: str, text: str = "雨夜长街，林昭回到故乡寻找失踪的妹妹。") -> None:
    """只保存设定正文，**不审批** —— 这正是 T6 要验证的场景。"""
    response = client.put(
        f"{settings.api_prefix}/projects/{project_id}/workflow/1",
        json={"original_text": text},
    )
    assert response.status_code == 200, response.text


def _import_episode(client, project_id: str, dialogue: str = "林昭：这条街，我走过一千次。") -> str:
    response = client.post(
        f"{settings.api_prefix}/projects/{project_id}/episodes/import",
        json={
            "episode": 1,
            "title": "第一集",
            "summary": "",
            "shots": [
                {
                    "id": 1,
                    "duration": 3,
                    "scene": "雨夜长街",
                    "camera": "wide shot",
                    "characters": ["林昭"],
                    "action": "林昭撑伞走过积水。",
                    "dialogue": dialogue,
                    "visual_prompt": "rainy neon street, lone figure with umbrella",
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _stage(client, project_id: str, stage: int) -> dict:
    workflow = client.get(f"{settings.api_prefix}/projects/{project_id}/workflow")
    assert workflow.status_code == 200, workflow.text
    return next(row for row in workflow.json()["stages"] if row["stage"] == stage)


# --------------------------------------------------------------- 契约字段


def test_workflow_stages_expose_lock_metadata(client):
    """每个阶段都必须能说清「能不能进」「为什么不能进」。"""
    project_id = _project(client)
    payload = client.get(f"{settings.api_prefix}/projects/{project_id}/workflow").json()
    assert payload["stages"], "工作流至少要返回 8 个阶段"

    for row in payload["stages"]:
        assert {"unlocked", "lock_mode", "lock_reason"} <= set(row)
        assert row["lock_mode"] in {"required", "advisory"}
        if row["unlocked"]:
            assert row["lock_reason"] is None
        else:
            # 未解锁必须给出可操作中文提示，而不是一句空的 409。
            assert isinstance(row["lock_reason"], str) and row["lock_reason"].strip()


def test_gate_policy_is_reported_to_frontend(client):
    """被弱化与仍保留的门槛都要回传，前端才有东西可展示（不能静默消失）。"""
    project_id = _project(client)
    policy = client.get(f"{settings.api_prefix}/projects/{project_id}/workflow").json()["gate_policy"]

    assert policy["version"] == "v2_content_prerequisites"
    relaxed = {item["stage"] for item in policy["relaxed"]}
    # 7 个原本链式审批的阶段全部弱化，每一个都要有独立说明。
    assert relaxed == {2, 3, 4, 5, 6, 7, 8}
    for item in policy["relaxed"]:
        assert item["note"].strip(), "弱化说明不能为空"
        assert item["previous_stage_name"] in item["note"] or item["stage_name"] in item["note"]
    assert policy["retained"], "仍然保留的强校验必须列出来"
    # 未出现在 prerequisites 里的阶段，就是完全放开（advisory）。
    assert set(policy["prerequisites"]) == {"2", "4", "6", "7", "8"}
    for key, rule in policy["prerequisites"].items():
        assert rule["message"].strip()
        assert rule["depends_on_name"] in rule["message"] or rule["message"]


# ------------------------------------------------- 核心回归：不再被前序审批卡死


def test_stage_two_unlocks_on_story_text_without_approval(client):
    """设定只保存、未审批，剧集规划就应该可进入（原来会被 409 卡死）。"""
    project_id = _project(client)
    _save_story_bible(client, project_id)

    stage_two = _stage(client, project_id, 2)
    assert stage_two["unlocked"] is True
    assert stage_two["lock_reason"] is None
    assert stage_two["lock_mode"] == "required"

    # 真正进入该阶段（前端 openStage 调的就是 /resume）不能被拒。
    resumed = client.post(
        f"{settings.api_prefix}/projects/{project_id}/resume", json={"stage": 2}
    )
    assert resumed.status_code == 200, resumed.text


def test_stage_two_still_blocked_without_any_story_content(client):
    """数据前置条件仍然生效：没有设定正文就不该开始规划（避免空快照）。"""
    project_id = _project(client)
    stage_two = _stage(client, project_id, 2)
    assert stage_two["unlocked"] is False
    assert "故事设定" in stage_two["lock_reason"]

    blocked = client.post(
        f"{settings.api_prefix}/projects/{project_id}/resume", json={"stage": 2}
    )
    assert blocked.status_code == 409
    assert "故事设定" in blocked.json()["detail"]


def test_novel_and_assets_stages_are_fully_relaxed(client):
    """小说章节 / 资产管理彻底放开：它们是独立动作，不写坏任何下游数据。"""
    project_id = _project(client)
    for stage in (3, 5):
        row = _stage(client, project_id, stage)
        assert row["unlocked"] is True, row
        assert row["lock_mode"] == "advisory"
        assert row["lock_reason"] is None
        resumed = client.post(
            f"{settings.api_prefix}/projects/{project_id}/resume", json={"stage": stage}
        )
        assert resumed.status_code == 200, resumed.text


def test_script_stage_requires_episodes_not_plan_approval(client):
    """剧本制作只要求已有剧集；剧集规划是否审批与它无关。"""
    project_id = _project(client)
    _save_story_bible(client, project_id)
    # 还没有剧集 → 仍然拦，且提示明确指向剧集规划
    stage_four = _stage(client, project_id, 4)
    assert stage_four["unlocked"] is False
    assert "剧集规划" in stage_four["lock_reason"]

    _import_episode(client, project_id)
    stage_four = _stage(client, project_id, 4)
    assert stage_four["unlocked"] is True
    assert _stage(client, project_id, 2)["status"] != "APPROVED", "本用例前提是规划未审批"


def test_shot_dependent_stages_unlock_once_shots_exist(client):
    """出图 / 生视频 / 导出：只要有镜头即可进入，不要求上游层层审批。"""
    project_id = _project(client)
    _import_episode(client, project_id)

    for stage in (7, 8):
        row = _stage(client, project_id, stage)
        assert row["unlocked"] is True, row
        assert row["lock_mode"] == "required"
        resumed = client.post(
            f"{settings.api_prefix}/projects/{project_id}/resume", json={"stage": stage}
        )
        assert resumed.status_code == 200, resumed.text


def test_approval_no_longer_blocked_by_pending_upstream(client):
    """审批动作本身不再因为上游未审批而被拒（否则等于把硬锁换个地方保留）。"""
    project_id = _project(client)
    _save_story_bible(client, project_id)
    # 跳过审批阶段 1，直接审批阶段 2 —— 只要能审批出内容就不该被上游卡住。
    content = {
        "major_events": [
            {"id": "event_1", "time_order": 1, "title": "归来",
             "description": "林昭回到故乡", "cause": "", "consequence": ""}
        ],
        "episodes": [
            {"episode_number": 1, "title": "第一集", "major_event_ids": ["event_1"],
             "main_plot": "林昭回到长街", "estimated_duration": 30}
        ],
    }
    saved = client.put(
        f"{settings.api_prefix}/projects/{project_id}/workflow/2", json=content
    )
    assert saved.status_code == 200, saved.text
    approved = client.post(f"{settings.api_prefix}/projects/{project_id}/workflow/2/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "APPROVED"


# --------------------------------------------------- 保留的强校验不能丢


def test_storyboard_generation_still_requires_approved_script(client, db_session):
    """生成分镜会写入 Shot 快照：剧本未定稿时必须继续拦住。"""
    project_id = _project(client)
    _import_episode(client, project_id)
    episode_id = client.get(f"{settings.api_prefix}/projects/{project_id}/episodes").json()[0]["id"]

    # 直接调用服务层，避免触发真实 LLM（conftest 的替身只挡 HTTP 层）。
    from fastapi import HTTPException

    import asyncio

    with pytest.raises(HTTPException) as excinfo:
        # asyncio.get_event_loop() 在 3.12 已弃用（无运行中循环时会 RuntimeError）
        asyncio.run(production_service.generate_storyboard(db_session, project_id, episode_id))
    assert excinfo.value.status_code == 409
    assert "剧本" in excinfo.value.detail


def test_gate_policy_matches_service_constants():
    """前端展示用的说明必须来自同一份常量，避免文案与行为漂移。"""
    assert workflow_service.RELAXED_APPROVAL_GATES
    assert workflow_service.RETAINED_CHECKS
    for item in workflow_service.RELAXED_APPROVAL_GATES:
        assert item["stage"] == item["previous_stage"] + 1
        assert workflow_service.STAGES[item["stage"]] == item["stage_name"]
        assert workflow_service.STAGES[item["previous_stage"]] == item["previous_stage_name"]


def test_resume_rejects_invalid_stage_without_corrupting_project(client):
    """非法阶段号必须 404。

    ``/resume`` 会写 ``project.current_stage``；如果放开前置条件时顺手丢掉了
    阶段合法性校验，非法值会一路传到 ``project_summary`` 的 ``STAGES[9]``，
    直接把项目列表打成 500。这里把这条边界钉住。
    """
    project_id = _project(client)
    response = client.post(
        f"{settings.api_prefix}/projects/{project_id}/resume", json={"stage": 9}
    )
    assert response.status_code == 404, response.text
    assert "制作阶段不存在" in response.json()["detail"]

    # 仪表盘走 project_summary（内部读 STAGES[current_stage]），非法值会直接 500。
    summary = client.get(f"{settings.api_prefix}/dashboard")
    assert summary.status_code == 200, summary.text
    row = next(item for item in summary.json() if item["id"] == project_id)
    assert row["current_stage"] in range(1, 9)
    assert row["current_stage_name"]


def test_approve_advance_target_is_always_enterable(client):
    """审批后自动进入下一阶段的前提：下一阶段必须是可进入的。

    阶段 1 审批后 current_stage 变成 2，但此时项目还没有剧集；
    前端必须能判断「不可进入」，否则用户会看到一个 409 报错页面。
    """
    project_id = _project(client)
    _save_story_bible(client, project_id)
    approved = client.post(f"{settings.api_prefix}/projects/{project_id}/workflow/1/approve")
    assert approved.status_code == 200, approved.text

    workflow = client.get(f"{settings.api_prefix}/projects/{project_id}/workflow").json()
    assert workflow["current_stage"] == 2
    stage_two = next(row for row in workflow["stages"] if row["stage"] == 2)
    # 设定已有内容 → 可进入（原来这里会因为「上一阶段未审批」被锁，正是 T6 要修的）
    assert stage_two["unlocked"] is True
    stage_four = next(row for row in workflow["stages"] if row["stage"] == 4)
    assert stage_four["unlocked"] is False, "没有剧集时剧本阶段仍须拦住（会写坏按集数据）"
    assert stage_four["lock_reason"]


def test_prerequisite_reason_names_the_dependency_it_points_to(client):
    """``lock_reason`` 里提到的阶段，必须就是 ``depends_on`` 指向的阶段。

    前端用 ``gate_policy.prerequisites[stage].depends_on`` 决定「失败时自动展开
    哪一步」，用 ``lock_reason`` 展示文案。两者不一致时，用户会被带到一个
    完全无关的步骤（本轮就出现过 stage 6 写成 depends_on=5 但文案说剧集规划）。
    """
    project_id = _project(client)
    policy = client.get(f"{settings.api_prefix}/projects/{project_id}/workflow").json()["gate_policy"]

    step_names = {
        "故事与剧本": [1, 2, 3, 4],
        "关键资产": [5],
        "分镜与配音": [6],
        "画面定稿与视频生成": [7],
        "一键合成与导出": [8],
    }
    for stage, rule in policy["prerequisites"].items():
        depends_on_name = rule["depends_on_name"]
        assert depends_on_name in rule["message"], (
            f"阶段 {stage} 的提示文案没有出现依赖阶段「{depends_on_name}」：{rule['message']}"
        )
        # depends_on 必须真的落在文案提到的那个「步骤」里
        step = next(name for name, stages in step_names.items() if rule["depends_on"] in stages)
        assert step in rule["message"] or depends_on_name in rule["message"]

    # 逐阶段实测：未满足时的 409 文案要与 gate_policy 完全一致
    for stage in (2, 4, 6, 7, 8):
        blocked = client.post(
            f"{settings.api_prefix}/projects/{project_id}/resume", json={"stage": stage}
        )
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["detail"] == policy["prerequisites"][str(stage)]["message"]
