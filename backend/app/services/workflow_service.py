import json
from copy import deepcopy
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.config import DEFAULT_VIDEO_MODEL_ID, settings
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



# =====================================================================
# 视频生成模型档案（配置化：换模型 = 改配置，不改业务代码）
# =====================================================================
#: 工作流模板 -> 依赖的 ComfyUI 节点；生成前逐项核对，缺节点时说清「装什么」。
VIDEO_WORKFLOW_TEMPLATES: dict[str, dict] = {
    "ltxv_i2v": {
        "label": "LTX-Video 首帧动画化（image -> video）",
        "architecture": "ltxv",
        "nodes": (
            "CheckpointLoaderSimple", "CLIPLoader", "LoadImage", "LTXVPreprocess",
            "CLIPTextEncode", "LTXVImgToVideo", "LTXVConditioning", "LTXVScheduler",
            "KSamplerSelect", "SamplerCustom", "VAEDecode", "VHS_VideoCombine",
        ),
        "output_node": "13",  # 出片节点：从 history 取视频文件的位置，与工作流同源
    },
    # Wan2.1 I2V：UNET + 文本编码器 + 独立 VAE + CLIP Vision 四件套。
    # 与 LTX 不同，VAE 与视觉编码器是**独立加载节点**，因此档案里必须有
    # vae_name / clip_vision_name，否则提交后只会得到英文的模型缺失堆栈。
    "wan21_i2v": {
        "label": "Wan2.1 图生视频（image -> video，含 CLIP Vision 参考）",
        "architecture": "wan21",
        "nodes": (
            "UNETLoader", "CLIPLoader", "VAELoader", "CLIPVisionLoader", "LoadImage",
            "CLIPVisionEncode", "CLIPTextEncode", "WanImageToVideo", "KSampler",
            "VAEDecode", "VHS_VideoCombine",
        ),
        "output_node": "12",  # 出片节点：VHS_VideoCombine
    },
}

#: 模板 -> 除模型权重外还必须显式登记的附加资产字段。
#:
#: Wan2.1 走 ``VAELoader`` / ``CLIPVisionLoader`` 两个独立加载器，只填 UNET 与文本
#: 编码器时工作流会在「VAE 权重为空」处失败。这里把依赖写成声明式配置，兼容性
#: 校验据此提前拦下「模板换了、档案没补」的半成品配置。
_TEMPLATE_REQUIRED_ASSETS: dict[str, tuple[str, ...]] = {
    "wan21_i2v": ("vae_name", "clip_vision_name"),
}

#: 档案 = 「架构 + 权重 + 编码器 + 采样器 + 步长」的组合；能力取决于整套组合，
#: 只换权重而沿用别的架构的编码器/调度器节点必然报错。默认档案即改造前的链路。
VIDEO_MODEL_CATALOG: dict[str, dict] = {
    "ltxv": {
        "label": "LTX-Video 2B distilled（首帧动画）",
        "architecture": "ltxv",
        "model_name": "ltxv-2b-0.9.8-distilled-fp8.safetensors",
        "model_loader": "CheckpointLoaderSimple",
        "model_input": "ckpt_name",
        "clip_name": "t5xxl_fp8_e4m3fn_scaled.safetensors",
        "clip_type": "ltxv",
        "workflow_template": "ltxv_i2v",
        "sampler": "euler",
        "steps": 8,
        "frame_step": 8,
        "min_steps": 1,
        "max_steps": 24,
        "fps_range": (4, 16),
        "size_range": (256, 768),
        "supported_samplers": ("euler", "uni_pc", "dpmpp_2m"),
    },
    # 云端高画质档用的 Wan2.1 I2V：架构 wan21、编码器 type=wan、uni_pc 20 步、
    # 帧数量化步长 4、1080p 级别的画面尺寸与 8–24fps。VAE / CLIP Vision 是
    # 独立加载节点，权重名一并登记，避免「档案 + 模板」半套配置。
    "wan21": {
        "label": "Wan2.1 I2V 14B（图生视频，uni_pc 20 步）",
        "architecture": "wan21",
        "model_name": "wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors",
        "model_loader": "UNETLoader",
        "model_input": "unet_name",
        "clip_name": "umt5_xxl_fp8_e4m3fn_scaled.safetensors",
        "clip_type": "wan",
        "vae_name": "wan_2.1_vae.safetensors",
        "clip_vision_name": "clip_vision_h.safetensors",
        "workflow_template": "wan21_i2v",
        "sampler": "uni_pc",
        "steps": 20,
        "frame_step": 4,
        "min_steps": 4,
        "max_steps": 40,
        "fps_range": (8, 24),
        "size_range": (480, 1280),
        "supported_samplers": ("uni_pc", "euler", "dpmpp_2m"),
    },
}

#: 架构 -> 合法编码器 type / 可接受的工作流模板（不匹配 = 节点类型全不对）。
_ARCHITECTURE_CLIP_TYPES: dict[str, tuple[str, ...]] = {
    "ltxv": ("ltxv",),
    "wan21": ("wan",),  # Wan2.1 的文本编码器是 UMT5，CLIPLoader.type 必须是 wan
}
_ARCHITECTURE_TEMPLATES: dict[str, tuple[str, ...]] = {
    "ltxv": ("ltxv_i2v",),
    "wan21": ("wan21_i2v",),
}

#: 加载节点 -> 权重清单输入字段。预检按 model_input 取清单、工作流按同一对字段
#: 装权重，错配会「预检通过、提交后英文堆栈」，必须前置拦截。
_LOADER_MODEL_INPUTS: dict[str, str] = {
    "CheckpointLoaderSimple": "ckpt_name",
    "UNETLoader": "unet_name",
    "UnetLoaderGGUF": "unet_name",
}

#: 档案必备字段 -> 允许类型（``bool`` 是 ``int`` 子类，校验时显式排除）。
_PROFILE_FIELDS: dict[str, tuple[type, ...]] = {
    "label": (str,), "architecture": (str,), "model_name": (str,),
    "model_loader": (str,), "model_input": (str,), "clip_name": (str,),
    "clip_type": (str,), "workflow_template": (str,), "sampler": (str,),
    "steps": (int,), "frame_step": (int,), "min_steps": (int,), "max_steps": (int,),
    "fps_range": (tuple, list), "size_range": (tuple, list),
    "supported_samplers": (tuple, list),
}
_RANGE_FIELDS = ("fps_range", "size_range")

#: 档案里的**可选**资产字段（独立 VAE / CLIP Vision 权重）。只在模板确实用到时
#: 才必须非空；空值绝不静默当成「用默认权重」交给 ComfyUI。
_OPTIONAL_ASSET_FIELDS: tuple[str, ...] = ("vae_name", "clip_vision_name")


def video_model_options() -> list[dict]:
    """可选档案列表（供设置页/错误提示展示）。一律 ``.get`` 兜底：本函数也会被
    「未知档案」错误路径调用，按下标取会让报错信息本身再炸一次 KeyError。"""
    return [
        {
            "id": model_id,
            "label": p.get("label") or model_id,
            "architecture": p.get("architecture") or "",
            "model_name": p.get("model_name") or "",
            "clip_name": p.get("clip_name") or "",
            "clip_type": p.get("clip_type") or "",
            "workflow_template": p.get("workflow_template") or "",
            "sampler": p.get("sampler") or "",
            "default_steps": p.get("steps") or 0,
            "frame_step": p.get("frame_step") or 0,
            # 可选资产：独立 VAE / CLIP Vision 加载器用的权重，没有就返回空串
            "vae_name": p.get("vae_name") or "",
            "clip_vision_name": p.get("clip_vision_name") or "",
        }
        for model_id, p in VIDEO_MODEL_CATALOG.items()
    ]


def video_profile_field_issues(profile: dict) -> list[str]:
    """档案字段是否**齐全且类型正确**：结构不全时返回中文说明而不是抛 ``KeyError``
    （作者看不懂英文 500，也定位不到该改什么）。建任务前与提交前都要用。"""
    if not isinstance(profile, dict):
        return ["视频模型档案必须是字典结构；请检查 VIDEO_MODEL_CATALOG 或任务快照中的模型档案"]
    issues: list[str] = []
    missing = [name for name in _PROFILE_FIELDS if name not in profile]
    if missing:
        issues.append(
            "档案缺少字段：" + "、".join(missing)
            + "。请在 workflow_service.VIDEO_MODEL_CATALOG 中补齐该档案后重试"
        )
    for name, expected in _PROFILE_FIELDS.items():
        if name not in profile:
            continue
        value = profile[name]
        if isinstance(value, bool) or not isinstance(value, expected):
            wanted = " / ".join(sorted({item.__name__ for item in expected}))
            issues.append(f"档案字段 {name} 的类型应为 {wanted}，当前为 {type(value).__name__}")
    for name in _RANGE_FIELDS:
        value = profile.get(name)
        if isinstance(value, (tuple, list)) and len(value) != 2:
            issues.append(f"档案字段 {name} 必须是「下限, 上限」两个数，当前为 {value!r}")
    samplers = profile.get("supported_samplers")
    if isinstance(samplers, (tuple, list)) and not samplers:
        issues.append("档案字段 supported_samplers 不能为空；请登记该模型验证过的采样器")
    return issues


def resolve_video_profile(overrides: dict | None = None) -> dict:
    """合并「档案默认值 + 配置覆盖」成可冻结的档案（overrides > settings > 档案）。

    未知档案 id 直接抛可操作中文错误并列出可选项，绝不默默退回默认模型——
    作者以为换成 Wan、成片却是 LTX，属于最坏的静默降级。
    """
    overrides = dict(overrides or {})
    model_id = (overrides.get("model_id") or settings.video_model_id or DEFAULT_VIDEO_MODEL_ID).strip()
    profile = VIDEO_MODEL_CATALOG.get(model_id)
    if profile is None:
        available = "、".join(f"{i['id']}（{i['label']}）" for i in video_model_options())
        raise HTTPException(
            status_code=400,
            detail=f"未知的视频模型档案：{model_id}。可选：{available}。"
            "请修改 VIDEO_MODEL_ID，或在 workflow_service.VIDEO_MODEL_CATALOG 注册新档案",
        )
    # 结构校验必须早于字段读取，否则漏字段只会变成英文 KeyError 500。
    field_issues = video_profile_field_issues(profile)
    if field_issues:
        raise HTTPException(
            status_code=400,
            detail=f"视频模型档案 {model_id} 定义不完整或类型错误：" + "；".join(field_issues)
            + "。修正登记后重试",
        )

    def pick(key: str, setting: str) -> str:
        return str(overrides.get(key) or getattr(settings, setting, "") or profile[key])

    resolved = {
        "model_id": model_id,
        "label": profile["label"],
        "architecture": profile["architecture"],
        "model_name": pick("model_name", "video_model_name"),
        "model_loader": profile["model_loader"],
        "model_input": profile["model_input"],
        "clip_name": pick("clip_name", "video_clip_name"),
        "clip_type": pick("clip_type", "video_clip_type"),
        "workflow_template": pick("workflow_template", "video_workflow_template"),
        "sampler": pick("sampler", "video_sampler"),
        "steps": int(overrides.get("steps") or settings.video_steps or profile["steps"]),
        "frame_step": int(overrides.get("frame_step") or settings.video_frame_step or profile["frame_step"]),
        "min_steps": profile["min_steps"],
        "max_steps": profile["max_steps"],
        "fps_range": profile["fps_range"],
        "size_range": profile["size_range"],
        "supported_samplers": profile["supported_samplers"],
    }
    # 可选资产（独立 VAE / CLIP Vision 权重）：overrides > settings > 档案。
    # 三处都没有就保持「不存在」，由兼容性校验按模板要求决定是否拦下——
    # 绝不用 ComfyUI 的默认权重顶替（那是最隐蔽的静默降级）。
    for key, setting in (
        ("vae_name", "video_vae_name"),
        ("clip_vision_name", "video_clip_vision_name"),
    ):
        value = str(
            overrides.get(key) or getattr(settings, setting, "") or profile.get(key) or ""
        ).strip()
        if value:
            resolved[key] = value
    # 「模型版本」= 决定成片外观的全部要素的可读摘要，冻结进任务快照。
    # 独立 VAE / CLIP Vision 权重同样影响成片外观，登记了就必须出现在摘要里，
    # 否则「换了 VAE 但版本号不变」会让成片无法回溯。
    resolved["model_version"] = (
        f"{resolved['model_id']}/{resolved['architecture']}:{resolved['model_name']}"
        f"@{resolved['clip_name']}+{resolved['clip_type']}"
        + "".join(
            f"+{key}={resolved[key]}" for key in _OPTIONAL_ASSET_FIELDS if resolved.get(key)
        )
        + f"|{resolved['workflow_template']}|{resolved['sampler']}|{resolved['steps']}step"
    )
    return resolved


def video_parameter_issues(profile: dict, *, steps: int, fps: int, width: int, height: int) -> list[str]:
    """核对参数与模型能力。任何一条都**不**自动修正，只返回中文说明，避免
    「作者要 20 步、实际跑 8 步」的静默截断（项目红线禁止）。"""
    # 结构性问题优先返回：能力校验按下标取区间/上限，快照残缺时会抛 KeyError。
    issues: list[str] = video_profile_field_issues(profile)
    if issues:
        return issues
    if steps > profile["max_steps"]:
        issues.append(
            f"{profile['label']} 最多支持 {profile['max_steps']} 步，本次请求 {steps} 步；"
            f"请把步数调到 {profile['min_steps']}–{profile['max_steps']}"
        )
    if steps < profile["min_steps"]:
        issues.append(
            f"{profile['label']} 至少需要 {profile['min_steps']} 步，本次请求 {steps} 步；"
            "步数过低会得到全噪声或静止画面"
        )
    low, high = profile["fps_range"]
    if not low <= fps <= high:
        issues.append(f"{profile['label']} 支持的帧率范围是 {low}–{high} fps，本次为 {fps} fps")
    size_low, size_high = profile["size_range"]
    for name, value in (("宽度", width), ("高度", height)):
        if not size_low <= value <= size_high:
            issues.append(
                f"{profile['label']} 支持的{name}范围是 {size_low}–{size_high} px，本次为 {value} px"
            )
    return issues


def video_compatibility_issues(profile: dict) -> list[str]:
    """检查档案自身的架构 / 模板 / 编码器 / 采样器是否互相兼容——「配置被改错」
    的唯一拦截点：架构与模板不匹配时节点类型全不对，提交只会拿到英文堆栈。"""
    issues: list[str] = video_profile_field_issues(profile)
    if issues:
        return issues
    architecture, template = profile["architecture"], profile["workflow_template"]

    allowed_templates = _ARCHITECTURE_TEMPLATES.get(architecture, ())
    if template not in VIDEO_WORKFLOW_TEMPLATES:
        known = "、".join(VIDEO_WORKFLOW_TEMPLATES) or "（无）"
        issues.append(f"未知的视频工作流模板：{template}。可选：{known}。请修改 VIDEO_MODEL_WORKFLOW_TEMPLATE")
    elif template not in allowed_templates:
        allowed = "、".join(allowed_templates) or "（无）"
        issues.append(
            f"工作流模板 {template} 与模型架构 {architecture} 不匹配；"
            f"{architecture} 架构只能使用：{allowed}"
        )

    allowed_clip_types = _ARCHITECTURE_CLIP_TYPES.get(architecture, ())
    if allowed_clip_types and profile["clip_type"] not in allowed_clip_types:
        issues.append(
            f"文本编码器 type={profile['clip_type']} 与模型架构 {architecture} 不匹配；"
            f"该架构要求 CLIPLoader.type 为：{'、'.join(allowed_clip_types)}"
            "（请修改 VIDEO_MODEL_CLIP_TYPE）"
        )

    if profile["sampler"] not in profile["supported_samplers"]:
        issues.append(
            f"采样器 {profile['sampler']} 未经该模型档案验证；{profile['label']} 支持："
            f"{'、'.join(profile['supported_samplers'])}（请修改 VIDEO_MODEL_SAMPLER）"
        )

    if profile["frame_step"] < 1:
        issues.append(
            f"帧数量化步长 {profile['frame_step']} 无效（必须为正整数，请修改 VIDEO_MODEL_FRAME_STEP）"
        )

    # 模板声明的附加资产（Wan2.1 的独立 VAE / CLIP Vision）：缺省级视为配置错误。
    # 「留空就用 ComfyUI 默认权重」是被明令禁止的静默降级，必须提前拦下。
    # 注意：这里**不**比对模板自带的 ``architecture`` 标注。历史上同一套节点骨架
    # 允许被不同架构复用（例如用 ltxv_i2v 骨架验证新档案），权威映射是
    # ``_ARCHITECTURE_TEMPLATES``，模板上的 architecture 仅作展示用途。
    for asset in _TEMPLATE_REQUIRED_ASSETS.get(template, ()):
        value = profile.get(asset)
        if not isinstance(value, str) or not value.strip():
            label = {"vae_name": "VAE 权重", "clip_vision_name": "CLIP Vision 权重"}.get(asset, asset)
            issues.append(
                f"工作流模板 {template} 需要 {label}，但档案 {profile.get('model_id') or profile['label']} "
                f"没有登记 {asset}；请在 VIDEO_MODEL_CATALOG 补齐该字段（留空不等于用默认权重）"
            )

    loader = profile["model_loader"]
    expected_input = _LOADER_MODEL_INPUTS.get(loader)
    if expected_input is None:
        issues.append(
            f"未知的视频模型加载节点：{loader}。可选：{'、'.join(_LOADER_MODEL_INPUTS) or '（无）'}。"
            "请在 workflow_service.VIDEO_MODEL_CATALOG 中登记该加载节点后重试"
        )
    elif profile["model_input"] != expected_input:
        issues.append(
            f"模型加载节点 {loader} 的权重输入字段应为 {expected_input}，"
            f"当前配置为 {profile['model_input']}；"
            "两者不一致会导致预检与实际装载查的不是同一个模型清单"
        )
    return issues


def plan_video_frames(duration: float, fps: int, frame_step: int) -> dict:
    """秒数 -> 模型可接受的帧数（``frame_step * n + 1``）与**真实**时长。

    步长由档案给出（LTX 为 8），不再写死在业务代码里；真实时长一并返回，
    避免界面报一个数、成片却是另一个数。
    """
    if frame_step < 1:
        raise HTTPException(
            status_code=400,
            detail=f"帧数量化步长无效：{frame_step}；请把 VIDEO_MODEL_FRAME_STEP 设为正整数",
        )
    seconds = float(duration)
    # 最少一个「1 + step」单元，否则模型拿不到首帧条件所需的最短序列。
    frames = max(1 + frame_step, frame_step * round((seconds * fps - 1) / frame_step) + 1)
    return {
        "frames": frames,
        "fps": int(fps),
        "duration": round(seconds, 3),
        "actual_duration": round(frames / fps, 3),
        "frame_step": int(frame_step),
    }


def video_profile_snapshot(profile: dict) -> dict:
    """冻结进任务快照的模型字段（只读副本，建任务后不再受配置变更影响）。"""
    frozen = deepcopy(dict(profile))
    for key in ("fps_range", "size_range", "supported_samplers"):
        frozen[key] = list(profile[key])  # tuple -> list：JSON 可序列化，且不共享可变对象
    return frozen
