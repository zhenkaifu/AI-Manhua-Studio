import json
import random
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.paths import data_dir
from app.database.models import Asset, Episode, GenerationJob, Shot, ShotImage, ShotVideo
from app.services.episode_service import get_shot
from app.services.image_generation_service import _job_out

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
    duration = duration or shot.duration or 3
    frames = max(9, 8 * round((duration * fps - 1) / 8) + 1)
    actual_duration = frames / fps
    config = {
        "character": [], "scene": [], "source_asset_id": selected.asset_id,
        "frames": frames, "fps": fps, "duration": duration,
        "actual_duration": actual_duration,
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
    return _job_out(job, db)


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
    return {"created": created, "skipped": skipped}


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
        videos = db.query(ShotVideo).filter(ShotVideo.shot_id == shot.id).order_by(ShotVideo.created_at.desc()).all()
        result.append({
            "shot_id": shot.id, "shot_index": shot.shot_index,
            "description": shot.action, "duration": shot.duration,
            "selected_image": {"asset_id": selected.asset_id, "id": selected.id} if selected else None,
            "active_job": _job_out(active) if active else None,
            "videos": [_video_out(db, video) for video in videos],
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
