"""整集合成与导出（FFmpeg）HTTP 接口。

分层约束（AGENTS.md §2.2）：本层只做请求解析、Pydantic 校验、调用
``app/services/episode_export_service``，并把异常翻译成可操作的中文
``HTTPException``；不拼 ffmpeg 参数、不写 SQL、不直接操作数据库模型。

长耗时合成走 ``GenerationJob`` + ``generation_worker`` 异步队列：
    * ``POST /episodes/{id}/export`` 只做体检、冻结快照、入队，立刻返回任务；
    * 进度来自 ffmpeg 的真实输出，``progress`` 是真实百分比，
      ``progress_message`` 是当前阶段（拼接/校验等无精确比例的阶段只给文本）；
    * 取消 / 重试都有独立端点，重试会**新增**成片版本而不是覆盖旧版本。
"""

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.core.config import settings
from app.database.connection import get_db
from app.providers import ffmpeg_provider as ff
from app.services import episode_export_service

router = APIRouter(tags=["episode-export"])


class EpisodeExportRequest(BaseModel):
    """整集导出参数。全部可省略，省略时使用 ``backend/.env`` 里的默认值。

    显式传入的分辨率/帧率/音量会冻结进任务快照，排队期间改配置不会影响
    已提交的任务，便于复现同一份成片。
    """

    width: int | None = Field(default=None, ge=256, le=3840, description="成片宽度")
    height: int | None = Field(default=None, ge=256, le=2160, description="成片高度")
    fps: int | None = Field(default=None, ge=8, le=60, description="成片帧率")
    subtitle_mode: str = Field(
        default="burned",
        description="字幕方式：burned 烧录进画面 / soft 软字幕封装 / off 不处理字幕",
    )
    bgm_asset_id: str | None = Field(
        default=None, description="背景音乐素材 ID（项目内的音频 Asset），留空则无 BGM"
    )
    bgm_volume: float | None = Field(
        default=None, ge=0.0, le=1.0, description="背景音乐音量（0–1），默认 0.18"
    )
    prefer_video: bool = Field(
        default=True,
        description="优先使用分镜视频；为 false 时一律用定稿图片定格（便于对比）",
    )
    profile_id: str | None = Field(
        default=None,
        description=(
            "本次导出使用的成套算力/模型档位（如 local_dev / cloud_hq）。"
            "未知档位名直接 400，绝不回退默认档；留空则按当前配置"
        ),
    )
    fast_recompose: bool = Field(
        default=False,
        description=(
            "快速重合片：未变更镜头直接复用片段缓存，只重渲染改动过的镜头。"
            "没有历史成片时等价于完整导出"
        ),
    )


class ShotReworkRequest(BaseModel):
    """单镜定向重做参数：``action`` 决定其余字段的语义。

    ``image``：可传 prompt / negative_prompt / seed / steps / width / height；
    ``video``：可传 motion_prompt / negative_prompt / seed / width / height / fps / steps；
    ``voice``：可传 text / voice（不传则用镜头台词与角色默认音色）；
    ``duration``：必须传 ``duration``（整数秒）。
    """

    action: str = Field(description="重做动作：image / video / voice / duration")
    prompt: str | None = Field(default=None, description="图片 Prompt（action=image）")
    negative_prompt: str | None = Field(default=None, description="反向 Prompt")
    seed: int | None = Field(default=None, ge=0, description="随机种子")
    steps: int | None = Field(default=None, ge=1, le=60, description="采样步数")
    width: int | None = Field(default=None, ge=256, le=2048, description="生成宽度")
    height: int | None = Field(default=None, ge=256, le=2048, description="生成高度")
    fps: int | None = Field(default=None, ge=4, le=24, description="视频帧率（action=video）")
    # 范围不在 Pydantic 层做：越界要返回可读的**中文** 400（含合法区间说明），
    # 而不是 Pydantic 的结构化英文 422。校验口径见
    # ``episode_export_service.rework_shot``（1–600 秒）。
    duration: int | None = Field(
        default=None, description="镜头时长整数秒（action=duration，合法 1–600）"
    )
    motion_prompt: str | None = Field(default=None, description="运动描述（action=video）")
    text: str | None = Field(default=None, description="配音文本（action=voice）")
    voice: str | None = Field(default=None, description="音色（action=voice）")
    profile_id: str | None = Field(
        default=None, description="成套算力/模型档位（action=image / video）"
    )


class FastRecomposeRequest(BaseModel):
    """快速重合片参数：全部可省略，省略时**沿用最新成片冻结的参数**。

    为什么默认沿用旧成片而不是当前配置：用户只想改一个镜头，
    不希望整集画幅、字幕方式、BGM 跟着变。
    """

    subtitle_mode: str | None = Field(
        default=None, description="字幕方式（省略则沿用上一版成片）"
    )
    bgm_asset_id: str | None = Field(
        default=None, description="背景音乐素材 ID（省略则沿用上一版成片）"
    )
    bgm_volume: float | None = Field(
        default=None, ge=0.0, le=1.0, description="背景音乐音量（省略则沿用上一版成片）"
    )
    prefer_video: bool | None = Field(
        default=None, description="是否优先用分镜视频（省略则沿用上一版成片）"
    )
    profile_id: str | None = Field(
        default=None, description="成套算力/模型档位（省略则沿用上一版成片）"
    )
    width: int | None = Field(default=None, ge=256, le=3840, description="成片宽度")
    height: int | None = Field(default=None, ge=256, le=2160, description="成片高度")
    fps: int | None = Field(default=None, ge=8, le=60, description="成片帧率")


@router.get("/export-config")
def export_config():
    """导出能力探测：FFmpeg 是否可用 + 默认参数（**不含任何凭据**）。

    前端据此提前提示安装 FFmpeg，而不是等用户点了导出才在任务里失败。
    """
    try:
        info = ff.ensure_available()
        available, detail, version = True, None, info["version"]
    except ff.FFmpegError as exc:
        available, detail, version = False, str(exc), None
    font = ff.resolve_subtitle_font()
    return {
        "available": available,
        "detail": detail,
        "version": version,
        "defaults": {
            "width": settings.ffmpeg_width,
            "height": settings.ffmpeg_height,
            "fps": settings.ffmpeg_fps,
            "crf": settings.ffmpeg_crf,
            "preset": settings.ffmpeg_preset,
            "audio_bitrate": settings.ffmpeg_audio_bitrate,
            "bgm_volume": settings.ffmpeg_bgm_volume,
            "fade_seconds": settings.ffmpeg_fade_seconds,
        },
        "subtitle_modes": list(episode_export_service.SUBTITLE_MODES),
        "subtitle_font": font,
        "subtitle_font_found": bool(font),
        "subtitle_notice": (
            None
            if font
            else "未找到可用的中文字体：烧录字幕会自动降级为软字幕并保留 .srt "
                 "（可用 FFMPEG_SUBTITLE_FONT 指定字体文件）"
        ),
    }


@router.get("/episodes/{episode_id}/export/preflight")
def export_preflight(
    episode_id: str,
    prefer_video: bool = True,
    bgm_asset_id: str | None = None,
    db: Session = Depends(get_db),
):
    """导出前体检：能否导出、缺哪些素材、预计时长、选中 BGM 是否可用。

    不创建任务、不写库；``bgm_asset_id`` 有值时同时校验该音频素材
    （不存在 / 非音频 / 文件丢失），结果在 ``bgm`` 字段里。
    """
    return episode_export_service.preflight(
        db, episode_id, prefer_video=prefer_video, bgm_asset_id=bgm_asset_id
    )


@router.post("/episodes/{episode_id}/export")
def create_export(
    episode_id: str,
    data: EpisodeExportRequest | None = None,
    db: Session = Depends(get_db),
):
    """创建整集导出任务（冻结逐镜头素材与参数快照后异步合成）。"""
    payload = data or EpisodeExportRequest()
    return episode_export_service.create_job(
        db,
        episode_id,
        width=payload.width,
        height=payload.height,
        fps=payload.fps,
        subtitle_mode=payload.subtitle_mode,
        bgm_asset_id=payload.bgm_asset_id,
        bgm_volume=payload.bgm_volume,
        prefer_video=payload.prefer_video,
        profile_id=payload.profile_id,
        fast_recompose=payload.fast_recompose,
    )


@router.get("/shots/{shot_id}/mix-preview")
def mix_preview(shot_id: str, db: Session = Depends(get_db)):
    """单镜头「视频 + 配音」合音预览：返回可直接播放的临时 MP4。

    纯 CPU 混流（无模型推理，不占显存），因此可以与生成任务并行。
    本层只做参数校验与错误码映射；素材解析与时长决策在
    ``episode_export_service.mix_preview``，ffmpeg 细节在
    ``providers/ffmpeg_provider.mix_voice_into_video``。
    """
    preview = episode_export_service.mix_preview(db, shot_id)
    path: Path = preview["path"]
    if not path.is_file():  # pragma: no cover - 极端竞态（临时目录被外部清理）
        episode_export_service.release_preview(preview)
        raise HTTPException(status_code=404, detail="合音预览文件已失效，请重新试听")
    background = BackgroundTask(episode_export_service.release_preview, preview)
    headers = {
        "Cache-Control": "no-store",
        # 预览是一次性临时产物，绝不写进 deliverables/；把客观事实放进响应头，
        # 前端无需再发一次请求就能显示「是否因台词更长而拉长了画面」。
        "X-Mix-Shot-Index": str(preview["shot_index"]),
        "X-Mix-Voice-Version": str(preview["voice_version"]),
        "X-Mix-Padded": "1" if preview["padded"] else "0",
    }
    return FileResponse(
        path, media_type=preview["mime_type"],
        filename=f"shot_{preview['shot_index']}_mix.mp4",
        headers=headers, background=background,
    )


@router.get("/shots/{shot_id}/mix-info")
def mix_preview_info(shot_id: str, db: Session = Depends(get_db)):
    """合音预览的前置条件（能否试听、为什么不能），不生成任何文件。

    供前端在渲染按钮前就给出可操作提示，避免「死按钮」。
    """
    return episode_export_service.mix_preview_readiness(db, shot_id)


@router.get("/episodes/{episode_id}/timeline")
def episode_timeline(
    episode_id: str,
    prefer_video: bool = True,
    db: Session = Depends(get_db),
):
    """整集时间轴逐镜明细（纯读，不建任务、不生成文件）。

    逐镜返回累计起止时间、图片/视频/配音预览 URL、台词、显式降级标签
    （``degradations``）、相对最新成片的改动标记（``changed_since_export``）
    与逐动作阻塞原因（``blockers``）。前端据此渲染时间轴与「局部重做」按钮，
    不需要自己去拼业务规则，也不会出现点了没反应的死按钮。
    """
    return episode_export_service.get_episode_timeline(
        db, episode_id, prefer_video=prefer_video
    )


@router.post("/episodes/{episode_id}/fast-recompose")
def episode_fast_recompose(
    episode_id: str,
    data: FastRecomposeRequest | None = None,
    db: Session = Depends(get_db),
):
    """快速重合片：沿用上一版成片参数，仅重渲染变更镜头并新增版本（vN+1）。

    未变更镜头直接复用片段缓存（``temp/segment_cache/``），成片与前版本并存，
    绝不覆盖。没有历史成片时返回 409 并提示先完整导出一次。
    """
    payload = data or FastRecomposeRequest()
    return episode_export_service.fast_recompose(
        db,
        episode_id,
        subtitle_mode=payload.subtitle_mode,
        bgm_asset_id=payload.bgm_asset_id,
        bgm_volume=payload.bgm_volume,
        prefer_video=payload.prefer_video,
        profile_id=payload.profile_id,
        width=payload.width,
        height=payload.height,
        fps=payload.fps,
    )


@router.post("/shots/{shot_id}/rework")
def shot_rework(
    shot_id: str,
    data: ShotReworkRequest,
    db: Session = Depends(get_db),
):
    """单镜定向重做：image / video / voice / duration。

    前置条件不满足时直接返回可操作的中文错误（本层不做业务判断，
    全部规则在 ``episode_export_service.rework_shot``）：
        * 该集整集导出进行中 → 409；
        * 该镜头已有进行中任务 → 409；
        * 无定稿图却要重做视频 → 409；无台词却要重配音 → 400；
        * 时长非法或缺失 → 400。
    """
    return episode_export_service.rework_shot(
        db,
        shot_id,
        data.action,
        prompt=data.prompt,
        negative_prompt=data.negative_prompt,
        seed=data.seed,
        steps=data.steps,
        width=data.width,
        height=data.height,
        fps=data.fps,
        duration=data.duration,
        motion_prompt=data.motion_prompt,
        text=data.text,
        voice=data.voice,
        profile_id=data.profile_id,
    )


@router.get("/episodes/{episode_id}/exports")
def list_exports(episode_id: str, db: Session = Depends(get_db)):
    """该集全部导出版本（新版本在前）+ 当前进行中/最近一次任务状态。"""
    return episode_export_service.list_exports(db, episode_id)


@router.get("/episode-export-jobs/{job_id}")
def get_export_job(job_id: str, db: Session = Depends(get_db)):
    """轮询导出任务进度：真实百分比 + 当前阶段文本。"""
    return episode_export_service.get_job_out(db, job_id)


@router.post("/episode-export-jobs/{job_id}/cancel")
def cancel_export_job(job_id: str, db: Session = Depends(get_db)):
    """停止整集合成：排队直接取消，运行中会终止 ffmpeg 子进程。"""
    return episode_export_service.cancel_job(db, job_id)


@router.post("/episode-export-jobs/{job_id}/retry")
def retry_export_job(job_id: str, db: Session = Depends(get_db)):
    """重试失败/已取消的导出任务：参数快照不变，成片新增版本。"""
    return episode_export_service.retry_job(db, job_id)


@router.get("/episode-exports/{export_id}")
def get_export(export_id: str, db: Session = Depends(get_db)):
    """单个导出版本的明细：成片信息、冻结参数、逐镜头素材清单与提示。"""
    return episode_export_service.get_export_out(db, export_id)


@router.get("/episode-exports/{export_id}/file")
def download_export(export_id: str, db: Session = Depends(get_db)):
    """播放/下载成片 MP4。"""
    path, mime = episode_export_service.get_export_file(db, export_id)
    return FileResponse(
        path, media_type=mime, filename=path.name,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/episode-exports/{export_id}/subtitle")
def download_export_subtitle(export_id: str, db: Session = Depends(get_db)):
    """下载外挂 SRT 字幕（软字幕或字体缺失降级时生成）。"""
    path = episode_export_service.get_export_subtitle(db, export_id)
    return FileResponse(
        path, media_type="text/plain; charset=utf-8", filename=path.name,
        headers={"Cache-Control": "no-store"},
    )
