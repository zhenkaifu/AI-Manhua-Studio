import json
import random
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.paths import data_dir
from app.database.models import (
    Asset,
    Episode,
    GenerationJob,
    Shot,
    ShotImage,
    ShotVideo,
    ShotVoice,
)
from app.services.episode_service import get_shot
from app.services.image_generation_service import _job_out
from app.services.voice_generation_service import (
    VOICE_TAIL_PADDING,
    _suggest_duration,
    _suggest_shot_duration,
)

DEFAULT_MOTION_PROMPT = (
    "clearly visible natural body movement, gentle blinking, hair and clothes swaying, "
    "preserve the original character, outfit, background and composition, static camera"
)
DEFAULT_NEGATIVE_PROMPT = (
    "camera movement, zoom, scene change, different character, changed outfit, "
    "changed background, distorted face, extra limbs, morphing, flicker, blurry, low quality, frozen frame"
)
VIDEO_MODEL = "checkpoint:ltxv:ltxv-2b-0.9.8-distilled-fp8.safetensors"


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



def create_job(
    db: Session, shot_id: str, motion_prompt: str, negative_prompt: str,
    seed: int | None, width: int, height: int, duration: float | None, fps: int,
    steps: int,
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
    duration = duration or shot.duration or 3
    frames = max(9, 8 * round((duration * fps - 1) / 8) + 1)
    actual_duration = frames / fps
    config = {
        "character": [], "scene": [], "source_asset_id": selected.asset_id,
        "frames": frames, "fps": fps, "duration": duration,
        "actual_duration": actual_duration,
        # 冻结当时生效的定稿配音（无配音时也如实记录，便于回溯成片为何无声）
        "voice_status": voice["status"],
        "voice_asset_voice_id": voice["voice_id"],
        "voice_version": voice["voice_version"],
        "voice_duration": voice["voice_duration"],
        "voice_notice": voice["notice"],
    }
    job = GenerationJob(
        project_id=episode.project_id, episode_id=episode.id, shot_id=shot.id,
        target_type="video", target_id=shot.id, progress_message="等待视频生成",
        prompt=motion_prompt.strip(), negative_prompt=negative_prompt.strip(),
        generation_model=VIDEO_MODEL, workflow_name="ltxv_i2v", variations=1,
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
        "voice_notice": voice["notice"],
        "voice_duration": voice["voice_duration"],
    }


def create_jobs_for_episode(db: Session, episode_id: str, **params) -> dict:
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
    return {
        "created": created,
        "skipped": skipped,
        "voice_notice": (
            f"{len(unvoiced)} 个镜头还没有定稿配音，建议先在配音工作台补齐再合成成片"
            if unvoiced else None
        ),
        "unvoiced_shot_count": len(unvoiced),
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
        "seed": job.seed if job else None, "steps": job.steps if job else None,
        "motion_prompt": job.prompt if job else None,
    }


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
            # 与配音工作台（voice_generation_service.shot_timing）复用同一套取整
            # 实现：「建议镜头时长」就是同步按钮真正写回 Shot.duration 的整数。
            # 两个面板若各算一份，作者会按两个不同数字改剧本。
            "suggested_shot_duration": _suggest_shot_duration(
                _suggest_duration(voice["voice_duration"])
            ),
        })
    return {"episode_id": episode_id, "title": episode.title, "shots": result}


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
        source_path = data_dir() / source.file_path
        job.status = "running"
        job.progress = 0
        job.progress_message = "准备 LTX-Video 模型与定稿图片"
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
            frames=config["frames"], fps=config["fps"], steps=job.steps,
            progress_callback=update_progress, cancel_callback=is_cancelled,
        )
        if is_cancelled():
            return
        rel_path = f"projects/{job.project_id}/videos/{uuid.uuid4().hex[:12]}.mp4"
        output_path = data_dir() / rel_path
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(content)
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
        job.progress_message = "视频生成完成"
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
