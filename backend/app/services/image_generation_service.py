import asyncio
import json
import random
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.profiles import freeze_profile_snapshot
from app.database.models import (
    Asset,
    Character,
    Episode,
    GenerationJob,
    Prop,
    Project,
    Scene,
    Shot,
    ShotImage,
)
from app.services import asset_service, entity_linker, prompt_builder
from app.services.episode_service import get_shot
#: 配音任务标记的**唯一来源**（零依赖模块，不会形成 import 循环）。
#: 配音侧 ``TARGET_TYPE`` 与 worker 的本地常量都指向它，改值只需改一处。
from app.services.enums import VOICE_TARGET_TYPE

DEFAULT_WIDTH = 512
DEFAULT_HEIGHT = 288  # 24 GB 统一内存默认使用轻量 16:9 分镜
DEFAULT_STEPS = 4
DEFAULT_VARIATIONS = 1
DEFAULT_IMAGE_MODEL = "fast:sd15:AOM3A1_orangemixs.safetensors"


def _default_steps(model_name: str | None) -> int:
    if (model_name or "").startswith("checkpoint:sdxl_turbo:"):
        return 4
    return 24 if (model_name or "").startswith("checkpoint:") else DEFAULT_STEPS


class GenerationCancelled(Exception):
    """用户主动停止，不作为失败任务自动重试。"""


def _project_style(db: Session, project_id: str) -> str:
    project = db.get(Project, project_id)
    return project.visual_style if project else prompt_builder.DEFAULT_STYLE


def _reference_snapshot(context: dict) -> str:
    """任务创建时冻结参考图身份，切换模型或继续排队都不会改变上游内容。"""
    characters = [c.get("reference_asset_id") for c in context.get("characters", []) if c.get("reference_asset_id")]
    scene = context.get("scene") or {}
    scenes = [scene.get("reference_asset_id")] if scene.get("reference_asset_id") else []
    # Omni 最多三张：保留最多两个角色，并给核心场景留一个位置。
    return json.dumps({"character": characters[:2], "scene": scenes[:1]}, ensure_ascii=False)


def _freeze_profile(profile_id: str | None) -> dict | None:
    """建任务时把算力/模型 Profile 冻结成快照（``None`` 表示调用方未指定档位）。

    必须在 ``db.add`` **之前**完成校验：未知档位名 / 参数越界时
    ``profiles.freeze_profile_snapshot`` 直接抛中文 ``HTTPException(400)``，
    因此绝不会先写一条脏任务再失败。冻结结果整份写进 ``reference_override``，
    排队期间切全局 ``PROFILE_NAME`` 或改环境变量都不会让已提交任务漂移。
    """
    if profile_id is None:
        return None
    return freeze_profile_snapshot(profile_id)


def _reference_override(
    context: dict | None = None,
    character_ids: list[str] | None = None,
    scene_ids: list[str] | None = None,
    snapshot: dict | None = None,
) -> str:
    """组装冻结用的 ``reference_override`` JSON（参考图 + Profile 快照）。

    ``_reference_summary`` 与前端只读 ``character`` / ``scene`` 两个键，
    因此多出的 ``profile_snapshot`` 键不会破坏既有输出契约。
    """
    if context is not None:
        refs = json.loads(_reference_snapshot(context))
    else:
        refs = {"character": character_ids or [], "scene": scene_ids or []}
    if isinstance(snapshot, dict):
        refs["profile_snapshot"] = snapshot
    return json.dumps(refs, ensure_ascii=False)


def _job_profile_snapshot(job: GenerationJob) -> dict | None:
    """取任务里冻结的成套档位快照（改造前/未指定档位的任务返回 ``None``）。"""
    if not job.reference_override:
        return None
    try:
        refs = json.loads(job.reference_override)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(refs, dict):
        return None
    snapshot = refs.get("profile_snapshot")
    return snapshot if isinstance(snapshot, dict) else None


def _profile_summary(job: GenerationJob) -> dict | None:
    """任务冻结的档位摘要（前端据此展示「这条任务用的是哪一档」）。

    只给展示必需的浅层字段：``_job_out`` 里塞整份快照会把交付规格等内部信息
    全铺到列表接口上，既臃肿又容易被误当成可写字段。
    """
    snapshot = _job_profile_snapshot(job)
    if snapshot is None:
        return None
    return {
        "id": snapshot.get("name") or snapshot.get("profile_name"),
        "label": snapshot.get("label"),
        "image_model": snapshot.get("image_model"),
        "video_steps": snapshot.get("video_steps"),
        "width": snapshot.get("width"),
        "height": snapshot.get("height"),
        "fps": snapshot.get("fps"),
    }


def _frozen_image_model(job: GenerationJob) -> str | None:
    """从任务快照取回建任务时冻结的图像模型（没有快照则返回 ``None``）。

    执行期只认这份快照：排队期间改全局 Profile / ``IMAGE_MODEL`` 环境变量
    都不影响已提交任务，参数语义零漂移。
    """
    snapshot = _job_profile_snapshot(job)
    if snapshot is None:
        return None
    model = snapshot.get("image_model")
    return model if isinstance(model, str) and model else None


def _resolve_model_name(snapshot: dict | None, model_name: str | None) -> str | None:
    """确定本次任务使用的图像模型：未指定档位则原样返回调用方入参。

    指定档位时以快照里的 ``image_model`` 为准；若调用方**同时**显式传了另一个
    模型名，两者矛盾必须报中文 400 —— 无论取哪一个，都会让「档位」或「入参」
    其中一方被静默忽略，这正是本项目禁止的静默行为。
    """
    if snapshot is None:
        return model_name
    frozen = snapshot.get("image_model")
    if model_name and frozen and model_name != frozen:
        raise HTTPException(
            status_code=400,
            detail=(
                f"模型 {model_name} 与算力/模型 Profile "
                f"{snapshot.get('name') or snapshot.get('profile_name')} 登记的 {frozen} 不一致；"
                "请从两者中选定一个后重试（不会静默忽略其中任意一项）"
            ),
        )
    return frozen or model_name


#: 图像生成参数的硬边界：指定 Profile 时越界**直接 400**，绝不静默截断成别的值。
_IMAGE_STEPS_RANGE = (1, 40)
_IMAGE_SIZE_RANGE = (64, 2048)
_IMAGE_SIZE_STEP = 8
_IMAGE_VARIATIONS_RANGE = (1, 4)
_IMAGE_UPSCALE_RANGE = (1, 2)


def _frozen_image_params(
    snapshot: dict | None,
    *,
    steps: int,
    width: int,
    height: int,
    variations: int,
    upscale: int,
) -> dict:
    """校验并冻结本次任务的图像参数（只在指定 Profile 时生效）。

    未指定档案时返回空字典，调用方继续沿用历史默认值与既有（截断式）行为，
    保证 ``local_dev`` 默认链路对老接口零变化；一旦作者显式选了档位，参数越界
    必须在建任务阶段报中文 400 并给出合法范围——「要 40 步、实际跑 8 步」正是
    项目红线禁止的静默截断。

    **注意**：Profile 里的 ``width`` / ``height`` / ``fps`` 是**成片交付规格**
    （FFmpeg 导出用），不是图像/视频的**生成**分辨率；此处只用它们校验档位本身
    已被 ``freeze_profile_snapshot`` 校验过的事实，绝不拿 1920×1080 去覆盖
    调用方传入的生成尺寸（那是另一层语义，混用会直接出坏图）。
    """
    if snapshot is None:
        return {}
    issues: list[str] = []
    low, high = _IMAGE_STEPS_RANGE
    if not low <= steps <= high:
        issues.append(f"步数 = {steps} 超出合法范围 {low}–{high} 步")
    for label, value in (("宽度", width), ("高度", height)):
        size_low, size_high = _IMAGE_SIZE_RANGE
        if not size_low <= value <= size_high:
            issues.append(f"{label} = {value} px 超出合法范围 {size_low}–{size_high} px")
        elif value % _IMAGE_SIZE_STEP:
            issues.append(f"{label} = {value} px 不是 {_IMAGE_SIZE_STEP} 的整数倍，图像模型无法采样")
    v_low, v_high = _IMAGE_VARIATIONS_RANGE
    if not v_low <= variations <= v_high:
        issues.append(f"候选图数量 = {variations} 超出合法范围 {v_low}–{v_high} 张")
    u_low, u_high = _IMAGE_UPSCALE_RANGE
    if not u_low <= upscale <= u_high:
        issues.append(f"放大倍数 = {upscale} 超出合法范围 {u_low}–{u_high} 倍")
    if issues:
        raise HTTPException(
            status_code=400,
            detail="图像参数与算力/模型 Profile 不匹配：" + "；".join(issues)
            + f"。该 Profile 为 {snapshot.get('name') or snapshot.get('profile_name')}"
            "，请调整参数后重试（不会自动截断成别的值）",
        )
    return {
        "steps": steps, "width": width, "height": height,
        "variations": variations, "upscale": upscale,
    }


def _prepare_image_params(
    snapshot: dict | None,
    *,
    model_name: str | None,
    steps: int | None,
    width: int,
    height: int,
    variations: int,
    upscale: int,
) -> dict:
    """解析本次任务的模型与图像参数（指定档位时校验越界，未指定时保持历史行为）。

    顺序刻意如此：先确定模型（档位的 ``image_model``），再按该模型推默认步数
    —— 否则「选了云端 SDXL 档」会得到 SD1.5 的 4 步默认值，等于把档位的语义
    悄悄换掉了。未指定档位时 ``variations`` 仍按历史行为夹在 1–4（既有接口契约），
    指定档位时越界一律 400，不截断。
    """
    resolved_model = _resolve_model_name(snapshot, model_name)
    resolved_steps = steps if steps is not None else _default_steps(resolved_model)
    if snapshot is None:
        return {
            "model_name": resolved_model,
            "steps": resolved_steps,
            "variations": max(1, min(variations, 4)),
        }
    frozen = _frozen_image_params(
        snapshot, steps=resolved_steps, width=width, height=height,
        variations=variations, upscale=upscale,
    )
    return {"model_name": resolved_model, **frozen}


def _reference_summary(job: GenerationJob) -> dict | None:
    if not job.reference_override:
        return None
    try:
        refs = json.loads(job.reference_override)
        return {
            "character": refs.get("character", []), "scene": refs.get("scene", []),
            "count": len(refs.get("character", [])) + len(refs.get("scene", [])),
        }
    except (TypeError, json.JSONDecodeError):
        return None


def _job_out(j: GenerationJob, db: Session | None = None) -> dict:
    target_name = None
    if db:
        if j.target_type == "character":
            target = db.get(Character, j.target_id)
            target_name = target.name if target else "已删除角色"
        elif j.target_type == "scene":
            target = db.get(Scene, j.target_id)
            target_name = target.name if target else "已删除场景"
        elif j.target_type == "prop":
            target = db.get(Prop, j.target_id)
            target_name = target.name if target else "已删除道具"
        else:
            target = db.get(Shot, j.shot_id)
            target_name = f"镜头 {target.shot_index}" if target else "分镜"
    # T18：配音任务把逐行计划冻结在 ``reference_override`` 里，任务查询接口
    # 必须把它和逐行状态一起回给前端——否则面板上的「每行音色 / 降级原因 /
    # 逐行生成进度」只能由前端凭猜测拼凑（此前完全拿不到）。
    line_plan = None
    line_state = None
    if j.target_type == VOICE_TARGET_TYPE:
        from app.services import voice_generation_service as _voice

        line_plan = _voice.frozen_line_plan(j)
        line_state = _voice._line_state(line_plan, j.status)
    out = {
        "id": j.id,
        "project_id": j.project_id,
        "episode_id": j.episode_id,
        "shot_id": j.shot_id,
        "target_type": j.target_type,
        "target_id": j.target_id or j.shot_id,
        "target_name": target_name,
        "provider": j.provider,
        "status": j.status,
        "progress": max(0, min(100, j.progress or 0)),
        "progress_message": j.progress_message,
        "current_variation": j.current_variation or 0,
        "result_asset_id": j.result_asset_id,
        "prompt": j.prompt,
        "negative_prompt": j.negative_prompt,
        "generation_model": j.generation_model,
        "workflow_name": j.workflow_name,
        "reference_summary": _reference_summary(j),
        # 附加字段（既有字段一个不改）：任务冻结的档位摘要，未指定档位时为 None
        "profile": _profile_summary(j),
        "variations": j.variations,
        "seed": j.seed,
        "width": j.width,
        "height": j.height,
        "steps": j.steps,
        "upscale": j.upscale,
        "attempts": j.attempts,
        "error_message": j.error_message,
        "created_at": j.created_at,
        "completed_at": j.completed_at,
    }
    if j.target_type == VOICE_TARGET_TYPE:
        # 只对配音任务追加：既有字段一个不改，图片/视频任务的返回结构零变化。
        out["line_plan"] = line_plan
        out["line_state"] = line_state
    return out


def get_job(db: Session, job_id: str) -> GenerationJob:
    j = db.get(GenerationJob, job_id)
    if not j:
        raise HTTPException(status_code=404, detail="生成任务不存在")
    return j


def get_job_out(db: Session, job_id: str) -> dict:
    return _job_out(get_job(db, job_id), db)


def list_jobs(db: Session, project_id: str, status: str | None = None) -> list[dict]:
    q = db.query(GenerationJob).filter(GenerationJob.project_id == project_id)
    if status:
        q = q.filter(GenerationJob.status == status)
    jobs = q.order_by(GenerationJob.created_at.desc()).all()
    waiting = sorted(
        (j for j in jobs if j.status == "pending"), key=lambda j: j.created_at
    )
    positions = {j.id: i + 1 for i, j in enumerate(waiting)}
    result = []
    for job in jobs:
        item = _job_out(job, db)
        item["queue_position"] = positions.get(job.id)
        result.append(item)
    return result


def create_job_for_shot(
    db: Session,
    shot_id: str,
    variations: int = DEFAULT_VARIATIONS,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    steps: int | None = None,
    upscale: int = 1,
    model_name: str | None = None,
    *,
    profile_id: str | None = None,
) -> dict:
    """读取 Phase 2.5 的 generation-context，构建 Prompt，创建生成任务。"""
    shot = get_shot(db, shot_id)
    episode = db.get(Episode, shot.episode_id)

    # 同一分镜已有排队/运行中的任务时不重复创建
    existing = (
        db.query(GenerationJob)
        .filter(
            GenerationJob.shot_id == shot_id,
            GenerationJob.status.in_(["pending", "running"]),
        )
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail="该分镜已有进行中的生成任务")

    # 先冻结档位与参数（非法档位 / 越界参数在这里就抛中文 400，不写脏任务）
    snapshot = _freeze_profile(profile_id)
    params = _prepare_image_params(
        snapshot, model_name=model_name, steps=steps, width=width, height=height,
        variations=variations, upscale=upscale,
    )
    model_name, resolved_steps = params["model_name"], params["steps"]
    resolved_variations = params["variations"]

    context = entity_linker.generation_context(db, shot_id)
    visual_style = _project_style(db, episode.project_id)
    prompt, negative = prompt_builder.build_prompt(context, visual_style)

    job = GenerationJob(
        project_id=episode.project_id,
        episode_id=episode.id,
        shot_id=shot_id,
        target_type="shot",
        target_id=shot_id,
        progress_message="等待生成",
        prompt=prompt,
        negative_prompt=negative,
        generation_model=model_name or DEFAULT_IMAGE_MODEL,
        variations=resolved_variations,
        seed=random.randint(0, 2**31 - 1),
        width=width,
        height=height,
        steps=resolved_steps,
        upscale=upscale,
        reference_override=_reference_override(context, snapshot=snapshot),
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    from app.workers import generation_worker
    generation_worker.enqueue(job.id)
    return _job_out(job)


def create_job_for_entity(
    db: Session, entity_type: str, entity_id: str,
    model_name: str | None = None,
    *,
    profile_id: str | None = None,
) -> dict:
    """从角色、场景或道具档案创建参考图任务，完成后自动回填参考图。"""
    if entity_type not in ("character", "scene", "prop"):
        raise HTTPException(status_code=400, detail="不支持的生成类型")
    # 档位冻结与参数校验必须在建任务之前完成（非法档位 → 中文 400，不写脏任务）
    snapshot = _freeze_profile(profile_id)
    entity_width, entity_height = 1024, 1024
    params = _prepare_image_params(
        snapshot, model_name=model_name, steps=None,
        width=entity_width, height=entity_height, variations=1, upscale=1,
    )
    model_name, resolved_steps = params["model_name"], params["steps"]
    model = {"character": Character, "scene": Scene, "prop": Prop}[entity_type]
    entity = db.get(model, entity_id)
    if not entity:
        raise HTTPException(status_code=404, detail="资产档案不存在")
    existing = (
        db.query(GenerationJob)
        .filter(
            GenerationJob.target_type == entity_type,
            GenerationJob.target_id == entity_id,
            GenerationJob.status.in_(["pending", "running"]),
        )
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail="该档案已有进行中的生成任务")

    visual_style = _project_style(db, entity.project_id)
    style = prompt_builder.style_settings(visual_style)
    if entity_type == "character":
        details = [
            entity.visual_prompt, entity.age_description, entity.appearance,
            entity.hairstyle, entity.clothing,
        ]
        subject = (
            "character reference sheet, single character, full body, clean neutral "
            "studio background, front view, expressive face, highly detailed character design"
        )
        negative = entity.negative_prompt or (
            "multiple characters, cropped head, cropped feet, blurry, low quality, "
            "text, watermark, busy background"
        )
    elif entity_type == "scene":
        details = [
            entity.visual_prompt, entity.environment, entity.architecture,
            entity.lighting, entity.atmosphere,
        ]
        subject = (
            "environment concept art, wide establishing shot, no people, coherent "
            "architecture, cinematic lighting, highly detailed"
        )
        negative = "people, character, blurry, low quality, text, watermark, distorted architecture"
    else:
        details = [entity.visual_prompt, entity.description, entity.narrative_significance]
        subject = (
            "prop design reference, single object, centered, full object visible, "
            "clean neutral studio background, highly detailed materials"
        )
        negative = "people, character, multiple objects, cropped object, blurry, text, watermark, busy background"
    prompt = style["prompt"] + ",\n" + subject + ". " + ". ".join(
        x.strip() for x in details if x and x.strip()
    )
    negative = negative + ", " + style["negative"]

    job = GenerationJob(
        project_id=entity.project_id,
        episode_id=None,
        shot_id=None,
        target_type=entity_type,
        target_id=entity_id,
        progress_message="等待生成",
        prompt=prompt,
        negative_prompt=negative,
        generation_model=model_name or DEFAULT_IMAGE_MODEL,
        variations=1,
        seed=random.randint(0, 2**31 - 1),
        width=entity_width,
        height=entity_height,
        steps=resolved_steps,
        upscale=1,
        # 未指定档位时保持历史行为：档案参考图任务不带 reference_override
        reference_override=_reference_override(snapshot=snapshot) if snapshot else None,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    from app.workers import generation_worker
    generation_worker.enqueue(job.id)
    return _job_out(job, db)


def create_jobs_for_episode(
    db: Session,
    episode_id: str,
    variations: int = DEFAULT_VARIATIONS,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    steps: int | None = None,
    upscale: int = 1,
    model_name: str | None = None,
    profile_id: str | None = None,
) -> dict:
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")
    # 非法档位 / 越界参数必须在建**任何**任务之前报 400：整集批量若逐镜头失败，
    # 会被下方 ``except HTTPException`` 当成 skip 计数、对外返回 200，等于把
    # 「参数非法」静默降级成「都建好了但都跳过」。
    snapshot = _freeze_profile(profile_id)
    if snapshot is not None:
        _prepare_image_params(
            snapshot, model_name=model_name, steps=steps, width=width,
            height=height, variations=variations, upscale=upscale,
        )
    shots = db.query(Shot).filter(Shot.episode_id == episode_id).all()
    created, skipped = [], 0
    for shot in shots:
        try:
            job = create_job_for_shot(
                db, shot.id, variations, width, height,
                # 指定档位时不在这里推算默认步数：交给 create_job_for_shot 按**档位
                # 的图像模型**推（SDXL 档 24 步 vs SD1.5 档 4 步），否则批量会把
                # 本地档的 4 步塞进云端档任务，等于静默改档。
                steps if (steps is not None or profile_id is not None) else _default_steps(model_name),
                upscale, model_name, profile_id=profile_id,
            )
            created.append(job["id"])
        except HTTPException:
            skipped += 1
    return {"episode_id": episode_id, "created": created, "skipped": skipped}


def cancel_job(db: Session, job_id: str) -> dict:
    job = get_job(db, job_id)
    if job.status not in ("pending", "running"):
        raise HTTPException(status_code=400, detail="该任务已结束，无法取消")
    was_running = job.status == "running"
    job.status = "cancelled"
    job.progress_message = "正在停止 ComfyUI 生成" if was_running else "已取消排队"
    job.error_message = None
    job.completed_at = datetime.now(timezone.utc)
    db.commit()
    return _job_out(job, db)


def retry_job(db: Session, job_id: str) -> dict:
    """失败的任务重新排队。参数不变，生成结果只新增版本不覆盖。"""
    job = get_job(db, job_id)
    if job.status not in ("failed", "cancelled"):
        raise HTTPException(status_code=400, detail="只有失败或已取消的任务可以重试")
    existing = (
        db.query(GenerationJob)
        .filter(
            GenerationJob.target_type == job.target_type,
            GenerationJob.target_id == (job.target_id or job.shot_id),
            GenerationJob.status.in_(["pending", "running"]),
            GenerationJob.id != job.id,
        )
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail="该目标已有进行中的生成任务")
    job.status = "pending"
    job.progress = 0
    job.progress_message = "等待重试"
    job.current_variation = 0
    job.error_message = None
    job.completed_at = None
    db.commit()
    from app.workers import generation_worker
    generation_worker.enqueue(job.id)
    return _job_out(job, db)


# ---------- 候选图 ----------

def _image_out(db: Session, img: ShotImage) -> dict:
    asset = db.get(Asset, img.asset_id)
    job = db.get(GenerationJob, img.generation_job_id)
    return {
        "id": img.id,
        "shot_id": img.shot_id,
        "asset_id": img.asset_id,
        "generation_job_id": img.generation_job_id,
        "variation_index": img.variation_index,
        "version": img.version,
        "is_selected": img.is_selected,
        "character_reference_asset_ids": json.loads(
            img.character_reference_asset_ids or "[]"
        ),
        "scene_reference_asset_ids": json.loads(
            img.scene_reference_asset_ids or "[]"
        ),
        "width": asset.width if asset else None,
        "height": asset.height if asset else None,
        "generation_model": asset.generation_model if asset else None,
        "seed": job.seed + img.variation_index - 1 if job else None,
        "steps": job.steps if job else None,
        "prompt": job.prompt if job else None,
        "created_at": img.created_at,
    }


def get_image_detail(db: Session, image_id: str) -> dict:
    """单张图片详情：版本、参考素材、完整生成参数。"""
    img = db.get(ShotImage, image_id)
    if not img:
        raise HTTPException(status_code=404, detail="图片不存在")
    out = _image_out(db, img)
    job = db.get(GenerationJob, img.generation_job_id)
    asset = db.get(Asset, img.asset_id)
    out["prompt"] = job.prompt if job else None
    out["negative_prompt"] = job.negative_prompt if job else None
    out["generation_params"] = (
        {
            "provider": job.provider,
            "seed": job.seed + img.variation_index - 1,
            "width": job.width,
            "height": job.height,
            "steps": job.steps,
            "upscale": job.upscale,
            "workflow_name": job.workflow_name,
        }
        if job
        else None
    )
    out["generation_model"] = asset.generation_model if asset else None
    return out


def get_selected_image(db: Session, shot_id: str) -> dict | None:
    """某个 Shot 当前选中的最终图片，没有则返回 None。"""
    img = (
        db.query(ShotImage)
        .filter(ShotImage.shot_id == shot_id, ShotImage.is_selected.is_(True))
        .first()
    )
    return get_image_detail(db, img.id) if img else None


def list_shot_images(db: Session, shot_id: str) -> list[dict]:
    rows = (
        db.query(ShotImage)
        .filter(ShotImage.shot_id == shot_id)
        .order_by(ShotImage.version, ShotImage.created_at)
        .all()
    )
    return [_image_out(db, r) for r in rows]


def select_image(db: Session, image_id: str) -> dict:
    img = db.get(ShotImage, image_id)
    if not img:
        raise HTTPException(status_code=404, detail="图片不存在")
    db.query(ShotImage).filter(ShotImage.shot_id == img.shot_id).update(
        {"is_selected": False}
    )
    img.is_selected = True
    shot = db.get(Shot, img.shot_id)
    if shot:
        shot.production_outdated = False
    db.commit()
    db.refresh(img)
    return _image_out(db, img)


# ---------- Sprint 6：分镜画廊 ----------

def episode_gallery(db: Session, episode_id: str) -> dict:
    """一集所有分镜 + 候选图 + 任务状态，一次查全，供画廊页使用。"""
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")
    shots = (
        db.query(Shot)
        .filter(Shot.episode_id == episode_id)
        .order_by(Shot.shot_index)
        .all()
    )
    result = []
    for shot in shots:
        active = (
            db.query(GenerationJob)
            .filter(
                GenerationJob.shot_id == shot.id,
                GenerationJob.target_type == "shot",
                GenerationJob.status.in_(["pending", "running"]),
            )
            .first()
        )
        last = (
            db.query(GenerationJob)
            .filter(GenerationJob.shot_id == shot.id, GenerationJob.target_type == "shot")
            .order_by(GenerationJob.created_at.desc())
            .first()
        )
        result.append(
            {
                "shot_id": shot.id,
                "shot_index": shot.shot_index,
                "description": shot.action,
                "scene": shot.scene,
                "camera": shot.camera,
                "dialogue": shot.dialogue,
                "images": list_shot_images(db, shot.id),
                "active_job": _job_out(active) if active else None,
                "last_job_status": last.status if last else None,
                "last_job_id": last.id if last else None,
                "last_job_error": (
                    last.error_message if last and last.status == "failed" else None
                ),
            }
        )
    return {
        "episode_id": episode.id,
        "title": episode.title,
        "shots": result,
    }


# ---------- Sprint 6.5：Prompt 编辑与重新生成 ----------

def get_shot_prompt(db: Session, shot_id: str) -> dict:
    """返回分镜当前生效的 Prompt（自定义优先）和由档案构建的原始 Prompt。"""
    shot = get_shot(db, shot_id)
    episode = db.get(Episode, shot.episode_id)
    visual_style = _project_style(db, episode.project_id)
    style = prompt_builder.style_settings(visual_style)
    context = entity_linker.generation_context(db, shot_id)
    built_prompt, built_negative = prompt_builder.build_prompt(context, visual_style)
    return {
        "shot_id": shot_id,
        "prompt": prompt_builder.with_style(shot.custom_prompt, visual_style) if shot.custom_prompt else built_prompt,
        "negative_prompt": (shot.custom_negative_prompt + ", " + style["negative"]) if shot.custom_negative_prompt else built_negative,
        "built_prompt": built_prompt,
        "built_negative_prompt": built_negative,
        "is_custom": bool(shot.custom_prompt),
    }


def save_shot_prompt(
    db: Session, shot_id: str, prompt: str, negative_prompt: str | None
) -> dict:
    """保存自定义 Prompt。只更新 shots 表，不创建图片版本，不动历史记录。"""
    shot = get_shot(db, shot_id)
    if not (prompt or "").strip():
        raise HTTPException(status_code=400, detail="Prompt 不能为空")
    shot.custom_prompt = prompt.strip()
    shot.custom_negative_prompt = (negative_prompt or "").strip() or None
    db.commit()
    return get_shot_prompt(db, shot_id)


def regenerate_shot(
    db: Session,
    shot_id: str,
    prompt: str | None = None,
    negative_prompt: str | None = None,
    seed: int | None = None,
    steps: int | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    variations: int = 1,
    upscale: int = 1,
    character_reference_ids: list[str] | None = None,
    scene_reference_ids: list[str] | None = None,
    model_name: str | None = None,
    *,
    profile_id: str | None = None,
) -> dict:
    """用自定义 Prompt / 参数 / 参考图重新生成。创建新任务，只新增不覆盖。"""
    shot = get_shot(db, shot_id)
    episode = db.get(Episode, shot.episode_id)

    # 防止重复提交：同一分镜有进行中的任务时拒绝
    existing = (
        db.query(GenerationJob)
        .filter(
            GenerationJob.shot_id == shot_id,
            GenerationJob.status.in_(["pending", "running"]),
        )
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail="该分镜已有进行中的生成任务")

    # 先冻结档位并校验参数：非法档位 / 越界参数在这里就抛中文 400，绝不写脏任务，
    # 也绝不把「要 32 步」静默截断成别的值。
    snapshot = _freeze_profile(profile_id)
    params = _prepare_image_params(
        snapshot, model_name=model_name, steps=steps, width=width, height=height,
        variations=variations, upscale=upscale,
    )
    model_name, resolved_steps = params["model_name"], params["steps"]
    resolved_variations = params["variations"]

    # Prompt 优先级：显式传入 > 已保存的自定义 > 档案构建
    prompts = get_shot_prompt(db, shot_id)
    visual_style = _project_style(db, episode.project_id)
    style = prompt_builder.style_settings(visual_style)
    final_prompt = prompt_builder.with_style((prompt or "").strip() or prompts["prompt"], visual_style)
    final_negative = (negative_prompt or "").strip() or prompts["negative_prompt"]
    if style["negative"] not in final_negative:
        final_negative += ", " + style["negative"]

    # 参考图覆盖：验证每个 ID 存在且文件未丢失
    ref_override = None
    if character_reference_ids is not None or scene_reference_ids is not None:
        if len(character_reference_ids or []) > 2 or len(scene_reference_ids or []) > 1:
            raise HTTPException(
                status_code=400,
                detail="Z-Image Omni 最多使用 2 张角色参考图和 1 张场景参考图",
            )
        for aid in (character_reference_ids or []) + (scene_reference_ids or []):
            asset = db.get(Asset, aid)
            if not asset:
                raise HTTPException(status_code=400, detail=f"参考素材不存在: {aid}")
            if asset_service.resolve_asset_file(asset) is None:
                raise HTTPException(status_code=400, detail=f"参考素材文件已丢失: {aid}")
        ref_override = _reference_override(
            character_ids=character_reference_ids or [],
            scene_ids=scene_reference_ids or [],
            snapshot=snapshot,
        )
    else:
        ref_override = _reference_override(
            entity_linker.generation_context(db, shot_id), snapshot=snapshot,
        )

    job = GenerationJob(
        project_id=episode.project_id,
        episode_id=episode.id,
        shot_id=shot_id,
        target_type="shot",
        target_id=shot_id,
        progress_message="等待生成",
        prompt=final_prompt,
        negative_prompt=final_negative,
        generation_model=model_name or DEFAULT_IMAGE_MODEL,
        variations=resolved_variations,
        seed=seed if seed is not None else random.randint(0, 2**31 - 1),
        width=width,
        height=height,
        # 指定档位时步数已在建任务前校验过（越界即 400），不再二次截断；
        # 未指定档位时保持历史行为（夹在 4–32 之间）。
        steps=resolved_steps if snapshot else max(4, min(resolved_steps, 32)),
        upscale=upscale,
        reference_override=ref_override,
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    from app.workers import generation_worker
    generation_worker.enqueue(job.id)
    return _job_out(job)


# ----------  Worker 执行入口 ----------

def _save_candidate(
    db: Session,
    job: GenerationJob,
    out_dir: Path,
    filename: str,
    data: bytes,
    variation_index: int,
    char_ref_ids: list[str],
    scene_ref_ids: list[str],
    max_retries: int = 5,
) -> ShotImage:
    """保存一张候选图：版本号分配 + 写文件 + 入库在同一事务，冲突自动重试。

    唯一索引 (shot_id, version) 兜底并发；即使重试失败也先把 PNG 写入磁盘，
    绝不丢失已成功生成的图片。
    """
    asset_service.media_storage().write_bytes(out_dir / filename, data)  # 先落盘，图片永远不丢

    for attempt in range(max_retries):
        try:
            with db.begin_nested():  # SAVEPOINT：版本分配与写入同一事务
                version = (
                    db.query(func.max(ShotImage.version))
                    .filter(ShotImage.shot_id == job.shot_id)
                    .scalar()
                    or 0
                ) + 1
                asset = Asset(
                    project_id=job.project_id,
                    asset_type="shot_image",
                    file_path=str(
                        Path("projects") / job.project_id / "generated"
                        / job.episode_id / job.shot_id / filename
                    ),
                    mime_type="image/png",
                    width=job.width * job.upscale,
                    height=job.height * job.upscale,
                    generation_model=job.generation_model,
                    prompt=job.prompt,
                )
                db.add(asset)
                db.flush()
                img = ShotImage(
                    shot_id=job.shot_id,
                    asset_id=asset.id,
                    generation_job_id=job.id,
                    variation_index=variation_index,
                    version=version,
                    character_reference_asset_ids=json.dumps(char_ref_ids),
                    scene_reference_asset_ids=json.dumps(scene_ref_ids),
                )
                db.add(img)
                db.flush()
            db.commit()
            return img
        except (IntegrityError, OperationalError):
            # 版本唯一冲突或 SQLite 写锁竞争：回滚后重试，图片已在磁盘不会丢
            db.rollback()
            if attempt == max_retries - 1:
                raise RuntimeError(
                    f"版本号分配重试 {max_retries} 次仍冲突（图片已保存在磁盘: {filename}）"
                )
            import time
            time.sleep(0.1 * (attempt + 1))
    raise RuntimeError("unreachable")


def _save_entity_reference(
    db: Session, job: GenerationJob, data: bytes, filename: str
) -> Asset:
    """保存档案生成图并设为当前参考图，旧资产仍保留在资产库。"""
    folder = {"character": "characters", "scene": "scenes", "prop": "props"}[job.target_type]
    rel_dir = Path("projects") / job.project_id / folder / job.target_id / "generated"
    out_dir = asset_service.media_storage().path(str(rel_dir))
    asset_service.media_storage().write_bytes(out_dir / filename, data)
    asset = Asset(
        project_id=job.project_id,
        asset_type=f"{job.target_type}_reference",
        file_path=str(rel_dir / filename),
        mime_type="image/png",
        width=job.width * job.upscale,
        height=job.height * job.upscale,
        generation_model=job.generation_model,
        prompt=job.prompt,
    )
    db.add(asset)
    db.flush()
    model = {"character": Character, "scene": Scene, "prop": Prop}[job.target_type]
    entity = db.get(model, job.target_id)
    if not entity:
        raise RuntimeError("生成期间档案已被删除，图片已保留但无法回填")
    entity.reference_asset_id = asset.id
    job.result_asset_id = asset.id
    db.commit()
    return asset


async def run_job(job_id: str, provider) -> None:
    """执行分镜或档案图片任务，并把 ComfyUI 的真实采样进度写入数据库。"""
    from app.database.connection import SessionLocal

    COOLDOWN_SECONDS = 45  # 给 M2 降温的间隔

    db = SessionLocal()
    try:
        job = db.get(GenerationJob, job_id)
        if not job or job.status != "pending":
            return
        job.status = "running"
        job.progress = 1
        job.progress_message = "准备模型与生成参数"
        job.attempts += 1
        db.commit()

        if job.target_type == "shot":
            # 候选图目录同样经存储抽象解析（写盘时自动建父目录）
            out_dir = asset_service.media_storage().path(
                "projects", job.project_id, "generated",
                job.episode_id, job.shot_id,
            )
            ref_paths, char_ref_ids, scene_ref_ids = [], [], []
            # 新任务在创建时已经冻结；历史任务首次执行时补冻结，重试也不再漂移。
            if job.reference_override is None:
                context = entity_linker.generation_context(db, job.shot_id)
                job.reference_override = _reference_snapshot(context)
                db.commit()
            try:
                override = json.loads(job.reference_override)
            except json.JSONDecodeError as exc:
                raise RuntimeError("任务参考图快照格式无效，请重新创建生成任务") from exc
            if not isinstance(override, dict):
                raise RuntimeError("任务参考图快照格式无效，请重新创建生成任务")
            for kind, id_list in (
                ("character", char_ref_ids), ("scene", scene_ref_ids)
            ):
                asset_ids = override.get(kind, [])
                if not isinstance(asset_ids, list):
                    raise RuntimeError("任务参考图快照格式无效，请重新创建生成任务")
                for aid in asset_ids:
                    asset = db.get(Asset, aid)
                    if not asset:
                        raise RuntimeError(f"任务冻结的参考素材不存在: {aid}")
                    path = asset_service.resolve_asset_file(asset)
                    if path is None:
                        raise RuntimeError(f"任务冻结的参考素材文件已丢失: {aid}")
                    ref_paths.append(path)
                    id_list.append(aid)
        else:
            out_dir = None
            ref_paths, char_ref_ids, scene_ref_ids = [], [], []

        # 执行期只认建任务时冻结的 Profile 快照：排队期间切全局 Profile / 改
        # IMAGE_MODEL 环境变量都不会让已提交任务的模型语义漂移。
        frozen_model = _frozen_image_model(job)
        model_id = frozen_model or job.generation_model or DEFAULT_IMAGE_MODEL
        model_parts = model_id.split(":")
        family = (
            "sd15_lcm" if model_id.startswith("fast:sd15:")
            else model_parts[1] if model_id.startswith("checkpoint:") and len(model_parts) > 1
            else "z_image"
        )
        if family in ("sdxl", "sdxl_turbo", "sd15"):
            # 普通 Checkpoint 工作流没有参考图输入，明确记录其实际工作流。
            ref_paths, char_ref_ids, scene_ref_ids = [], [], []
        job.workflow_name = (
            "z_image_omni" if family == "z_image" and ref_paths
            else "sd15_lcm_ipadapter" if family == "sd15_lcm" and ref_paths
            else family
        )
        model_filename = model_id.rsplit(":", 1)[-1]
        model_hint = "SD 1.5 LCM＋IPAdapter" if family == "sd15_lcm" else "SDXL Turbo" if family == "sdxl_turbo" else next(
            (label for token, label in (("int8", "INT8"), ("bf16", "BF16"), ("q5", "GGUF Q5"))
             if token in model_filename.lower()),
            "GGUF" if model_id.startswith("gguf:") else model_filename,
        )
        reference_hint = f"{len(ref_paths)} 张参考图" if ref_paths else "无参考图"
        db.commit()

        def is_cancelled():
            db.expire_all()
            current = db.get(GenerationJob, job_id)
            return not current or current.status == "cancelled"

        for i in range(job.variations):
            if is_cancelled():
                raise GenerationCancelled()
            if i > 0:
                job.progress = round(i / job.variations * 95)
                job.progress_message = f"设备冷却中，准备第 {i + 1}/{job.variations} 张"
                db.commit()
                for _ in range(COOLDOWN_SECONDS):
                    await asyncio.sleep(1)
                    if is_cancelled():
                        raise GenerationCancelled()
                db.expire_all()
                job = db.get(GenerationJob, job_id)
            job.current_variation = i + 1
            job.progress_message = (
                f"第 {i + 1}/{job.variations} 张 · {model_hint} · "
                f"{reference_hint} · 等待 ComfyUI"
            )
            db.commit()

            async def on_progress(percent: int, message: str):
                db.expire_all()
                current = db.get(GenerationJob, job_id)
                if not current or current.status == "cancelled":
                    return
                current.progress = max(
                    current.progress or 0,
                    min(95, round((i + percent / 100) / job.variations * 95)),
                )
                current.progress_message = (
                    f"第 {i + 1}/{job.variations} 张 · {model_hint} · "
                    f"{reference_hint} · {message}"
                )
                db.commit()

            seed = job.seed + i
            # 显式消费冻结的参数与模型：provider 拿到的是任务快照里的值，
            # 不是执行瞬间的全局配置（排队期改 Profile 也不会漂移）。
            data = await provider.generate(
                job.prompt, job.negative_prompt or "",
                seed, job.width, job.height, job.steps, job.upscale,
                reference_paths=ref_paths,
                progress_callback=on_progress,
                cancel_callback=is_cancelled,
                model_name=model_id,
            )
            if is_cancelled():
                raise GenerationCancelled()
            db.expire_all()
            job = db.get(GenerationJob, job_id)
            filename = f"{'candidate' if job.target_type == 'shot' else job.target_type}_{i + 1:03d}_{seed}.png"
            if job.target_type == "shot":
                _save_candidate(
                    db, job, out_dir, filename, data, i + 1,
                    char_ref_ids, scene_ref_ids,
                )
            else:
                _save_entity_reference(db, job, data, filename)
            job.progress = round((i + 1) / job.variations * 95)
            job.progress_message = f"第 {i + 1}/{job.variations} 张已保存"
            db.commit()

        job.status = "completed"
        job.progress = 100
        job.progress_message = "生成完成"
        job.completed_at = datetime.now(timezone.utc)
        db.commit()
    except Exception as e:
        db.rollback()
        db.expire_all()
        job = db.get(GenerationJob, job_id)
        cancelled = isinstance(e, GenerationCancelled) or str(e) == "GENERATION_CANCELLED_BY_USER" or (job and job.status == "cancelled")
        if job and cancelled:
            job.status = "cancelled"
            job.progress_message = "已由用户停止"
            job.error_message = None
            job.completed_at = datetime.now(timezone.utc)
            db.commit()
            return
        if job:
            job.progress_message = str(e)[:240]
            job.error_message = str(e)[:500]
            if job.attempts < 2:
                job.status = "pending"
                job.progress = 0
                job.current_variation = 0
                db.commit()
                from app.workers import generation_worker
                generation_worker.enqueue(job_id)
            else:
                job.status = "failed"
                job.completed_at = datetime.now(timezone.utc)
                db.commit()
        raise
    finally:
        db.close()
