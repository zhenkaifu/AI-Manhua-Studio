"""镜头配音服务层（Edge-TTS）。

职责（AGENTS.md §2.2）：
    * 创建 ``GenerationJob`` 时**冻结参数快照**（台词、声音、音色参数、Provider），
      排队期间用户改剧本或换声音都不会让已提交任务「漂移」；
    * 真正的网络合成交给 ``generation_worker`` 异步执行，绝不阻塞 HTTP 线程；
    * 配音版本「只增不改」：每次重新生成都新增 ``ShotVoice``，已选定版本不被覆盖；
    * 试听只返回临时音频，不落库、不产生版本、不覆盖用户已选定稿。

Provider 的具体封装在 ``app/providers/tts_provider.py``；本模块不直接调用
``edge_tts``，只在异常处把 :class:`ProviderUnavailable` 翻译成可操作的中文错误。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.paths import data_dir
from app.database.models import Asset, Episode, GenerationJob, Shot, ShotVoice
from app.providers.base import ProviderUnavailable, normalize_voice_options
from app.providers.tts_provider import (
    builtin_voices,
    default_voice,
    get_voice_provider,
)
from app.services.episode_service import get_shot
from app.services.image_generation_service import _job_out

#: 配音在 ``GenerationJob`` 里的目标类型标记。
TARGET_TYPE = "voice"

#: Provider 抛出的取消标记，worker 会把它转成 cancelled 而不是 failed。
CANCEL_MARKER = "GENERATION_CANCELLED_BY_USER"

#: 台词里常见的说话人前缀：``角色名：台词`` / ``角色名: 台词``。
_SPEAKER_RE = re.compile(r"^\s*([^：:\n]{1,24})\s*[：:]\s*(.+)$", re.DOTALL)

#: ffprobe 单次探测超时（秒）。只读本地文件，失败不阻塞主流程。
_FFPROBE_TIMEOUT = 10


class GenerationCancelled(Exception):
    """用户主动停止配音，不作为失败任务自动重试。"""


# ------------------------------------------------------------------ 台词工具

def split_speaker(dialogue: str | None) -> tuple[str | None, str]:
    """把 ``角色名：台词`` 拆成（说话人, 台词正文）。

    剧本台词普遍带说话人前缀。保留说话人用于界面展示与声音推荐，但**默认不把
    名字读进配音**；没有前缀时说话人为 ``None``，正文即原文。
    """
    text = (dialogue or "").strip()
    if not text:
        return None, ""
    match = _SPEAKER_RE.match(text)
    if not match:
        return None, text
    speaker = match.group(1).strip()
    line = match.group(2).strip()
    if not speaker or not line:
        return None, text
    # 排除「12:30 出发」这类时间/比例写法：说话人不能是纯数字，也不能含空白。
    if speaker.isdigit() or any(ch.isspace() for ch in speaker):
        return None, text
    return speaker, line


def ffprobe_duration(path: Path) -> float | None:
    """用本地 ffprobe 读取音频真实时长；任何失败都返回 ``None``（绝不猜测）。

    ffprobe 缺失或文件损坏时不影响配音本身，只是后续音画同步需要人工确认。
    """
    if not shutil.which("ffprobe"):
        return None
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=_FFPROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    raw = (result.stdout or "").strip()
    if result.returncode != 0 or not raw:
        return None
    try:
        value = float(raw.splitlines()[0])
    except (TypeError, ValueError):
        return None
    return round(value, 3) if value > 0 else None


def _voice_config(job: GenerationJob) -> dict:
    """读取并校验任务冻结的快照；损坏时给出可操作的中文错误。"""
    try:
        config = json.loads(job.reference_override or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("配音任务参数快照格式无效，请重新创建配音任务") from exc
    if not isinstance(config, dict):
        raise RuntimeError("配音任务参数快照格式无效，请重新创建配音任务")
    return config


def _snapshot(text: str, voice: str, rate: str, pitch: str, volume: str,
              provider: str) -> str:
    """冻结本次任务的全部输入参数。Provider 也一起冻结，重试不会换链路。"""
    return json.dumps(
        {
            "text": text,
            "voice": voice,
            "rate": rate,
            "pitch": pitch,
            "volume": volume,
            "provider": provider,
        },
        ensure_ascii=False,
    )


def _resolve_provider(provider_name: str | None):
    """按配置解析配音 Provider；不支持的值立刻翻成可操作的中文错误。

    Provider 名称在建任务时就被冻结进快照，因此必须**在入队前**确认它可用：
    否则用户会看到任务一直「排队中」，直到 worker 执行才失败。
    """
    try:
        if provider_name:
            from app.core.config import Settings

            return get_voice_provider(Settings(tts_provider=provider_name))
        return get_voice_provider()
    except ProviderUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _voice_out(db: Session, voice: ShotVoice) -> dict:
    asset = db.get(Asset, voice.asset_id)
    return {
        "id": voice.id,
        "shot_id": voice.shot_id,
        "asset_id": voice.asset_id,
        "generation_job_id": voice.generation_job_id,
        "version": voice.version,
        "text": voice.text,
        "voice": voice.voice,
        "provider": voice.provider,
        "rate": voice.rate,
        "pitch": voice.pitch,
        "volume": voice.volume,
        "duration": voice.duration,
        "is_selected": bool(voice.is_selected),
        "mime_type": asset.mime_type if asset else "audio/mpeg",
        "created_at": voice.created_at,
    }


def _active_job(db: Session, shot_id: str) -> GenerationJob | None:
    return (
        db.query(GenerationJob)
        .filter(
            GenerationJob.target_type == TARGET_TYPE,
            GenerationJob.target_id == shot_id,
            GenerationJob.status.in_(["pending", "running"]),
        )
        .first()
    )


def _last_job(db: Session, shot_id: str) -> GenerationJob | None:
    return (
        db.query(GenerationJob)
        .filter(
            GenerationJob.target_type == TARGET_TYPE,
            GenerationJob.target_id == shot_id,
        )
        .order_by(GenerationJob.created_at.desc())
        .first()
    )


# --------------------------------------------------------------- 声音与试听

async def list_voices(
    locale_prefix: str = "zh-", provider=None
) -> dict:
    """声音清单。实时失败时回退内置清单，并**显式标注降级**，不伪装成实时结果。"""
    active = provider or get_voice_provider()
    prefix = (locale_prefix or "zh-").strip()
    try:
        voices = await active.list_voices(prefix)
        return {
            "provider": getattr(active, "name", settings.tts_provider),
            "locale_prefix": prefix,
            "default_voice": default_voice(),
            "source": "remote",
            "degraded": False,
            "notice": None,
            "voices": voices,
        }
    except ProviderUnavailable as exc:
        return {
            "provider": getattr(active, "name", settings.tts_provider),
            "locale_prefix": prefix,
            "default_voice": default_voice(),
            "source": "builtin",
            "degraded": True,
            "notice": f"无法读取在线声音列表（{exc}），正在显示内置中文声音清单。",
            "voices": builtin_voices(prefix),
        }


def preview_text(text: str | None, shot_id: str | None, db: Session) -> str:
    """确定试听文本：显式传入 > 分镜台词。试听才截断，正式配音不截断。"""
    candidate = (text or "").strip()
    if not candidate and shot_id:
        shot = get_shot(db, shot_id)
        _, candidate = split_speaker(shot.dialogue)
    if not candidate:
        raise HTTPException(
            status_code=400,
            detail="该分镜没有可配音的台词，请先填写台词或直接输入试听文本",
        )
    limit = max(20, int(settings.tts_preview_max_chars or 120))
    return candidate[:limit]


async def preview(
    db: Session,
    text: str | None = None,
    shot_id: str | None = None,
    voice: str | None = None,
    rate: str | None = None,
    pitch: str | None = None,
    volume: str | None = None,
    provider=None,
) -> tuple[bytes, str]:
    """同步（异步 I/O）合成一段试听音频，返回 ``(mp3 字节, 声音名)``。

    试听**不创建 GenerationJob、不写数据库、不产生版本**：它是短素材确认，
    不应污染版本历史。``edge-tts`` 全程异步 I/O，因此在 async 端点里 await
    不会阻塞工作线程。正式配音仍走队列。
    """
    content = preview_text(text, shot_id, db)
    active = provider or get_voice_provider()
    chosen = (voice or "").strip() or default_voice()
    try:
        checked = normalize_voice_options(
            rate, pitch, volume,
            default_rate=settings.tts_default_rate,
            default_pitch=settings.tts_default_pitch,
            default_volume=settings.tts_default_volume,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        result = await active.synthesize(content, chosen, *checked)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ProviderUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"试听生成失败：{exc}") from exc
    return result.audio, result.voice


# ------------------------------------------------------------------- 创建任务

def create_job(
    db: Session,
    shot_id: str,
    text: str | None = None,
    voice: str | None = None,
    rate: str | None = None,
    pitch: str | None = None,
    volume: str | None = None,
    provider_name: str | None = None,
) -> dict:
    """为分镜台词创建配音任务：冻结快照 → 入库 → 交给 worker 异步执行。"""
    shot = get_shot(db, shot_id)
    episode = db.get(Episode, shot.episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="分镜所属剧集已不存在")

    existing = _active_job(db, shot_id)
    if existing:
        raise HTTPException(status_code=409, detail="该分镜已有进行中的配音任务")

    _, default_text = split_speaker(shot.dialogue)
    final_text = (text or "").strip() or default_text
    if not final_text:
        raise HTTPException(
            status_code=400,
            detail="该分镜没有台词，请先填写台词或指定要配音的文本",
        )

    chosen_voice = (voice or "").strip() or default_voice()
    try:
        checked_rate, checked_pitch, checked_volume = normalize_voice_options(
            rate, pitch, volume,
            default_rate=settings.tts_default_rate,
            default_pitch=settings.tts_default_pitch,
            default_volume=settings.tts_default_volume,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    active_provider = (provider_name or settings.tts_provider or "edge-tts").strip()
    # 入队前确认 Provider 可用，配置写错时立刻返回中文错误而不是留下假「排队中」
    _resolve_provider(provider_name)

    job = GenerationJob(
        project_id=episode.project_id,
        episode_id=episode.id,
        shot_id=shot.id,
        target_type=TARGET_TYPE,
        target_id=shot.id,
        provider=active_provider,
        progress_message="等待配音",
        # prompt 存完整台词，与图片任务一样保留「实际送进模型的输入」
        prompt=final_text,
        negative_prompt=None,
        generation_model=chosen_voice,
        workflow_name="edge_tts",
        variations=1,
        seed=0,
        width=0,
        height=0,
        steps=0,
        upscale=1,
        reference_override=_snapshot(
            final_text, chosen_voice, checked_rate, checked_pitch, checked_volume,
            active_provider,
        ),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    from app.workers import generation_worker

    generation_worker.enqueue(job.id)
    return {**_job_out(job, db), "voice": chosen_voice}


def create_jobs_for_episode(db: Session, episode_id: str, **params) -> dict:
    """整集批量配音：没有台词或已有进行中任务的分镜会被跳过并给出原因。"""
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")
    shots = (
        db.query(Shot).filter(Shot.episode_id == episode_id)
        .order_by(Shot.shot_index).all()
    )
    if not shots:
        raise HTTPException(status_code=404, detail="该集还没有分镜")
    created, skipped = [], []
    for shot in shots:
        try:
            created.append(create_job(db, shot.id, **params))
        except HTTPException as exc:
            skipped.append(
                {"shot_id": shot.id, "shot_index": shot.shot_index, "reason": exc.detail}
            )
    return {"episode_id": episode_id, "created": created, "skipped": skipped}


# ------------------------------------------------------------------- 查询

def list_shot_voices(db: Session, shot_id: str) -> dict:
    """一个分镜的全部配音版本 + 当前选中 + 进行中任务 + 原始台词。"""
    shot = get_shot(db, shot_id)
    speaker, line = split_speaker(shot.dialogue)
    voices = (
        db.query(ShotVoice).filter(ShotVoice.shot_id == shot_id)
        .order_by(ShotVoice.version.asc()).all()
    )
    active = _active_job(db, shot_id)
    last = _last_job(db, shot_id)
    return {
        "shot_id": shot_id,
        # 供前端直接发起「整集配音」，无需再猜剧集归属
        "episode_id": shot.episode_id,
        "shot_index": shot.shot_index,
        "dialogue": shot.dialogue,
        "speaker": speaker,
        "default_text": line,
        "default_voice": default_voice(),
        "voices": [_voice_out(db, v) for v in voices],
        "selected_voice_id": next((v.id for v in voices if v.is_selected), None),
        "active_job": _job_out(active, db) if active else None,
        "last_job_status": last.status if last else None,
        "last_job_error": (
            last.error_message if last and last.status == "failed" else None
        ),
    }


def episode_voices(db: Session, episode_id: str) -> dict:
    """整集配音总览：每个分镜的台词、版本、选中项与任务状态，一次查全。"""
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")
    shots = (
        db.query(Shot).filter(Shot.episode_id == episode_id)
        .order_by(Shot.shot_index).all()
    )
    items = []
    total_duration = 0.0
    for shot in shots:
        speaker, line = split_speaker(shot.dialogue)
        voices = (
            db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id)
            .order_by(ShotVoice.version.asc()).all()
        )
        selected = next((v for v in voices if v.is_selected), None)
        if selected and selected.duration:
            total_duration += selected.duration
        active = _active_job(db, shot.id)
        items.append(
            {
                "shot_id": shot.id,
                "shot_index": shot.shot_index,
                "duration": shot.duration,
                "dialogue": shot.dialogue,
                "speaker": speaker,
                "default_text": line,
                "has_dialogue": bool(line),
                "voices": [_voice_out(db, v) for v in voices],
                "selected_voice_id": selected.id if selected else None,
                "active_job": _job_out(active, db) if active else None,
            }
        )
    return {
        "episode_id": episode.id,
        "title": episode.title,
        "default_voice": default_voice(),
        "shots": items,
        "selected_total_duration": round(total_duration, 3),
    }


def get_voice(db: Session, voice_id: str) -> ShotVoice:
    voice = db.get(ShotVoice, voice_id)
    if not voice:
        raise HTTPException(status_code=404, detail="配音版本不存在")
    return voice


def get_voice_file(db: Session, voice_id: str) -> tuple[Path, str]:
    """返回配音音频文件路径与 MIME，供试听/合成阶段使用。"""
    voice = get_voice(db, voice_id)
    asset = db.get(Asset, voice.asset_id)
    if not asset:
        raise HTTPException(status_code=404, detail="配音音频资产记录已丢失")
    path = data_dir() / asset.file_path
    if not path.is_file():
        raise HTTPException(status_code=404, detail="配音音频文件已丢失，请重新生成")
    return path, asset.mime_type or "audio/mpeg"


def select_voice(db: Session, voice_id: str) -> dict:
    """把某个版本设为该分镜的最终配音；同一分镜内唯一，历史版本全部保留。"""
    voice = get_voice(db, voice_id)
    db.query(ShotVoice).filter(ShotVoice.shot_id == voice.shot_id).update(
        {"is_selected": False}
    )
    voice.is_selected = True
    db.commit()
    db.refresh(voice)
    return _voice_out(db, voice)


def cancel_job(db: Session, job_id: str) -> dict:
    """停止配音任务：排队直接取消，运行中由 worker 的取消回调尽快中断。"""
    job = db.get(GenerationJob, job_id)
    if not job or job.target_type != TARGET_TYPE:
        raise HTTPException(status_code=404, detail="配音任务不存在")
    if job.status not in ("pending", "running"):
        raise HTTPException(status_code=400, detail="该配音任务已结束，无法取消")
    job.status = "cancelled"
    job.progress_message = "已停止配音"
    job.error_message = None
    job.completed_at = datetime.now(timezone.utc)
    db.commit()
    return _job_out(job, db)


def retry_job(db: Session, job_id: str) -> dict:
    """失败/取消的配音任务重新排队，冻结参数不变，结果只新增版本。"""
    job = db.get(GenerationJob, job_id)
    if not job or job.target_type != TARGET_TYPE:
        raise HTTPException(status_code=404, detail="配音任务不存在")
    if job.status not in ("failed", "cancelled"):
        raise HTTPException(status_code=400, detail="只有失败或已取消的配音任务可以重试")
    if _active_job(db, job.target_id or job.shot_id):
        raise HTTPException(status_code=409, detail="该分镜已有进行中的配音任务")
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


# ------------------------------------------------------------- Worker 执行入口

def _save_version(
    db: Session, job: GenerationJob, config: dict, path: Path, filename: str,
    audio: bytes, max_retries: int = 5,
) -> ShotVoice:
    """落盘 + 分配版本号 + 入库，统一在一个事务里；唯一索引兜底并发。

    版本号只增不改；只有「该分镜尚无选中版本」时才把新版本设为选中，
    避免重新生成静默顶掉用户已选定的配音。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(audio)  # 先落盘：已成功合成的音频永不丢失

    rel_path = path.relative_to(data_dir())
    for attempt in range(max_retries):
        try:
            with db.begin_nested():
                version = (
                    db.query(func.max(ShotVoice.version))
                    .filter(ShotVoice.shot_id == job.shot_id)
                    .scalar()
                    or 0
                ) + 1
                asset = Asset(
                    project_id=job.project_id,
                    asset_type="shot_voice",
                    file_path=str(rel_path),
                    mime_type="audio/mpeg",
                    width=None,
                    height=None,
                    generation_model=config.get("voice"),
                    prompt=config.get("text"),
                )
                db.add(asset)
                db.flush()
                has_selected = (
                    db.query(ShotVoice.id)
                    .filter(
                        ShotVoice.shot_id == job.shot_id,
                        ShotVoice.is_selected.is_(True),
                    )
                    .first()
                    is not None
                )
                voice = ShotVoice(
                    shot_id=job.shot_id,
                    asset_id=asset.id,
                    generation_job_id=job.id,
                    version=version,
                    text=config.get("text") or "",
                    voice=config.get("voice") or "",
                    provider=config.get("provider") or "edge-tts",
                    rate=config.get("rate") or "+0%",
                    pitch=config.get("pitch") or "+0Hz",
                    volume=config.get("volume") or "+0%",
                    duration=ffprobe_duration(path),
                    is_selected=not has_selected,
                )
                db.add(voice)
                db.flush()
            db.commit()
            return voice
        except (IntegrityError, OperationalError):
            # 版本号唯一冲突 / SQLite 写锁竞争：回滚后重试，音频已在磁盘不会丢
            db.rollback()
            if attempt == max_retries - 1:
                raise RuntimeError(
                    f"配音版本号分配重试 {max_retries} 次仍冲突（音频已保存在磁盘：{filename}）"
                ) from None
            import time

            time.sleep(0.1 * (attempt + 1))
    raise RuntimeError("unreachable")


async def run_job(job_id: str, provider=None) -> None:
    """worker 执行入口：读出冻结快照 → 合成 → 落盘入库。

    ``provider`` 允许测试注入替身；生产环境按 ``TTS_PROVIDER`` 现取，
    因此换 Provider 不需要改 worker。
    """
    from app.database.connection import SessionLocal

    db = SessionLocal()
    try:
        job = db.get(GenerationJob, job_id)
        if not job or job.target_type != TARGET_TYPE or job.status != "pending":
            return
        config = _voice_config(job)
        text = (config.get("text") or job.prompt or "").strip()
        if not text:
            raise RuntimeError("配音任务快照缺少台词，请重新创建配音任务")

        job.status = "running"
        job.progress = 0
        job.progress_message = "正在连接 Edge-TTS 合成配音"
        job.error_message = None
        job.completed_at = None
        job.attempts += 1
        db.commit()

        def is_cancelled() -> bool:
            db.expire_all()
            current = db.get(GenerationJob, job_id)
            return current is None or current.status == "cancelled"

        async def update_progress(message: str) -> None:
            db.expire_all()
            current = db.get(GenerationJob, job_id)
            if not current or current.status == "cancelled":
                return
            # 合成没有精确百分比：只更新阶段文本，不伪造进度数字。
            current.progress_message = str(message)[:255]
            db.commit()

        active = provider or get_voice_provider()
        try:
            result = await active.synthesize(
                text,
                config.get("voice") or default_voice(),
                config.get("rate") or "+0%",
                config.get("pitch") or "+0Hz",
                config.get("volume") or "+0%",
                progress_callback=update_progress,
                cancel_callback=is_cancelled,
            )
        except ProviderUnavailable as exc:
            raise RuntimeError(str(exc)) from exc
        except ValueError as exc:
            raise RuntimeError(f"配音参数无效：{exc}") from exc

        if is_cancelled():
            return

        filename = f"voice_{uuid.uuid4().hex[:12]}.mp3"
        path = (
            data_dir() / "projects" / job.project_id / "voices"
            / job.shot_id / filename
        )
        voice = _save_version(db, job, config, path, filename, result.audio)

        db.expire_all()
        job = db.get(GenerationJob, job_id)
        if not job:
            return
        job.result_asset_id = voice.asset_id
        job.status = "completed"
        job.progress = 100
        job.progress_message = f"配音完成（版本 {voice.version}）"
        job.completed_at = datetime.now(timezone.utc)
        db.commit()
    except Exception as exc:
        db.rollback()
        db.expire_all()
        job = db.get(GenerationJob, job_id)
        if not job:
            return
        cancelled = (
            isinstance(exc, GenerationCancelled)
            or str(exc) == CANCEL_MARKER
            or job.status == "cancelled"
        )
        if cancelled:
            job.status = "cancelled"
            job.progress_message = "已停止配音"
            job.error_message = None
        else:
            job.status = "failed"
            job.progress_message = "配音失败"
            job.error_message = str(exc)[:500]
        job.completed_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()


__all__ = [
    "CANCEL_MARKER",
    "TARGET_TYPE",
    "cancel_job",
    "create_job",
    "create_jobs_for_episode",
    "episode_voices",
    "ffprobe_duration",
    "get_voice",
    "get_voice_file",
    "list_shot_voices",
    "list_voices",
    "preview",
    "preview_text",
    "retry_job",
    "run_job",
    "select_voice",
    "split_speaker",
]

