import json
import random
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.profiles import freeze_profile_snapshot
from app.database.models import (
    Asset,
    Episode,
    GenerationJob,
    Shot,
    ShotImage,
    ShotVideo,
    ShotVoice,
)
from app.services import asset_service, workflow_service
from app.services.episode_service import get_shot
from app.services.image_generation_service import _job_out
from app.services.voice_generation_service import (
    VOICE_TAIL_PADDING,
    _suggest_duration,
    _suggest_shot_duration,
    apply_timing,
    shot_timing,
)

DEFAULT_MOTION_PROMPT = (
    "clearly visible natural body movement, gentle blinking, hair and clothes swaying, "
    "preserve the original character, outfit, background and composition, static camera"
)
DEFAULT_NEGATIVE_PROMPT = (
    "camera movement, zoom, scene change, different character, changed outfit, "
    "changed background, distorted face, extra limbs, morphing, flicker, blurry, low quality, frozen frame"
)
#: 视频模型不再硬编码：由 ``workflow_service.resolve_video_profile()`` 按配置解析，
#: 并在建任务时把整份档案（含模型版本摘要）冻结进任务快照。见 :func:`video_profile`。

#: 视频时长来源标记：前端据此告诉作者「这个秒数从哪来」，绝不伪造。
DURATION_SOURCE_VOICE = "voice"      # 来自定稿配音的 ffprobe 实测时长（音画对齐的正确来源）
DURATION_SOURCE_REQUEST = "request"  # 作者本次请求显式指定的秒数
DURATION_SOURCE_SCRIPT = "script"    # 没有实测时长可用，沿用剧本 Shot.duration（显式降级）
DURATION_SOURCE_MISSING = "missing"  # 既无实测配音时长、剧本时长也不可用：必须报错

#: 视频时长来源的中文说明，前端可直接展示，作者能一眼看出秒数的出处。
DURATION_SOURCE_LABELS = {
    DURATION_SOURCE_VOICE: "定稿配音实测时长",
    DURATION_SOURCE_REQUEST: "本次请求显式指定时长",
    DURATION_SOURCE_SCRIPT: "剧本分镜时长（未测得配音时长）",
    DURATION_SOURCE_MISSING: "无可用时长",
}


def _selected_image(db: Session, shot_id: str) -> ShotImage | None:
    return db.query(ShotImage).filter(
        ShotImage.shot_id == shot_id, ShotImage.is_selected.is_(True)
    ).first()


# ------------------------------------------------- 「先配音后生视频」体检

#: 镜头配音状态。视频可以照常生成，但作者必须知道成片是否有人声。
VOICE_STATUS_READY = "ready"            # 已有定稿配音（ffprobe 实测时长可用）
VOICE_STATUS_UNMEASURED = "unmeasured"  # 已有定稿配音，但未能读出时长
VOICE_STATUS_MISSING = "missing"        # 还没有定稿配音
VOICE_STATUS_SILENT = "silent"          # 该镜头本来就没有台词（无需配音）


def voice_status(db: Session, shot: Shot) -> dict:
    """检查该镜头是否「先配好音」，返回客观状态 + 可操作中文提示（纯读）。

    为什么不阻断：视频生成是作者的自由选择。缺失配音时按 ``silent`` 降级
    （成片该镜头无人声），但必须用中文说清楚代价，绝不静默降级。

    为什么只看定稿（``is_selected``）：配音版本只增不改，未选定的候选版本
    随时可能被替换；用它去生成视频会让成片与作者最终选定的声音不一致。
    """
    has_dialogue = bool((shot.dialogue or "").strip())
    selected = (
        db.query(ShotVoice)
        .filter(ShotVoice.shot_id == shot.id, ShotVoice.is_selected.is_(True))
        .order_by(ShotVoice.created_at.desc(), ShotVoice.id.desc())
        .first()
    )
    index = shot.shot_index
    if selected is None:
        candidate_count = (
            db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id).count()
        )
        if candidate_count:
            return {
                "status": VOICE_STATUS_MISSING,
                "has_dialogue": has_dialogue,
                "voice_id": None,
                "voice_version": None,
                "voice_duration": None,
                "blocking": False,
                # 有候选但没定稿：明确告知「先定稿」，避免成片用错声音
                "notice": (
                    f"镜头 {index} 有 {candidate_count} 个配音版本但尚未定稿，"
                    "请先在配音工作台「设为最终配音」再生成视频"
                ),
            }
        if has_dialogue:
            return {
                "status": VOICE_STATUS_MISSING,
                "has_dialogue": True,
                "voice_id": None,
                "voice_version": None,
                "voice_duration": None,
                "blocking": False,
                "notice": (
                    f"镜头 {index} 还没有配音，建议先完成配音再生成视频；"
                    "现在生成则成片该镜头无人声"
                ),
            }
        return {
            "status": VOICE_STATUS_SILENT,
            "has_dialogue": False,
            "voice_id": None,
            "voice_version": None,
            "voice_duration": None,
            "blocking": False,
            "notice": f"镜头 {index} 没有台词，无需配音，可正常生成视频",
        }
    if selected.duration:
        return {
            "status": VOICE_STATUS_READY,
            "has_dialogue": has_dialogue,
            "voice_id": selected.id,
            "voice_version": selected.version,
            "voice_duration": selected.duration,
            "blocking": False,
            "notice": None,
        }
    return {
        "status": VOICE_STATUS_UNMEASURED,
        "has_dialogue": has_dialogue,
        "voice_id": selected.id,
        "voice_version": selected.version,
        "voice_duration": None,
        "blocking": False,
        "notice": (
            f"镜头 {index} 的定稿配音未能读出时长（请检查 ffprobe），"
            "视频时长将沿用剧本时长，可能与人声长度不匹配"
        ),
    }



# ---------------------------------------------- 时长解析：先配音、再定长

def _final_voice(db: Session, shot_id: str) -> ShotVoice | None:
    """取该镜头的**定稿**配音（``is_selected``）。

    只看定稿：配音版本只增不改，候选版本随时会被替换，用未定稿的版本量时长
    会让成片与作者最终选定的声音不一致。
    """
    return (
        db.query(ShotVoice)
        .filter(ShotVoice.shot_id == shot_id, ShotVoice.is_selected.is_(True))
        .order_by(ShotVoice.created_at.desc(), ShotVoice.id.desc())
        .first()
    )


def video_profile(
    steps: int | None = None,
    *,
    profile_id: str | None = None,
    overrides: dict | None = None,
) -> dict:
    """解析本次生效的视频模型档案并校验自身兼容性。模型名 / 工作流模板 /
    编码器 / 调度器 / 采样器 / 步数全部来自配置，业务代码里没有写死的模型。
    配置写错时**建任务阶段**就报可操作中文错误，而不是排队到 worker 才失败。

    两种来源，语义互斥且都不做静默降级：

    * ``profile_id``：从成套「算力/模型 Profile」解析（``local_dev`` /
      ``cloud_hq``）。此时模型 / 步数 / 采样器**全部来自该档位**，
      ``settings.VIDEO_MODEL_*`` 与 ``.env`` 残留不再参与，避免「切了云端档
      却还带着本地 LTX 权重」的静默降级；未知档位名直接中文 400。
    * 既不传 ``profile_id`` 也不传 ``overrides``：保持历史行为
      （``resolve_video_profile`` 按当前配置解析），``local_dev`` 链路零变化。
    """
    if profile_id is not None:
        snapshot = freeze_profile_snapshot(profile_id)
        # 快照里的 ``video_model_profile`` 是 JSON 友好的 list 形态，
        # 运行期恢复成 tuple，与 ``VIDEO_MODEL_CATALOG`` 里的档案同形。
        profile = _restore_video_profile(snapshot["video_model_profile"])
    else:
        resolve_overrides = dict(overrides or {})
        if steps is not None:
            resolve_overrides["steps"] = steps
        profile = workflow_service.resolve_video_profile(resolve_overrides or None)
    issues = workflow_service.video_compatibility_issues(profile)
    if issues:
        raise HTTPException(
            status_code=400,
            detail=(
                "视频模型配置不兼容：" + "；".join(issues) + "。"
                "请修正 VIDEO_MODEL_* 配置后重试（不会降级到其它模型）"
            ),
        )
    return profile


def _restore_video_profile(frozen: dict) -> dict:
    """把任务快照里的视频模型档案复原成运行期形态（list → tuple）。

    残缺快照在提交前就报中文错误，绝不让执行链以英文 ``KeyError`` 收场。
    """
    if not isinstance(frozen, dict) or not frozen.get("model_id"):
        raise HTTPException(
            status_code=400,
            detail="算力/模型 Profile 缺少冻结的视频模型档案，无法确定模型与参数；"
            "请重新创建生成任务（新任务会重新冻结完整档案）",
        )
    profile = dict(frozen)
    for key in ("fps_range", "size_range", "supported_samplers"):
        if isinstance(profile.get(key), list):
            profile[key] = tuple(profile[key])
    issues = workflow_service.video_profile_field_issues(profile)
    if issues:
        raise HTTPException(
            status_code=400,
            detail="算力/模型 Profile 冻结的视频模型档案不完整：" + "；".join(issues)
            + "。请重新创建生成任务（新任务会重新冻结完整档案）",
        )
    return profile


def _profile_from_frozen(snapshot: dict, *, steps: int) -> dict:
    """按冻结的档位快照重建可执行档案，并把本次实际步数写进档案。

    只从 ``snapshot["video_model_profile"]`` 经 :func:`_restore_video_profile`
    提取冻结字段重建档案，绝不回读全局 ``settings.VIDEO_MODEL_*`` 或 ``.env``
    残留：排队期/建任务期改全局配置都不会影响本次任务；同时按本次实际步数
    刷新 ``model_version`` 并执行兼容性校验，避免「快照自称 20 步、实际跑 8 步」。
    """
    frozen = snapshot.get("video_model_profile") if isinstance(snapshot, dict) else None
    profile = _restore_video_profile(frozen)
    profile["steps"] = steps
    optional_assets = "".join(
        f"+{key}={profile[key]}"
        for key in ("vae_name", "clip_vision_name")
        if profile.get(key)
    )
    profile["model_version"] = (
        f"{profile['model_id']}/{profile['architecture']}:{profile['model_name']}"
        f"@{profile['clip_name']}+{profile['clip_type']}"
        f"{optional_assets}"
        f"|{profile['workflow_template']}|{profile['sampler']}|{profile['steps']}step"
    )
    issues = workflow_service.video_compatibility_issues(profile)
    if issues:
        raise HTTPException(
            status_code=400,
            detail=(
                "视频模型配置不兼容：" + "；".join(issues) + "。"
                "请修正 VIDEO_MODEL_* 配置后重试（不会降级到其它模型）"
            ),
        )
    return profile


def frame_plan(duration: float, fps: int, frame_step: int = 8) -> dict:
    """把秒数换算成模型可接受的帧数（``frame_step * n + 1``）并回算真实时长。

    量化步长来自模型档案（LTX 是 8），不再写死；帧数不满足规则时模型会直接
    报错，因此实际时长与请求时长有不到 1/fps 的量化误差——这里把**真实**结果
    一并返回，前端与快照都用它，避免界面报一个数、成片却是另一个数。
    """
    return workflow_service.plan_video_frames(duration, fps, frame_step)


def resolve_video_duration(
    db: Session, shot: Shot, voice: ShotVoice | None,
    requested: float | None = None, *, apply: bool = True,
) -> dict:
    """确定本次视频任务的时长，并**先**把实测配音时长回写 ``Shot.duration``。

    顺序铁律（音画对齐）：
        1. 先取定稿配音的 ffprobe 实测时长（``ShotVoice.duration``）；
        2. 用它算出建议镜头时长并**写回** ``Shot.duration``（复用
           ``voice_generation_service.apply_timing``，幂等、不删任何产物）；
        3. 视频按写回后的 ``Shot.duration`` 定长。

    没有可用实测时长时分成三种**显式**情况，绝不悄悄沿用默认值：
        * 作者本次请求了秒数 → 用请求值，来源 ``request``，带中文说明；
        * 剧本有时长        → 用剧本时长，来源 ``script``，带中文说明；
        * 两者都没有        → 抛 :class:`~fastapi.HTTPException`，要求先配音/补时长。
    """
    timing = shot_timing(shot, voice)
    measured = timing["voice_duration"]
    planned = int(shot.duration or 0)
    result: dict = {
        "duration": None,
        "source": None,
        "source_label": None,
        "voice_duration": measured,
        "voice_suggested_duration": timing["suggested_duration"],
        "suggested_shot_duration": timing["suggested_shot_duration"],
        "script_duration": planned,
        "synced": False,
        "sync": None,
        "duration_delta": timing["duration_delta"],
        # 没走「实测时长」时的显式原因；成功走实测时长时为 None
        "skipped_reason": None,
        # 走通但需要作者注意的说明（例如已回写镜头时长、请求秒数被纠正）
        "notice": None,
    }

    if measured and timing["suggested_shot_duration"] is not None:
        target = timing["suggested_shot_duration"]
        if requested is not None and float(requested) != float(target):
            result["notice"] = (
                f"镜头 {shot.shot_index} 定稿配音实测 {measured:.2f} 秒，含尾部停顿的建议时长为 "
                f"{timing['suggested_duration']:.2f} 秒（取整 {target} 秒），与本次请求的 "
                f"{float(requested):.2f} 秒不一致；为保持音画对齐，已按配音实测时长生成视频"
            )
        sync = apply_timing(db, shot, timing, dry_run=not apply)
        result["sync"] = sync
        result["synced"] = bool(sync.get("applied"))
        final = sync.get("new_duration") or target
        result["duration"] = float(final)
        result["source"] = DURATION_SOURCE_VOICE
        if sync.get("applied"):
            detail = (
                f"镜头 {shot.shot_index} 已按定稿配音实测 {measured:.2f} 秒把镜头时长从 "
                f"{sync.get('previous_duration')} 秒同步为 {final} 秒"
            )
            result["notice"] = (
                f"{result['notice']}；{detail}" if result["notice"] else detail
            )
            if sync.get("marked_outdated"):
                warning = (
                    f"镜头 {shot.shot_index} 已有图片/视频产物，已标记「下游需复核」："
                    "请按新时长重新生成分镜视频与成片"
                )
                result["notice"] = f"{result['notice']}；{warning}"
        return result

    # ---- 以下均为「没有可用实测配音时长」的显式降级路径 ----
    if voice is not None and not measured:
        reason = (
            f"镜头 {shot.shot_index} 的定稿配音未能读出时长（请检查 ffprobe / 音频文件），"
            "本次无法按配音时长定长"
        )
    elif voice is None and (shot.dialogue or "").strip():
        reason = (
            f"镜头 {shot.shot_index} 还没有定稿配音，本次无法按配音实测时长定长；"
            "建议先在配音工作台完成配音并设为最终配音，再同步时长后生成视频"
        )
    elif voice is None:
        reason = f"镜头 {shot.shot_index} 没有台词，无需配音，本次按剧本时长定长"
    else:  # 理论上不可达：有定稿配音就一定走上面的 measured 分支
        reason = f"镜头 {shot.shot_index} 缺少可用的配音实测时长"

    if requested is not None:
        result.update({
            "duration": round(float(requested), 3),
            "source": DURATION_SOURCE_REQUEST,
            "skipped_reason": f"{reason}；本次按请求的 {float(requested):.2f} 秒生成视频",
        })
    elif planned > 0:
        result.update({
            "duration": float(planned),
            "source": DURATION_SOURCE_SCRIPT,
            "skipped_reason": f"{reason}；本次沿用剧本 {planned} 秒生成视频",
        })
    else:
        # 既没有配音实测时长，也没有剧本时长：绝不猜一个默认值糊过去。
        raise HTTPException(
            status_code=409,
            detail=(
                f"{reason}；该镜头剧本时长也是空的，无法确定视频长度。"
                "请先完成配音并在配音工作台执行「同步时长」，或为镜头补一个剧本时长后再生成视频"
            ),
        )
    result["source_label"] = DURATION_SOURCE_LABELS[result["source"]]
    return result


def create_job(
    db: Session, shot_id: str, motion_prompt: str, negative_prompt: str,
    seed: int | None, width: int, height: int, duration: float | None, fps: int,
    steps: int, profile_id: str | None = None,
) -> dict:
    shot = get_shot(db, shot_id)
    episode = db.get(Episode, shot.episode_id)
    selected = _selected_image(db, shot_id)
    if not selected:
        raise HTTPException(status_code=409, detail="请先在图像生成与审核阶段为该镜头选择最终图片")
    existing = db.query(GenerationJob).filter(
        GenerationJob.target_type == "video", GenerationJob.target_id == shot_id,
        GenerationJob.status.in_(["pending", "running"]),
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="该镜头已有进行中的视频任务")
    if not motion_prompt.strip():
        raise HTTPException(status_code=400, detail="Motion Prompt 不能为空")
    # 「先配音后生视频」体检：**不阻断**，但把状态与中文提示冻结进任务快照，
    # 这样排队期间作者补上配音也不会让已提交的任务语义漂移。
    voice = voice_status(db, shot)
    # 顺序铁律：先定稿配音 → 实测时长回写 Shot.duration → 再按该时长定长。
    # 缺失 / 读不出配音时长时这里会给出显式中文原因（或在毫无依据时 409），
    # 绝不静默沿用默认值。
    final_voice = _final_voice(db, shot_id)
    # 模型档案全部来自配置或**建任务时冻结的成套档位**：不兼容（架构/模板/编码器
    # type/采样器/步长）在这里报错；参数超出模型能力时报中文错误，绝不静默截断
    # 步数或改分辨率。指定 ``profile_id`` 时档位说了算（含步数），未指定则沿用
    # 历史的「配置 + 入参步数」路径，local_dev 默认行为零变化。
    profile_snapshot = (
        freeze_profile_snapshot(profile_id) if profile_id is not None else None
    )
    if profile_snapshot is None:
        profile = video_profile(steps)
    else:
        # 成套档位解析出的档案**完全自描述**（权重 / 编码器 / 采样器 / 模板 / 步数），
        # 因此这里只需按档位重建档案，并把「本次实际步数」一并写进档案：
        # 快照里的 model_version 必须与实际送进 Provider 的步数一致，不能报 20 步跑 8 步。
        profile = _profile_from_frozen(profile_snapshot, steps=steps)
    param_issues = workflow_service.video_parameter_issues(
        profile, steps=steps, fps=fps, width=width, height=height
    )
    if param_issues:
        raise HTTPException(
            status_code=400,
            detail="视频参数与模型能力不匹配：" + "；".join(param_issues)
            + "。请调整参数后重试（不会自动截断成别的值）",
        )
    timing = resolve_video_duration(db, shot, final_voice, duration)
    plan = frame_plan(timing["duration"], fps, profile["frame_step"])
    config = {
        "character": [], "scene": [], "source_asset_id": selected.asset_id,
        "frames": plan["frames"], "fps": plan["fps"], "duration": plan["duration"],
        "actual_duration": plan["actual_duration"],
        # 时长出处：成片为什么是这个长度，必须能一眼回溯
        "duration_source": timing["source"],
        "duration_source_label": DURATION_SOURCE_LABELS[timing["source"]],
        "duration_notice": timing["notice"],
        "duration_skipped_reason": timing["skipped_reason"],
        "duration_synced": timing["synced"],
        "script_duration": timing["script_duration"],
        "voice_suggested_duration": timing["voice_suggested_duration"],
        # 冻结当时生效的定稿配音（无配音时也如实记录，便于回溯成片为何无声）
        "voice_status": voice["status"],
        "voice_asset_voice_id": voice["voice_id"],
        "voice_version": voice["voice_version"],
        "voice_duration": (
            timing["voice_duration"] if timing["voice_duration"] is not None
            else voice["voice_duration"]
        ),
        "voice_notice": voice["notice"],
        # 模型版本冻结：排队期间改 .env / 换模型都不会让已提交任务漂移
        "video_model_id": profile["model_id"],
        "video_model_version": profile["model_version"],
        "video_model_profile": workflow_service.video_profile_snapshot(profile),
    }
    if profile_snapshot is not None:
        # 成套档位快照整份冻结：档位名 + 图像/视频/交付规格一次写死，
        # worker 只认这里，不再回读全局 Profile 或环境变量。
        frozen = dict(profile_snapshot)
        # 快照里的视频档案必须与**本次实际执行**的档案逐字一致（含实际步数），
        # 否则 worker 复原出的步数会与 job.steps / Provider 收到的参数不符。
        frozen["video_model_profile"] = workflow_service.video_profile_snapshot(profile)
        declared_steps = frozen.get("video_steps")
        if declared_steps is not None and declared_steps != profile["steps"]:
            # 请求步数覆盖档位默认值：显式记录，绝不「报 20 步却跑 8 步」
            frozen["video_steps_declared"] = declared_steps
            config["video_steps_notice"] = (
                f"本次按请求 {profile['steps']} 步执行，覆盖档位 {frozen['name']} 默认的 "
                f"{declared_steps} 步；两者都保留在任务快照里（不静默截断也不静默改档）"
            )
        frozen["video_steps"] = profile["steps"]
        config["profile_id"] = frozen["name"]
        config["profile_snapshot"] = frozen
    job = GenerationJob(
        project_id=episode.project_id, episode_id=episode.id, shot_id=shot.id,
        target_type="video", target_id=shot.id, progress_message="等待视频生成",
        prompt=motion_prompt.strip(), negative_prompt=negative_prompt.strip(),
        generation_model=f"{profile['model_id']}:{profile['model_name']}",
        workflow_name=profile["workflow_template"], variations=1,
        seed=seed if seed is not None else random.randint(0, 2**31 - 1),
        width=width, height=height, steps=steps, upscale=1,
        reference_override=json.dumps(config),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    from app.workers import generation_worker
    generation_worker.enqueue(job.id)
    return {
        **_job_out(job, db),
        # 前端据此在视频面板展示「该镜头是否已配音」的降级提示
        "voice_status": voice["status"],
        # 既有契约：voice_notice 只承载「先配音后生视频」体检提示，
        # 不能被时长原因覆盖（否则前端读不到「还没有配音」这句关键提示）。
        "voice_notice": voice["notice"],
        # 「为什么没按配音实测时长定长」单独用一个键承载，两条信息都要保留
        "voice_duration_notice": timing["skipped_reason"],
        "voice_duration": config["voice_duration"],
        "voice_suggested_duration": timing["voice_suggested_duration"],
        # 时长出处（前端据此解释「为什么是 3 秒」），以及定长前是否回写了镜头时长
        "duration": plan["duration"],
        "actual_duration": plan["actual_duration"],
        "frames": plan["frames"],
        "fps": plan["fps"],
        "duration_source": timing["source"],
        "duration_source_label": DURATION_SOURCE_LABELS[timing["source"]],
        "duration_notice": timing["notice"],
        "duration_skipped_reason": timing["skipped_reason"],
        "duration_synced": timing["synced"],
        "shot_duration": db.get(Shot, shot_id).duration,
        "script_duration": timing["script_duration"],
        # 本次冻结的视频模型（前端可直接展示「用哪个模型 / 步数」）
        "video_model_id": profile["model_id"],
        "video_model_label": profile["label"],
        "video_model_version": profile["model_version"],
        "video_workflow_template": profile["workflow_template"],
        # 冻结的成套档位摘要（未指定档位时为 None）：前端据此显示「这条任务用的是
        # 哪一档、几步」，并与「排队期改全局 Profile 不会漂移」的事实对齐。
        "profile": (
            {
                "id": config["profile_snapshot"]["name"],
                "label": config["profile_snapshot"].get("label"),
                "video_steps": config["profile_snapshot"].get("video_steps"),
                "video_model_id": config["video_model_id"],
                "video_steps_notice": config.get("video_steps_notice"),
            }
            if "profile_snapshot" in config else None
        ),
    }


def _validate_batch_profile_params(params: dict) -> None:
    """整集批量建任务前，用冻结档位一次性校验本次请求的全部参数。

    单镜头接口靠 ``create_job`` 的校验抛 400；批量接口若不做这件事，
    每个镜头的 400 都会被 skip 计数吞掉，作者只会看到「全部跳过」的 200。
    """
    profile_id = params.get("profile_id")
    if profile_id is None:
        return
    snapshot = freeze_profile_snapshot(profile_id)
    probe_keys = ("steps", "fps", "width", "height")
    if not all(params.get(key) is not None for key in probe_keys):
        # 参数不完整时交给单镜头接口报它自己的中文错误，这里不重复判。
        return
    profile = _profile_from_frozen(snapshot, steps=params["steps"])
    issues = workflow_service.video_parameter_issues(
        profile, steps=params["steps"], fps=params["fps"],
        width=params["width"], height=params["height"],
    )
    if issues:
        raise HTTPException(
            status_code=400,
            detail="视频参数与模型能力不匹配：" + "；".join(issues)
            + "。请调整参数后重试（不会自动截断成别的值）",
        )


def create_jobs_for_episode(db: Session, episode_id: str, **params) -> dict:
    # 非法档位 / 越界参数必须先整体拦一次：否则每个镜头都会抛 400 被下方
    # ``except HTTPException`` 记成 skipped，对外返回 200「全部跳过」——
    # 把参数错误静默降级成正常响应。
    _validate_batch_profile_params(params)
    shots = db.query(Shot).filter(Shot.episode_id == episode_id).order_by(Shot.shot_index).all()
    if not shots:
        raise HTTPException(status_code=404, detail="该集还没有分镜")
    created = []
    skipped = []
    for shot in shots:
        try:
            created.append(create_job(db, shot.id, **params))
        except HTTPException as exc:
            skipped.append({"shot_id": shot.id, "shot_index": shot.shot_index, "reason": exc.detail})
    # 整集批量：把「哪些镜头还没配音」汇总成一条可操作提示，绝不静默降级
    unvoiced = [
        item["voice_notice"] for item in created
        if item.get("voice_status") == VOICE_STATUS_MISSING and item.get("voice_notice")
    ]
    # 时长同步汇总：整集一次说清楚「哪些镜头按配音实测时长定长了、哪些没有」
    synced = [item["shot_id"] for item in created if item.get("duration_synced")]
    unsynced = [
        item["duration_skipped_reason"] for item in created
        if item.get("duration_source") != DURATION_SOURCE_VOICE
        and item.get("duration_skipped_reason")
    ]
    return {
        "created": created,
        "skipped": skipped,
        "voice_notice": (
            f"{len(unvoiced)} 个镜头还没有定稿配音，建议先在配音工作台补齐再合成成片"
            if unvoiced else None
        ),
        "unvoiced_shot_count": len(unvoiced),
        "duration_synced_shot_ids": synced,
        "duration_synced_count": len(synced),
        "duration_unsynced_reasons": unsynced,
        "duration_unsynced_shot_count": len(unsynced),
    }


def _video_out(db: Session, video: ShotVideo) -> dict:
    job = db.get(GenerationJob, video.generation_job_id)
    asset = db.get(Asset, video.asset_id)
    config = json.loads(job.reference_override or "{}") if job else {}
    return {
        "id": video.id, "shot_id": video.shot_id, "asset_id": video.asset_id,
        "generation_job_id": video.generation_job_id, "created_at": video.created_at,
        "width": job.width if job else asset.width if asset else None,
        "height": job.height if job else asset.height if asset else None,
        "frames": config.get("frames"), "fps": config.get("fps"),
        "duration": config.get("actual_duration"),
        # 时长出处：这一版视频是按配音实测时长生成的，还是降级用了剧本时长
        "duration_source": config.get("duration_source"),
        "duration_source_label": config.get("duration_source_label"),
        "voice_duration": config.get("voice_duration"),
        "seed": job.seed if job else None, "steps": job.steps if job else None,
        "motion_prompt": job.prompt if job else None,
        # 这一版视频由哪个模型 / 工作流产出（快照冻结，事后可回溯）
        "video_model_id": config.get("video_model_id"),
        "video_model_version": config.get("video_model_version"),
        "workflow_name": job.workflow_name if job else None,
    }


def _needs_duration_sync(shot: Shot, voice: ShotVoice | None) -> bool:
    """该镜头是否「已有实测配音时长但还没同步进剧本时长」。"""
    timing = shot_timing(shot, voice)
    return bool(timing["voice_duration"]) and bool(timing["needs_sync"])


def _duration_sync_notice(shot: Shot, voice: ShotVoice | None) -> str | None:
    """未同步时给出可直接执行的中文下一步；已同步或无配音时返回 ``None``。"""
    timing = shot_timing(shot, voice)
    if not timing["voice_duration"]:
        return None
    if not timing["needs_sync"]:
        return None
    return (
        f"镜头 {shot.shot_index} 定稿配音实测 {timing['voice_duration']:.2f} 秒，"
        f"建议镜头时长 {timing['suggested_shot_duration']} 秒，"
        f"剧本当前是 {timing['shot_duration']} 秒：请先执行「同步时长」再生成视频，"
        "否则成片时长会与配音对不上"
    )


def _duration_source_of(shot: Shot, voice: ShotVoice | None) -> str:
    """此刻为该镜头建视频任务会采用的时长出处（供面板展示，不建任务）。"""
    timing = shot_timing(shot, voice)
    if timing["voice_duration"] and timing["suggested_shot_duration"] is not None:
        return DURATION_SOURCE_VOICE
    if int(shot.duration or 0) > 0:
        return DURATION_SOURCE_SCRIPT
    return DURATION_SOURCE_MISSING


def episode_videos(db: Session, episode_id: str) -> dict:
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")
    shots = db.query(Shot).filter(Shot.episode_id == episode_id).order_by(Shot.shot_index).all()
    result = []
    for shot in shots:
        selected = _selected_image(db, shot.id)
        active = db.query(GenerationJob).filter(
            GenerationJob.target_type == "video", GenerationJob.target_id == shot.id,
            GenerationJob.status.in_(["pending", "running"]),
        ).first()
        # 「最近一次视频任务」：失败 / 已取消 / 已完成也必须能回到前端。
        # 只查 pending/running 会让一次失败的生成在界面上彻底消失——作者看不到
        # 失败原因、也没有重试入口，只能干等，是必须堵上的死局。
        last = (
            db.query(GenerationJob)
            .filter(
                GenerationJob.target_type == "video",
                GenerationJob.target_id == shot.id,
            )
            .order_by(GenerationJob.created_at.desc())
            .first()
        )
        videos = db.query(ShotVideo).filter(ShotVideo.shot_id == shot.id).order_by(ShotVideo.created_at.desc()).all()
        voice = voice_status(db, shot)
        # shot_timing 要的是 ShotVoice 行（含 ffprobe 实测 duration），
        # 不是 voice_status 返回的 dict；这里取同一「定稿」口径的 ORM 行。
        # 未定稿时传 None：绝不用候选版本冒充定稿去算时长。
        final_voice = _final_voice(db, shot.id)
        result.append({
            "shot_id": shot.id, "shot_index": shot.shot_index,
            "description": shot.action, "duration": shot.duration,
            "dialogue": shot.dialogue,
            "selected_image": {"asset_id": selected.asset_id, "id": selected.id} if selected else None,
            "active_job": _job_out(active) if active else None,
            "last_job": _job_out(last) if last else None,
            "videos": [_video_out(db, video) for video in videos],
            # 「先配音后生视频」：逐镜标注配音状态与视频建议时长
            "voice_status": voice["status"],
            "voice_id": voice["voice_id"],
            "voice_version": voice["voice_version"],
            "voice_duration": voice["voice_duration"],
            "voice_notice": voice["notice"],
            "suggested_duration": (
                round(voice["voice_duration"] + VOICE_TAIL_PADDING, 3)
                if voice["voice_duration"] else None
            ),
            # 音画对齐铁律：实测时长没写回 Shot.duration 之前就生成视频，
            # 成片长度会与配音对不上。这里逐镜给出「还需同步」的显式提示。
            "needs_duration_sync": _needs_duration_sync(shot, final_voice),
            "duration_sync_notice": _duration_sync_notice(shot, final_voice),
            # 现在为这个镜头创建视频任务会用的时长出处（voice / script / missing）
            "duration_source": _duration_source_of(shot, final_voice),
            # 与配音工作台（voice_generation_service.shot_timing）复用同一套取整
            # 实现：「建议镜头时长」就是同步按钮真正写回 Shot.duration 的整数。
            # 两个面板若各算一份，作者会按两个不同数字改剧本。
            "suggested_shot_duration": _suggest_shot_duration(
                _suggest_duration(voice["voice_duration"])
            ),
        })
    return {"episode_id": episode_id, "title": episode.title, "shots": result}


def _frozen_frame_plan(config: dict) -> tuple[int, int, float]:
    """从冻结快照里取出 ``(frames, fps, 真实时长)``，并校验三者自洽。

    为什么校验：快照是任务与成片之间的唯一契约。一旦 ``frames`` / ``fps`` /
    ``duration`` 互相矛盾（历史任务、被手改的库），按快照生成就会出现
    「界面说 4 秒、成片 3.1 秒」这类无法解释的偏差。此时必须失败并说明
    怎么修，而不是静默挑一个值继续跑。
    """
    try:
        frames = int(config["frames"])
        fps = int(config["fps"])
    except (KeyError, TypeError, ValueError):
        raise RuntimeError(
            "视频任务的时长快照已损坏（缺少 frames/fps），无法确定成片长度；"
            "请删除该任务后在视频面板重新生成"
        ) from None
    if frames <= 0 or fps <= 0:
        raise RuntimeError(
            "视频任务的时长快照无效（frames/fps 必须为正数）；请重新生成视频任务"
        )
    actual = frames / fps
    frozen = config.get("duration")
    if frozen is None:
        raise RuntimeError(
            "视频任务快照缺少冻结时长（duration），无法确定成片长度；"
            "请重新生成视频任务（新任务会记录定稿配音的实测时长）"
        )
    frozen = float(frozen)
    if abs(actual - frozen) > 1.0 / fps + 1e-6:
        raise RuntimeError(
            f"视频任务快照自相矛盾：{frozen:.2f} 秒无法用 {frames} 帧 / {fps} fps "
            f"（实际 {actual:.2f} 秒）表达；请重新生成视频任务以重建时长快照"
        )
    return frames, fps, round(actual, 3)


def _frozen_video_profile(config: dict, generation_model: str | None = None) -> dict:
    """从快照取回冻结的视频模型档案。只有「改造前创建、排队跨过升级」的任务才
    可能没有该字段；此时仅当当前配置的模型名与任务冻结的 ``generation_model``
    一致才允许续跑，否则报可操作中文错误——绝不因为缺字段就换模型出片。
    """
    # 优先读成套档位快照里的视频档案：新建任务会把档位与实际步数一起冻结在
    # ``profile_snapshot`` 里，其 ``video_model_profile`` 与顶层键同源但更权威
    # （例如档位步数被显式覆盖时，摘要与本次真实步数一致）。
    snapshot = config.get("profile_snapshot")
    frozen = (
        snapshot.get("video_model_profile")
        if isinstance(snapshot, dict) and isinstance(snapshot.get("video_model_profile"), dict)
        else None
    )
    if not (isinstance(frozen, dict) and frozen.get("model_id")):
        frozen = config.get("video_model_profile")
    if isinstance(frozen, dict) and frozen.get("model_id"):
        profile = dict(frozen)
        # 快照里是 list（JSON），运行期恢复成 tuple 以便与目录定义同形
        for key in ("fps_range", "size_range", "supported_samplers"):
            if isinstance(profile.get(key), list):
                profile[key] = tuple(profile[key])
        # 残缺快照必须在提交前拦下，否则执行链会以英文 KeyError 收场。
        field_issues = workflow_service.video_profile_field_issues(profile)
        if field_issues:
            raise RuntimeError(
                f"该视频任务的模型快照不完整（任务创建时的版本记录缺字段）："
                + "；".join(field_issues)
                + "。请删除该任务后在视频面板重新生成（新任务会重新冻结完整模型档案）"
            )
        return profile

    profile = workflow_service.resolve_video_profile()
    frozen_name = (generation_model or "").rsplit(":", 1)[-1]
    if frozen_name and frozen_name != profile["model_name"]:
        raise RuntimeError(
            f"该视频任务的快照没有记录模型版本（改造前创建），当前配置的模型是 "
            f"{profile['model_name']}，与任务冻结的 {frozen_name} 不一致，无法保证成片与预期一致。"
            "请删除该任务后在视频面板重新生成（新任务会冻结模型版本）"
        )
    return profile


async def run_job(job_id: str, provider) -> None:
    from app.database.connection import SessionLocal
    db = SessionLocal()
    try:
        job = db.get(GenerationJob, job_id)
        if not job or job.target_type != "video" or job.status == "cancelled":
            return
        config = json.loads(job.reference_override or "{}")
        source = db.get(Asset, config.get("source_asset_id"))
        if not source:
            raise RuntimeError("任务冻结的定稿图片记录已丢失")
        # 时长只认任务快照里冻结的那个数（排队期间配音/剧本再改也不让任务漂移）；
        # 快照缺失或不自洽时直接报可操作中文错误，绝不回退到别的默认值。
        frames, fps, frozen_duration = _frozen_frame_plan(config)
        # 模型档案同样只认快照：排队期间换模型 / 改配置不得影响已提交任务。
        profile = _frozen_video_profile(config, job.generation_model)
        # 源图路径经存储抽象解析（相对 key 也可），不再硬编码本地路径拼接；
        # 存在性由 Provider 侧校验，这里不新增前置检查（保持原有行为契约）。
        source_path = asset_service.media_storage().resolve(source.file_path)
        job.status = "running"
        job.progress = 0
        job.progress_message = (
            f"准备 {profile['label']} 模型与定稿图片（{frozen_duration:.2f} 秒，"
            f"来源：{DURATION_SOURCE_LABELS.get(config.get('duration_source'), '任务快照')}）"
        )
        job.error_message = None
        job.completed_at = None
        job.attempts += 1
        db.commit()

        def is_cancelled():
            db.expire_all()
            return db.get(GenerationJob, job_id).status == "cancelled"

        async def update_progress(percent: int, message: str):
            db.expire_all()
            current = db.get(GenerationJob, job_id)
            if current.status == "cancelled":
                return
            current.progress = max(current.progress or 0, min(100, percent))
            current.progress_message = message[:255]
            db.commit()

        content = await provider.generate_video(
            source_path=source_path, prompt=job.prompt,
            negative_prompt=job.negative_prompt or DEFAULT_NEGATIVE_PROMPT,
            seed=job.seed, width=job.width, height=job.height,
            frames=frames, fps=fps, steps=job.steps,
            progress_callback=update_progress, cancel_callback=is_cancelled,
            profile=profile,
        )
        if is_cancelled():
            return
        rel_path = f"projects/{job.project_id}/videos/{uuid.uuid4().hex[:12]}.mp4"
        # 落盘只走存储抽象（自动建目录），相对 key 形态与此前完全一致。
        output_path = asset_service.media_storage().write_bytes(rel_path, content)
        asset = Asset(
            project_id=job.project_id, asset_type="shot_video", file_path=rel_path,
            mime_type="video/mp4", width=job.width, height=job.height,
            generation_model=job.generation_model, prompt=job.prompt,
        )
        db.add(asset)
        db.flush()
        video = ShotVideo(shot_id=job.shot_id, asset_id=asset.id, generation_job_id=job.id)
        db.add(video)
        job.result_asset_id = asset.id
        job.status = "completed"
        job.progress = 100
        job.progress_message = (
            f"视频生成完成（{profile['label']}，{round(frames / fps, 2)} 秒，"
            f"来源：{DURATION_SOURCE_LABELS.get(config.get('duration_source'), '任务快照')}）"
        )
        job.completed_at = datetime.now(timezone.utc)
        db.commit()
    except Exception as exc:
        db.rollback()
        cancelled = False
        job = db.get(GenerationJob, job_id)
        if job:
            cancelled = job.status == "cancelled" or str(exc) == "GENERATION_CANCELLED_BY_USER"
            job.status = "cancelled" if cancelled else "failed"
            job.progress_message = "已停止视频生成" if cancelled else "视频生成失败"
            job.error_message = None if cancelled else str(exc)
            job.completed_at = datetime.now(timezone.utc)
            db.commit()
        if not cancelled:
            raise
    finally:
        db.close()
