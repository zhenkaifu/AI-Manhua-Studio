import json
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.database.models import (
    ApprovalRecord,
    Asset,
    Character,
    Episode,
    ProductionRevision,
    ProductionState,
    Project,
    Scene,
    Shot,
    ShotImage,
)

STAGES = {
    1: "故事设定",
    2: "剧集规划",
    3: "小说章节",
    4: "剧本制作",
    5: "资产管理",
    6: "分镜制作",
    7: "图像生成与审核",
    8: "视频制作就绪",
}
ACTIVE_STATES = {"IN_PROGRESS", "AI_GENERATING", "REVIEW_REQUIRED", "NEEDS_REVISION", "FAILED"}

#: 仍然强制锁定的阶段门槛：**只保留会写坏数据的前置条件**。
#:
#: 设计取舍（对应 README「保留人工定稿，削减多余卡点」）：
#:   * 门禁只检查「上游是否已有内容」，**不再要求上一阶段「已人工审批」**。
#:     链式审批硬锁会让创作者只想补写一集剧本时，被前面的分集规划审批卡死；
#:     而剧本、剧集列表等本身带 revision 版本记录，误改可回退，不需要锁兜底。
#:   * 真正会写坏数据的任务（提取资产、生成分镜、出图、生视频、整集导出）
#:     仍要求上游对象存在，否则任务会写入空快照或产出无意义的成片，
#:     所以这些阶段继续保留「上游内容必须存在」的 required 门槛。
#:
#: dict 结构：stage -> (依赖类型, 依赖阶段, 未满足时的可操作中文提示)
#:   * ``content``：上游阶段的全局内容必须非空；
#:   * ``episodes``：项目下必须已经存在剧集（剧本 / 分镜按集编写）；
#:   * ``shots``：项目下必须已经存在镜头记录。
#:
#: 刻意**不**出现在这张表里的阶段（即完全放开，属 advisory）：
#:   * 3 小说章节：导入原著是独立动作，不读也不写任何下游对象；
#:   * 5 资产管理：角色 / 场景档案可随时增删，真正的把关在「审批资产」时的
#:     参考图校验与「从剧本提取资产」时的已审批剧本提示。
STAGE_PREREQUISITES: dict[int, tuple[str, int, str]] = {
    2: ("content", 1, "请先在「故事与剧本 · 故事设定」输入或上传故事设定，再规划剧集"),
    4: ("episodes", 2, "请先在「故事与剧本 · 剧集规划」生成或录入剧集，剧本按集编写"),
    6: ("episodes", 2, "请先在「故事与剧本 · 剧集规划」生成或录入剧集，分镜按集生成"),
    7: ("shots", 6, "请先在「分镜与配音 · 分镜制作」保存镜头，出图需要真实镜头与台词"),
    8: ("shots", 6, "请先在「分镜与配音 · 分镜制作」保存镜头，生视频与整集成片需要镜头"),
}

#: 被弱化的审批门槛说明（前端必须展示，不允许静默消失）。
#: 每条都写明「原来卡在哪里」「现在靠什么保证安全」「是否仍依赖上游内容」，
#: 并且**逐字使用** ``STAGES`` 里的阶段名，方便和左侧导航一一对应。
RELAXED_APPROVAL_GATES: list[dict] = [
    {
        "stage": 2, "stage_name": STAGES[2], "previous_stage": 1,
        "previous_stage_name": STAGES[1], "still_requires_data": True,
        "note": "「剧集规划」不再要求先审批「故事设定」：设定一有内容就能规划，"
                "改动写入规划版本记录，随时可回退。",
    },
    {
        "stage": 3, "stage_name": STAGES[3], "previous_stage": 2,
        "previous_stage_name": STAGES[2], "still_requires_data": False,
        "note": "「小说章节」完全放开：不再要求先审批「剧集规划」，可直接导入原著，"
                "章节按版本追加，不会覆盖已导入原文。",
    },
    {
        "stage": 4, "stage_name": STAGES[4], "previous_stage": 3,
        "previous_stage_name": STAGES[3], "still_requires_data": True,
        "note": "「剧本制作」不再要求先审批「小说章节」：只要求项目里已有剧集，"
                "每集剧本独立保存与审批，且都有历史版本。",
    },
    {
        "stage": 5, "stage_name": STAGES[5], "previous_stage": 4,
        "previous_stage_name": STAGES[4], "still_requires_data": False,
        "note": "「资产管理」完全放开：不再要求先审批「剧本制作」，角色 / 场景档案"
                "可随时维护；「从剧本提取资产」仍会提示需要已审批的剧本。",
    },
    {
        "stage": 6, "stage_name": STAGES[6], "previous_stage": 5,
        "previous_stage_name": STAGES[5], "still_requires_data": True,
        "note": "「分镜制作」不再要求先审批「资产管理」：配角与背景交给模型即时生成，"
                "只有跨镜头一致的主角 / 核心场景才需要先建档案；"
                "但「生成分镜」仍需本集剧本已审批，避免基于未定稿剧本返工。",
    },
    {
        "stage": 7, "stage_name": STAGES[7], "previous_stage": 6,
        "previous_stage_name": STAGES[6], "still_requires_data": True,
        "note": "「图像生成与审核」不再要求先审批「分镜制作」：有镜头即可出候选图，"
                "定稿图片仍由你逐镜头人工选择。",
    },
    {
        "stage": 8, "stage_name": STAGES[8], "previous_stage": 7,
        "previous_stage_name": STAGES[7], "still_requires_data": True,
        "note": "「视频制作就绪」不再要求先审批「图像生成与审核」：有镜头即可生视频 / "
                "导出成片，缺定稿图的镜头会降级为定稿图定格并在体检里提示。",
    },
]

#: 仍然保留的强校验（不是链式审批，而是会产出无效数据的关卡）。
RETAINED_CHECKS: list[str] = [
    "生成分镜要求本集剧本已人工审批，避免基于未定稿剧本返工",
    "审批资产要求主要角色 / 核心场景都有参考图",
    "审批图像审核要求每个镜头都有你选定的定稿图",
    "整集导出前做素材体检，缺镜头或缺配音会明确报错而不是静默成片",
    "同一集不允许并排第二个导出任务，避免成片互相覆盖",
]


def utcnow():
    return datetime.now(timezone.utc)


def content(state: ProductionState) -> dict:
    return json.loads(state.content_json or "{}")


def lock_mode(stage: int) -> str:
    """``required`` 表示存在会写坏数据的前置条件；``advisory`` 表示仅提醒。"""
    return "required" if stage in STAGE_PREREQUISITES else "advisory"


def lock_reason(db: Session, project_id: str, stage: int) -> str | None:
    """返回未满足前置条件时的可操作中文提示；满足时返回 ``None``。"""
    rule = STAGE_PREREQUISITES.get(stage)
    if not rule:
        return None
    kind, depends_on, message = rule
    if kind in ("episodes", "shots"):
        episode_ids = [row[0] for row in db.query(Episode.id).filter(Episode.project_id == project_id).all()]
        if not episode_ids:
            return message
        if kind == "episodes":
            return None
        if db.query(Shot).filter(Shot.episode_id.in_(episode_ids)).count():
            return None
        return message
    upstream = get_state(db, project_id, depends_on, create=False)
    if upstream is not None and content(upstream):
        return None
    return message


def state_out(state: ProductionState, unlocked: bool = True, reason: str | None = None) -> dict:
    return {
        "id": state.id,
        "project_id": state.project_id,
        "episode_id": state.episode_id,
        "stage": state.stage,
        "stage_name": STAGES[state.stage],
        "status": state.status,
        "content": content(state),
        "version": state.version,
        "outdated": state.outdated,
        "approved_at": state.approved_at,
        "updated_at": state.updated_at,
        "unlocked": unlocked,
        # 被弱化 / 保留的门槛必须在 UI 上说得清楚，不能静默消失。
        "lock_mode": lock_mode(state.stage),
        "lock_reason": reason,
    }


def get_project(db: Session, project_id: str) -> Project:
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    return project


def get_state(
    db: Session, project_id: str, stage: int, episode_id: str | None = None,
    create: bool = True,
) -> ProductionState | None:
    if stage not in STAGES:
        raise HTTPException(404, "制作阶段不存在")
    query = db.query(ProductionState).filter(
        ProductionState.project_id == project_id,
        ProductionState.stage == stage,
    )
    query = query.filter(ProductionState.episode_id == episode_id) if episode_id else query.filter(ProductionState.episode_id.is_(None))
    state = query.order_by(ProductionState.created_at).first()
    if not state and create:
        get_project(db, project_id)
        state = ProductionState(project_id=project_id, stage=stage, episode_id=episode_id)
        db.add(state)
        db.commit()
        db.refresh(state)
    return state


def is_unlocked(db: Session, project_id: str, stage: int) -> bool:
    """阶段是否可进入。

    v2 起不再要求上一阶段已审批：只检查 ``STAGE_PREREQUISITES`` 里的
    数据前置条件（上游内容存在 / 已有镜头）。这样创作者可以在剧集规划
    未审批时直接补写某集剧本，同时不会产出任何坏数据。
    """
    if stage == 1:
        return True
    if stage not in STAGES:
        return False
    return lock_reason(db, project_id, stage) is None


def require_unlocked(db: Session, project_id: str, stage: int):
    # 非法阶段号仍要 404：否则 /resume 会把 project.current_stage 写成 9，
    # 之后 project_summary 里的 STAGES[9] 会直接 KeyError。
    if stage not in STAGES:
        raise HTTPException(404, "制作阶段不存在")
    reason = lock_reason(db, project_id, stage)
    if reason:
        raise HTTPException(409, reason)


def touch_project(db: Session, project_id: str, stage: int | None = None):
    project = get_project(db, project_id)
    project.updated_at = utcnow()
    if stage is not None:
        project.current_stage = stage
    db.commit()


def invalidate_downstream(db: Session, project_id: str, stage: int, episode_id: str | None):
    query = db.query(ProductionState).filter(
        ProductionState.project_id == project_id,
        ProductionState.stage > stage,
    )
    if episode_id:
        query = query.filter((ProductionState.episode_id == episode_id) | (ProductionState.episode_id.is_(None)))
    for downstream in query.all():
        if downstream.status != "NOT_STARTED":
            downstream.status = "NEEDS_REVISION"
        downstream.outdated = True
        downstream.approved_at = None
    if stage in (4, 6) and episode_id:
        for shot in db.query(Shot).filter(Shot.episode_id == episode_id).all():
            shot.production_outdated = True


def save_content(
    db: Session, project_id: str, stage: int, data: dict,
    episode_id: str | None = None, note: str = "手动保存",
    review_required: bool = False,
) -> dict:
    state = get_state(db, project_id, stage, episode_id)
    was_approved = state.status == "APPROVED"
    if state.content_json and state.content_json != "{}":
        db.add(ProductionRevision(
            state_id=state.id,
            revision_number=state.version,
            content_json=state.content_json,
            note=note,
        ))
        state.version += 1
    state.content_json = json.dumps(data, ensure_ascii=False)
    state.outdated = False
    state.approved_at = None
    state.status = "REVIEW_REQUIRED" if review_required else ("NEEDS_REVISION" if was_approved else "IN_PROGRESS")
    if was_approved:
        invalidate_downstream(db, project_id, stage, episode_id)
    project = get_project(db, project_id)
    project.current_stage = stage
    project.updated_at = utcnow()
    if episode_id:
        project.last_active_episode_id = episode_id
    db.commit()
    db.refresh(state)
    if stage > 4:
        global_state = get_state(db, project_id, stage)
        if global_state.status == "APPROVED":
            global_state.status = "NEEDS_REVISION"
            global_state.approved_at = None
            global_state.outdated = True
            db.commit()
    return state_out(state, is_unlocked(db, project_id, stage), lock_reason(db, project_id, stage))


def set_status(db: Session, project_id: str, stage: int, status: str, episode_id: str | None = None):
    state = get_state(db, project_id, stage, episode_id)
    state.status = status
    state.updated_at = utcnow()
    db.commit()


def approve(db: Session, project_id: str, stage: int, episode_id: str | None = None, note: str | None = None) -> dict:
    # 审批本身就是人工把关动作：这里只确认「有内容可审批」，
    # 不再因为上游未审批而拒绝，否则等于把链式硬锁换个地方保留下来。
    state = get_state(db, project_id, stage, episode_id)
    if not content(state):
        raise HTTPException(409, "当前阶段还没有可审批的内容")
    if episode_id:
        state.status = "APPROVED"
        state.outdated = False
        state.approved_at = utcnow()
    global_state = get_state(db, project_id, stage)
    global_state.status = "APPROVED"
    global_state.content_json = state.content_json if not episode_id else json.dumps({"last_approved_episode_id": episode_id})
    global_state.outdated = False
    global_state.approved_at = utcnow()
    for item in {state, global_state}:
        db.add(ApprovalRecord(
            project_id=project_id, episode_id=item.episode_id, stage=stage,
            version=item.version, note=note,
        ))
    next_state = get_state(db, project_id, min(8, stage + 1)) if stage < 8 else None
    if next_state and next_state.status == "NOT_STARTED":
        next_state.status = "IN_PROGRESS"
    project = get_project(db, project_id)
    project.current_stage = min(8, stage + 1)
    project.updated_at = utcnow()
    if episode_id:
        project.last_active_episode_id = episode_id
    db.commit()
    return state_out(state, True)


def reject(db: Session, project_id: str, stage: int, episode_id: str | None = None, note: str | None = None):
    state = get_state(db, project_id, stage, episode_id)
    state.status = "NEEDS_REVISION"
    state.approved_at = None
    db.add(ApprovalRecord(project_id=project_id, episode_id=episode_id, stage=stage, version=state.version, action="rejected", note=note))
    db.commit()
    return state_out(state, is_unlocked(db, project_id, stage), lock_reason(db, project_id, stage))


def project_workflow(db: Session, project_id: str) -> dict:
    project = get_project(db, project_id)
    states = [
        state_out(
            get_state(db, project_id, stage),
            is_unlocked(db, project_id, stage),
            lock_reason(db, project_id, stage),
        )
        for stage in STAGES
    ]
    return {
        "project_id": project_id,
        "current_stage": project.current_stage,
        "last_active_episode_id": project.last_active_episode_id,
        "stages": states,
        # 门槛弱化 / 保留项必须回传给前端展示，避免「静默消失」。
        "gate_policy": {
            "version": "v2_content_prerequisites",
            "relaxed": RELAXED_APPROVAL_GATES,
            "retained": RETAINED_CHECKS,
            "prerequisites": {
                str(stage): {
                    "depends_on": rule[1],
                    "depends_on_name": STAGES[rule[1]],
                    "kind": rule[0],
                    "message": rule[2],
                }
                for stage, rule in STAGE_PREREQUISITES.items()
            },
        },
    }


def project_summary(db: Session, project: Project) -> dict:
    states = db.query(ProductionState).filter(ProductionState.project_id == project.id, ProductionState.episode_id.is_(None)).all()
    approved = [s.stage for s in states if s.status == "APPROVED"]
    current = next((s for s in states if s.status in ACTIVE_STATES), None)
    cover = (
        db.query(ShotImage).join(Shot, Shot.id == ShotImage.shot_id)
        .join(Episode, Episode.id == Shot.episode_id)
        .filter(Episode.project_id == project.id, ShotImage.is_selected.is_(True))
        .order_by(ShotImage.created_at.desc()).first()
    )
    return {
        "id": project.id,
        "name": project.name,
        "description": project.description,
        "novel_name": project.novel_name,
        "visual_style": project.visual_style,
        "created_at": project.created_at,
        "updated_at": project.updated_at,
        "current_stage": project.current_stage,
        "current_stage_name": STAGES[project.current_stage],
        "last_completed_stage": max(approved) if approved else 0,
        "status": "已完成制作准备" if 8 in approved else ("制作中" if states else "尚未开始"),
        "progress": round(len(set(approved)) / 8 * 100),
        "episode_count": db.query(Episode).filter(Episode.project_id == project.id).count(),
        "character_count": db.query(Character).filter(Character.project_id == project.id).count(),
        "scene_count": db.query(Scene).filter(Scene.project_id == project.id).count(),
        "cover_asset_id": cover.asset_id if cover else None,
        "last_active_episode_id": project.last_active_episode_id,
    }


def dashboard(db: Session) -> list[dict]:
    rows = db.query(Project).order_by(Project.updated_at.desc()).all()
    return [project_summary(db, p) for p in rows]


def revisions(db: Session, state_id: str) -> list[dict]:
    rows = db.query(ProductionRevision).filter(ProductionRevision.state_id == state_id).order_by(ProductionRevision.revision_number.desc()).all()
    return [{"id": r.id, "revision_number": r.revision_number, "content": json.loads(r.content_json), "note": r.note, "created_at": r.created_at} for r in rows]
