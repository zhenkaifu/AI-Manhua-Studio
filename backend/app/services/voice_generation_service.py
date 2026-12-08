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
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.config import DEFAULT_NARRATOR_VOICE, settings
from app.core.paths import SCOPE_TEMP, TraversalPathError, get_storage
from app.database.models import (
    Asset,
    Character,
    Episode,
    GenerationJob,
    ProductionState,
    Shot,
    ShotEntityLink,
    ShotImage,
    ShotVideo,
    ShotVoice,
)
from app.providers import ffmpeg_provider
from app.providers.base import ProviderUnavailable, normalize_voice_options
from app.providers.tts_provider import (
    builtin_voices,
    default_voice,
    get_voice_provider,
)
from app.services import asset_service
from app.services.episode_service import get_shot
from app.services.enums import VOICE_TARGET_TYPE as TARGET_TYPE
from app.services.image_generation_service import _job_out

#: Provider 抛出的取消标记，worker 会把它转成 cancelled 而不是 failed。
CANCEL_MARKER = "GENERATION_CANCELLED_BY_USER"

#: 台词里常见的说话人前缀：``角色名：台词`` / ``角色名: 台词``。
_SPEAKER_RE = re.compile(r"^\s*([^：:\n]{1,24})\s*[：:]\s*(.+)$", re.DOTALL)

#: 配音末尾留给观众的停顿（秒），与整集导出的 ``VOICE_TAIL_PADDING`` 保持一致。
#: 「建议镜头时长 = 配音时长 + 该值」，保证成片里台词不被硬切。
VOICE_TAIL_PADDING = 0.35

#: 镜头时长允许的误差（秒）。小于该差值视为「已同步」，避免 0.1 秒抖动反复改写。
#: 注：``Shot.duration`` 是整数列，同步写回按整秒步进，1 秒最小差值天然大于
#: 该容差，因此它主要供前端展示与人工核对，不影响写回判定。
DURATION_SYNC_TOLERANCE = 0.25

#: 音频容器扩展名 / MIME 映射。
#: Provider 决定真实容器（Edge-TTS 输出 mp3，部分离线引擎输出 wav），
#: 落盘文件名与 ``Asset.mime_type`` 必须跟随真实格式，否则
#: 「ffprobe 实测时长 + 声明格式不一致」会让播放器和后续合成产生误判。
AUDIO_FORMATS: dict[str, tuple[str, str]] = {
    "mp3": (".mp3", "audio/mpeg"),
    "mpeg": (".mp3", "audio/mpeg"),
    "wav": (".wav", "audio/wav"),
    "wave": (".wav", "audio/wav"),
    "ogg": (".ogg", "audio/ogg"),
    "opus": (".opus", "audio/ogg"),
    "flac": (".flac", "audio/flac"),
    "aac": (".aac", "audio/aac"),
    "m4a": (".m4a", "audio/mp4"),
}

#: 无法识别格式时的兜底（与历史行为一致：Edge-TTS 默认产出 mp3）。
DEFAULT_AUDIO_FORMAT = ("mp3", ".mp3", "audio/mpeg")


def audio_container(audio_format: str | None) -> tuple[str, str]:
    """把 Provider 声明的音频格式映射成 ``(扩展名, MIME)``，未知格式走 mp3 兜底。

    只做纯字符串映射，不探测文件，便于单测。
    """
    key = (audio_format or "").strip().lower().lstrip(".")
    if key in AUDIO_FORMATS:
        suffix, mime = AUDIO_FORMATS[key]
        return suffix, mime
    _name, suffix, mime = DEFAULT_AUDIO_FORMAT
    return suffix, mime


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
    """用 ffprobe 读取音频真实时长；任何失败都返回 ``None``（绝不猜测）。

    实现统一收敛在 :func:`app.providers.ffmpeg_provider.probe_duration`：
    ``app/services/`` 不直接调用子进程，也复用 ``FFMPEG_PROBE_BIN`` 配置。
    ffprobe 缺失或文件损坏时不影响配音本身，只是音画同步需要人工确认。
    """
    return ffmpeg_provider.probe_duration(path)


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
              provider: str, lines: list[dict] | None = None) -> str:
    """冻结本次任务的全部输入参数。Provider 也一起冻结，重试不会换链路。

    ``lines`` 为逐行配音计划（T15）。``None`` 表示「本次按整段合成」，
    与 ``[]`` 区分开：后者只可能是历史快照的脏数据，同样按整段合成处理，
    但语义上我们只冻结 ``None`` 或非空计划。
    """
    payload = {
        "text": text,
        "voice": voice,
        "rate": rate,
        "pitch": pitch,
        "volume": volume,
        "provider": provider,
    }
    if lines:
        payload["lines"] = lines
    return json.dumps(payload, ensure_ascii=False)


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


def voice_lines(voice: ShotVoice) -> list[dict]:
    """读取某个配音版本的逐行明细；旧版本（整段合成）返回空数组。

    读接口绝不能因为一行脏 JSON 打成 500，因此解析失败一律退化为 ``[]``。
    """
    try:
        value = json.loads(getattr(voice, "lines_json", "[]") or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _voice_out(db: Session, voice: ShotVoice) -> dict:
    asset = db.get(Asset, voice.asset_id)
    lines = voice_lines(voice)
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
        # T15：逐行明细（文本/角色/音色/实测时长/降级原因）。
        # 旧版本为 []，前端据此显示「历史整段配音」而不是伪造逐行信息。
        "lines": lines,
        "line_count": len(lines),
        "fallback_count": sum(1 for item in lines if item.get("fallback_reason")),
        "created_at": voice.created_at,
    }


# ------------------------------------------------------------ 时长同步计算

def _selected_voice(db: Session, shot_id: str) -> tuple[ShotVoice | None, bool]:
    """取该分镜用于展示/同步的配音版本：优先人工选定，否则退到最新版本。

    返回 ``(voice, fell_back)``。回退时调用方必须显式标注，绝不能把
    「没选定稿、临时用最新版」伪装成「已定稿配音」。
    """
    voice = (
        db.query(ShotVoice)
        .filter(ShotVoice.shot_id == shot_id, ShotVoice.is_selected.is_(True))
        .first()
    )
    if voice is not None:
        return voice, False
    latest = (
        db.query(ShotVoice)
        .filter(ShotVoice.shot_id == shot_id)
        .order_by(ShotVoice.created_at.desc(), ShotVoice.id.desc())
        .first()
    )
    return latest, latest is not None


def _suggest_duration(voice_duration: float | None) -> float | None:
    """建议镜头时长 = 配音真实时长 + 尾部停顿；无实测时长时返回 ``None``。

    绝不按字符数估算：猜测出来的时长会直接改写作者剧本，代价太高。
    """
    if not voice_duration or voice_duration <= 0:
        return None
    return round(float(voice_duration) + VOICE_TAIL_PADDING, 3)


def _suggest_shot_duration(suggested: float | None) -> int | None:
    """把建议秒数取整成可写入 ``Shot.duration`` 的整数（最少 1 秒）。

    为什么要单独给出整数：``shots.duration`` 是 INTEGER 列，写回时必须取整。
    如果用浮点建议值判断「是否需要同步」，取整后残留的零点几秒会让
    ``needs_sync`` 永远为真，同步按钮就会变成「点了没反应」的假按钮。
    因此对齐判断一律以这个**实际会被写入的整数**为准。

    为什么用「四舍五入」而不是 Python 内建 ``round``：``round`` 采用银行家
    舍入，``round(2.5) == 2``，会把 1.8 秒台词算成 2 秒、2.5 秒台词压进
    2 秒镜头里，直接造成台词被切。这里显式向上进位，宁可长一点也不截断人声。

    ``DURATION_SYNC_TOLERANCE`` 的 0.25 秒抖动被**整秒步进自然吸收**：
    两个整数比较的最小非零差值是 1 秒，永远大于 0.25 秒，因此不需要再加
    额外偏移量。该常量对外暴露，用于前端展示与人工核对。
    """
    if suggested is None:
        return None
    value = float(suggested)
    return max(1, int(value + 0.5))


def shot_timing(shot: Shot, voice: ShotVoice | None, fell_back: bool = False) -> dict:
    """计算单个镜头的「配音时长 ↔ 镜头时长」对齐情况（纯函数，便于单测）。

    返回值里每个数字都有明确出处：
        * ``voice_duration``         —— ``ShotVoice.duration``，由 ffprobe 实测；
        * ``suggested_duration``     —— 配音实测时长 + :data:`VOICE_TAIL_PADDING`（浮点）；
        * ``suggested_shot_duration`` —— 取整后的建议镜头时长，即同步会写入的值；
        * ``duration_delta``         —— ``suggested_shot_duration - shot.duration``
          （**正数代表需要拉长镜头**，负数代表镜头有余量）；
        * ``needs_sync``             —— 当前时长与建议整数时长不一致。

    没有实测时长时以上字段全为 ``None`` / ``False``，绝不按字数估算。
    """
    planned = int(shot.duration or 0)
    voice_duration = float(voice.duration) if (voice and voice.duration) else None
    suggested = _suggest_duration(voice_duration)
    suggested_int = _suggest_shot_duration(suggested)
    delta = round(float(suggested_int - planned), 3) if suggested_int is not None else None
    return {
        "shot_id": shot.id,
        "shot_index": shot.shot_index,
        "shot_duration": planned,
        "voice_id": voice.id if voice else None,
        "voice_version": voice.version if voice else None,
        "voice_duration": voice_duration,
        "suggested_duration": suggested,
        "suggested_shot_duration": suggested_int,
        "duration_delta": delta,
        "needs_sync": bool(suggested_int is not None and suggested_int != planned),
        "voice_is_selected": bool(voice.is_selected) if voice else False,
        "voice_fell_back": bool(fell_back),
    }


def _shot_has_downstream(db: Session, shot_id: str) -> bool:
    """该镜头是否已有下游产物（图片/视频）。有产物时改时长需要提示复核。"""
    if db.query(ShotImage.id).filter(ShotImage.shot_id == shot_id).first():
        return True
    if db.query(ShotVideo.id).filter(ShotVideo.shot_id == shot_id).first():
        return True
    return False


def _downstream_summary(db: Session, shot: Shot) -> dict:
    """下游产物概况，供前端在「同步时长」前提前提示需要复核。

    为什么要单独暴露：同步时长会改写 ``Shot.duration``，而成片里的图片/视频
    是按旧时长产出的。后端已经会把 ``production_outdated`` 置真，但如果作者
    在点按钮**之前**看不到「这一改动会让我的图/视频需要复核」，那这个标记
    就只能事后补救。本函数只读，不写库。
    """
    has_images = (
        db.query(ShotImage.id).filter(ShotImage.shot_id == shot.id).first() is not None
    )
    has_videos = (
        db.query(ShotVideo.id).filter(ShotVideo.shot_id == shot.id).first() is not None
    )
    return {
        "has_images": has_images,
        "has_videos": has_videos,
        "needs_review": bool(has_images or has_videos),
        "production_outdated": bool(shot.production_outdated),
    }


def _batched_downstream(db: Session, shot_ids: list[str]) -> dict[str, dict]:
    """整集用：两条 SQL 查全图片/视频产物，避免逐镜两查的 N+1。

    语义与 :func:`_downstream_summary` 完全一致，只是把「逐镜查」换成
    「整批查」。整集总览会被前端以 2.5 秒间隔轮询，N+1 会白烧 SQLite。
    """
    summary = {
        shot_id: {"has_images": False, "has_videos": False, "needs_review": False}
        for shot_id in shot_ids
    }
    if not shot_ids:
        return summary
    with_images = {
        row[0]
        for row in db.query(ShotImage.shot_id)
        .filter(ShotImage.shot_id.in_(shot_ids))
        .distinct()
    }
    with_videos = {
        row[0]
        for row in db.query(ShotVideo.shot_id)
        .filter(ShotVideo.shot_id.in_(shot_ids))
        .distinct()
    }
    for shot_id, item in summary.items():
        item["has_images"] = shot_id in with_images
        item["has_videos"] = shot_id in with_videos
        item["needs_review"] = bool(item["has_images"] or item["has_videos"])
    return summary


def _batched_last_jobs(db: Session, shot_ids: list[str]) -> dict[str, GenerationJob]:
    """整集用：一次取回每个分镜「最近一次」配音任务。

    为什么需要「最近一次」：``/shots/{id}/voices`` 的 ``active_job`` 只包含
    ``pending`` / ``running``。任务一旦失败或被取消就从 ``active_job`` 里消失，
    前端若只看它，就再也看不到失败原因、也永远渲染不出「重新排队」按钮。
    """
    if not shot_ids:
        return {}
    rows = (
        db.query(GenerationJob)
        .filter(
            GenerationJob.target_type == TARGET_TYPE,
            GenerationJob.target_id.in_(shot_ids),
        )
        # 倒序 + setdefault：每条分镜只保留最新那条，与 ``_last_job`` 同一口径
        .order_by(GenerationJob.created_at.desc())
        .all()
    )
    latest: dict[str, GenerationJob] = {}
    for job in rows:
        latest.setdefault(job.target_id or "", job)
    return latest


def apply_timing(db: Session, shot: Shot, timing: dict, dry_run: bool = True) -> dict:
    """把建议时长写回 ``Shot.duration``（``dry_run=True`` 时只预览不落库）。

    安全策略：
        * 只在有 ffprobe 实测时长时才写，绝不按估算值改写剧本；
        * 与建议整数时长一致时视为「已同步」，不重复写库（幂等）；
        * 已有图片/视频产物时把 ``production_outdated`` 置为 ``True``，
          提示用户下游需要复核，而不是静默让成片与剧本不一致；
        * **不删除、不覆盖**任何图片/视频/配音版本，只改镜头时长这一个整数。
    """
    planned = int(shot.duration or 0)
    suggested = timing.get("suggested_duration")
    final = timing.get("suggested_shot_duration")
    if final is None:
        final = _suggest_shot_duration(suggested)
    result = {
        **timing,
        "previous_duration": planned,
        "new_duration": final,
        "applied": False,
        "dry_run": bool(dry_run),
        "skipped_reason": None,
    }
    if final is None:
        result["skipped_reason"] = "该镜头还没有实测配音时长，无法计算建议时长"
        return result
    if final == planned:
        result["skipped_reason"] = "镜头时长与配音建议时长已一致，无需修改"
        return result
    if dry_run:
        # 预览模式：明确告知「将会」改成多少，但不落库。
        # 必须给出原因文案：否则整集逐镜列表里这一行会变成「无原因的空行」，
        # 用户无法区分「预览未写入」与「被静默跳过」。
        result["skipped_reason"] = (
            f"预览未写入：镜头时长将从 {planned} 秒改为 {final} 秒，"
            "确认后再执行同步"
        )
        return result

    shot.duration = final
    if _shot_has_downstream(db, shot.id):
        shot.production_outdated = True
        result["marked_outdated"] = True
    db.commit()
    db.refresh(shot)
    result.update(
        {
            "applied": shot.duration == final,
            "shot_duration": shot.duration,
            "needs_sync": False,
            "duration_delta": 0.0,
        }
    )
    return result


def _timing_row(db: Session, shot: Shot) -> tuple[dict, ShotVoice | None]:
    voice, fell_back = _selected_voice(db, shot.id)
    return shot_timing(shot, voice, fell_back), voice


def frozen_line_plan(job: GenerationJob | None) -> list[dict] | None:
    """读取任务快照里冻结的逐行计划（无快照 / 整段合成时返回 ``None``）。

    纯读、容错：快照可能来自更老的版本、也可能被手工改坏，这里绝不抛异常。
    ``None`` 表示「该任务按整段合成」，与空列表区分开（后者同样按整段处理，
    但语义上不应出现）。
    """
    if job is None:
        return None
    try:
        payload = json.loads(job.reference_override or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    lines = payload.get("lines")
    if not isinstance(lines, list) or not lines:
        return None
    return [row for row in lines if isinstance(row, dict)]


#: 逐行状态里几种「非成功终态」的显式标记：前端必须能区分「失败」「已取消」
#: 与「还没开始」，绝不允许把它们统一折叠成「N 行待生成」。
_NON_SUCCESS_TERMINAL = ("failed", "cancelled")


def _line_state(plan: list[dict] | None, status: str | None) -> dict:
    """把「冻结的行计划 + 任务状态」折算成逐行进度（真实状态，不伪造百分比）。

    ``done`` 只在该任务**已完成**时才对全部行成立：合成是逐行串行、没有可靠的
    行内进度回传，凭空插值就是假进度。进行中时把已完成行数交给前端展示
    「第 N 行待生成」，并由前端明确标注「无逐行进度」。

    失败 / 取消必须**原样透出**（``status`` 为 ``failed`` / ``cancelled``，
    ``failed_lines`` 记录受影响行数，``pending`` 归零）：否则前端会把「合成失败，
    12 行一句没出」渲染成「12 行待生成」，用「待生成」掩盖异常分支。
    """
    rows = plan or []
    total = len(rows)
    completed = status == "completed"
    failed = status in _NON_SUCCESS_TERMINAL
    done = total if completed else 0
    return {
        "total": total,
        "done": done,
        "pending": 0 if failed else max(0, total - done),
        "status": status,
        "failed": failed,
        "failed_lines": total if failed else 0,
        "per_line_progress": False,
    }


def _line_history_map(job: GenerationJob | None) -> dict[int, dict]:
    """最近一次任务快照里的逐行音色 → ``{source_index: row}``（纯读、容错）。"""
    rows = frozen_line_plan(job)
    if not rows:
        return {}
    mapping: dict[int, dict] = {}
    for index, row in enumerate(rows, start=1):
        key = row.get("source_index")
        key = key if isinstance(key, int) else index
        mapping[key] = {
            "voice": str(row.get("voice") or "").strip() or None,
            "text": row.get("text"),
            "fallback_reason": row.get("fallback_reason"),
        }
    return mapping


def _line_version_map(voice: ShotVoice | None) -> dict[int, dict]:
    """已生成配音版本里的逐行实测时长 → ``{source_index: {"duration": float}}``。

    旧版本（整段合成）``lines_json`` 是 ``[]``，这里返回空字典，前端因此显示
    「历史整段配音」而不是伪造逐行时长。
    """
    if voice is None:
        return {}
    try:
        payload = json.loads(voice.lines_json or "[]")
    except (TypeError, ValueError):
        return {}
    if not isinstance(payload, list):
        return {}
    mapping: dict[int, dict] = {}
    for index, row in enumerate(payload, start=1):
        if not isinstance(row, dict):
            continue
        key = row.get("source_index")
        key = key if isinstance(key, int) else index
        duration = row.get("duration")
        mapping[key] = {
            "duration": float(duration) if isinstance(duration, (int, float)) else None
        }
    return mapping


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


# --------------------------------------------------- 角色默认音色回退解析

#: 音色来源标记：界面据此告诉作者「这个声音是谁定的」，绝不静默顶替。
VOICE_SOURCE_EXPLICIT = "explicit"      # 用户在本次请求里显式指定
VOICE_SOURCE_CHARACTER = "character"    # 回退到角色档案的默认音色
VOICE_SOURCE_GLOBAL = "global"          # 回退到 backend/.env 的全局默认
VOICE_SOURCE_NARRATOR = "narrator"      # 旁白音色配置（NARRATOR_VOICE / Profile）
VOICE_SOURCE_LINE = "line"              # 该行自带的行内音色（逐行编辑时指定）


def narrator_voice(profile: dict | None = None) -> str:
    """旁白实际生效的音色：Profile 快照 > ``NARRATOR_VOICE`` 配置 > 默认常量。

    Profile 快照（``freeze_profile_snapshot``）里已经折算成确定字符串，因此
    任务创建时把该值冻结进行计划后，执行期改配置也不会让任务漂移。
    任何环节缺失都退回 :data:`DEFAULT_NARRATOR_VOICE`，绝不返回空串——
    空音色会让 TTS 报错或悄悄换声。
    """
    if isinstance(profile, dict):
        candidate = str(profile.get("narrator_voice") or "").strip()
        if candidate:
            return candidate
    configured = str(getattr(settings, "narrator_voice", "") or "").strip()
    return configured or DEFAULT_NARRATOR_VOICE


def _frozen_narrator_voice() -> str:
    """取当前生效 Profile 冻结后的旁白音色；Profile 解析失败时退回配置值。

    Profile 只用于「覆盖旁白音色」，它解析失败（例如配额/目录被改坏）不应
    让配音任务连创建都做不到——但这属于**显式降级**：调用方会看到
    ``narrator_voice_source="settings"``，而不是被伪装成 Profile 生效。
    """
    try:
        from app.core.profiles import freeze_profile_snapshot

        return narrator_voice(freeze_profile_snapshot(None))
    except Exception:
        return narrator_voice(None)


def _project_id_of(db: Session, shot: Shot) -> str | None:
    episode = db.get(Episode, shot.episode_id)
    return episode.project_id if episode else None


def _alias_names(character: Character) -> set[str]:
    """解析角色别名；损坏的 JSON 视为「无别名」而不是抛错。

    别名直接决定「说话人 → 角色」的匹配结果，因此这里宁可不匹配，
    也绝不因为一条脏数据让整个配音工作台 500。
    """
    try:
        aliases = json.loads(character.aliases or "[]")
    except json.JSONDecodeError:
        return set()
    if not isinstance(aliases, list):
        return set()
    return {str(alias).strip() for alias in aliases if str(alias).strip()}


class SpeakerIndex:
    """「说话人 → 角色」判定的预取索引，供逐镜/整集两条路径共用。

    为什么要预取：整集配音总览会对每个分镜解析推荐音色。若每次解析都重新
    读「本集所属项目 + 全部角色 + 全部关联」，30 个镜头就会发出上百条 SQL
    （实测 152 条），分集越多越慢，而解析结果只依赖本集数据。

    因此把这三份数据一次性读进来，逐镜解析退化为内存查表。索引作用域严格
    限定在「本集 + 本集所属项目」，与逐镜直接查库的结果完全一致。
    """

    __slots__ = ("project_id", "characters", "links_by_shot")

    def __init__(
        self,
        project_id: str | None,
        characters: list[Character],
        links_by_shot: dict[str, list[Character]],
    ) -> None:
        self.project_id = project_id
        self.characters = list(characters)
        self.links_by_shot = links_by_shot

    def match_by_name(self, name: str | None) -> Character | None:
        """按正式名/别名精确匹配角色；名字为空或项目不存在时返回 ``None``。

        正式名优先于别名：两个角色互为别名时，先命中正式名更符合作者预期。
        """
        candidate = (name or "").strip()
        if not candidate or not self.project_id:
            return None
        for row in self.characters:
            if (row.name or "").strip() == candidate:
                return row
        for row in self.characters:
            if candidate in _alias_names(row):
                return row
        return None

    def linked(self, shot_id: str) -> list[Character]:
        """该分镜已确认关联（``linked``）的角色，用于「没有说话人前缀」时判定。"""
        return list(self.links_by_shot.get(shot_id) or [])

    def speaker(self, shot: Shot) -> tuple[Character | None, str | None]:
        """判定该分镜台词的说话人角色，返回 ``(角色, 未能唯一确定的原因)``。

        判定顺序（宁可判定失败也不猜错，猜错会让角色说出别人的声音）：
            1. 台词前缀 ``角色名：台词`` 与角色正式名/别名精确匹配；
            2. 台词没有前缀时，分镜只关联了**一个**角色 → 就是 TA；
            3. 其余情况（多个角色、无关联角色）→ 返回 ``None`` + 中文原因。

        注意：原因里**只描述诊断结论**，不描述「最终用了哪个音色」——
        最终音色由调用方（:func:`resolve_shot_voice`）决定，把两者混在一句
        里会在「用户显式指定音色」时说出与事实相反的话。
        """
        speaker, _line = split_speaker(shot.dialogue)
        if speaker:
            matched = self.match_by_name(speaker)
            if matched is not None:
                return matched, None
            return None, f"台词说话人「{speaker}」没有对应的角色档案"
        linked = self.linked(shot.id)
        if len(linked) == 1:
            return linked[0], None
        if len(linked) > 1:
            names = "、".join(character.name for character in linked)
            return None, (
                f"该镜头关联了多个角色（{names}）且台词没有写明说话人，"
                "无法确定角色默认音色"
            )
        return None, None


def _load_linked_characters(
    db: Session, shot_ids: list[str], by_id: dict[str, Character]
) -> dict[str, list[Character]]:
    """一次性读出这些分镜的「已关联角色」，返回 ``shot_id -> 角色列表``。"""
    if not shot_ids:
        return {}
    links = (
        db.query(ShotEntityLink)
        .filter(
            ShotEntityLink.shot_id.in_(shot_ids),
            ShotEntityLink.entity_type == "character",
            ShotEntityLink.status == "linked",
        )
        .all()
    )
    result: dict[str, list[Character]] = {}
    for link in links:
        character = by_id.get(link.entity_id) if link.entity_id else None
        if character is None:
            continue
        bucket = result.setdefault(link.shot_id, [])
        if character not in bucket:
            bucket.append(character)
    return result


def _speaker_index_for_episode(db: Session, episode: Episode) -> SpeakerIndex:
    """整集索引：3 条查询覆盖全部分镜的说话人判定（不再逐镜重复查库）。"""
    characters = (
        db.query(Character).filter(Character.project_id == episode.project_id).all()
    )
    shot_ids = [
        shot_id
        for (shot_id,) in db.query(Shot.id).filter(Shot.episode_id == episode.id).all()
    ]
    by_id = {character.id: character for character in characters}
    links_by_shot = _load_linked_characters(db, shot_ids, by_id)
    return SpeakerIndex(episode.project_id, characters, links_by_shot)


def _speaker_index_for_shot(db: Session, shot: Shot) -> SpeakerIndex:
    """单镜索引：只读该镜头所属项目的角色与该镜头自身的关联（查询数与旧实现一致）。"""
    project_id = _project_id_of(db, shot)
    characters = (
        db.query(Character).filter(Character.project_id == project_id).all()
        if project_id
        else []
    )
    by_id = {character.id: character for character in characters}
    links_by_shot = _load_linked_characters(db, [shot.id], by_id)
    return SpeakerIndex(project_id, characters, links_by_shot)


def speaker_character(db: Session, shot: Shot) -> tuple[Character | None, str | None]:
    """判定该分镜台词的说话人角色，返回 ``(角色, 未能唯一确定的原因)``。

    只读；判定规则见 :meth:`SpeakerIndex.speaker`。
    """
    return _speaker_index_for_shot(db, shot).speaker(shot)


# --------------------------------------------------- 逐行音色计划（T15）

#: 行间插入的固定静音时长（秒）：多角色对白之间必须有可感知的停顿，
#: 否则两个角色的话会连成一句，听感上分不清是谁在说。
VOICE_LINE_GAP_SECONDS = 0.3

#: 逐行合成用的静音源与采样参数。所有行统一重采样成 48kHz 单声道 PCM，
#: 拼接时才能 ``-c copy`` 不二次编码（不同 TTS 输出的采样率/声道数可能不同）。
LINE_SILENCE_SAMPLE_RATE = 48000
LINE_CONCAT_ARGS = ("-c", "copy")


def shot_audio_lines(shot: Shot) -> list[dict]:
    """读取该镜头的结构化音频行（``Shot.audio_lines_json``），脏数据一律退化为空。

    与 ``episode_service.normalize_audio_lines`` 的分工：那里负责**写入期**严格
    校验，这里只负责**读取期**容错——历史库该列可能为 NULL 或手工写坏，
    绝不能因为一行脏 JSON 让配音任务无法创建。
    """
    try:
        value = json.loads(getattr(shot, "audio_lines_json", "[]") or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [line for line in value if isinstance(line, dict)]


def _line_voice(
    line: dict,
    *,
    index: SpeakerIndex,
    explicit: str | None,
    narrator: str,
    global_default: str,
) -> tuple[str, str, str | None]:
    """解析单行音色，返回 ``(voice, source, fallback_reason)``。

    解析链（与整段配音的 :func:`resolve_shot_voice` 保持同一口径）：
        0. 该行自己写了 ``voice``（行内音色）→ 用它，来源标记 ``line``；
        1. 用户显式指定音色 → 全部行都用它（含旁白行，显式优先）；
        2. ``dialogue`` 行 → 说话人角色的 ``default_voice``；
        3. ``narration`` 且带 ``character``（内心独白）→ 该角色音色；
        4. ``narration`` 且无 ``character``（纯旁白）→ 旁白音色配置；
        5. 任一步解析不到 → 全局默认音色，并把**原因**写进 ``fallback_reason``
           （显式降级：不阻断流程，但产物自己解释自己）。

    行内音色排在「整镜显式指定」之前还是之后？——**行内优先**：作者在面板里
    针对某一行单独挑了音色，那是比整镜参数更具体、更晚做出的决定；整镜参数
    只是「没单独指定行的默认值」。两者都冻结进快照，执行期不再重算。
    """
    line_type = str(line.get("type") or "dialogue").strip().lower()
    character_name = line.get("character")
    character_name = str(character_name).strip() if character_name else ""

    line_voice = str(line.get("voice") or "").strip()
    if line_voice:
        return line_voice, VOICE_SOURCE_LINE, None

    if explicit:
        return explicit, VOICE_SOURCE_EXPLICIT, None

    if line_type == "narration" and not character_name:
        return narrator, VOICE_SOURCE_NARRATOR, None

    character = index.match_by_name(character_name) if character_name else None
    if character is None:
        if character_name:
            reason = f"说话人「{character_name}」没有对应的角色档案"
        else:
            reason = "该对白行没有写说话人，无法匹配角色默认音色"
        return (
            global_default,
            VOICE_SOURCE_GLOBAL,
            f"{reason}，已回退全局默认音色 {global_default}",
        )

    default = (character.default_voice or "").strip()
    if not default:
        return (
            global_default,
            VOICE_SOURCE_GLOBAL,
            f"角色「{character.name}」还没有设置默认音色，"
            f"已回退全局默认音色 {global_default}",
        )
    return default, VOICE_SOURCE_CHARACTER, None


def build_line_plan(
    db: Session,
    shot: Shot,
    index: SpeakerIndex | None = None,
    *,
    voice: str | None = None,
    narrator: str | None = None,
    default_text: str | None = None,
) -> list[dict] | None:
    """把该镜头拆成逐行配音计划（纯读，不写库），供建任务时冻结进快照。

    返回 ``None`` 表示**没有可用的结构化行**：老镜头只有 ``dialogue`` 字符串，
    必须继续走原有的「整段合成」路径，行为零变化（这是兼容性红线）。

    返回列表时每个元素都是可 JSON 序列化的完整行计划::

        {"index": 1, "type": "dialogue", "character": "林昭",
         "text": "你终于来了。", "voice": "zh-CN-YunjianNeural",
         "voice_source": "character", "fallback_reason": None,
         "duration": None}

    ``voice_source`` 让前端能直接展示「这一行用了哪来的音色」；
    ``fallback_reason`` 非空即表示该行发生了**显式降级**。
    """
    lines = shot_audio_lines(shot)
    if not lines:
        return None

    active_index = index if index is not None else _speaker_index_for_shot(db, shot)
    explicit = (voice or "").strip() or None
    narrator_voice_value = narrator or _frozen_narrator_voice()
    global_default = default_voice()
    # 用户显式指定了配音文本时，只有一行仍沿用结构化类型/角色，
    # 文本以用户输入为准（与旧路径 `text or default_text` 的优先级一致）。
    override_text = (default_text or "").strip() or None

    plan: list[dict] = []
    for position, line in enumerate(lines, start=1):
        text = str(line.get("text") or "").strip()
        if not text:
            # 空文本行不送 TTS（合成必然失败），跳过但不隐藏：
            # 前端看到的行序号与落库行数会因此少于 audio_lines，属可核对差异。
            continue
        if override_text and len(lines) == 1:
            text = override_text
        chosen, source, reason = _line_voice(
            line,
            index=active_index,
            explicit=explicit,
            narrator=narrator_voice_value,
            global_default=global_default,
        )
        plan.append(
            {
                "index": len(plan) + 1,
                "source_index": position,
                "type": "narration"
                if str(line.get("type") or "").strip().lower() == "narration"
                else "dialogue",
                "character": (str(line.get("character")).strip() or None)
                if line.get("character")
                else None,
                "text": text,
                "voice": chosen,
                "voice_source": source,
                "fallback_reason": reason,
                "duration": None,
            }
        )
    return plan or None


def resolve_shot_voice(
    db: Session,
    shot: Shot,
    voice: str | None = None,
    *,
    index: SpeakerIndex | None = None,
) -> dict:
    """解析本次配音实际要用的音色：显式指定 → 角色默认 → 全局默认。

    ``index`` 由整集调用方预取后传入，避免逐镜重复查库；不传则按单镜自建。

    返回结构自解释，供接口直接展示与测试断言::

        {
          "voice": "zh-CN-YunjianNeural",   # 最终写进任务快照的音色
          "source": "character",            # explicit / character / global
          "character_id": "...", "character_name": "林昭",
          "character_default_voice": "zh-CN-YunjianNeural",
          "global_default_voice": "zh-CN-YunxiNeural",
          "notice": None,                   # 最终说明（与实际生效音色一致）
          "notice_reason": None,            # 判定诊断（为什么没拿到角色音色）
        }

    说明文案必须与实际生效的音色一致：当用户**显式指定**音色时，
    ``notice`` 绝不出现「已使用全局默认音色」这类与事实相反的降级说明，
    否则作者会被误导成「我选的声音没生效」。

    注意：本函数**只读数据库**，不改任何记录。真正的快照冻结在
    :func:`create_job` 里完成，因此排队期间作者改角色档案不会让任务漂移。
    """
    explicit = (voice or "").strip()
    active_index = index if index is not None else _speaker_index_for_shot(db, shot)
    character, reason = active_index.speaker(shot)
    character_default = (
        ((character.default_voice or "").strip() or None)
        if character is not None
        else None
    )
    result = {
        "voice": None,
        "source": VOICE_SOURCE_GLOBAL,
        "character_id": character.id if character is not None else None,
        "character_name": character.name if character is not None else None,
        "character_default_voice": character_default,
        "global_default_voice": default_voice(),
        "notice": None,
        "notice_reason": reason,
    }
    if explicit:
        result["voice"] = explicit
        result["source"] = VOICE_SOURCE_EXPLICIT
        # 只在「确实没能匹配到角色」时补充诊断，且如实说明本次用的是用户选的声音
        result["notice"] = (
            f"{reason}；本次仍按你的选择使用 {explicit}" if reason else None
        )
        return result
    if character_default:
        result["voice"] = character_default
        result["source"] = VOICE_SOURCE_CHARACTER
        result["notice"] = (
            f"已使用角色「{character.name}」的默认音色 {character_default}"
        )
        return result
    result["voice"] = default_voice()
    result["source"] = VOICE_SOURCE_GLOBAL
    if character is not None:
        result["notice"] = (
            f"角色「{character.name}」还没有设置默认音色，已使用全局默认音色 "
            f"{result['voice']}；可在角色档案里为 TA 指定专属音色"
        )
    elif reason:
        result["notice"] = f"{reason}，已使用全局默认音色 {result['voice']}"
    return result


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
    if (voice or "").strip():
        chosen = voice.strip()
    elif shot_id:
        # 试听必须与随后「正式配音」使用同一个回退链，否则作者听完再生成会换声音
        chosen = resolve_shot_voice(db, get_shot(db, shot_id))["voice"]
    else:
        chosen = default_voice()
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

    # T15：逐行音色计划也在**创建时**一次算好并冻结。执行期只读快照，
    # 因此排队期间改角色音色 / 旁白音色都不会让已完成的任务「漂移」。
    # 老镜头（没有结构化 lines）冻结 None，走原有整段合成路径，行为零变化。
    line_plan = build_line_plan(
        db, shot, voice=voice, default_text=(text or "").strip() or None
    )
    if not line_plan:
        # 冻结 None 而不是 []：明确表达「本次是整段合成」，前端不会被空数组误导
        line_plan = None
    if not final_text:
        # T18 纯旁白镜头：``derive_dialogue`` 明确排除 narration，纯旁白镜头的
        # ``shot.dialogue`` 必然是 None。旧门槛只看 dialogue，导致这类镜头被
        # 400 拦死——而它们恰恰是逐行配音最需要支持的场景。
        # 这里退回「全部旁白/对白行拼起来的完整原文」，仍然一句话都没有时才拒绝。
        if line_plan:
            final_text = "\n".join(
                str(row.get("text") or "").strip()
                for row in line_plan
                if str(row.get("text") or "").strip()
            )
    if not final_text:
        raise HTTPException(
            status_code=400,
            detail="该分镜没有台词或旁白，请先填写台词或指定要配音的文本",
        )

    # 音色回退：显式指定 → 角色默认音色 → backend/.env 全局默认。
    # 解析结果随后被冻结进 task 快照，排队期间改角色档案不会让任务漂移。
    resolution = resolve_shot_voice(db, shot, voice)
    chosen_voice = resolution["voice"]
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
            active_provider, line_plan,
        ),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    from app.workers import generation_worker

    generation_worker.enqueue(job.id)
    return {
        **_job_out(job, db),
        # 与快照里冻结的音色保持一致；前端据此展示「谁定的这个声音」
        "voice": chosen_voice,
        # 逐行计划（含每行音色与降级原因）；整段合成时为 None
        "line_plan": line_plan,
        "voice_source": resolution["source"],
        "voice_character_id": resolution["character_id"],
        "voice_character_name": resolution["character_name"],
        "voice_notice": resolution["notice"],
    }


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
    selected, fell_back = _selected_voice(db, shot_id)
    timing, _ = _timing_row(db, shot)
    # 该镜头「不显式指定 voice 时会用哪个声音」——前端下拉默认选中它，
    # 避免作者每次配音都要重新挑一次角色音色。
    recommendation = resolve_shot_voice(db, shot)
    episode = db.get(Episode, shot.episode_id)
    project_id = episode.project_id if episode else None
    # T18 读接口逐行字段：把「落库的音频行 + 音效标签 + 实时推导的逐行音色计划」
    # 一次下发给前端。此前面板只能拿到 dialogue 字符串与配音版本，展示「每行
    # 音色 / 为什么回退 / 逐行生成进度」在客观上不可能，只能前端自己瞎猜。
    # 计划是**实时只读**推导：未生成配音时也有值；已生成时每行再叠加最近一次
    # 任务快照里冻结的音量/降级原因与该版本落库的实测时长。
    from app.services.episode_service import MAX_AUDIO_LINES, MAX_SFX_TAGS, _load_json_list

    stored_lines = shot_audio_lines(shot)
    line_plan = build_line_plan(db, shot) or []
    history_map = _line_history_map(last)
    version_map = _line_version_map(selected)
    merged_plan = []
    for row in line_plan:
        source_index = row.get("source_index")
        history = history_map.get(source_index) or {}
        version_row = version_map.get(source_index) or {}
        merged_plan.append(
            {
                **row,
                # 最近一次任务快照里这些行是真实送进 TTS 的；没有历史时留空，
                # 前端据此区分「计划」与「已生成」而不是伪造状态。
                "snapshot_voice": history.get("voice"),
                "snapshot_text": history.get("text"),
                "fallback_reason": row.get("fallback_reason") or history.get("fallback_reason"),
                "duration": version_row.get("duration", row.get("duration")),
                "measured": version_row.get("duration") is not None,
            }
        )
    return {
        "shot_id": shot_id,
        # 供前端直接发起「整集配音」，无需再猜剧集归属
        "episode_id": shot.episode_id,
        # T18：面板需要 project_id 才能列角色档案、项目音效库与提交行编辑，
        # 缺它会让面板在真实调用点退化成只读（此前父级漏传即全盘误报）。
        "project_id": project_id,
        "shot_index": shot.shot_index,
        "dialogue": shot.dialogue,
        # T18：落库的逐行音频行与音效标签（读取容错，脏 JSON 退化为 []）
        "lines": stored_lines,
        "sfx_tags": _load_json_list(getattr(shot, "sfx_tags_json", None)),
        "line_count": len(line_plan),
        # 实时只读的逐行音色计划（含 voice / voice_source / fallback_reason /
        # 已生成版本的行时长），前端只负责渲染，不自行推断音色归属。
        "line_plan": merged_plan,
        # 上限由后端口径唯一下发，前端禁止再写死数字（曾出现前端 6 / 后端 3 漂移）
        "max_audio_lines": MAX_AUDIO_LINES,
        "max_sfx_tags": MAX_SFX_TAGS,
        "speaker": speaker,
        "default_text": line,
        "default_voice": default_voice(),
        # 实际生效的推荐音色（角色默认 > 全局默认）与其来源
        "recommended_voice": recommendation["voice"],
        "recommended_voice_source": recommendation["source"],
        "character_id": recommendation["character_id"],
        "character_name": recommendation["character_name"],
        "voice_notice": recommendation["notice"],
        # 角色档案默认音色 / 全局默认音色各自的原值：前端据此告诉作者
        # 「这个声音是角色的、还是 .env 的」，不硬编码任何音色名。
        "character_default_voice": recommendation["character_default_voice"],
        "global_default_voice": recommendation["global_default_voice"],
        "voices": [_voice_out(db, v) for v in voices],
        "selected_voice_id": selected.id if (selected and selected.is_selected) else None,
        "active_job": _job_out(active, db) if active else None,
        "last_job_status": last.status if last else None,
        "last_job_error": (
            last.error_message if last and last.status == "failed" else None
        ),
        # 最近一次任务全量信息（含 failed / cancelled）：前端用它渲染失败原因
        # 与「重新排队」入口。active_job 只含 pending/running，单靠它无法重试。
        "last_job": _job_out(last, db) if last else None,
        # 「配音时长同步至镜头时长」所需字段（真实实测值，不估算）
        "timing": timing,
        "voice_duration": timing["voice_duration"],
        "suggested_duration": timing["suggested_duration"],
        "suggested_shot_duration": timing["suggested_shot_duration"],
        "duration_delta": timing["duration_delta"],
        "needs_sync": timing["needs_sync"],
        # 已有图片/视频时，同步时长会让下游需要复核；提前告知而不是事后补救
        "downstream": _downstream_summary(db, shot),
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
    # 说话人 → 角色的判定索引一次性预取：否则逐镜解析推荐音色会重复查
    # 「项目 + 全量角色 + 全量关联」，30 个镜头就是上百条 SQL。
    speaker_index = _speaker_index_for_episode(db, episode)
    shot_ids = [shot.id for shot in shots]
    # 整批预取「最近任务 / 下游产物」：整集总览会被前端 2.5 秒轮询一次，
    # 逐镜查询会退化成 N+1。两条批查询与镜头数无关。
    last_jobs = _batched_last_jobs(db, shot_ids)
    downstream_map = _batched_downstream(db, shot_ids)
    items = []
    total_duration = 0.0
    voiced_count = 0
    needs_sync_count = 0
    suggested_total = 0.0
    #: 有实测配音的镜头时长之和（用于「参考配音总长 vs 剧本总长」对照）
    shot_total = 0
    #: 全剧集镜头时长之和（交付/成片时长口径，前端不要与上一个混用）
    episode_total = 0
    for shot in shots:
        speaker, line = split_speaker(shot.dialogue)
        voices = (
            db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id)
            .order_by(ShotVoice.version.asc()).all()
        )
        selected = next((v for v in voices if v.is_selected), None)
        if selected and selected.duration:
            total_duration += selected.duration
        recommendation = resolve_shot_voice(db, shot, index=speaker_index)
        active = _active_job(db, shot.id)
        timing, _ = _timing_row(db, shot)
        if timing["voice_duration"]:
            voiced_count += 1
        if timing["needs_sync"]:
            needs_sync_count += 1
        planned = int(shot.duration or 0)
        episode_total += planned
        if timing["suggested_duration"] is not None:
            suggested_total += timing["suggested_duration"]
            # 只累计「有实测配音」的镜头，与 suggested_total_duration 同口径，
            # 否则 1 个镜头有配音、9 个没有时，两个总数会莫名其妙地不相等。
            shot_total += planned
        items.append(
            {
                "shot_id": shot.id,
                "shot_index": shot.shot_index,
                "duration": shot.duration,
                "dialogue": shot.dialogue,
                "speaker": speaker,
                "default_text": line,
                "has_dialogue": bool(line),
                # 该镜头的推荐音色（角色默认优先），前端逐镜展示与一键配音共用
                "recommended_voice": recommendation["voice"],
                "recommended_voice_source": recommendation["source"],
                "character_id": recommendation["character_id"],
                "character_name": recommendation["character_name"],
                "voice_notice": recommendation["notice"],
                "character_default_voice": recommendation["character_default_voice"],
                "global_default_voice": recommendation["global_default_voice"],
                "voices": [_voice_out(db, v) for v in voices],
                "selected_voice_id": selected.id if selected else None,
                "active_job": _job_out(active, db) if active else None,
                "last_job": (
                    _job_out(last_jobs[shot.id], db) if shot.id in last_jobs else None
                ),
                "downstream": downstream_map.get(
                    shot.id,
                    {"has_images": False, "has_videos": False, "needs_review": False},
                ),
                # 与 /shots/{id}/voices 完全一致的字段，前端可复用同一套展示
                "timing": timing,
                "voice_duration": timing["voice_duration"],
                "suggested_duration": timing["suggested_duration"],
                "suggested_shot_duration": timing["suggested_shot_duration"],
                "duration_delta": timing["duration_delta"],
                "needs_sync": timing["needs_sync"],
            }
        )
    return {
        "episode_id": episode.id,
        "title": episode.title,
        "default_voice": default_voice(),
        "shots": items,
        "selected_total_duration": round(total_duration, 3),
        # 时长同步汇总：前端据此显示「N 个镜头建议同步」，不需要自己算
        "voiced_count": voiced_count,
        "needs_sync_count": needs_sync_count,
        "suggested_total_duration": round(suggested_total, 3),
        # 两个总数口径不同，命名必须自解释，前端不可互换使用：
        #   * shot_total_duration   —— 仅「已配音」镜头的剧本时长之和；
        #   * episode_total_duration —— 整集全部镜头的剧本时长之和。
        "shot_total_duration": shot_total,
        "episode_total_duration": episode_total,
        "timing_tolerance": DURATION_SYNC_TOLERANCE,
        "voice_tail_padding": VOICE_TAIL_PADDING,
    }


# ------------------------------------------------- 缺音镜头检测与一键补配

#: 缺音原因的稳定枚举（前端据此决定按钮文案，不要解析中文串）。
MISSING_VOICE_NO_VOICE = "no_voice"            # 一次都没配过音
MISSING_VOICE_UNSELECTED = "unselected"        # 有候选版本但没有定稿
MISSING_VOICE_FILE_LOST = "file_lost"          # 库里有版本但音频文件丢了
MISSING_VOICE_UNMEASURED = "unmeasured"        # 定稿配音读不出时长

#: 补配动作：直接建配音任务 / 把最新版本设为定稿 / 重新生成 / 人工听审
FILL_ACTION_GENERATE = "generate"
FILL_ACTION_SELECT = "select"
FILL_ACTION_REGENERATE = "regenerate"
FILL_ACTION_REVIEW = "review"


def _locate_legacy_media_file(absolute: Path) -> Path:
    """历史绝对路径 → 当前媒体根内的真实路径（越界抛 :class:`TraversalPathError`）。

    为什么需要这一段兼容：
        早期版本可能把 ``Asset.file_path`` 写成**绝对路径**（``/Users/…/data/…``）。
        存储抽象只接受「相对存储根」的 key，因此这里把历史绝对路径**相对化**后
        再交给存储抽象——既让老项目继续可读，又绝不允许 ``file_path`` 变成读取
        媒体根之外任意文件的把手（根外路径一律拒绝）。
    """
    storage = asset_service.media_storage()
    root = Path(storage.root).expanduser().resolve()
    resolved = absolute.expanduser().resolve()
    if resolved == root or root in resolved.parents:
        return resolved
    raise TraversalPathError("配音音频路径超出媒体根目录，已拒绝该请求")


def _resolve_voice_file(asset: Asset | None) -> Path | None:
    """把配音 ``Asset.file_path`` 解析成真实文件；缺失返回 ``None``，越界抛 400。

    读取入口统一收敛在这里，两个调用方共用同一份语义：
        * ``get_voice_file``（试听/合成）把 ``None`` 翻译成中文 404；
        * ``_voice_asset_path``（缺音体检）把 ``None`` 当作「文件丢失」。

    解析顺序：
        1. 先走 :func:`app.services.asset_service.resolve_asset_file`（存储抽象，
           相对 key 的唯一正解，并对 ``..`` 注入抛中文 400）；
        2. 若它判定不可用且记录是**历史绝对路径**，再按媒体根相对化兼容一次。
    """
    path = asset_service.resolve_asset_file(asset, require_exists=True)
    if path is not None:
        return path
    raw = str(asset.file_path or "").strip() if asset is not None else ""
    if not raw or not Path(raw).is_absolute():
        return None
    try:
        legacy = _locate_legacy_media_file(Path(raw))
    except TraversalPathError as exc:
        raise HTTPException(
            status_code=400, detail=f"配音音频路径无效：{exc}"
        ) from None
    return legacy if asset_service.media_storage().exists(legacy) else None


def _voice_asset_path(db: Session, voice: ShotVoice) -> Path | None:
    """配音版本对应的真实音频文件；资产缺失或文件丢失都返回 ``None``。"""
    asset = db.get(Asset, voice.asset_id) if voice.asset_id else None
    if asset is None or not asset.file_path:
        return None
    try:
        return _resolve_voice_file(asset)
    except HTTPException:
        # 库里存着 ``..`` / 根外绝对路径这类非法 key：体检按「文件不可用」处理。
        return None


def _missing_reason(status: str, *, shot_index: int, candidate_count: int) -> str:
    """缺音原因的中文说明（含镜头号，作者能直接定位到分镜）。"""
    if status == MISSING_VOICE_NO_VOICE:
        return f"镜头 {shot_index} 还没有任何配音版本"
    if status == MISSING_VOICE_UNSELECTED:
        return (
            f"镜头 {shot_index} 有 {candidate_count} 个配音版本但还没有定稿，"
            "成片不知道该用哪一版"
        )
    if status == MISSING_VOICE_FILE_LOST:
        return f"镜头 {shot_index} 的定稿配音音频文件已丢失，成片该镜头会没有声音"
    return (
        f"镜头 {shot_index} 的定稿配音读不出时长（ffprobe 未返回），"
        "无法核对音画是否对齐"
    )


def _missing_hint(status: str, *, shot_index: int) -> str:
    """可操作的中文下一步（导出前提示与补配接口共用同一句话）。"""
    if status == MISSING_VOICE_NO_VOICE:
        return (
            f"镜头 {shot_index} 请点击「一键补配」或到配音工作台生成配音，"
            "否则成片该镜头只有画面、没有人声"
        )
    if status == MISSING_VOICE_UNSELECTED:
        return (
            f"镜头 {shot_index} 请在配音工作台把满意的版本「设为最终配音」，"
            "或直接使用「一键补配」（会自动定稿最新版本）"
        )
    if status == MISSING_VOICE_FILE_LOST:
        return (
            f"镜头 {shot_index} 请点击「一键补配」重新生成配音，"
            "历史版本记录会保留（配音版本只增不改）"
        )
    return (
        f"镜头 {shot_index} 建议重新生成配音后再导出，"
        "或人工确认音画长度是否可接受"
    )


def missing_voice_shots(db: Session, episode_id: str) -> dict:
    """导出前检查整集**缺配音**的镜头，返回明确清单（镜头号 + 原因 + 下一步）。

    只读，不改任何记录。判定口径（为什么这样定义「缺音」）：

    * 无台词镜头（``silent``）**不算**缺音：它本来就不需要配音；
    * 有台词但一个版本都没有 → ``no_voice``；
    * 有版本但没定稿 → ``unselected``：导出会用最新版兜底，但作者必须知道；
    * 定稿版本音频文件丢失 → ``file_lost``：导出会退化成静音，必须显式提醒；
    * 定稿版本存在但 ffprobe 读不出时长 → ``unmeasured``：不影响出声，
      但影响「镜头时长是否够」的核对，因此单独列出。

    ``count`` 只统计**会让人声缺失**的镜头（前三种），``unmeasured`` 单独计数，
    避免把「有人声但对不齐」和「完全没声音」混为一谈。
    """
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")
    shots = (
        db.query(Shot).filter(Shot.episode_id == episode_id)
        .order_by(Shot.shot_index, Shot.id).all()
    )
    speaker_index = _speaker_index_for_episode(db, episode)
    shot_ids = [shot.id for shot in shots]
    last_jobs = _batched_last_jobs(db, shot_ids)
    items: list[dict] = []
    silent_shot_ids: list[str] = []
    blocking = 0
    unmeasured = 0
    for shot in shots:
        _, line = split_speaker(shot.dialogue)
        has_dialogue = bool((shot.dialogue or "").strip())
        if not has_dialogue:
            silent_shot_ids.append(shot.id)
            continue
        voices = (
            db.query(ShotVoice).filter(ShotVoice.shot_id == shot.id)
            .order_by(ShotVoice.created_at.desc(), ShotVoice.id.desc()).all()
        )
        candidate_count = len(voices)
        selected = next((item for item in voices if item.is_selected), None)
        current = selected or (voices[0] if voices else None)
        if current is None:
            status = MISSING_VOICE_NO_VOICE
        elif selected is None:
            status = MISSING_VOICE_UNSELECTED
        elif _voice_asset_path(db, current) is None:
            status = MISSING_VOICE_FILE_LOST
        elif not current.duration:
            status = MISSING_VOICE_UNMEASURED
        else:
            continue  # 已定稿且可播放、可量长：不是缺音镜头
        if status == MISSING_VOICE_UNMEASURED:
            unmeasured += 1
        else:
            blocking += 1
        if status == MISSING_VOICE_NO_VOICE:
            action = FILL_ACTION_GENERATE
        elif status == MISSING_VOICE_UNSELECTED:
            # 已有候选版本：定稿即可，不需要再花一次 TTS（也绝不覆盖历史版本）
            action = FILL_ACTION_SELECT
        elif status == MISSING_VOICE_FILE_LOST:
            action = FILL_ACTION_REGENERATE
        else:
            action = FILL_ACTION_REVIEW
        recommendation = resolve_shot_voice(db, shot, index=speaker_index)
        last = last_jobs.get(shot.id)
        items.append(
            {
                "shot_id": shot.id,
                "shot_index": shot.shot_index,
                "dialogue": shot.dialogue,
                "default_text": line,
                "status": status,
                "reason": _missing_reason(
                    status, shot_index=shot.shot_index,
                    candidate_count=candidate_count,
                ),
                "hint": _missing_hint(status, shot_index=shot.shot_index),
                "action": action,
                # 补配要用的音色：与建任务时同一套解析（角色默认 → 全局默认），
                # 前端「一键补配」按钮旁可以直接显示这次会用谁的声音。
                "recommended_voice": recommendation["voice"],
                "voice_source": recommendation["source"],
                "character_id": recommendation["character_id"],
                "character_name": recommendation["character_name"],
                "candidate_count": candidate_count,
                "candidate_voice_id": (
                    current.id if current and status == MISSING_VOICE_UNSELECTED else None
                ),
                "voice_id": current.id if current else None,
                "voice_version": current.version if current else None,
                "active_job": (
                    _job_out(job, db) if (job := _active_job(db, shot.id)) else None
                ),
                "last_job_status": last.status if last else None,
                # 补配入口：前端不需要自己拼路由（也不能拼错成死按钮）
                "fill_url": f"{settings.api_prefix}/episodes/{episode_id}/voices/fill-missing",
                "voice_panel_url": f"{settings.api_prefix}/shots/{shot.id}/voices",
            }
        )
    notice = None
    if blocking:
        notice = (
            f"本集还有 {blocking} 个镜头缺配音（镜头 "
            + "、".join(str(item["shot_index"]) for item in items
                        if item["status"] != MISSING_VOICE_UNMEASURED)
            + "）。现在导出会得到无声片段，请先补配或确认接受无声。"
        )
    elif unmeasured:
        notice = (
            f"本集有 {unmeasured} 个镜头的定稿配音读不出时长，"
            "建议导出前人工核对音画长度"
        )
    return {
        "episode_id": episode.id,
        "episode_title": episode.title,
        "count": blocking,
        "unmeasured_count": unmeasured,
        "total_shot_count": len(shots),
        "voiced_shot_count": len(shots) - len(silent_shot_ids) - len(items),
        "silent_shot_ids": silent_shot_ids,
        "shots": items,
        "notice": notice,
        "fill_url": (
            f"{settings.api_prefix}/episodes/{episode_id}/voices/fill-missing"
        ),
        "fill_available": blocking > 0,
    }


def fill_missing_voices(db: Session, episode_id: str) -> dict:
    """一键补配：为缺配音的镜头**新增**配音任务或定稿已有版本。

    「补配」不等于「重新配音」——按原因分派最小动作，绝不多生成一版覆盖定稿：

    * ``no_voice`` / ``file_lost`` → 用推荐音色新建配音任务（版本只增不改）；
    * ``unselected`` → 直接把最新版本设为定稿（不重复消耗 TTS，也不产生新版本）；
    * ``silent`` / ``unmeasured`` → 不处理，并在 ``skipped`` 里说明原因。

    返回 ``filled`` / ``skipped`` / ``failed`` 三组清单，接口层据此映射错误码，
    不做任何业务判断。
    """
    report = missing_voice_shots(db, episode_id)
    filled: list[dict] = []
    skipped: list[dict] = []
    failed: list[dict] = []
    for item in report["shots"]:
        action = item.get("action")
        if action == FILL_ACTION_REVIEW:
            skipped.append(
                {
                    "shot_id": item["shot_id"],
                    "shot_index": item["shot_index"],
                    "status": item["status"],
                    "reason": "该镜头已有定稿配音（仅时长读不出来），补配不会重复生成，"
                              "请人工核对音画长度或重新生成配音",
                }
            )
            continue
        try:
            if action == FILL_ACTION_SELECT:
                voice = select_voice(db, item["candidate_voice_id"])
                filled.append(
                    {
                        "shot_id": item["shot_id"],
                        "shot_index": item["shot_index"],
                        "action": FILL_ACTION_SELECT,
                        "voice_id": voice["id"],
                        "voice_version": voice["version"],
                        "job_id": None,
                    }
                )
                continue
            job = create_job(db, item["shot_id"], voice=item["recommended_voice"])
            filled.append(
                {
                    "shot_id": item["shot_id"],
                    "shot_index": item["shot_index"],
                    "action": FILL_ACTION_GENERATE,
                    "voice_id": None,
                    "voice_version": None,
                    "job_id": job["id"],
                    "voice": job.get("voice"),
                }
            )
        except HTTPException as exc:
            failed.append(
                {
                    "shot_id": item["shot_id"],
                    "shot_index": item["shot_index"],
                    "reason": str(exc.detail),
                }
            )
    if filled:
        notice = (
            f"已为 {len(filled)} 个镜头提交补配"
            + (f"，另有 {len(skipped)} 个镜头未处理" if skipped else "")
            + (f"，{len(failed)} 个镜头补配失败" if failed else "")
            + "；配音完成后请重新执行导出前检查"
        )
    elif failed:
        # 全部失败时绝不能假称「没有缺配音的镜头」——那样作者会以为已修好。
        notice = (
            f"{len(failed)} 个镜头补配失败："
            + "；".join(str(item["reason"]) for item in failed[:3])
        )
    elif skipped:
        notice = "没有需要补配的镜头"
    else:
        notice = "本集没有缺配音的镜头，可以直接导出"
    return {
        "episode_id": report["episode_id"],
        "requested_count": report["count"] + report["unmeasured_count"],
        "filled_count": len(filled),
        "skipped_count": len(skipped),
        "failed_count": len(failed),
        "filled": filled,
        "skipped": skipped,
        "failed": failed,
        "notice": notice,
        "check_url": (
            f"{settings.api_prefix}/episodes/{episode_id}/voices/missing"
        ),
    }


def shot_timing_overview(db: Session, shot_id: str) -> dict:
    """单镜头「配音时长 ↔ 镜头时长」总览。

    前端「配音时长同步至镜头时长」卡片直接消费本结构：所有数字都来自
    ``ShotVoice.duration``（ffprobe 实测）与 ``Shot.duration``，无可估算字段。
    """
    shot = get_shot(db, shot_id)
    timing, voice = _timing_row(db, shot)
    return {
        **timing,
        "episode_id": shot.episode_id,
        "dialogue": shot.dialogue,
        "speaker": split_speaker(shot.dialogue)[0],
        "voice_tail_padding": VOICE_TAIL_PADDING,
        "timing_tolerance": DURATION_SYNC_TOLERANCE,
        # 时长为未知时给出可操作提示，而不是显示 0 秒
        "notice": (
            ("该镜头还没有可用配音，请先生成配音再同步时长"
             if voice is None
             else "配音已完成但未能读出时长，请检查 ffprobe 是否可用")
            if timing["voice_duration"] is None
            else None
        ),
    }


def episode_timing_overview(db: Session, episode_id: str) -> dict:
    """整集每个镜头的配音时长、建议时长与差值，附汇总。"""
    overview = episode_voices(db, episode_id)
    return {
        "episode_id": overview["episode_id"],
        "title": overview["title"],
        "timing_tolerance": overview["timing_tolerance"],
        "voice_tail_padding": overview["voice_tail_padding"],
        "voiced_count": overview["voiced_count"],
        "needs_sync_count": overview["needs_sync_count"],
        "suggested_total_duration": overview["suggested_total_duration"],
        "shot_total_duration": overview["shot_total_duration"],
        "episode_total_duration": overview["episode_total_duration"],
        "shots": [
            {
                "shot_id": item["shot_id"],
                "shot_index": item["shot_index"],
                "dialogue": item["dialogue"],
                "speaker": item["speaker"],
                **item["timing"],
            }
            for item in overview["shots"]
        ],
    }


def sync_shot_duration(db: Session, shot_id: str, dry_run: bool = True) -> dict:
    """把配音实测时长同步（写回）到镜头时长；默认 ``dry_run`` 只预览。

    为什么默认预览：镜头时长会牵动剧本、分镜图与视频，静默改写风险太高。
    前端先拿到「将会从 4 秒变成 6 秒」的确切数字，再由用户显式确认。
    """
    shot = get_shot(db, shot_id)
    timing, _ = _timing_row(db, shot)
    result = apply_timing(db, shot, timing, dry_run=dry_run)
    if not dry_run and result["applied"]:
        # 应用后镜头时长已变，重新算一次对齐情况返回给前端
        refreshed, _ = _timing_row(db, db.get(Shot, shot_id) or shot)
        result["timing"] = refreshed
    return result


def sync_episode_durations(db: Session, episode_id: str, dry_run: bool = True) -> dict:
    """整集时长同步：只处理「有实测配音且需要调整」的镜头，逐条给出原因。

    不会因为某一镜头缺配音/缺时长而中断整批；每条结果都带
    ``skipped_reason`` 或 ``applied``，前端可逐镜展示，绝不静默跳过。
    """
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")
    shots = (
        db.query(Shot).filter(Shot.episode_id == episode_id)
        .order_by(Shot.shot_index).all()
    )
    results, applied, skipped = [], [], []
    for shot in shots:
        timing, _ = _timing_row(db, shot)
        item = apply_timing(db, shot, timing, dry_run=dry_run)
        results.append(item)
        (skipped if not item["applied"] else applied).append(item["shot_id"])
    return {
        "episode_id": episode_id,
        "dry_run": bool(dry_run),
        "shots": results,
        "applied_shot_ids": applied,
        "skipped_shot_ids": skipped,
        "applied_count": len(applied),
        "skipped_count": len(skipped),
    }


def get_voice(db: Session, voice_id: str) -> ShotVoice:
    voice = db.get(ShotVoice, voice_id)
    if not voice:
        raise HTTPException(status_code=404, detail="配音版本不存在")
    return voice


def get_voice_file(db: Session, voice_id: str) -> tuple[Path, str]:
    """返回配音音频文件路径与 MIME，供试听/合成阶段使用。

    落盘位置只经存储抽象解析（:func:`asset_service.resolve_asset_file`）：
        * ``Asset.file_path`` 是相对媒体根的 key，同时兼容历史绝对路径记录；
        * 记录缺失 → 中文 ``404``；
        * 路径越界（``..`` / 根外绝对路径）→ 中文 ``400``（由 asset_service 抛出）；
        * 文件丢失 → 中文 ``404``（绝不返回一个指向空文件的路径）。
    """
    voice = get_voice(db, voice_id)
    asset = db.get(Asset, voice.asset_id)
    if not asset:
        raise HTTPException(status_code=404, detail="配音音频资产记录已丢失")
    path = _resolve_voice_file(asset)
    if path is None:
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
    audio: bytes, max_retries: int = 5, mime_type: str = "audio/mpeg",
    *, lines: list[dict] | None = None,
) -> tuple[ShotVoice, float | None]:
    """落盘 + 实测时长 + 分配版本号 + 入库，统一在一个事务里；唯一索引兜底并发。

    版本号只增不改；只有「该分镜尚无选中版本」时才把新版本设为选中，
    避免重新生成静默顶掉用户已选定的配音。

    返回值 ``(voice, measured_duration)``：时长在**同一个事务**里由 ffprobe
    实测后写入 ``ShotVoice.duration``，探测失败写 ``None``（绝不猜测），
    这样「时长同步」接口读到的永远是真实数据。

    ``lines`` 是该版本的逐行明细（T15）：走整段合成时为 ``None``，落库为 ``[]``，
    让「有没有逐行信息」在数据里可分辨，前端不做任何猜测。
    """
    storage = asset_service.media_storage()
    # 落盘只走存储抽象（自动建父目录）：先落盘，已成功合成的音频永不丢失。
    path = storage.write_bytes(path, audio)

    # 只探测一次：既写进版本记录，也用于任务阶段文案（真实数据，不估算）
    measured = ffprobe_duration(path)

    # 库里只存相对 key（``projects/...``），把存储细节留给后端实现。
    rel_path = asset_service.media_relative(path)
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
                    # MIME 跟随 Provider 的真实容器，不写死 audio/mpeg
                    mime_type=mime_type,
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
                    # 逐行合成时 duration 是拼接后的**总**时长（ffprobe 实测）
                    duration=measured,
                    lines_json=json.dumps(lines, ensure_ascii=False) if lines else "[]",
                    is_selected=not has_selected,
                )
                db.add(voice)
                db.flush()
            db.commit()
            return voice, measured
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


# --------------------------------------------------- 逐行合成与拼接（T15）

#: 逐行拼接产物的容器后缀。单独抽成常量而不是散落的 ``"wav"`` 字面量：
#: ``run_job`` 里的 ``audio_container(...)`` 分支必须认识这个值，否则会退化成
#: 默认的 mp3 后缀 + mp3 mime —— 一个恒不报错的静默错配（wav 字节存成 .mp3，
#: 播放器与整集导出会各自猜错格式）。测试 ``test_line_runtime_container_is_known``
#: 直接锁定二者一致。
LINE_RUNTIME_CONTAINER = "wav"


def svc_concat_suffix() -> str:
    """逐行拼接产物的后缀（``.wav``），由 :data:`LINE_RUNTIME_CONTAINER` 派生。

    单独暴露成函数是为了让「常量 → 后缀 → 落库 mime」这条链只有**一处**真相：
    测试直接断言 ``svc_concat_suffix() == audio_container(LINE_RUNTIME_CONTAINER)[0]``，
    避免某天有人改了常量却漏改后缀。
    """
    suffix, _mime = audio_container(LINE_RUNTIME_CONTAINER)
    return suffix


def _temp_storage():
    """``temp`` 作用域的存储后端（进程内缓存由 ``get_storage`` 负责）。"""
    return get_storage(SCOPE_TEMP)


def _line_work_dir(job: GenerationJob) -> Path:
    """逐行合成的临时目录：经存储抽象落在 ``temp`` 作用域下，**按任务稳定**。

    中间产物是「合成过程文件」而非交付资产，绝不能落到 ``projects/`` 下
    （否则会被当成可访问素材）；但同样**不能**绕过存储抽象自己写盘
    （``tests/test_storage_abstraction.py`` 的源码级守卫会拦住，且上云后
    本地临时目录对对象存储无意义）。因此统一走 ``get_storage(SCOPE_TEMP)``。

    目录名只带 ``job.id``（不含随机串）：
        * 重试复用同一目录，旧片段先被清空，不会把上一轮的残片拼进新配音；
        * 取消/崩溃留下垃圾时，下一次执行会**覆盖式清理**，不会越积越多；
        * ``job.id`` 是服务端生成的 UUID，不含路径分隔符，天然安全。
    """
    key = f"voice_lines/{job.id}"
    storage = _temp_storage()
    # 先删后建：上一轮（被取消/崩溃）留下的片段必须清掉，否则会拼进本轮结果
    storage.delete(key)
    storage.ensure_dir(key)
    return storage.resolve(key)


def _line_timeout() -> float:
    """单行 ffmpeg 操作的超时上限，复用配音请求超时配置（不另造一套阈值）。"""
    return float(getattr(settings, "tts_request_timeout", 120.0) or 120.0) * 2


def _run_ffmpeg(args: list[str], *, is_cancelled=None) -> str:
    """逐行合成的 ffmpeg 调用统一出口：带超时 + 协作式取消。

    为什么要传 ``is_cancelled``：一个镜头可能有几十行，用户在界面上点「停止」
    时不该等到最后一行才生效。``ffmpeg_provider.run`` 会在检查点终止子进程并抛
    ``FFmpegCancelled``，这里翻成 :class:`GenerationCancelled`，
    与 TTS 阶段的取消语义完全一致（对外只暴露一种「用户已停止」）。
    """
    probe = (lambda: bool(is_cancelled())) if is_cancelled else None
    try:
        return ffmpeg_provider.run(args, timeout=_line_timeout(), is_cancelled=probe)
    except ffmpeg_provider.FFmpegCancelled as exc:
        raise GenerationCancelled("用户已停止配音") from exc


def _silence_path(work_dir: Path, *, is_cancelled=None) -> Path:
    """生成行间静音片段（``anullsrc`` 合成，不依赖任何外部素材）。

    参数刻意与 :func:`_normalize_line_audio` 完全一致（48kHz / 单声道 /
    pcm_s16le），这样 concat 解复用器才能 ``-c copy`` 拼接而不必二次编码。
    """
    path = work_dir / "silence.wav"
    _run_ffmpeg(
        [
            "-f", "lavfi",
            "-i", f"anullsrc=r={LINE_SILENCE_SAMPLE_RATE}:cl=mono",
            "-t", f"{VOICE_LINE_GAP_SECONDS:.3f}",
            "-ac", "1",
            "-ar", str(LINE_SILENCE_SAMPLE_RATE),
            "-c:a", "pcm_s16le",
            str(path),
        ],
        is_cancelled=is_cancelled,
    )
    return path


def _normalize_line_audio(source: Path, target: Path, *, is_cancelled=None) -> Path:
    """把单行音频统一重采样成 48kHz 单声道 16bit PCM。

    为什么必须统一：Edge-TTS 输出 mp3、离线引擎可能是 wav/ogg，采样率与声道
    数各不相同。只有参数完全一致时 concat 解复用器才能 ``-c copy`` 拼接，
    否则会得到断音或时长错乱的配音轨。
    """
    _run_ffmpeg(
        [
            "-i", str(source),
            "-vn",
            "-ac", "1",
            "-ar", str(LINE_SILENCE_SAMPLE_RATE),
            "-c:a", "pcm_s16le",
            str(target),
        ],
        is_cancelled=is_cancelled,
    )
    return target


def _concat_lines(
    pieces: list[Path],
    work_dir: Path,
    suffix: str | None = None,
    *,
    is_cancelled=None,
) -> Path:
    """用现有的 concat 清单 + ``ffmpeg_provider.run`` 把逐行音频拼成一条轨。"""
    list_path = _temp_storage().write_text(
        work_dir / "concat.txt", ffmpeg_provider.concat_list_content(pieces)
    )
    output = work_dir / f"merged{suffix or svc_concat_suffix()}"
    _run_ffmpeg(
        [
            "-f", "concat",
            "-safe", "0",
            "-i", str(list_path),
            *LINE_CONCAT_ARGS,
            str(output),
        ],
        is_cancelled=is_cancelled,
    )
    return output


def _line_label(line: dict) -> str:
    """逐行文案里怎么称呼这一行：有角色名用角色名，纯旁白就是「旁白」。"""
    return str(line.get("character") or "旁白")


async def _synthesize_lines(
    job: GenerationJob,
    config: dict,
    plan: list[dict],
    provider,
    *,
    is_cancelled,
    update_progress,
) -> tuple[bytes, str, list[dict], float | None]:
    """按冻结的行计划逐行合成 → 穿插 0.3s 静音 → 拼接成一条镜头配音轨。

    返回 ``(audio_bytes, audio_format, lines, measured_total)``。任何一行的
    音色问题都已在本函数之外（建任务时）折算过，这里只负责「如实合成」——
    执行期不读角色档案、不读旁白配置，因此排队期间改音色不会让任务漂移。

    逐行实测时长写回每行明细；拼接后用 ``probe_duration`` 实测**总**时长，
    该值即 ``ShotVoice.duration`` —— 镜头时长同步以它为准，绝不按行数估算。
    """
    work_dir = _line_work_dir(job)
    pieces: list[Path] = []
    results: list[dict] = []
    silence: Path | None = None
    try:
        for position, line in enumerate(plan, start=1):
            if is_cancelled():
                raise GenerationCancelled("用户已停止配音")
            # 行序号一律取行计划里**冻结的** index（缺省才退回顺序号）：
            # 用 enumerate 会在计划被手工整理过时与用户看到/库里的行号错位。
            line_no = line.get("index") or position
            await update_progress(
                f"正在逐行合成配音（{position}/{len(plan)}，{_line_label(line)}）"
            )
            try:
                result = await provider.synthesize(
                    line["text"],
                    line.get("voice") or default_voice(),
                    config.get("rate") or "+0%",
                    config.get("pitch") or "+0Hz",
                    config.get("volume") or "+0%",
                    progress_callback=update_progress,
                    cancel_callback=is_cancelled,
                )
            except GenerationCancelled:
                raise
            except ProviderUnavailable as exc:
                raise RuntimeError(
                    f"第 {line_no} 行配音合成失败（{_line_label(line)}）：{exc}"
                ) from exc
            except ValueError as exc:
                raise RuntimeError(
                    f"第 {line_no} 行配音参数无效：{exc}"
                ) from exc
            if not result or not getattr(result, "audio", None):
                raise RuntimeError(
                    f"第 {line_no} 行配音没有返回音频数据，请重新生成配音"
                )

            suffix, _mime = audio_container(getattr(result, "audio_format", None))
            raw_key = work_dir / f"line_{position:03d}_raw{suffix}"
            raw_path = _temp_storage().write_bytes(raw_key, result.audio)
            normalized = _normalize_line_audio(
                raw_path,
                work_dir / f"line_{position:03d}.wav",
                is_cancelled=is_cancelled,
            )
            # 逐行时长同样交给 ffmpeg_provider.probe_duration 实测：
            # 与整段合成共用唯一探测入口，不在本层另起子进程
            measured = ffmpeg_provider.probe_duration(normalized)
            results.append({**line, "index": line_no, "duration": measured})

            if silence is None:
                silence = _silence_path(work_dir, is_cancelled=is_cancelled)
            # 行间固定静音：首行前不插、末行后不插，总时长 = Σ行 + (n-1)×gap
            if pieces:
                pieces.append(silence)
            pieces.append(normalized)

        if not pieces:
            raise RuntimeError("配音行计划为空，无法合成")

        merged = _concat_lines(pieces, work_dir, is_cancelled=is_cancelled)
        total = ffmpeg_provider.probe_duration(merged)
        if not total or total <= 0:
            # 探测失败不能当成「时长 0 秒」继续入库：那会让镜头时长同步
            # 静默地把镜头压到最短。显式报错让用户重试，而不是产出坏配音轨。
            raise RuntimeError("拼接后的配音轨实测时长无效，请重新生成配音")
        return merged.read_bytes(), LINE_RUNTIME_CONTAINER, results, total
    finally:
        # 中间产物只留在 temp 作用域，任务结束即整体清理（失败也不留垃圾）。
        # 清理本身绝不能让已完成的任务变成失败：吞掉清理异常并忽略即可，
        # 下一轮 ``_line_work_dir`` 会先删后建，残留也不会污染新结果。
        try:
            _temp_storage().delete(work_dir)
        except Exception:  # pragma: no cover - 清理失败不影响交付物正确性
            pass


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
        # T15：快照里冻结了行计划就逐行合成，否则走原有整段合成（老镜头零变化）。
        # 执行期**只读快照**，绝不回查最新角色音色 / 旁白音色配置。
        #
        # 冻结规则（由 ``create_job`` 保证，这里只做防御性判读）：
        #   * 有结构化 ``audio_lines`` → 快照 ``lines`` 是非空列表（逐行合成）；
        #   * 旧镜头只有 ``dialogue`` → 快照里**没有** ``lines`` 键（整段合成）。
        # 空列表 / 非列表一律视为「走旧路径」：空计划无法拼接出任何音频，
        # 若当成逐行任务会产出一条 0 秒配音轨——那是比走旧路径更糟的静默降级。
        frozen_lines = config.get("lines")
        line_plan = frozen_lines if isinstance(frozen_lines, list) and frozen_lines else None
        if line_plan:
            audio, audio_format, lines, total = await _synthesize_lines(
                job, config, line_plan, active,
                is_cancelled=is_cancelled, update_progress=update_progress,
            )
        else:
            lines = []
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
            audio = result.audio
            audio_format = getattr(result, "audio_format", None)

        if is_cancelled():
            return

        # 扩展名跟随 Provider 声明的真实容器（Edge-TTS=mp3，离线引擎可能是 wav）。
        # 写死 .mp3 会让 ffprobe 实测出的时长与文件格式对不上，播放器与
        # 后续整集合成都会受影响。
        suffix, mime_type = audio_container(audio_format)
        filename = f"voice_{uuid.uuid4().hex[:12]}{suffix}"
        # 目标位置由存储抽象解析（相对 key 形态与重构前完全一致），
        # 业务层不再自己拼 projects_dir()，迁到对象存储时无需改这里。
        rel_path = (
            f"projects/{job.project_id}/voices/{job.shot_id}/{filename}"
        )
        path = asset_service.media_storage().path(rel_path)
        voice, measured = _save_version(
            db, job, config, path, filename, audio, mime_type=mime_type,
            lines=lines or None,
        )

        db.expire_all()
        job = db.get(GenerationJob, job_id)
        if not job:
            return
        job.result_asset_id = voice.asset_id
        job.status = "completed"
        job.progress = 100
        line_hint = f"，{len(lines)} 行" if lines else ""
        fallback_hint = ""
        if lines:
            fallback_count = sum(1 for item in lines if item.get("fallback_reason"))
            if fallback_count:
                # 显式降级：把「有几行回退了默认音色」写进阶段文案，不静默
                fallback_hint = f"，{fallback_count} 行回退默认音色"
        if measured:
            job.progress_message = (
                f"配音完成（版本 {voice.version}，实测时长 {measured:.2f} 秒"
                f"{line_hint}{fallback_hint}）"
            )
        else:
            job.progress_message = (
                f"配音完成（版本 {voice.version}，ffprobe 未能读出时长）"
            )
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
    "AUDIO_FORMATS",
    "CANCEL_MARKER",
    "DEFAULT_AUDIO_FORMAT",
    "DURATION_SYNC_TOLERANCE",
    "SpeakerIndex",
    "TARGET_TYPE",
    "VOICE_SOURCE_CHARACTER",
    "VOICE_SOURCE_EXPLICIT",
    "VOICE_SOURCE_GLOBAL",
    "VOICE_TAIL_PADDING",
    "apply_timing",
    "audio_container",
    "cancel_job",
    "create_job",
    "create_jobs_for_episode",
    "episode_timing_overview",
    "episode_voices",
    "ffprobe_duration",
    "get_voice",
    "get_voice_file",
    "list_shot_voices",
    "list_voices",
    "preview",
    "preview_text",
    "resolve_shot_voice",
    "retry_job",
    "run_job",
    "select_voice",
    "speaker_character",
    "shot_timing",
    "shot_timing_overview",
    "split_speaker",
    "sync_episode_durations",
    "sync_shot_duration",
]

