from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.services import video_generation_service

router = APIRouter(tags=["video-generation"])


class VideoGenerateRequest(BaseModel):
    motion_prompt: str = video_generation_service.DEFAULT_MOTION_PROMPT
    negative_prompt: str = video_generation_service.DEFAULT_NEGATIVE_PROMPT
    seed: int | None = Field(default=None, ge=0)
    width: int = Field(default=512, ge=256, le=768)
    height: int = Field(default=288, ge=256, le=768)
    duration: float | None = Field(default=None, ge=1, le=12)
    fps: int = Field(default=8, ge=4, le=16)
    steps: int = Field(default=8, ge=4, le=24)


@router.post("/shots/{shot_id}/generate-video")
def generate_video(shot_id: str, data: VideoGenerateRequest, db: Session = Depends(get_db)):
    return video_generation_service.create_job(db, shot_id, **data.model_dump())


@router.post("/episodes/{episode_id}/generate-videos")
def generate_episode_videos(episode_id: str, data: VideoGenerateRequest, db: Session = Depends(get_db)):
    return video_generation_service.create_jobs_for_episode(db, episode_id, **data.model_dump())


@router.get("/episodes/{episode_id}/videos")
def list_episode_videos(episode_id: str, db: Session = Depends(get_db)):
    return video_generation_service.episode_videos(db, episode_id)
