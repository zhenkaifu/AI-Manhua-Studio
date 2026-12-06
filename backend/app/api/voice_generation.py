"""配音（Edge-TTS）HTTP 接口。

分层约束（AGENTS.md §2.2）：本层只做请求解析、Pydantic 校验、调用
``app/services/voice_generation_service``，并把异常翻译成可操作的中文
``HTTPException``；不写业务逻辑、不拼 SQL、不直接调用 ``edge_tts``。

真正的长耗时合成走 ``GenerationJob`` + ``generation_worker`` 异步队列，
HTTP 请求只负责「读台词 / 建任务 / 查状态」。唯一同步等待外部的接口是试听
（短文本、用户显式点击、不落库），它同样是 ``async`` 的 ``aiohttp`` I/O。
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database.connection import get_db
from app.providers.base import ProviderUnavailable
from app.schemas.voice import (
    DurationSyncResult,
    EpisodeDurationSyncOut,
    EpisodeVoiceTimingOut,
    ShotVoiceTimingOut,
)
from app.services import voice_generation_service
from app.services.episode_service import get_shot

router = APIRouter(tags=["voice-generation"])


class VoiceGenerateRequest(BaseModel):
    """分镜配音/重新生成请求。

    全部字段可省略：省略时使用分镜台词与 ``backend/.env`` 里的默认声音与音色。
    显式传入的文本会写进任务快照，允许用户只改这一版配音而不动剧本原文。
    """

    text: str | None = Field(default=None, description="要配音的台词，留空使用分镜台词")
    voice: str | None = Field(
        default=None,
        description=(
            "Edge-TTS 声音 ShortName；留空时按「台词说话人角色档案的默认音色 → "
            "backend/.env 全局默认音色」逐级回退，回退结果会被冻结进任务快照"
        ),
    )
    rate: str | None = Field(default=None, description="语速，形如 +10% / -5%")
    pitch: str | None = Field(default=None, description="音调，形如 +20Hz / -10Hz")
    volume: str | None = Field(default=None, description="音量，形如 +10%")


class VoicePreviewRequest(VoiceGenerateRequest):
    """试听请求：文本留空时自动取分镜台词，并按配置截断为试听片段。"""


@router.get("/voice-voices")
async def list_voices(locale_prefix: str = Query(default="zh-")):
    """可用中文声音清单。

    在线查询失败时回退内置清单，``degraded=true`` + ``notice`` 明确说明降级，
    前端不得把内置清单当作实时结果展示。
    """
    return await voice_generation_service.list_voices(locale_prefix)


@router.post("/shots/{shot_id}/voice-preview")
async def preview_shot_voice(
    shot_id: str,
    data: VoicePreviewRequest | None = None,
    db: Session = Depends(get_db),
):
    """试听：返回 MP3 直接播放，不创建任务、不写数据库、不产生版本。"""
    payload = data or VoicePreviewRequest()
    audio, voice = await voice_generation_service.preview(
        db,
        text=payload.text,
        shot_id=shot_id,
        voice=payload.voice,
        rate=payload.rate,
        pitch=payload.pitch,
        volume=payload.volume,
    )
    return Response(
        content=audio,
        media_type="audio/mpeg",
        headers={
            # 声音名可能含非 ASCII，用 URL 编码放进头里，避免 latin-1 编码报错
            "X-Voice-Name": voice.encode("utf-8").hex(),  # 十六进制避免非 latin-1 头编码错误
            "Cache-Control": "no-store",
        },
    )


@router.post("/shots/{shot_id}/generate-voice")
def generate_voice(
    shot_id: str,
    data: VoiceGenerateRequest | None = None,
    db: Session = Depends(get_db),
):
    """为分镜创建配音任务（冻结台词/声音/音色快照后异步执行）。"""
    payload = data or VoiceGenerateRequest()
    return voice_generation_service.create_job(
        db, shot_id,
        text=payload.text,
        voice=payload.voice,
        rate=payload.rate,
        pitch=payload.pitch,
        volume=payload.volume,
    )


@router.post("/shots/{shot_id}/regenerate-voice")
def regenerate_voice(
    shot_id: str,
    data: VoiceGenerateRequest | None = None,
    db: Session = Depends(get_db),
):
    """重新生成配音：新增版本，不覆盖已选定的历史版本。"""
    payload = data or VoiceGenerateRequest()
    return voice_generation_service.create_job(
        db, shot_id,
        text=payload.text,
        voice=payload.voice,
        rate=payload.rate,
        pitch=payload.pitch,
        volume=payload.volume,
    )


@router.post("/episodes/{episode_id}/generate-voices")
def generate_episode_voices(
    episode_id: str,
    data: VoiceGenerateRequest | None = None,
    db: Session = Depends(get_db),
):
    """整集批量配音。没台词或已有进行中任务的分镜会跳过并说明原因。"""
    payload = data or VoiceGenerateRequest()
    return voice_generation_service.create_jobs_for_episode(
        db, episode_id,
        text=payload.text,
        voice=payload.voice,
        rate=payload.rate,
        pitch=payload.pitch,
        volume=payload.volume,
    )


@router.get("/shots/{shot_id}/voices")
def list_shot_voices(shot_id: str, db: Session = Depends(get_db)):
    """分镜配音详情：版本、当前选中、进行中任务、原始台词与推荐音色。

    ``recommended_voice`` / ``recommended_voice_source`` 是该镜头「不显式
    指定 voice 时会用哪个声音」的解析结果（角色默认音色优先），前端声音下拉
    直接默认选中它，并与随后真正生成的配音保持一致。
    """
    return voice_generation_service.list_shot_voices(db, shot_id)


@router.get("/shots/{shot_id}/voice-resolution")
def shot_voice_resolution(shot_id: str, db: Session = Depends(get_db)):
    """只读解析：该镜头默认会用哪个音色、为什么。

    供前端在角色档案改过音色后即时刷新提示，不创建任务、不改任何记录。
    """
    shot = get_shot(db, shot_id)
    resolution = voice_generation_service.resolve_shot_voice(db, shot)
    return {"shot_id": shot.id, "shot_index": shot.shot_index, **resolution}


@router.get("/episodes/{episode_id}/voices")
def list_episode_voices(episode_id: str, db: Session = Depends(get_db)):
    """整集配音总览，供配音工作台一次查全。"""
    return voice_generation_service.episode_voices(db, episode_id)


@router.get("/episodes/{episode_id}/voices/missing")
def list_missing_voices(episode_id: str, db: Session = Depends(get_db)):
    """导出前检查：整集**缺配音**的镜头清单（镜头号 + 原因 + 下一步）。

    只读，不创建任务。``count`` 只统计会让人声缺失的镜头，无台词镜头不算缺音。
    """
    return voice_generation_service.missing_voice_shots(db, episode_id)


@router.post("/episodes/{episode_id}/voices/fill-missing")
def fill_missing_voices(episode_id: str, db: Session = Depends(get_db)):
    """一键补配：为缺配音镜头新增配音任务 / 定稿已有版本。

    接口层不做业务判断：按原因分派动作与逐镜错误都已在服务层完成，
    这里只返回结果并映射「一镜都没能补上」的 409。
    """
    result = voice_generation_service.fill_missing_voices(db, episode_id)
    if result["requested_count"] and not result["filled_count"]:
        raise HTTPException(
            status_code=409,
            detail=result["notice"] or "本次没有镜头被补配，请检查配音工作台的失败原因",
        )
    return result


@router.get("/voices/{voice_id}/file")
def get_voice_file(voice_id: str, db: Session = Depends(get_db)):
    """播放/下载某个已保存的配音版本。"""
    path, mime = voice_generation_service.get_voice_file(db, voice_id)
    return FileResponse(path, media_type=mime)


@router.post("/voices/{voice_id}/select")
def select_voice(voice_id: str, db: Session = Depends(get_db)):
    """把某个版本设为该分镜的最终配音（同分镜内唯一，历史版本保留）。"""
    return voice_generation_service.select_voice(db, voice_id)


@router.post("/voice-jobs/{job_id}/cancel")
def cancel_voice_job(job_id: str, db: Session = Depends(get_db)):
    return voice_generation_service.cancel_job(db, job_id)


@router.post("/voice-jobs/{job_id}/retry")
def retry_voice_job(job_id: str, db: Session = Depends(get_db)):
    return voice_generation_service.retry_job(db, job_id)


# ------------------------------------------------- 配音时长 ↔ 镜头时长同步


def _timing_service_call(action, *args, **kwargs):
    """把 service 的已知异常翻译成可操作的中文 ``HTTPException``。

    ``app/api/`` 不写业务逻辑，只负责把已知异常转成语义正确的状态码：
    分镜不存在 → 404；其它未预期异常 → 500 并带上中文说明，绝不返回英文堆栈。
    """
    try:
        return action(*args, **kwargs)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/shots/{shot_id}/voice-timing", response_model=ShotVoiceTimingOut)
def shot_voice_timing(shot_id: str, db: Session = Depends(get_db)):
    """单镜头：实测配音时长、建议镜头时长与两者差值。

    所有数字都来自 ffprobe 实测；没有配音或探测失败时字段为 ``null``，
    并在 ``notice`` 里给出可操作提示，前端不得显示 0 秒冒充真实值。
    """
    get_shot(db, shot_id)  # 分镜不存在时抛出 404 中文提示
    return _timing_service_call(
        voice_generation_service.shot_timing_overview, db, shot_id
    )


@router.get("/episodes/{episode_id}/voice-timing", response_model=EpisodeVoiceTimingOut)
def episode_voice_timing(episode_id: str, db: Session = Depends(get_db)):
    """整集逐镜配音时长与建议镜头时长，附「N 个镜头建议同步」汇总。"""
    return _timing_service_call(
        voice_generation_service.episode_timing_overview, db, episode_id
    )


@router.post("/shots/{shot_id}/voice-duration/sync", response_model=DurationSyncResult)
def sync_shot_voice_duration(
    shot_id: str,
    apply: bool = Query(
        default=False,
        description="true 才真正写回镜头时长；默认 false 只预览「将会变成多少」",
    ),
    db: Session = Depends(get_db),
):
    """把配音实测时长同步到镜头时长（默认只预览，``apply=true`` 才落库）。

    写回是**显式动作**：不会因为生成了配音就静默改写作者剧本。
    已有图片/视频产物时会同时把镜头标记为「下游需复核」（``marked_outdated``）。
    """
    get_shot(db, shot_id)
    payload = _timing_service_call(
        voice_generation_service.sync_shot_duration, db, shot_id, dry_run=not apply
    )
    return payload


@router.post(
    "/episodes/{episode_id}/voice-duration/sync", response_model=EpisodeDurationSyncOut
)
def sync_episode_voice_durations(
    episode_id: str,
    apply: bool = Query(
        default=False,
        description="true 才真正写回全部镜头时长；默认 false 只预览",
    ),
    db: Session = Depends(get_db),
):
    """整集配音时长同步：逐镜给出「已同步 / 跳过原因」，不会静默跳过任何镜头。"""
    return _timing_service_call(
        voice_generation_service.sync_episode_durations,
        db, episode_id, dry_run=not apply,
    )


@router.get("/voice-config")
def voice_config():
    """配音默认值与当前 Provider（**不含任何凭据**）。

    前端用它渲染默认声音与提示，而不是自己硬编码声音名或模型地址。
    """
    try:
        provider = settings.tts_provider
        return {
            "provider": provider,
            "default_voice": settings.tts_default_voice,
            "default_rate": settings.tts_default_rate,
            "default_pitch": settings.tts_default_pitch,
            "default_volume": settings.tts_default_volume,
            "preview_max_chars": settings.tts_preview_max_chars,
            "requires_credential": False,
            "notice": "Edge-TTS 使用公开朗读端点，无需 API Key。",
        }
    except ProviderUnavailable as exc:  # pragma: no cover - 配置层兜底
        raise HTTPException(status_code=503, detail=str(exc)) from exc
