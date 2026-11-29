"""视频生成 HTTP 接口。

分层约束（AGENTS.md §2.2）：本层只做请求校验、调用
``app/services/video_generation_service``、把已知异常翻成可操作中文
``HTTPException``；不写 SQL、不调外部进程。

「先配音后生视频」纪律：
    * 缺少定稿配音时**不阻断**视频生成（那是作者的自由选择），
      但响应里必须带 ``voice_status`` 与中文 ``voice_notice``，
      说明「成片该镜头将无人声」这类代价，绝不静默降级；
    * 单独提供 ``/shots/{id}/video-voice-check``，供前端在点击「生成视频」
      之前就展示配音体检结果（不需要先建任务）。
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.services import video_generation_service
from app.services.episode_service import get_shot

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
    """为单镜头创建视频任务。缺配音不阻断，但返回中文降级说明。"""
    return video_generation_service.create_job(db, shot_id, **data.model_dump())


@router.post("/episodes/{episode_id}/generate-videos")
def generate_episode_videos(episode_id: str, data: VideoGenerateRequest, db: Session = Depends(get_db)):
    """整集批量生成视频，汇总「N 个镜头还没有定稿配音」提示。"""
    return video_generation_service.create_jobs_for_episode(db, episode_id, **data.model_dump())


@router.get("/episodes/{episode_id}/videos")
def list_episode_videos(episode_id: str, db: Session = Depends(get_db)):
    """整集视频总览，逐镜附带配音状态与建议视频时长（来自实测配音时长）。"""
    return video_generation_service.episode_videos(db, episode_id)


@router.get("/shots/{shot_id}/video-voice-check")
def shot_video_voice_check(shot_id: str, db: Session = Depends(get_db)):
    """点击「生成视频」前的配音体检：只读，不建任务、不改任何记录。

    返回 ``status``（ready / unmeasured / missing / silent）、
    ``voice_duration``（ffprobe 实测，缺配音时为 null）与 ``suggested_duration``。
    """
    shot = get_shot(db, shot_id)
    current = video_generation_service.voice_status(db, shot)
    measured = current["voice_duration"]
    return {
        "shot_id": shot.id,
        "shot_index": shot.shot_index,
        "shot_duration": shot.duration,
        "dialogue": shot.dialogue,
        **current,
        # 建议视频时长 = 实测配音时长 + 尾部停顿；无实测时长时为 null（不估算）
        "suggested_duration": (
            round(measured + video_generation_service.VOICE_TAIL_PADDING, 3)
            if measured
            else None
        ),
        "voice_tail_padding": video_generation_service.VOICE_TAIL_PADDING,
    }
