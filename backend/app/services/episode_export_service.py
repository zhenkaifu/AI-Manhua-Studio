"""整集合成与导出服务层（本地 FFmpeg）。

职责边界（AGENTS.md §2.2）：
    * 本模块负责**业务编排**：按 ``shot_index`` 顺序把「定稿视频 > 定稿图片」
      与选定配音、字幕、背景音乐合成整集 MP4，落盘到 ``deliverables/``，
      并把客观事实写入 ``EpisodeExport``（版本只增不改）；
    * 所有 ffmpeg 子进程细节（滤镜串、进度解析、取消、中文错误）在
      ``app/providers/ffmpeg_provider.py``，本模块不直接拼 ffmpeg 参数之外的协议；
    * 合成是长时间任务，**绝不阻塞 HTTP 线程**：``create_job`` 只冻结参数快照
      并创建 ``GenerationJob``（``target_type="export"``），真正的合成由
      ``generation_worker`` 在独立线程里执行（``asyncio.to_thread``）。

数据安全（只增不改）：
    * 只**读取** ``ShotVideo`` / ``ShotVoice`` / ``ShotImage``，不修改、不删除、
      不覆盖任何历史版本；
    * 每次导出在 ``deliverables/<episode_id>/v<version>/`` 下生成一个全新目录，
      旧成片目录保持原样；
    * 版本号由 ``ux_episode_exports_episode_version`` 唯一索引兜底，
      并发导出也不会互相覆盖。

素材策略（为什么「视频优先、图片兜底」）：
    已生成分镜视频的镜头用真实动态；还没有视频的镜头用定稿图片定格，
    时长严格等于剧本 ``Shot.duration``。这是**可解释的降级**，会写进
    导出的 ``notes`` 与逐镜头清单，不会悄悄换成别的素材。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.paths import (
    SCOPE_DELIVERABLES,
    SCOPE_MEDIA,
    SCOPE_TEMP,
    TraversalPathError,
    get_storage,
    temp_dir,
)
from app.core.profiles import (
    DEFAULT_PROFILE_NAME,
    freeze_profile_snapshot,
    resolve_profile,
)
from app.database.models import (
    Asset,
    Episode,
    EpisodeExport,
    GenerationJob,
    Shot,
    ShotImage,
    ShotVideo,
    ShotVoice,
)
from app.providers import ffmpeg_provider as ff
from app.services import asset_service, sfx_service

#: 整集导出在 ``GenerationJob`` 里的目标类型标记。
TARGET_TYPE = "export"

#: 任务 ``provider`` 字段取值：本地 ffmpeg，不涉及任何云端服务。
PROVIDER_NAME = "ffmpeg"

#: 字幕处理方式：烧录进画面 / 软字幕封装 / 不处理。
SUBTITLE_MODES = ("burned", "soft", "off")

#: 单镜头片段的最短时长（秒）。剧本写 0 或负数时兜底，避免 0 帧片段。
MIN_SEGMENT_SECONDS = 0.5

#: 配音结束后留给观众的反应时间（秒）：镜头时长会被拉长到「配音 + 该值」，
#: 保证台词不被截断（剧本时长通常按朗读节奏估，实际配音可能更长）。
VOICE_TAIL_PADDING = 0.35

#: 拼接与封装阶段占总进度的权重（其余按各镜头时长加权）。
CONCAT_WEIGHT = 0.05

#: 版本号冲突时的重试次数（唯一索引兜底并发导出）。
VERSION_RETRY = 5

#: 显式降级枚举：**每一类都影响成片观感**，必须冻结进成片 notes 并在前端可见。
#: 这里用枚举而不是自由文本，是为了让时间轴接口与前端能做条件渲染（而不是正则猜中文）。
DEGRADATION_STILL_IMAGE = "still_image_fallback"        # 没有分镜视频，用定稿图定格
DEGRADATION_SILENT_MISSING = "silent_missing_voice"     # 有台词但没有可用配音
DEGRADATION_SILENT_SCRIPT = "silent_no_dialogue"        # 镜头本来就没有台词
DEGRADATION_VOICE_FALLBACK = "voice_unselected_fallback"  # 未选定稿，用了最新配音版本
DEGRADATION_VOICE_EXTENDED = "voice_extended_duration"  # 台词比剧本长，镜头被拉长
DEGRADATION_SFX_MISSING = "sfx_missing"                 # 镜头音效未命中 / 丢失 / 非音频

#: 降级枚举 -> 中文标签（前端直接展示，不需要自己维护一套翻译）。
DEGRADATION_LABELS: dict[str, str] = {
    DEGRADATION_STILL_IMAGE: "定稿图定格（该镜还没有分镜视频）",
    DEGRADATION_SILENT_MISSING: "无人声（有台词但缺可用配音）",
    DEGRADATION_SILENT_SCRIPT: "无台词（剧本未写台词，本来无需配音）",
    DEGRADATION_VOICE_FALLBACK: "未选定稿，使用最新配音版本",
    DEGRADATION_VOICE_EXTENDED: "镜头已拉长以容纳超长台词",
    DEGRADATION_SFX_MISSING: "部分或全部音效缺失（未混入缺失音效）",
}

#: 片段缓存在 ``get_storage(SCOPE_TEMP)`` 下的固定子目录。
#: 单镜局部重做后「快速重合片」靠它直接复用未变更镜头的片段 MP4，
#: 只重渲染真正改动过的那几镜，避免整集重复编码。
#:
#: 命名刻意不用 ``export_`` 前缀：``ff.make_workdir`` 的导出工作目录叫
#: ``export_<job>_xxx``，而「导出结束后 temp/ 不许留下工作目录」是既有约定
#: （:func:`run_job` 的 ``finally`` 会清理）。缓存是**有意保留**的产物，
#: 换个前缀就能让「残渣检查」继续只针对真正的工作目录。
SEGMENT_CACHE_DIR = "segment_cache"

#: 缓存片段的有效性下限：至少要有可解码的视频流，且时长为正。
CACHE_MIN_DURATION = 0.05


# ------------------------------------------------------------------ 素材解析


def _media_storage():
    """当前生效的媒体存储后端（``data/`` 作用域）。"""
    return get_storage(SCOPE_MEDIA)


def _deliverables_storage():
    """当前生效的成片交付存储后端（``deliverables/`` 作用域）。"""
    return get_storage(SCOPE_DELIVERABLES)


def _temp_storage():
    """当前生效的临时暂存存储后端（``temp/`` 作用域）。

    合成片段、concat 清单、导出中间文件都落在这里。单独一个作用域是因为
    「临时暂存」与「媒体资产」生命周期完全不同：即使媒体层换成对象存储，
    ffmpeg 仍然需要真实本地文件，由该作用域的后端自行决定落盘位置。
    """
    return get_storage(SCOPE_TEMP)


def _asset_path(asset: Asset | None) -> Path | None:
    """把 Asset 的相对路径解析成真实文件；不存在返回 ``None``（绝不猜测）。

    统一走 :func:`app.services.asset_service.resolve_asset_file`：那里会校验
    相对路径必须落在 ``data/`` 之内，避免库里被写入 ``../`` 之类路径后
    ffmpeg 读到项目外的文件。
    """
    return asset_service.resolve_asset_file(asset)


def _asset_url(asset_id: str | None) -> str | None:
    """素材的浏览器可播地址（走通用资产端点）。

    为什么不在响应里放磁盘路径：前端只需要一个能播放的 URL，
    暴露 ``data/projects/...`` 这类相对路径既没有用处，也会随存储抽象
    （对象存储）失效。统一由接口层按 ID 提供文件。
    """
    if not asset_id:
        return None
    return f"{settings.api_prefix}/assets/{asset_id}/file"


# ------------------------------------------------------------------ BGM 校验


def resolve_bgm_asset(
    db: Session, episode: Episode, bgm_asset_id: str | None
) -> tuple[Asset | None, Path | None]:
    """校验并解析整集导出的背景音乐素材，返回 ``(Asset, 真实文件路径)``。

    ``bgm_asset_id`` 为空表示「本集不要 BGM」，返回 ``(None, None)``。
    传入但不可用时**绝不静默降级为无 BGM**——那是用户明确选择的内容，
    悄悄丢掉会让成片与预期不符，因此逐项给出可操作的中文错误：

    ======================  ======  ====================================
    情形                    HTTP    提示
    ======================  ======  ====================================
    素材 ID 不存在           404    换一个或重新上传
    素材属于别的项目         404    只能引用本项目素材
    素材不是音频             400    说明要求 MP3/WAV/...
    文件已丢失               409    重新上传
    ======================  ======  ====================================
    """
    if not bgm_asset_id:
        return None, None

    asset = db.get(Asset, bgm_asset_id)
    if asset is None:
        raise HTTPException(
            status_code=404,
            detail="指定的背景音乐素材不存在，请重新选择或先上传音频素材",
        )
    if asset.project_id != episode.project_id:
        raise HTTPException(
            status_code=404,
            detail="指定的背景音乐素材不属于本项目，只能使用本项目上传的音频",
        )
    if not asset_service.is_audio_asset(asset):
        raise HTTPException(
            status_code=400,
            detail=(
                "指定的素材不是音频文件，无法作为背景音乐；"
                "请上传 MP3 / WAV / OGG / FLAC / AAC / M4A 音频后再选择"
            ),
        )
    path = _asset_path(asset)
    if path is None:
        raise HTTPException(
            status_code=409,
            detail="指定的背景音乐文件已丢失，请重新上传音频素材后再导出",
        )
    return asset, path


def _selected_image(db: Session, shot_id: str) -> ShotImage | None:
    """该分镜**人工选定**的定稿图片（``is_selected``），没有则为 ``None``。"""
    return (
        db.query(ShotImage)
        .filter(ShotImage.shot_id == shot_id, ShotImage.is_selected.is_(True))
        .first()
    )


def _latest_video(db: Session, shot_id: str) -> tuple[ShotVideo | None, Path | None]:
    """该分镜**最新且文件仍在**的分镜视频。

    ``ShotVideo`` 没有「选定」字段，规范是「只增不改保留版本历史」，
    因此这里只读最新一条，绝不修改或删除历史视频；文件缺失时回溯更早版本。
    """
    videos = (
        db.query(ShotVideo)
        .filter(ShotVideo.shot_id == shot_id)
        .order_by(ShotVideo.created_at.desc(), ShotVideo.id.desc())
        .all()
    )
    for video in videos:
        path = _asset_path(db.get(Asset, video.asset_id))
        if path is not None:
            return video, path
    return None, None


def _selected_voice(db: Session, shot_id: str) -> tuple[ShotVoice | None, Path | None, bool]:
    """该分镜的配音：优先人工选定版本，否则退到最新版本并标记 ``fell_back``。

    返回 ``(voice, 文件路径, 是否回退)``。回退时调用方必须写进 ``notes``，
    让用户知道「这一镜用的不是选定的那一版」，而不是静默替换。
    """
    voice = (
        db.query(ShotVoice)
        .filter(ShotVoice.shot_id == shot_id, ShotVoice.is_selected.is_(True))
        .first()
    )
    fell_back = False
    if voice is None:
        voice = (
            db.query(ShotVoice)
            .filter(ShotVoice.shot_id == shot_id)
            .order_by(ShotVoice.created_at.desc(), ShotVoice.id.desc())
            .first()
        )
        fell_back = voice is not None
    if voice is None:
        return None, None, False
    path = _asset_path(db.get(Asset, voice.asset_id))
    if path is None:
        return voice, None, fell_back
    return voice, path, fell_back


def _speaker_line(dialogue: str | None) -> str:
    """字幕文本：保留「说话人：台词」的完整信息，不做任何截断。"""
    text = (dialogue or "").strip()
    if not text:
        return ""
    try:
        from app.services.voice_generation_service import split_speaker

        speaker, line = split_speaker(text)
    except Exception:  # pragma: no cover - 台词解析失败时退回原文
        return text
    if speaker and line:
        return f"{speaker}：{line}"
    return text


def _shot_audio_lines(shot: Shot) -> list[dict]:
    """读取镜头结构化音频行（纯读、容错）；无 lines 的旧镜头返回空列表。"""
    from app.services.voice_generation_service import shot_audio_lines

    lines: list[dict] = []
    for raw in shot_audio_lines(shot):
        text = str(raw.get("text") or "").strip()
        if not text:
            continue
        line_type = str(raw.get("type") or "dialogue").strip().lower()
        if line_type not in ("dialogue", "narration"):
            line_type = "dialogue"
        character = raw.get("character")
        character = str(character).strip() if isinstance(character, str) else None
        character = character or None
        lines.append(
            {
                "type": line_type,
                "character": character,
                "text": text,
            }
        )
    return lines


def _has_spoken_text(
    dialogue: str | None, audio_lines: list[dict] | None = None
) -> bool:
    """判断镜头是否有需要配音的内容（兼容旧 dialogue 与新 audio_lines）。"""
    if (dialogue or "").strip():
        return True
    for line in audio_lines or ():
        if isinstance(line, dict) and str(line.get("text") or "").strip():
            return True
    return False


def _format_audio_line_subtitle(line: dict) -> str:
    """把单条结构化音频行格式化为字幕文本（含旁白与内心独白前缀）。

    约定（T17）：
        * 纯旁白（``type="narration"`` 且无 ``character``）→ ``旁白：{text}``；
        * 内心独白（``type="narration"`` 且带 ``character``）→ ``{character}（内心）：{text}``；
        * 对白（``type="dialogue"``）→ ``{character}：{text}``（无 character 时回退 ``_speaker_line``）。
    """
    text = str(line.get("text") or "").strip()
    if not text:
        return ""
    line_type = str(line.get("type") or "dialogue").strip().lower()
    character = line.get("character")
    character = str(character).strip() if isinstance(character, str) else ""
    if line_type == "narration":
        if character:
            return f"{character}（内心）：{text}"
        return f"旁白：{text}"
    if character:
        return f"{character}：{text}"
    return _speaker_line(text)


def _format_shot_subtitle(
    dialogue: str | None, audio_lines: list[dict] | None = None
) -> str:
    """生成单镜字幕文本：有结构化 ``audio_lines`` 时逐行格式化，旧剧集保持原口径。"""
    if audio_lines:
        formatted = [
            item
            for line in audio_lines
            if isinstance(line, dict) and (item := _format_audio_line_subtitle(line))
        ]
        if formatted:
            return "\n".join(formatted)
    return _speaker_line(dialogue)


def _sfx_manifest_summary(resolution: dict) -> dict:
    """把 ``sfx_service.resolve_shot_sfx`` 的结果整理成逐镜 manifest 结构。"""
    return {
        "tags": list(resolution.get("tags") or []),
        "items": [dict(item) for item in (resolution.get("items") or [])],
        "resolved_count": int(resolution.get("resolved_count") or 0),
        "missing_count": int(resolution.get("missing_count") or 0),
        "file_missing_count": int(resolution.get("file_missing_count") or 0),
        "not_audio_count": int(resolution.get("not_audio_count") or 0),
        "unresolved_count": int(resolution.get("unresolved_count") or 0),
        "ok": bool(resolution.get("ok", True)),
        "notes": list(resolution.get("notes") or []),
        "cache_key": str(resolution.get("cache_key") or ""),
    }


def _apply_runtime_sfx_missing(summary: dict, runtime_missing: list[dict]) -> dict:
    """把**渲染期**才发现丢失的音效从 ``resolved`` 降级为 ``file_missing``（纯函数）。

    为什么需要它：``build_manifest`` 的音效明细来自**创建任务时**的体检快照
    （``sfx_service.resolve_shot_sfx``）。排队期间素材被删或移动时，快照仍写着
    「命中」，而片段渲染已经跳过该条——若不在这里按运行期事实覆写，
    manifest 就会宣称成片里有音效，属于静默降级。

    只改「确实送进滤镜图前丢失」的那几条（按 ``tag`` 精确匹配 ``resolved`` 项），
    未命中/非音频等既有状态保持原样；计数与 ``ok`` 同步重算。
    """
    if not runtime_missing:
        return summary
    lost: dict[str, str] = {}
    for entry in runtime_missing:
        if isinstance(entry, dict):
            tag = str(entry.get("tag") or "")
            if tag:
                lost[tag] = str(entry.get("reason") or "音效文件在合成时已丢失")

    items: list[dict] = []
    for item in summary.get("items") or []:
        if not isinstance(item, dict):
            continue
        current = dict(item)
        tag = str(current.get("tag") or "")
        if tag in lost and current.get("status") == sfx_service.STATUS_RESOLVED:
            current["status"] = sfx_service.STATUS_FILE_MISSING
            current["file_size"] = None
            current["message"] = (
                f"标签 {tag} 对应的音效文件在合成时已丢失，本次未混入成片"
                f"（{lost[tag]}）"
            )
        items.append(current)

    counts = {status: 0 for status in sfx_service.ALL_STATUSES}
    for item in items:
        status = str(item.get("status") or "")
        if status in counts:
            counts[status] += 1
    unresolved = (
        counts[sfx_service.STATUS_MISSING]
        + counts[sfx_service.STATUS_FILE_MISSING]
        + counts[sfx_service.STATUS_NOT_AUDIO]
    )
    extra_notes = [
        str(item["message"])
        for item in items
        if item.get("status") == sfx_service.STATUS_FILE_MISSING
        and str(item.get("tag") or "") in lost
        and item.get("message")
    ]
    merged = {**summary}
    merged.update(
        {
            "items": items,
            "resolved_count": counts[sfx_service.STATUS_RESOLVED],
            "missing_count": counts[sfx_service.STATUS_MISSING],
            "file_missing_count": counts[sfx_service.STATUS_FILE_MISSING],
            "not_audio_count": counts[sfx_service.STATUS_NOT_AUDIO],
            "unresolved_count": unresolved,
            "ok": unresolved == 0,
            "notes": [*(summary.get("notes") or []), *extra_notes],
        }
    )
    return merged


def _resolve_runtime_sfx_paths(spec: dict) -> tuple[list[Path], list[dict]]:
    """把镜头快照中 ``resolved`` 的音效项解析成真实本地路径（缺失不抛错）。

    返回 ``(可用音效文件列表, 运行期发现缺失的条目)``。同一份文件被多个标签命中时
    按规范路径去重，避免同一音效重复叠加导致音量翻倍。
    """
    sfx = spec.get("sfx") or {}
    items = sfx.get("items") or []
    media = _media_storage()
    resolved_paths: list[Path] = []
    seen_paths: set[str] = set()
    runtime_missing: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("status") != sfx_service.STATUS_RESOLVED:
            continue
        rel = item.get("file_path")
        tag = str(item.get("tag") or "")
        if not rel:
            runtime_missing.append({"tag": tag, "reason": "音效路径为空"})
            continue
        try:
            path = media.path(str(rel))
        except TraversalPathError:
            runtime_missing.append({"tag": tag, "reason": "音效路径无效"})
            continue
        if not media.exists(path):
            runtime_missing.append({"tag": tag, "reason": "音效文件在合成时已丢失"})
            continue
        key = str(media.resolve(path))
        if key in seen_paths:
            continue
        seen_paths.add(key)
        resolved_paths.append(media.resolve(path))
    return resolved_paths, runtime_missing


def _sfx_cache_entries(spec: dict) -> list[dict]:
    """提取参与缓存键的音效信息（不含 shot_id，含真实文件内容 SHA256）。"""
    sfx = spec.get("sfx") or {}
    items = sfx.get("items") or []
    media = _media_storage()
    entries: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rel = item.get("file_path")
        sha256: str | None = None
        if item.get("status") == sfx_service.STATUS_RESOLVED and rel:
            try:
                resolved = media.path(str(rel))
                sha256 = _file_fingerprint(resolved)
            except TraversalPathError:
                sha256 = None
        entries.append(
            {
                "tag": str(item.get("tag") or ""),
                "status": str(item.get("status") or ""),
                "asset_id": item.get("asset_id"),
                "file_size": item.get("file_size"),
                "sha256": sha256,
            }
        )
    return entries


def _shot_audio_plan(
    *, has_voice: bool, has_bgm: bool, sfx_count: int = 0,
    duck_bgm: bool = True, duck_available: bool = True,
) -> dict:
    """片段多轨规划 → manifest 字段（纯函数，委托 provider 统一判定）。

    manifest 里刻意**不含** ``duck_available``：本机滤镜能力属于运行时环境，
    不应该写进「这一集的内容清单」；它只影响同一份清单在缓存键里的闪避模式。
    """
    plan = ff.segment_audio_plan(
        has_voice=has_voice, has_bgm=has_bgm,
        duck_bgm=duck_bgm, duck_available=duck_available,
        sfx_count=sfx_count,
    )
    return {
        "bgm_duck": plan["bgm_duck"],
        "sfx_count": plan["sfx_count"],
    }


def _config_bgm_volume(config: dict) -> float:
    raw = config.get("bgm_volume")
    return float(settings.ffmpeg_bgm_volume if raw is None else raw)


def _config_sfx_volume(config: dict) -> float:
    raw = config.get("sfx_volume")
    value = ff.DEFAULT_SFX_VOLUME if raw is None else float(raw)
    return max(0.0, min(1.0, value))


def _config_duck_bgm(config: dict) -> bool:
    raw = config.get("duck_bgm")
    return True if raw is None else bool(raw)


def _lines_for_cache(lines: list[dict] | None) -> list[list[str]]:
    """把结构化音频行压成稳定、可哈希的缓存指纹片段（纯函数）。

    只保留「会影响配音内容」的字段（类型/角色/文本），并沿用 manifest 的字幕
    格式化口径：旁白/内心独白前缀会改变烧录字幕与 SRT，因此必须进缓存键。
    """
    entries: list[list[str]] = []
    for line in lines or ():
        if not isinstance(line, dict):
            continue
        text = _format_audio_line_subtitle(line)
        if not text:
            continue
        entries.append(
            [
                str(line.get("type") or "dialogue"),
                str(line.get("character") or ""),
                text,
            ]
        )
    return entries


def sfx_export_summary(manifest: dict) -> dict:
    """整集音效汇总（供 preflight / 任务回执给前端做导出前提示）。

    ``resolved_count`` / ``missing_count`` 统计的是**音效条目**而非镜头数：
    一个镜头可能登记多个标签，只命中一半时用户需要看到「缺几个」而不是「缺一镜」。
    该函数只读 ``build_manifest`` 的产出，不再查库。
    """
    shots_with_tags = 0
    resolved = missing = 0
    file_missing = not_audio = 0
    for item in manifest.get("shots") or ():
        sfx = item.get("sfx") or {}
        if not sfx.get("tags"):
            continue
        shots_with_tags += 1
        resolved += int(sfx.get("resolved_count") or 0)
        missing += int(sfx.get("missing_count") or 0)
        file_missing += int(sfx.get("file_missing_count") or 0)
        not_audio += int(sfx.get("not_audio_count") or 0)
    unresolved = missing + file_missing + not_audio
    return {
        "ok": unresolved == 0,
        "shot_count": shots_with_tags,
        "resolved_count": resolved,
        "missing_count": missing,
        "file_missing_count": file_missing,
        "not_audio_count": not_audio,
        "unresolved_count": unresolved,
        "volume": ff.DEFAULT_SFX_VOLUME,
        "detail": (
            None
            if unresolved == 0
            else (
                f"有 {unresolved} 个镜头音效未命中或文件不可用，"
                "这些音效不会混入成片（导出仍可继续，交付说明会逐镜标注）"
                if shots_with_tags
                else None
            )
        ),
    }


# ------------------------------------------------------------------ 计划构建


def build_manifest(db: Session, episode: Episode, *, prefer_video: bool = True) -> dict:
    """按 ``shot_index`` 顺序构建整集合成清单（纯读，不写库）。

    返回结构::

        {
          "shots": [ {shot_id, shot_index, source_kind, asset_id, rel_path,
                      segment_duration, planned_duration, voice_..., dialogue} ],
          "notes": ["镜头 2 无定稿视频，使用定稿图片定格 3.0 秒", ...],
          "missing": [ {shot_id, shot_index, reason} ],
          "total_duration": 12.5,
          "video_count": 3, "image_count": 2, "voice_count": 4,
        }

    ``missing`` 非空表示这集**还不能导出**——调用方据此给出可操作中文错误。
    """
    shots = (
        db.query(Shot)
        .filter(Shot.episode_id == episode.id)
        .order_by(Shot.shot_index, Shot.id)
        .all()
    )
    plan: list[dict] = []
    notes: list[str] = []
    missing: list[dict] = []
    #: 缺配音的镜头（镜头号 + 原因 + 下一步）。与 ``missing`` 语义严格区分：
    #: ``missing`` 表示「没有画面素材，无法合成」，必须阻断；缺配音只影响人声，
    #: 由作者决定是否接受无声，因此只提醒、不阻断，且必须显式写进成片 notes。
    missing_voice: list[dict] = []
    video_count = image_count = voice_count = 0
    #: 时间轴游标：逐镜累加「实际片段时长」，是 start_time/end_time 的唯一来源。
    cursor = 0.0

    for shot in shots:
        planned = max(MIN_SEGMENT_SECONDS, float(shot.duration or 0))
        # 定稿图与分镜视频**始终各自解析一次**：``prefer_video`` 只决定「用哪一个
        # 作为成片渲染主源」，绝不决定「查不查」。
        # 旧写法只在没有视频时才查定稿图，导致真实场景里「既有定稿图又有分镜视频」
        # 的镜头在时间轴里丢掉 image_url，下游据此误判 has_image=False，把本来
        # 完全可用的「重做分镜视频」锁死成假阻塞（并给出「请先选图」的错误提示）。
        video, video_path = _latest_video(db, shot.id)
        image = _selected_image(db, shot.id)
        image_path = _asset_path(db.get(Asset, image.asset_id)) if image else None
        video_in_plan = bool(prefer_video and video_path is not None)

        if video_in_plan:
            source_kind, asset_id, rel_path, video_id = (
                "video", video.asset_id, video_path, video.id,
            )
            video_count += 1
        elif image_path is not None:
            source_kind, asset_id, rel_path, video_id = (
                "image", image.asset_id, image_path, None,
            )
            image_count += 1
            if video_path is not None:
                # 视频其实存在，只是本次选了「仅用定稿图」：如实说明原因，
                # 不能写成「还没有分镜视频」（那会让作者以为视频丢了）。
                notes.append(
                    f"镜头 {shot.shot_index} 本次按「仅用定稿图」导出，使用定稿图片定格 "
                    f"{planned:.1f} 秒（该镜已有分镜视频，切回视频优先即可用上动态）"
                )
            else:
                notes.append(
                    f"镜头 {shot.shot_index} 还没有分镜视频，使用定稿图片定格 "
                    f"{planned:.1f} 秒（生成视频后重新导出即可用上动态）"
                )
        else:
            missing.append(
                {
                    "shot_id": shot.id,
                    "shot_index": shot.shot_index,
                    "reason": (
                        "既没有分镜视频，也没有选定的定稿图片"
                        if video_path is None
                        else "本次选择了「仅用定稿图」，但该镜还没有选定定稿图片"
                             "（该镜已有分镜视频，切回视频优先即可导出）"
                    ),
                }
            )
            continue

        voice, voice_path, fell_back = _selected_voice(db, shot.id)
        voice_duration = float(voice.duration) if (voice and voice.duration) else None
        segment = planned
        if voice_path is not None:
            voice_count += 1
            if voice_duration and voice_duration + VOICE_TAIL_PADDING > planned:
                # 台词比剧本给的时间长：拉长镜头而不是截断人声（不丢作者原文）。
                segment = round(voice_duration + VOICE_TAIL_PADDING, 3)
                notes.append(
                    f"镜头 {shot.shot_index} 配音时长 {voice_duration:.1f} 秒超过剧本 "
                    f"{planned:.1f} 秒，镜头已拉长到 {segment:.1f} 秒以避免截断台词"
                )
            if fell_back:
                notes.append(
                    f"镜头 {shot.shot_index} 未选定配音版本，已使用最新版本 "
                    f"v{voice.version}"
                )
        elif (shot.dialogue or "").strip():
            # 有台词却没有可用配音：这是**必须显式告知**的静音降级，
            # 绝不能让作者拿到一份「某镜突然没人声」的成片而不知情。
            reason = (
                f"镜头 {shot.shot_index} 有台词但还没有可用配音"
                if voice is None
                else f"镜头 {shot.shot_index} 的配音音频文件已丢失"
            )
            hint = (
                f"镜头 {shot.shot_index} 请先在配音工作台补配"
                "（或调用一键补配接口），否则成片该镜头只有画面、没有人声"
            )
            missing_voice.append(
                {
                    "shot_id": shot.id,
                    "shot_index": shot.shot_index,
                    "dialogue": shot.dialogue,
                    "reason": reason,
                    "hint": hint,
                    "voice_id": voice.id if voice else None,
                    "voice_version": voice.version if voice else None,
                    "file_lost": voice is not None,
                }
            )
            notes.append(
                f"镜头 {shot.shot_index} 有台词但没有可用配音，该镜头为静音；"
                "请先在配音工作台补配后再导出（本次成片该镜头无人声）"
            )
        else:
            # 无台词镜头本来就不需要配音，如实说明「无需配音」而不是报成缺音。
            notes.append(f"镜头 {shot.shot_index} 没有台词，无需配音，该镜头为静音")

        # 显式降级的**机器可读**清单：与 notes 里的中文说明一一对应，
        # 但它是枚举值，前端可以直接按类型渲染标签与补救入口（不需要匹配中文）。
        degradations: list[str] = []
        if source_kind == "image":
            degradations.append(DEGRADATION_STILL_IMAGE)
        if voice_path is not None:
            if fell_back:
                degradations.append(DEGRADATION_VOICE_FALLBACK)
            if voice_duration and voice_duration + VOICE_TAIL_PADDING > planned:
                degradations.append(DEGRADATION_VOICE_EXTENDED)
        elif (shot.dialogue or "").strip():
            degradations.append(DEGRADATION_SILENT_MISSING)
        else:
            degradations.append(DEGRADATION_SILENT_SCRIPT)

        # ---- 多轨音源（T17）：结构化音频行 + 镜头音效解析结果 ----
        # ``audio_lines`` 是配音与字幕的唯一真值来源（旧剧集为空列表，
        # 其字幕仍按 ``dialogue`` 走 ``_speaker_line``，产物结构零回归）。
        audio_lines = _shot_audio_lines(shot)
        sfx_resolution = (
            sfx_service.resolve_shot_sfx(db, shot)
            if sfx_service.load_shot_sfx_tags(shot)
            else {
                "tags": [],
                "items": [],
                "resolved_count": 0,
                "missing_count": 0,
                "file_missing_count": 0,
                "not_audio_count": 0,
                "unresolved_count": 0,
                "ok": True,
                "notes": [],
                "cache_key": "",
            }
        )
        sfx_summary = _sfx_manifest_summary(sfx_resolution)
        if sfx_summary["unresolved_count"] > 0:
            # 音效缺失**不阻断导出**（画面与配音仍然成立），但必须显式可见：
            # 机读标签进 ``degradations``，中文原因进 notes。
            degradations.append(DEGRADATION_SFX_MISSING)
            notes.append(
                f"镜头 {shot.shot_index} 有 {sfx_summary['unresolved_count']} 个音效"
                "未命中或文件不可用，该镜音效未完整混入成片；"
                f"请到音效库补齐或移除对应标签后重新导出（{DEGRADATION_SFX_MISSING}）"
            )

        segment_seconds = round(max(MIN_SEGMENT_SECONDS, segment), 3)
        plan.append(
            {
                "shot_id": shot.id,
                "shot_index": shot.shot_index,
                "scene": shot.scene,
                "action": shot.action,
                "dialogue": shot.dialogue,
                "subtitle": _format_shot_subtitle(shot.dialogue, audio_lines),
                # 结构化音频行（含旁白/内心独白）与音效解析明细：manifest 逐镜
                # 记录「这一版的这一镜到底念了什么、叠了哪些音效、哪些没命中」。
                "audio_lines": audio_lines,
                "sfx": sfx_summary,
                # 多轨事实：本次这一镜实际叠了哪些轨、BGM 闪避是否真的生效。
                # ``bgm_duck`` 由 provider 的纯函数判定，filter 走哪条路就记哪条，
                # 回退档会在这里如实写 ``fallback_volume``（显式降级）。
                **_shot_audio_plan(
                    has_voice=voice_path is not None and _has_spoken_text(
                        shot.dialogue, audio_lines
                    ),
                    has_bgm=False,
                    sfx_count=sfx_summary["resolved_count"],
                ),
                "source_kind": source_kind,
                "asset_id": asset_id,
                "rel_path": asset_service.media_relative(rel_path),
                "shot_video_id": video_id,
                "planned_duration": round(planned, 3),
                "segment_duration": segment_seconds,
                "voice_id": voice.id if voice else None,
                "voice_version": voice.version if voice else None,
                "voice_duration": voice_duration,
                "voice_rel_path": (
                    asset_service.media_relative(voice_path) if voice_path else None
                ),
                # ---- 时间轴：累计起止点（与 _subtitles 用同一套口径，
                # 由 segment_duration 逐镜累加而来，因此时间轴与字幕绝对一致）
                "start_time": round(cursor, 3),
                "end_time": round(cursor + segment_seconds, 3),
                # ---- 预览资产：前端可直接 <img>/<video>/<audio> 播放，
                # 全部走通用资产端点（不暴露真实磁盘路径，也不含任何凭据）
                "image_asset_id": image.asset_id if image_path is not None else None,
                "image_url": (
                    _asset_url(image.asset_id)
                    if image_path is not None and image is not None else None
                ),
                "video_asset_id": video.asset_id if video_path is not None else None,
                "video_url": (
                    _asset_url(video.asset_id)
                    if video_path is not None and video is not None else None
                ),
                # ---- 素材**是否存在**（与「本次用哪个渲染」解耦）
                # 时间轴据此判断「重做分镜视频」的前置条件：既有定稿图又有视频的
                # 镜头必须两项都为 True，否则会把本来可用的动作误锁成不可点。
                "has_image": image_path is not None,
                "has_video": video_path is not None,
                "voice_asset_id": voice.asset_id if voice else None,
                "voice_url": (
                    _asset_url(voice.asset_id)
                    if voice_path is not None and voice is not None else None
                ),
                "degradations": degradations,
                "degradation_labels": [
                    DEGRADATION_LABELS[item] for item in degradations
                ],
            }
        )
        cursor += segment_seconds

    if missing_voice:
        notes.append(
            "本集还有 "
            f"{len(missing_voice)} 个镜头缺配音（镜头 "
            + "、".join(str(item["shot_index"]) for item in missing_voice)
            + "），成片对应片段将没有声音；可用一键补配接口补齐后重新导出"
        )
    degradation_counts: dict[str, int] = {}
    for item in plan:
        for tag in item["degradations"]:
            degradation_counts[tag] = degradation_counts.get(tag, 0) + 1
    return {
        "shots": plan,
        "notes": notes,
        "missing": missing,
        "missing_voice": missing_voice,
        "total_duration": round(sum(item["segment_duration"] for item in plan), 3),
        "video_count": video_count,
        "image_count": image_count,
        "voice_count": voice_count,
        # 整集层面的降级汇总：前端顶部横幅直接读它，不需要自己遍历镜头。
        "degradations": degradation_counts,
        "degradation_labels": {
            tag: DEGRADATION_LABELS[tag]
            for tag in degradation_counts
            if tag in DEGRADATION_LABELS
        },
    }


def _bgm_preflight(db: Session, episode: Episode, bgm_asset_id: str | None) -> dict:
    """体检阶段只描述 BGM 状态，不抛异常（体检接口本身不该 4xx 打断页面）。"""
    if not bgm_asset_id:
        return {
            "asset_id": None,
            "ok": True,
            "detail": None,
            "mime_type": None,
            "file_size": None,
        }
    try:
        asset, path = resolve_bgm_asset(db, episode, bgm_asset_id)
    except HTTPException as exc:
        return {
            "asset_id": bgm_asset_id,
            "ok": False,
            "detail": str(exc.detail),
            "mime_type": None,
            "file_size": None,
        }
    if asset is None or path is None:  # 理论上不可达：有 id 就一定解析出两者
        return {
            "asset_id": bgm_asset_id,
            "ok": False,
            "detail": "背景音乐素材解析失败，请重新选择或重新上传音频",
            "mime_type": None,
            "file_size": None,
        }
    return {
        "asset_id": asset.id,
        "ok": True,
        "detail": None,
        "mime_type": asset.mime_type,
        "file_size": _media_storage().size(path),
    }


def _missing_voice_report(db: Session, episode: Episode, manifest_missing: list[dict]) -> dict:
    """把「清单里的缺音镜头」与配音服务的权威判定合并成一份可操作报告。

    为什么两处都要看：
        * ``build_manifest`` 只看本模块实际能不能读到配音文件（渲染真相）；
        * ``voice_generation_service.missing_voice_shots`` 还能识别
          「有版本但没定稿」「定稿读不出时长」这类只有配音域才知道的情况。

    合并在本模块完成，避免导出服务直接依赖配音服务的内部实现细节：
    缺音条目统一成 ``{shot_id, shot_index, reason, hint, status, action}``。
    """
    from app.services import voice_generation_service as voice_service

    report = voice_service.missing_voice_shots(db, episode.id)
    by_id = {item["shot_id"]: item for item in report["shots"]}
    shots: list[dict] = []
    seen: set[str] = set()
    for item in manifest_missing:
        detail = by_id.get(item["shot_id"])
        shots.append(
            {
                "shot_id": item["shot_id"],
                "shot_index": item["shot_index"],
                "dialogue": item.get("dialogue"),
                "status": (
                    detail["status"] if detail
                    else voice_service.MISSING_VOICE_FILE_LOST
                ),
                "reason": item["reason"],
                "hint": item["hint"],
                "action": (
                    detail["action"] if detail
                    else voice_service.FILL_ACTION_REGENERATE
                ),
                "recommended_voice": detail["recommended_voice"] if detail else None,
                "voice_id": item.get("voice_id"),
                "voice_version": item.get("voice_version"),
                # 逐行的补配入口与配音工作台入口：前端不需要自己拼路由
                "fill_url": f"{settings.api_prefix}/episodes/{episode.id}/voices/fill-missing",
                "voice_panel_url": f"{settings.api_prefix}/shots/{item['shot_id']}/voices",
            }
        )
        seen.add(item["shot_id"])
    for detail in report["shots"]:
        if detail["shot_id"] in seen:
            continue
        if detail["status"] == voice_service.MISSING_VOICE_UNMEASURED:
            # 有人声、只是量不出长度：不放进「无声清单」，由 unmeasured 计数提醒
            continue
        shots.append(
            {
                "shot_id": detail["shot_id"],
                "shot_index": detail["shot_index"],
                "dialogue": detail.get("dialogue"),
                "status": detail["status"],
                "reason": detail["reason"],
                "hint": detail["hint"],
                "action": detail["action"],
                "recommended_voice": detail.get("recommended_voice"),
                "voice_id": detail.get("voice_id"),
                "voice_version": detail.get("voice_version"),
                "fill_url": detail.get("fill_url"),
                "voice_panel_url": detail.get("voice_panel_url"),
            }
        )
    count = sum(
        1 for item in shots
        if item["status"] != voice_service.MISSING_VOICE_UNMEASURED
    )
    notice = None
    if count:
        notice = (
            f"本集还有 {count} 个镜头缺配音（镜头 "
            + "、".join(str(item["shot_index"]) for item in shots)
            + "）。现在导出会得到无声片段：可先点「一键补配」，或确认接受无声后继续导出。"
        )
    elif report["unmeasured_count"]:
        notice = report["notice"]
    return {
        "count": count,
        "unmeasured_count": report["unmeasured_count"],
        "shots": shots,
        "notice": notice,
        "fill": {
            "available": count > 0,
            "url": f"{settings.api_prefix}/episodes/{episode.id}/voices/fill-missing",
            "check_url": f"{settings.api_prefix}/episodes/{episode.id}/voices/missing",
            "label": "一键补配缺配音镜头",
        },
    }


def preflight(
    db: Session,
    episode_id: str,
    *,
    prefer_video: bool = True,
    bgm_asset_id: str | None = None,
) -> dict:
    """导出前体检：告诉前端「能不能导出、缺什么、预计多长」，不创建任务。

    ``bgm_asset_id`` 有值时顺带校验该素材（不存在 / 非音频 / 文件丢失），
    结果放进 ``bgm`` 字段，让前端在点「开始合成」之前就给出可操作提示。
    """
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")
    manifest = build_manifest(db, episode, prefer_video=prefer_video)
    available = _ffmpeg_status()
    bgm = _bgm_preflight(db, episode, bgm_asset_id)
    voice_report = _missing_voice_report(db, episode, manifest["missing_voice"])
    # 音效汇总：与 bgm 并列，让前端在「开始合成」之前就能提示「有几个音效不会混入」。
    sfx = sfx_export_summary(manifest)
    return {
        "bgm": bgm,
        "sfx": sfx,
        "episode_id": episode.id,
        "episode_title": episode.title,
        "ready": not manifest["missing"] and available["available"],
        "total_duration": manifest["total_duration"],
        "shot_count": len(manifest["shots"]),
        "video_count": manifest["video_count"],
        "image_count": manifest["image_count"],
        "voice_count": manifest["voice_count"],
        "missing": manifest["missing"],
        # 缺配音镜头清单：镜头号 + 原因 + 下一步 + 一键补配入口。
        # ``ready`` 不因缺配音变 false —— 无声是作者的合法选择，
        # 但前端必须能拿到清单做显式提醒（不静默产出无声片段）。
        "missing_voice": voice_report["shots"],
        "missing_voice_count": voice_report["count"],
        "missing_voice_unmeasured_count": voice_report["unmeasured_count"],
        "voice_notice": voice_report["notice"],
        "missing_voice_fill": voice_report["fill"],
        "notes": manifest["notes"],
        "ffmpeg": available,
        "settings": {
            "width": settings.ffmpeg_width,
            "height": settings.ffmpeg_height,
            "fps": settings.ffmpeg_fps,
            "subtitle_font_found": bool(ff.resolve_subtitle_font()),
        },
    }


def mix_preview(db: Session, shot_id: str) -> dict:
    """单镜头「视频 + 配音」合音预览：返回临时 MP4 路径与实测信息。

    为什么放在 ``services``：
        素材解析（`ShotVideo` / `ShotVoice` / `Asset`）、路径安全、时长决策都是
        业务规则；真正的 ffmpeg 调用在 ``ffmpeg_provider.mix_voice_into_video``。
        本函数**只读**数据库，不创建任务、不写版本、不占用显存（无模型推理）。

    时长的取舍（不截断台词）：
        * 配音不长于视频 → 画面原样复用（``-c:v copy``），人声补静音到画面末尾；
        * 配音长于视频 → 画面克隆末帧拉长到「配音时长 + 尾停顿」，
          与整集导出 ``VOICE_TAIL_PADDING`` 同一口径，作者听到的就是成片节奏。

    临时文件落在 ``data/temp/`` 下的私有目录，由调用方（接口层）在返回响应后
    负责删除（:func:`release_preview`），失败分支在这里就地清理，不留垃圾。
    """
    shot = db.get(Shot, shot_id)
    if not shot:
        raise HTTPException(status_code=404, detail="分镜不存在")
    video, video_path = _latest_video(db, shot.id)
    if video is None or video_path is None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"镜头 {shot.shot_index} 还没有可用的分镜视频，"
                "请先生成视频再试听合音效果"
            ),
        )
    voice, voice_path, fell_back = _selected_voice(db, shot.id)
    if (shot.dialogue or "").strip():
        if voice is None or voice_path is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"镜头 {shot.shot_index} 有台词但还没有可用配音，"
                    "无法生成合音预览；请先到配音工作台补配（或调用一键补配接口）"
                ),
            )
    elif voice is None or voice_path is None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"镜头 {shot.shot_index} 没有台词也没有配音，"
                "合音预览需要一条可混音的音频"
            ),
        )

    try:
        ff.ensure_available()
    except ff.FFmpegError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    voice_duration = float(voice.duration) if voice.duration else ff.probe_duration(voice_path)
    if voice_duration is None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"镜头 {shot.shot_index} 的配音读不出时长（文件可能损坏），"
                "请重新生成配音后再试听合音"
            ),
        )
    video_duration = ff.probe_duration(video_path)
    pad_to = (
        round(voice_duration + VOICE_TAIL_PADDING, 3)
        if video_duration is None or voice_duration > video_duration
        else None
    )

    workdir = ff.make_workdir(temp_dir(), prefix=f"mix_{shot.id[-8:]}_")
    output = workdir / f"shot_{shot.shot_index}_mix.mp4"
    try:
        info = ff.mix_voice_into_video(
            video_path, voice_path, output,
            pad_to=pad_to,
            audio_bitrate=settings.ffmpeg_audio_bitrate,
            timeout=settings.ffmpeg_shot_timeout_seconds,
        )
    except ff.FFmpegCancelled as exc:  # pragma: no cover - 预览链路不支持取消
        ff.cleanup_workdir(workdir)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ff.FFmpegError as exc:
        ff.cleanup_workdir(workdir)
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    notes: list[str] = []
    if pad_to:
        if video_duration is None:
            notes.append(
                f"镜头 {shot.shot_index} 的视频时长探测失败，预览按配音时长 "
                f"{info.duration:.1f} 秒生成，请人工确认画面是否正常"
            )
        else:
            notes.append(
                f"镜头 {shot.shot_index} 配音 {voice_duration:.1f} 秒长于视频 "
                f"{video_duration:.1f} 秒，预览已克隆末帧把画面拉长到 "
                f"{info.duration:.1f} 秒，避免截断台词"
            )
    if fell_back:
        notes.append(
            f"镜头 {shot.shot_index} 尚未选定配音版本，本次预览使用最新版本 "
            f"v{voice.version}"
        )
    return {
        "shot_id": shot.id,
        "shot_index": shot.shot_index,
        "path": output,
        "workdir": workdir,
        "duration": info.duration,
        "has_video": info.has_video,
        "has_audio": info.has_audio,
        "voice_id": voice.id,
        "voice_version": voice.version,
        "voice_duration": voice_duration,
        "video_id": video.id,
        "video_duration": video_duration,
        "padded": bool(pad_to),
        "notes": notes,
        "mime_type": "video/mp4",
    }


def mix_preview_readiness(db: Session, shot_id: str) -> dict:
    """合音预览的前置条件体检（纯读、不生成文件、不写库）。

    前端据此决定「试听合音」按钮是否可点，并显示不能点的真实原因——
    绝不渲染一个点了没反应的死按钮。这里只回答客观事实：
    有没有视频、有没有可用配音、ffmpeg 是否可用。
    """
    shot = db.get(Shot, shot_id)
    if not shot:
        raise HTTPException(status_code=404, detail="分镜不存在")
    video, video_path = _latest_video(db, shot.id)
    voice, voice_path, fell_back = _selected_voice(db, shot.id)
    has_dialogue = bool((shot.dialogue or "").strip())
    reasons: list[str] = []
    if video is None or video_path is None:
        reasons.append(
            f"镜头 {shot.shot_index} 还没有可用的分镜视频，请先生成视频"
        )
    if voice is None or voice_path is None:
        if has_dialogue:
            reasons.append(
                f"镜头 {shot.shot_index} 有台词但还没有可用配音，"
                "请先补配（或调用一键补配接口）"
            )
        else:
            reasons.append(
                f"镜头 {shot.shot_index} 没有台词也没有配音，"
                "没有可混音的音频"
            )
    status = _ffmpeg_status()
    if not status["available"]:
        reasons.append(f"FFmpeg 不可用：{status['detail']}")
    url = f"{settings.api_prefix}/shots/{shot.id}/mix-preview"
    return {
        "shot_id": shot.id,
        "shot_index": shot.shot_index,
        "has_dialogue": has_dialogue,
        "ready": not reasons,
        "preview_url": url if not reasons else None,
        "reasons": reasons,
        "notice": reasons[0] if reasons else None,
        "video_id": video.id if video else None,
        "video_duration": ff.probe_duration(video_path) if video_path else None,
        "voice_id": voice.id if voice else None,
        "voice_version": voice.version if voice else None,
        "voice_duration": float(voice.duration) if (voice and voice.duration) else None,
        "voice_fell_back": fell_back,
        "fill_url": f"{settings.api_prefix}/episodes/{shot.episode_id}/voices/fill-missing",
        "cpu_only": True,
        "notice_about_gpu": "合音预览只做本地音视频混流，不调用任何生成模型，不占用显存",
    }


def release_preview(preview: dict) -> None:
    """删除合音预览的临时目录（接口层在响应发完之后调用，失败静默）。"""
    ff.cleanup_workdir(preview.get("workdir"))


def _ffmpeg_status() -> dict:
    """FFmpeg / ffprobe 可用性（界面据此提前提示安装，而不是等到任务失败）。"""
    try:
        info = ff.ensure_available()
        return {"available": True, "ffmpeg": info["ffmpeg"], "ffprobe": info["ffprobe"],
                "version": info["version"], "detail": None}
    except ff.FFmpegError as exc:
        return {"available": False, "ffmpeg": None, "ffprobe": None,
                "version": None, "detail": str(exc)}


# ------------------------------------------------------------------ 创建任务


def _snapshot(manifest: dict, options: dict) -> str:
    """冻结本次导出的全部参数与逐镜头素材，排队期间改动素材不会让任务漂移。"""
    return json.dumps(
        {
            **options,
            "shots": manifest["shots"],
            # 素材降级事实必须一起冻结：否则 run_job 只拿得到「运行期」临时说明，
            # EpisodeExport.notes 会丢掉「某镜没有视频、用定稿图定格」这类关键信息，
            # 用户事后无法核对成片里那一镜究竟用了什么素材。
            "manifest_notes": list(manifest.get("notes") or []),
            # 缺配音镜头清单也必须冻结：成片交付后作者仍要能查到
            # 「这一版里哪几个镜头是无声的、为什么」，而不是靠回忆。
            "missing_voice": list(manifest.get("missing_voice") or []),
        },
        ensure_ascii=False,
    )


def _job_config(job: GenerationJob) -> dict:
    """读取并校验任务冻结的快照；损坏时给出可操作的中文错误。"""
    try:
        config = json.loads(job.reference_override or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("导出任务参数快照损坏，请重新创建导出任务") from exc
    if not isinstance(config, dict) or not config.get("shots"):
        raise RuntimeError("导出任务参数快照缺少镜头清单，请重新创建导出任务")
    return config


def _active_job(db: Session, episode_id: str) -> GenerationJob | None:
    return (
        db.query(GenerationJob)
        .filter(
            GenerationJob.target_type == TARGET_TYPE,
            GenerationJob.target_id == episode_id,
            GenerationJob.status.in_(["pending", "running"]),
        )
        .first()
    )


def _frozen_profile(profile_id: str | None) -> dict | None:
    """冻结成套 Profile 快照（``profile_id`` 为 None 时不冻结，保持历史行为）。

    ``freeze_profile_snapshot`` 对未知档位名会抛中文 400 并列出可选项，
    因此这里不做任何「抓不到就用默认档」的兜底——那正是本项目红线禁止的
    静默降级（作者以为在用云端高画质档，成片却是本地轻量档）。
    """
    if profile_id is None:
        return None
    return freeze_profile_snapshot(profile_id)


def _apply_profile_delivery(config: dict, snapshot: dict | None) -> dict:
    """把成套档位里的**成片交付规格**落到本次导出参数上（纯函数）。

    为什么成片规格要跟档位走：``local_dev`` 是 720p/30fps、``cloud_hq`` 是
    1080p/30fps，作者切档后如果成片分辨率还停在 ``.env`` 的旧值，
    「切了档却看不出区别」本身就是一种静默降级。显式传入的宽高仍优先
    （调用方已经解析进 ``config``），因此这里只在**没显式传**时用档位值。
    """
    if not snapshot:
        return config
    resolved = dict(config)
    explicit_width = resolved.get("width_explicit")
    explicit_height = resolved.get("height_explicit")
    explicit_fps = resolved.get("fps_explicit")
    if not explicit_width and snapshot.get("width"):
        resolved["width"] = _even(int(snapshot["width"]))
    if not explicit_height and snapshot.get("height"):
        resolved["height"] = _even(int(snapshot["height"]))
    if not explicit_fps and snapshot.get("fps"):
        resolved["fps"] = int(snapshot["fps"])
    for key in ("width_explicit", "height_explicit", "fps_explicit"):
        resolved.pop(key, None)
    return resolved


def _even(value: int) -> int:
    """偶数化：``yuv420p`` 要求宽高为偶数，奇数会让 x264 直接失败。"""
    return value + value % 2


def snapshot_name(snapshot: dict | None) -> str | None:
    """Profile 快照里的档位名（未冻结档位时为 ``None``）。"""
    if not snapshot:
        return None
    return str(snapshot.get("profile_name") or snapshot.get("name") or "") or None


def create_job(
    db: Session,
    episode_id: str,
    *,
    width: int | None = None,
    height: int | None = None,
    fps: int | None = None,
    subtitle_mode: str = "burned",
    bgm_asset_id: str | None = None,
    bgm_volume: float | None = None,
    sfx_volume: float | None = None,
    prefer_video: bool = True,
    profile_id: str | None = None,
    fast_recompose: bool = False,
) -> dict:
    """创建整集导出任务：体检 → 冻结快照 → 入库 → 交给 worker 异步合成。

    ``profile_id``：本次导出使用的成套算力/模型档位（未知档位名在建任务前
    就抛中文 400）。冻结进快照后，排队期间切档不会让成片规格漂移。
    ``fast_recompose``：快速重合片模式——未变更镜头直接复用片段缓存
    （见 :func:`_segment_cache_key`），只重渲染真正改动过的镜头。
    ``sfx_volume``：镜头音效的独立音量（0–1，缺省
    :data:`ffmpeg_provider.DEFAULT_SFX_VOLUME`）。它只作用于音效轨，不影响配音
    与 BGM；必须冻结进快照，否则排队期间改配置会让成片音效响度莫名变化。
    """
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")

    mode = (subtitle_mode or "burned").strip().lower()
    if mode not in SUBTITLE_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"字幕方式无效，可选值：{'、'.join(SUBTITLE_MODES)}",
        )

    # 先冻结档位：未知档位名立刻中文 400，绝不写脏任务、绝不回退默认档。
    profile_snapshot = _frozen_profile(profile_id)

    existing = _active_job(db, episode_id)
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"该集已有进行中的导出任务（{existing.progress}%："
                   f"{existing.progress_message or '排队中'}），请等待完成或先停止",
        )

    status = _ffmpeg_status()
    if not status["available"]:
        raise HTTPException(status_code=503, detail=status["detail"])

    manifest = build_manifest(db, episode, prefer_video=prefer_video)
    if not manifest["shots"]:
        raise HTTPException(
            status_code=409,
            detail="该集还没有任何可分镜的素材，请先完成分镜图或分镜视频",
        )
    if manifest["missing"]:
        detail = "；".join(
            f"镜头 {item['shot_index']} {item['reason']}" for item in manifest["missing"]
        )
        raise HTTPException(
            status_code=409,
            detail=f"还有 {len(manifest['missing'])} 个镜头缺少素材，无法导出：{detail}",
        )

    # BGM 在选择阶段就做完整校验：ID 不存在 / 属于别的项目 / 不是音频 /
    # 文件已丢失，都在入队前拒绝，绝不让任务跑到一半才静默没有背景音乐。
    bgm_asset, bgm_path = resolve_bgm_asset(db, episode, bgm_asset_id)

    checked_width = int(width or settings.ffmpeg_width)
    checked_height = int(height or settings.ffmpeg_height)
    checked_fps = int(fps or settings.ffmpeg_fps)
    # 偶数分辨率是 yuv420p 的硬要求，奇数会让 x264 直接失败。
    checked_width = _even(checked_width)
    checked_height = _even(checked_height)

    options = {
        "width": checked_width,
        "height": checked_height,
        "fps": checked_fps,
        # 显式传参标记：只有「作者没指定」时才允许档位的交付规格覆盖，
        # 否则就是悄悄改掉用户明确要求的画幅。
        "width_explicit": width is not None,
        "height_explicit": height is not None,
        "fps_explicit": fps is not None,
        "crf": settings.ffmpeg_crf,
        "preset": settings.ffmpeg_preset,
        "audio_bitrate": settings.ffmpeg_audio_bitrate,
        "subtitle_mode": mode,
        "bgm_asset_id": bgm_asset.id if bgm_asset else None,
        "bgm_rel_path": asset_service.media_relative(bgm_path) if bgm_path else None,
        # 冻结 MIME / 原始文件信息：任务事后可解释「这条 BGM 当时用的是什么」。
        "bgm_mime_type": (bgm_asset.mime_type if bgm_asset else None),
        "bgm_file_size": (
            _media_storage().size(bgm_path) if bgm_path else None
        ),
        "bgm_volume": float(
            settings.ffmpeg_bgm_volume if bgm_volume is None else bgm_volume
        ),
        # 音效独立音量冻结进快照（与 bgm_volume 同一口径：显式传参优先，否则用默认档）。
        "sfx_volume": _config_sfx_volume({"sfx_volume": sfx_volume}),
        "fade_seconds": settings.ffmpeg_fade_seconds,
        "prefer_video": bool(prefer_video),
        "planned_duration": manifest["total_duration"],
        # 快速重合片开关冻结进快照：worker 只认快照，不能回读全局配置。
        "fast_recompose": bool(fast_recompose),
        "profile_id": snapshot_name(profile_snapshot),
        "profile_snapshot": profile_snapshot,
    }
    options = _apply_profile_delivery(options, profile_snapshot)
    checked_width = int(options["width"])
    checked_height = int(options["height"])
    checked_fps = int(options["fps"])

    job = GenerationJob(
        project_id=episode.project_id,
        episode_id=episode.id,
        shot_id=None,
        target_type=TARGET_TYPE,
        target_id=episode.id,
        provider=PROVIDER_NAME,
        progress_message="等待整集合成",
        prompt=f"整集导出：{episode.title}（{len(manifest['shots'])} 个镜头）",
        negative_prompt=None,
        generation_model="ffmpeg",
        workflow_name="episode_export",
        variations=1,
        seed=0,
        width=checked_width,
        height=checked_height,
        steps=0,
        upscale=1,
        reference_override=_snapshot(manifest, options),
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    from app.workers import generation_worker

    generation_worker.enqueue(job.id)
    missing_voice = manifest["missing_voice"]
    return {
        **_export_job_out(db, job),
        "notes": manifest["notes"],
        "planned_duration": manifest["total_duration"],
        "shot_count": len(manifest["shots"]),
        # 无声是合法选择，但**绝不静默**：任务回执里直接带上清单与补配入口，
        # 前端可以在进度面板顶部常驻显示「本片 N 个镜头无人声」。
        "missing_voice": missing_voice,
        "missing_voice_count": len(missing_voice),
        "voice_notice": (
            (
                f"本片有 {len(missing_voice)} 个镜头缺配音（镜头 "
                + "、".join(str(item["shot_index"]) for item in missing_voice)
                + "），成片对应片段将没有声音；可先停止本任务，补配后重新导出"
            )
            if missing_voice
            else None
        ),
        "missing_voice_fill": {
            "available": bool(missing_voice),
            "url": f"{settings.api_prefix}/episodes/{episode.id}/voices/fill-missing",
            "check_url": f"{settings.api_prefix}/episodes/{episode.id}/voices/missing",
            "label": "一键补配缺配音镜头",
        },
    }


def cancel_job(db: Session, job_id: str) -> dict:
    """停止导出：排队直接取消；运行中由 ffmpeg 的取消回调尽快终止子进程。"""
    job = db.get(GenerationJob, job_id)
    if not job or job.target_type != TARGET_TYPE:
        raise HTTPException(status_code=404, detail="导出任务不存在")
    if job.status not in ("pending", "running"):
        raise HTTPException(status_code=400, detail="该导出任务已结束，无法取消")
    job.status = "cancelled"
    job.progress_message = "已停止整集合成"
    job.error_message = None
    job.completed_at = datetime.now(timezone.utc)
    db.commit()
    return _export_job_out(db, job)


def retry_job(db: Session, job_id: str) -> dict:
    """失败/取消的导出任务重新排队：冻结参数不变，成片只新增版本。"""
    job = db.get(GenerationJob, job_id)
    if not job or job.target_type != TARGET_TYPE:
        raise HTTPException(status_code=404, detail="导出任务不存在")
    if job.status not in ("failed", "cancelled"):
        raise HTTPException(status_code=400, detail="只有失败或已取消的导出任务可以重试")
    active = _active_job(db, job.target_id or "")
    if active and active.id != job.id:
        raise HTTPException(status_code=409, detail="该集已有进行中的导出任务")
    status = _ffmpeg_status()
    if not status["available"]:
        raise HTTPException(status_code=503, detail=status["detail"])
    job.status = "pending"
    job.progress = 0
    job.progress_message = "等待重试整集合成"
    job.current_variation = 0
    job.error_message = None
    job.completed_at = None
    db.commit()
    from app.workers import generation_worker

    generation_worker.enqueue(job.id)
    return _export_job_out(db, job)


# ------------------------------------------------------------------ 查询出口


def _export_out(db: Session, export: EpisodeExport) -> dict:
    try:
        config = json.loads(export.config_json or "{}")
    except json.JSONDecodeError:
        config = {}
    try:
        manifest = json.loads(export.shot_manifest_json or "[]")
    except json.JSONDecodeError:
        manifest = []
    return {
        "id": export.id,
        "project_id": export.project_id,
        "episode_id": export.episode_id,
        "generation_job_id": export.generation_job_id,
        "version": export.version,
        "file_path": export.file_path,
        "subtitle_path": export.subtitle_path,
        "mime_type": export.mime_type,
        "file_size": export.file_size,
        "duration": export.duration,
        "width": export.width,
        "height": export.height,
        "fps": export.fps,
        "subtitle_mode": export.subtitle_mode,
        "notes": export.notes,
        "config": config,
        # 快速重合片的复用统计：既留在 ``config`` 里让每个版本自证，也在顶层
        # 镜像一份。否则「字段确实存在，但藏在某个 JSON 子键里没人找得到」，
        # 前端与契约测试都只能靠猜路径，等于记录了个隐性字段。
        "fast_recompose": bool(config.get("fast_recompose")),
        "reused_shot_count": int(config.get("reused_shot_count") or 0),
        "rerendered_shot_count": int(config.get("rerendered_shot_count") or 0),
        "shot_manifest": manifest,
        "created_at": export.created_at,
        "file_url": f"{settings.api_prefix}/episode-exports/{export.id}/file",
        "subtitle_url": (
            f"{settings.api_prefix}/episode-exports/{export.id}/subtitle"
            if export.subtitle_path else None
        ),
    }


def _export_job_out(db: Session, job: GenerationJob) -> dict:
    """导出任务的对外字段。**不使用** ``image_generation_service._job_out``：
    导出任务没有 ``shot_id``，那个函数会去查 ``Shot(None)`` 并产生告警。
    """
    export = (
        db.query(EpisodeExport)
        .filter(EpisodeExport.generation_job_id == job.id)
        .order_by(EpisodeExport.version.desc())
        .first()
    )
    try:
        frozen = json.loads(job.reference_override or "{}")
    except json.JSONDecodeError:
        frozen = {}
    if not isinstance(frozen, dict):
        frozen = {}
    return {
        "id": job.id,
        "project_id": job.project_id,
        "episode_id": job.episode_id,
        "target_type": job.target_type,
        "target_id": job.target_id,
        "provider": job.provider,
        "status": job.status,
        "progress": max(0, min(100, job.progress or 0)),
        "progress_message": job.progress_message,
        "workflow_name": job.workflow_name,
        "width": job.width,
        "height": job.height,
        "attempts": job.attempts,
        "error_message": job.error_message,
        "prompt": job.prompt,
        "created_at": job.created_at,
        "completed_at": job.completed_at,
        "export_id": export.id if export else None,
        "export_version": export.version if export else None,
        "bgm_asset_id": frozen.get("bgm_asset_id"),
        "has_bgm": bool(frozen.get("bgm_rel_path")),
    }


def list_exports(db: Session, episode_id: str) -> dict:
    """该集全部导出版本（新版本在前）+ 最近一次任务状态。"""
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")
    exports = (
        db.query(EpisodeExport)
        .filter(EpisodeExport.episode_id == episode_id)
        .order_by(EpisodeExport.version.desc(), EpisodeExport.created_at.desc())
        .all()
    )
    active = _active_job(db, episode_id)
    latest_job = (
        db.query(GenerationJob)
        .filter(
            GenerationJob.target_type == TARGET_TYPE,
            GenerationJob.target_id == episode_id,
        )
        .order_by(GenerationJob.created_at.desc())
        .first()
    )
    return {
        "episode_id": episode.id,
        "episode_title": episode.title,
        "active_job": _export_job_out(db, active) if active else None,
        "latest_job": _export_job_out(db, latest_job) if latest_job else None,
        "export_count": len(exports),
        "latest_version": exports[0].version if exports else None,
        "exports": [_export_out(db, export) for export in exports],
    }


def get_export(db: Session, export_id: str) -> EpisodeExport:
    export = db.get(EpisodeExport, export_id)
    if not export:
        raise HTTPException(status_code=404, detail="导出记录不存在")
    return export


def get_export_out(db: Session, export_id: str) -> dict:
    return _export_out(db, get_export(db, export_id))


def get_job(db: Session, job_id: str) -> GenerationJob:
    job = db.get(GenerationJob, job_id)
    if not job or job.target_type != TARGET_TYPE:
        raise HTTPException(status_code=404, detail="导出任务不存在")
    return job


def get_job_out(db: Session, job_id: str) -> dict:
    return _export_job_out(db, get_job(db, job_id))


def _deliverable_file(relative: str | None) -> Path:
    """把库里的相对路径还原成 ``deliverables/`` 下的真实文件（防目录穿越）。"""
    if not relative:
        raise HTTPException(status_code=404, detail="该导出记录没有对应的文件")
    storage = _deliverables_storage()
    try:
        path = storage.path(str(relative))
    except TraversalPathError:
        raise HTTPException(status_code=400, detail="导出文件路径无效") from None
    if not storage.exists(path):
        raise HTTPException(
            status_code=404,
            detail="成片文件已不存在（可能被手动移动或删除），请重新导出",
        )
    return path


def get_export_file(db: Session, export_id: str) -> tuple[Path, str]:
    export = get_export(db, export_id)
    return _deliverable_file(export.file_path), export.mime_type or "video/mp4"


def get_export_subtitle(db: Session, export_id: str) -> Path:
    export = get_export(db, export_id)
    return _deliverable_file(export.subtitle_path)


# ------------------------------------------------------------- Worker 执行入口


def _is_cancelled(db: Session, job_id: str) -> bool:
    """协作式取消：每次进度回调都重新读库，用户点「停止」后立刻生效。"""
    db.expire_all()
    current = db.get(GenerationJob, job_id)
    return current is None or current.status == "cancelled"


def _update_progress(
    db: Session, job_id: str, percent: float, message: str
) -> None:
    """写入真实进度（由 ffmpeg 输出驱动），并保持单调不回退。"""
    db.expire_all()
    current = db.get(GenerationJob, job_id)
    if current is None or current.status == "cancelled":
        return
    current.progress = max(
        current.progress or 0, min(100, max(0, int(round(percent))))
    )
    current.progress_message = str(message)[:255]
    db.commit()


def _silent_specs(specs: list[dict]) -> list[dict]:
    """从冻结快照里找出「有台词但没有可用配音文件」的镜头（纯函数）。

    判定与渲染保持一致：只有 ``voice_rel_path`` 存在**且文件仍在**才算有声。
    无台词镜头不算缺音（它本来就不需要配音），绝不误报。
    """
    silent: list[dict] = []
    for spec in specs:
        if not (spec.get("dialogue") or "").strip():
            continue
        relative = spec.get("voice_rel_path")
        if relative and _media_storage().exists(str(relative)):
            continue
        silent.append({"shot_id": spec.get("shot_id"),
                       "shot_index": spec.get("shot_index")})
    return silent


def _segment_args(
    spec: dict, config: dict, workdir: Path, index: int, *, font: str | None,
    burned: bool, last: bool,
) -> tuple[list[str], str, str]:
    """拼一个镜头片段的全部 ffmpeg 输入与滤镜图。

    返回 ``(args, 视频标签, 音频标签)``；``args`` 不含可执行文件与输出。
    """
    width = int(config["width"])
    height = int(config["height"])
    fps = int(config["fps"])
    duration = float(spec["segment_duration"])
    fade = float(config.get("fade_seconds") or 0.0)
    fade_in = fade if index == 0 else 0.0
    fade_out = fade if last else 0.0

    source = _media_storage().resolve(spec["rel_path"])
    if not _media_storage().exists(source):
        raise RuntimeError(
            f"镜头 {spec['shot_index']} 的素材文件已丢失（{spec['rel_path']}），请重新导出"
        )

    args: list[str] = []
    inputs = 0

    if spec["source_kind"] == "video":
        args += ["-i", str(source)]
        chain = ff.fit_video_filter(width, height, fps, duration, fade_in)
    else:
        args += ["-loop", "1", "-framerate", str(fps), "-t", f"{duration:.3f}",
                 "-i", str(source)]
        chain = ff.loop_image_filter(width, height, fps, duration, fade_in)
    video_index = inputs
    inputs += 1

    if fade_out > 0:
        chain += (
            f",fade=t=out:st={max(0.0, duration - fade_out):.3f}:d={fade_out:.3f}"
        )

    # 静音底轨：保证每个片段都有完整时长的音轨，成片不会出现「音轨断档」。
    args += ["-f", "lavfi", "-t", f"{duration:.3f}", "-i",
             "anullsrc=channel_layout=stereo:sample_rate=44100"]
    silent_index = inputs
    inputs += 1

    voice_index = None
    if spec.get("voice_rel_path"):
        voice_path = _media_storage().resolve(spec["voice_rel_path"])
        if _media_storage().exists(voice_path):
            args += ["-i", str(voice_path)]
            voice_index = inputs
            inputs += 1

    # 镜头音效（T17）：每条命中的音效作为独立输入，各自按 ``sfx_volume`` 调音量后
    # 与配音总线 amix 叠加。文件在渲染期丢失时**不中断导出**——只跳过该条，
    # 由 run_job 依据快照把 ``sfx_missing`` 写进交付 notes（显式降级）。
    sfx_inputs: list[tuple[int, float]] = []
    sfx_volume = _config_sfx_volume(config)
    sfx_paths, runtime_sfx_missing = _resolve_runtime_sfx_paths(spec)
    if runtime_sfx_missing:
        spec.setdefault("runtime_sfx_missing", []).extend(runtime_sfx_missing)
    for sfx_path in sfx_paths:
        args += ["-i", str(sfx_path)]
        sfx_inputs.append((inputs, sfx_volume))
        inputs += 1
    # 运行期事实：快照里的 ``sfx_count`` 只是「创建任务时体检命中」的数字，
    # 排队期间文件被删就会与成片不符。manifest 必须以**实际送进滤镜图**的条数
    # 为准，否则会出现「sfx_count=1 而成片里没有音效」的静默降级。
    spec["runtime_sfx_count"] = len(sfx_inputs)
    spec["runtime_sfx_missing"] = list(runtime_sfx_missing)

    bgm_index = None
    if config.get("bgm_rel_path"):
        # 走到这里 BGM 已由 verify_frozen_bgm 校验过；若仍读不到，说明渲染期间
        # 被并发删除，此时必须抛错而不是静默跳过（否则成片会莫名没有音乐）。
        try:
            bgm_path = _media_storage().path(str(config["bgm_rel_path"]))
        except TraversalPathError as exc:
            raise RuntimeError(
                f"背景音乐路径无效：{exc}，请重新选择 BGM 后导出"
            ) from None
        if not _media_storage().exists(bgm_path):
            raise RuntimeError(
                "背景音乐文件在合成过程中丢失，请重新上传音频素材后重新导出"
            )
        # -stream_loop -1：BGM 比整集短时循环播放，不会中途静音。
        args += ["-stream_loop", "-1", "-i", str(bgm_path)]
        bgm_index = inputs
        inputs += 1

    subtitle_index = None
    if burned and spec.get("subtitle") and font:
        png = ff.render_subtitle_png(
            spec["subtitle"], width, height,
            workdir / f"sub_{index:03d}.png", font,
        )
        args += ["-loop", "1", "-framerate", str(fps), "-t", f"{duration:.3f}",
                 "-i", str(png)]
        subtitle_index = inputs
        inputs += 1

    graph, video_label, audio_label = ff.segment_filtergraph(
        chain, duration,
        video_input=video_index,
        silent_input=silent_index,
        voice_input=voice_index,
        sfx_inputs=sfx_inputs,
        bgm_input=bgm_index,
        subtitle_input=subtitle_index,
        bgm_volume=float(config.get("bgm_volume") or 0.18),
        sfx_volume=sfx_volume,
        duck_bgm=_config_duck_bgm(config),
        duck_available=bool(config.get("duck_available", True)),
    )
    args += ["-filter_complex", graph, "-map", f"[{video_label}]",
             "-map", f"[{audio_label}]"]
    return args, video_label, audio_label


# ------------------------------------------------------------ 片段缓存（快速重合片）


def _cache_dir(episode_id: str) -> Path:
    """该集片段缓存的目录键（相对 ``temp/`` 作用域）。

    用相对 key 而不是绝对路径：对象存储后端的 ``path()`` 仍会给出可写位置，
    但业务层不需要知道根在哪（禁止值拷贝 ``DATA_DIR`` 一类常量）。
    """
    return _temp_storage().path(SEGMENT_CACHE_DIR, str(episode_id))


def _file_fingerprint(path: Path | None) -> str | None:
    """素材内容的 SHA256（分块读，避免整段视频读进内存）。

    为什么按**内容**而不是按路径/mtime：定稿图的路径在一次重做后可能复用
    （同名覆盖），只看路径会命中过期缓存，把旧画面当成新素材复用；
    内容指纹才能保证「片段内容 == 当前素材内容」。
    """
    if path is None:
        return None
    storage = _media_storage()
    try:
        if not storage.exists(path):
            return None
        digest = hashlib.sha256()
        with storage.resolve(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:  # pragma: no cover - 读取失败按「无指纹」处理（必然重渲染）
        return None


def _segment_duck_mode(config: dict, spec: dict | None = None) -> str:
    """该片段的 BGM 闪避实际模式（**纯函数**，manifest / 缓存键共用同一口径）。"""
    spec = spec or {}
    return ff.bgm_duck_mode(
        duck_bgm=_config_duck_bgm(config),
        duck_available=bool(config.get("duck_available", True)),
        has_voice=bool(
            spec.get("voice_rel_path") and _has_spoken_text(
                spec.get("dialogue"), spec.get("audio_lines")
            )
        ),
        has_bgm=bool(config.get("bgm_rel_path")),
    )


def _segment_cache_key(spec: dict, config: dict, *, index: int, last: bool) -> str:
    """片段缓存键（**纯函数**）：同内容 + 同参数 → 同键，任何一项变化都会换键。

    参与的维度（少任何一项都会导致「复用错画面」）：
        * 素材内容指纹（图片/视频）+ 配音内容指纹；
        * 片段时长、素材类型；
        * 影响画面的全部编码与合成参数（分辨率/帧率/CRF/preset/音频码率）；
        * 影响音轨的 BGM（内容指纹 + 音量）与字幕（文本 + 是否烧录）；
        * 首尾淡入淡出：``index`` / ``last`` 决定 fade in/out，必须进键。
    绝不把 ``shot_id`` 放进键：同一镜头两次重做但素材没变时应当命中缓存。
    """
    media = _media_storage()
    source = media.resolve(spec["rel_path"])
    voice_path = (
        media.resolve(spec["voice_rel_path"]) if spec.get("voice_rel_path") else None
    )
    bgm_path = (
        media.resolve(str(config["bgm_rel_path"])) if config.get("bgm_rel_path") else None
    )
    payload = {
        "v": 3,  # 键格式版本：算法升级时整体失效，避免复用旧口径的片段
        # （v3：音效链加入 adelay、manifest 增加 bgm_duck/sfx_count 字段）
        "source_kind": spec.get("source_kind"),
        "source_sha256": _file_fingerprint(source),
        "segment_duration": round(float(spec["segment_duration"]), 3),
        "voice_sha256": _file_fingerprint(voice_path),
        "width": int(config["width"]),
        "height": int(config["height"]),
        "fps": int(config["fps"]),
        "crf": str(config["crf"]),
        "preset": str(config["preset"]),
        "audio_bitrate": str(config["audio_bitrate"]),
        "bgm_sha256": _file_fingerprint(bgm_path),
        "bgm_volume": round(float(config.get("bgm_volume") or 0.18), 4),
        "fade_seconds": round(float(config.get("fade_seconds") or 0.0), 3),
        "fade_in": index == 0,
        "fade_out": bool(last),
        "subtitle": spec.get("subtitle") or "",
        "subtitle_mode": str(config.get("subtitle_mode") or "burned"),
        "burned": bool(config.get("subtitle_mode") == "burned"),
        # ---- T17 多轨混音：任何一项失效都会让旧片段「听感不对」而必须重渲。
        # 结构化音频行（含旁白/内心独白）决定配音内容与烧录字幕文本；
        "audio_lines": _lines_for_cache(spec.get("audio_lines")),
        # 音效 tags + asset_id + 文件内容 SHA256：局部换音效/改标签必须换键；
        "sfx": _sfx_cache_entries(spec),
        "sfx_volume": round(_config_sfx_volume(config), 4),
        # 闪避模式决定 BGM 的实际响度包络，必须进键（回退档不能复用闪避档片段）。
        "bgm_duck": _segment_duck_mode(config, spec),
    }
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return digest[:32]


def _cache_path(episode_id: str, key: str) -> Path:
    """缓存片段的目标路径（``temp/export_cache/<episode_id>/<key>.mp4``）。"""
    return _temp_storage().path(SEGMENT_CACHE_DIR, str(episode_id), f"{key}.mp4")


def _cached_segment(episode_id: str, key: str, expected: float) -> Path | None:
    """命中即可复用：文件存在、可探测、时长与预期片段时长一致。

    用 ``ff.probe_duration`` 校验而不是「文件存在就算命中」：被外部截断或
    写坏的片段会静默产出黑屏/变短的成片，那是比不复用严重得多的故障。
    """
    path = _cache_path(episode_id, key)
    storage = _temp_storage()
    if not storage.exists(path):
        return None
    measured = ff.probe_duration(path)
    if measured is None or measured < CACHE_MIN_DURATION:
        return None
    if abs(measured - float(expected)) > 0.25:
        return None
    return path


def _cached_copy(episode_id: str, key: str, expected: float, workdir: Path,
                 index: int) -> Path | None:
    """把命中的缓存片段**复制**进本次任务工作目录并返回。

    为什么复制而不是直接 concat 缓存文件：缓存是跨任务的共享产物，
    若直接把它交给 ffmpeg，任何一次异常（例如失败后被清理）都会污染缓存；
    复制一份后，缓存与任务生命周期彻底解耦，且 ``run_job`` 的清理逻辑
    只需要处理自己的工作目录。
    """
    cached = _cached_segment(episode_id, key, expected)
    if cached is None:
        return None
    target = workdir / f"seg_{index:03d}.mp4"
    try:
        shutil.copyfile(_temp_storage().resolve(cached), target)
    except OSError:  # pragma: no cover - 复制失败就当没命中，重渲染即可
        return None
    return target if _temp_storage().exists(target) else None


def _store_segment(episode_id: str, key: str, segment: Path) -> None:
    """把刚渲染好的片段写入缓存（写缓冲 + 原子改名，避免读到半个文件）。

    缓存失败绝不阻断导出：缓存只是加速手段，丢缓存最多让下次重合片慢一点，
    但**绝不**可以让出片失败，因此这里静默容错并保留已渲染片段。
    """
    storage = _temp_storage()
    target = _cache_path(episode_id, key)
    staging = target.parent / f".{target.name}.{uuid.uuid4().hex[:8]}.part"
    try:
        storage.ensure_dir(target.parent)
        shutil.copyfile(storage.resolve(segment), staging)
        storage.move(staging, target)
    except (OSError, shutil.Error):  # pragma: no cover - 缓存失败不影响出片
        # 清掉可能残留的半成品，避免下次被误判为「命中但损坏」。
        try:
            storage.delete(staging)
        except OSError:
            pass


def clear_segment_cache(episode_id: str) -> bool:
    """清空该集片段缓存，返回是否删除了目录（供运维/排障使用）。"""
    directory = _cache_dir(episode_id)
    storage = _temp_storage()
    if not storage.is_dir(directory):
        return False
    storage.delete(directory)
    return True


def _segment_weights(specs: list[dict]) -> list[float]:
    """整集进度权重 = 每镜**真实片段时长（秒）**；单一真值来源，避免口径漂移。"""
    return [max(0.0, float(item["segment_duration"])) for item in specs]


def _segment_progress(weights: list[float], index: int, percent: float) -> float:
    """把「第 ``index`` 个镜头已渲染到 ``percent``%」折算成整集真实百分比。

    ``weights`` 是**每个镜头片段的时长（秒）**，因此这里的分子与分母同量纲：
    ``已渲染秒数 = 前面所有镜头时长之和 + 本镜时长 × 本镜进度``，
    ``总秒数 = 全部镜头时长之和``。

    为什么不能拿镜头数当分母：单镜时长普遍 > 1 秒，用 ``len(specs)`` 做分母会让
    前 1~2 个镜头就把渲染区间冲满、被单调钳制在 100%，之后整集编码期间进度假停——
    正是 AGENTS.md「不得伪造进度」要禁止的行为，也会让取消/重试判断失真。

    返回值限制在 ``[0, 渲染区间上限]``；拼接封装阶段单独占用剩余权重。
    """
    durations = [max(0.0, float(item)) for item in weights]
    span = (1.0 - CONCAT_WEIGHT) * 100.0
    clamped = max(0.0, min(100.0, float(percent))) / 100.0

    if not durations:  # 空清单（正常流程不会发生）：不臆造进度
        return 0.0
    if index < 0 or index >= len(durations):
        return 0.0

    total = sum(durations)
    if total <= 1e-9:
        # 兜底：全部镜头时长为 0（剧本未填时长）时，按镜头数均分仍是真实推进比例。
        return max(0.0, min(span, (index + clamped) / len(durations) * span))

    done = sum(durations[:index])
    rendered = durations[index] * clamped
    return max(0.0, min(span, (done + rendered) / total * span))


def _render_segment(
    db: Session, job: GenerationJob, spec: dict, config: dict, workdir: Path,
    index: int, *, font: str | None, burned: bool, last: bool,
) -> Path:
    """渲染单个镜头片段，并把真实 ffmpeg 进度折算进整集进度。"""
    output = workdir / f"seg_{index:03d}.mp4"
    duration = float(spec["segment_duration"])
    args, _, _ = _segment_args(
        spec, config, workdir, index, font=font, burned=burned, last=last
    )
    args += [
        "-c:v", "libx264", "-preset", str(config["preset"]),
        "-crf", str(config["crf"]), "-pix_fmt", "yuv420p",
        "-r", str(int(config["fps"])),
        "-c:a", "aac", "-b:a", str(config["audio_bitrate"]),
        "-ar", "44100", "-ac", "2",
        "-movflags", "+faststart",
        str(output),
    ]

    weights = _segment_weights(config["shots"])

    def on_progress(percent: int) -> None:
        _update_progress(
            db, job.id, _segment_progress(weights, index, percent),
            f"正在合成第 {index + 1}/{len(config['shots'])} 个镜头（{percent}%）",
        )

    ff.run(
        args,
        duration=duration,
        timeout=settings.ffmpeg_shot_timeout_seconds,
        on_progress=on_progress,
        is_cancelled=lambda: _is_cancelled(db, job.id),
        cwd=workdir,
    )
    # 片段是 ffmpeg 刚写出的本地暂存物，存在性经 temp 作用域校验。
    if not _temp_storage().exists(output):
        raise RuntimeError(f"镜头 {spec['shot_index']} 合成后未生成片段文件")
    return output


def _subtitles(specs: list[dict]) -> list[dict]:
    """按累计时长生成 SRT 字幕条目；空台词跳过，不占时间轴。"""
    cues: list[dict] = []
    offset = 0.0
    for spec in specs:
        duration = float(spec["segment_duration"])
        text = (spec.get("subtitle") or "").strip()
        if text:
            cues.append(
                {
                    "start": offset + 0.05,
                    "end": offset + max(0.6, duration - 0.05),
                    "text": text,
                }
            )
        offset += duration
    return cues


def _concat_segments(
    db: Session, job: GenerationJob, segments: list[Path], workdir: Path,
    total: float,
) -> Path:
    """把统一编码参数的片段 ``-c copy`` 拼成整集（不二次编码，速度快且无代际损失）。"""
    list_file = workdir / "concat.txt"
    # concat 清单是临时暂存物，走 temp 作用域（不是媒体资产）。
    list_file = _temp_storage().write_text(
        list_file, ff.concat_list_content(segments)
    )
    output = workdir / "episode.mp4"
    ff.run(
        ["-f", "concat", "-safe", "0", "-i", str(list_file),
         "-c", "copy", "-movflags", "+faststart", str(output)],
        duration=total,
        timeout=settings.ffmpeg_export_timeout_seconds,
        on_progress=lambda percent: _update_progress(
            db, job.id, (1.0 - CONCAT_WEIGHT) * 100.0 + CONCAT_WEIGHT * percent,
            f"正在拼接整集成片（{percent}%）",
        ),
        is_cancelled=lambda: _is_cancelled(db, job.id),
        cwd=workdir,
    )
    if not _temp_storage().exists(output):
        raise RuntimeError("拼接后未生成整集成片文件")
    return output


def _mux_soft_subtitles(
    db: Session, job: GenerationJob, video: Path, srt: Path, workdir: Path,
    total: float,
) -> Path:
    """把外挂 SRT 以 ``mov_text`` 封装进 MP4（软字幕，播放器可开关）。

    失败时**不**让整集导出失败：字幕是附加信息，成片本身已经可用，
    调用方会记一条 ``notes`` 说明「软字幕封装失败，请使用外挂 .srt」。
    """
    output = workdir / "episode_soft.mp4"
    ff.run(
        ["-i", str(video), "-i", str(srt),
         "-map", "0:v", "-map", "0:a", "-map", "1:0",
         "-c", "copy", "-c:s", "mov_text",
         "-metadata:s:s:0", "language=chi",
         "-movflags", "+faststart", str(output)],
        duration=total,
        timeout=settings.ffmpeg_export_timeout_seconds,
        is_cancelled=lambda: _is_cancelled(db, job.id),
        cwd=workdir,
    )
    if not _temp_storage().exists(output):
        raise RuntimeError("软字幕封装未生成成片文件")
    return output


def _next_version(db: Session, episode_id: str, target_dir: Path) -> int:
    """下一个导出版本号：库内最大值 +1，并跳过已存在的目录（磁盘为真相）。"""
    current = (
        db.query(func.max(EpisodeExport.version))
        .filter(EpisodeExport.episode_id == episode_id)
        .scalar()
        or 0
    )
    candidate = int(current) + 1
    # 目录存在性同样经存储抽象（对象存储后端可换成「前缀下是否还有对象」）。
    while _deliverables_storage().is_dir(target_dir.parent / f"v{candidate}"):
        candidate += 1
    return candidate


def _save_export(
    db: Session, job: GenerationJob, config: dict, manifest: list[dict],
    video: Path, srt: Path | None, info: ff.MediaInfo, notes: list[str],
    subtitle_mode: str, stats: dict | None = None,
) -> EpisodeExport:
    """把成片搬进 ``deliverables/`` 并写入 ``EpisodeExport``（版本只增不改）。

    版本号由唯一索引兜底：并发导出发生冲突时回滚、换下一个版本号重试，
    绝不覆盖已有成片目录。

    ``stats`` 是「本次合成事实」（复用/重渲染镜头数等）：写进冻结的
    ``config_json``，让每个版本都能自证「哪些镜头是复用缓存、哪些重渲染了」。
    """
    if stats:
        config = {**config, **stats}
    storage = _deliverables_storage()
    episode_key = str(job.episode_id)
    episode_dir = storage.path(episode_key)
    for attempt in range(VERSION_RETRY):
        version = _next_version(db, job.episode_id, episode_dir)
        target_dir = storage.path(episode_key, f"v{version}")
        storage.ensure_dir(target_dir)
        target_video = target_dir / "episode.mp4"
        target_srt = target_dir / "episode.srt" if srt is not None else None
        try:
            storage.move(video, target_video)
            if srt is not None and target_srt is not None:
                storage.move(srt, target_srt)
            with db.begin_nested():
                export = EpisodeExport(
                    project_id=job.project_id,
                    episode_id=job.episode_id,
                    generation_job_id=job.id,
                    version=version,
                    file_path=storage.relative(target_video),
                    subtitle_path=(
                        storage.relative(target_srt) if target_srt else None
                    ),
                    mime_type="video/mp4",
                    file_size=storage.size(target_video),
                    duration=info.duration,
                    width=info.width,
                    height=info.height,
                    fps=int(config["fps"]),
                    subtitle_mode=subtitle_mode,
                    config_json=json.dumps(config, ensure_ascii=False),
                    shot_manifest_json=json.dumps(manifest, ensure_ascii=False),
                    notes="\n".join(notes) if notes else None,
                )
                db.add(export)
                db.flush()
            db.commit()
            return export
        except (IntegrityError, OperationalError):
            db.rollback()
            # 版本号撞车：**绝不删除已渲染的成片**（那是几分钟编码的成果）。
            # 把目录整体改名为下一个可用版本号即可——仍然只增不改，
            # 也不会因为源文件已被移走而在重试里二次失败。
            if attempt == VERSION_RETRY - 1:
                raise RuntimeError(
                    f"导出版本号分配重试 {VERSION_RETRY} 次仍冲突，"
                    f"成片已保存在 {target_dir}，请稍后重新导出"
                ) from None
            parked = storage.path(
                episode_key,
                f"v{_next_version(db, job.episode_id, episode_dir)}",
            )
            storage.move(target_dir, parked)
            time.sleep(0.1 * (attempt + 1))
    raise RuntimeError("unreachable")


def verify_frozen_bgm(config: dict) -> None:
    """校验任务快照里冻结的 BGM 文件仍然存在；缺失时抛可操作的中文错误。

    只在「快照确实带了 BGM」时生效：``bgm_rel_path`` 为空表示本集本来就不要
    背景音乐，属于用户选择，不是异常。路径同样经存储抽象归一化并强制限制
    在 ``data/`` 作用域内（防止快照被篡改成项目外路径）。
    """
    relative = config.get("bgm_rel_path")
    if not relative:
        return
    try:
        path = _media_storage().path(str(relative))
    except TraversalPathError as exc:
        raise RuntimeError(f"背景音乐路径无效：{exc}，请重新选择 BGM 后导出") from None
    if not _media_storage().exists(path):
        raise RuntimeError(
            "背景音乐文件已丢失（可能被手动移动或删除），"
            "请重新上传音频素材并在交付面板重新选择 BGM 后再导出"
        )


def run_job(job_id: str) -> None:
    """worker 执行入口（同步阻塞；由 worker 放进线程执行，不占用事件循环）。

    流程：校验快照 → 逐镜头合成 → 拼接 → 可选的软字幕封装 → ffprobe 校验
    → 落盘 ``deliverables/`` + 写 ``EpisodeExport`` → 标记完成。
    任何异常都会清理临时目录并把任务标成 failed（取消时标记 cancelled）。
    """
    from app.database.connection import SessionLocal

    db = SessionLocal()
    workdir: Path | None = None
    try:
        job = db.get(GenerationJob, job_id)
        if not job or job.target_type != TARGET_TYPE:
            return
        # 只接受排队中/运行中的任务：已结束的任务若被重复执行，会在已归档的
        # 成片之上再叠加一个版本（worker 恢复与重复入队都必须被挡住）。
        if job.status not in ("pending", "running"):
            return

        config = _job_config(job)
        job.status = "running"
        job.progress = 0
        job.progress_message = "检查 FFmpeg 与素材完整性"
        job.error_message = None
        job.completed_at = None
        job.attempts += 1
        db.commit()

        ff.ensure_available()
        # 快照里的 BGM 在排队期间可能被手动删除：此时**必须**失败并说明原因，
        # 绝不能让整集「悄悄变成无 BGM」的成片交付出去（用户明确选过音乐）。
        verify_frozen_bgm(config)
        specs: list[dict] = config["shots"]
        # 以任务快照里冻结的素材降级说明为起点（创建任务时体检的结论），
        # 再叠加本次实际运行中发现的问题；旧任务快照没有该字段时按空处理。
        notes: list[str] = [str(item) for item in (config.get("manifest_notes") or [])]
        # 再以**冻结快照**复核「哪些片段最终无人声」：快照不可变，因此这里
        # 得到的就是这一版成片的客观事实（排队期间补配的配音不会进入本快照）。
        # 逐镜清单写进成片 notes，让交付物自己解释得清，而不是事后翻快照。
        silent_specs = _silent_specs(specs)
        if silent_specs:
            notes.append(
                "本片有 "
                f"{len(silent_specs)} 个镜头没有可用配音（镜头 "
                + "、".join(str(item["shot_index"]) for item in silent_specs)
                + "），对应片段没有人声；补配后重新导出即可消除本提醒"
            )
        subtitle_mode = str(config.get("subtitle_mode") or "burned")
        font = ff.resolve_subtitle_font()
        burned = subtitle_mode == "burned"
        if burned and not font:
            # 字体缺失绝不静默丢字幕：改成软字幕并显式告知用户。
            burned = False
            subtitle_mode = "soft"
            notes.append(
                "未找到可用的中文字体，本次未烧录字幕，已改为输出软字幕，"
                "并在同目录保留 episode.srt（可用 FFMPEG_SUBTITLE_FONT 指定字体）"
            )

        # 整集音效事实（T17）：以冻结快照为准，统计「混入 / 未命中」的条目数。
        # 缺失音效不阻断导出，但必须在交付 notes 里可见；
        # 一镜都没有音效时**不写任何提示**（无音效是正常状态，不是降级）。
        sfx_resolved = sum(int(item.get("sfx_count") or 0) for item in specs)
        sfx_unresolved = sum(
            int((item.get("sfx") or {}).get("unresolved_count") or 0)
            for item in specs
        )
        if sfx_resolved or sfx_unresolved:
            notes.append(
                f"镜头音效：已混入 {sfx_resolved} 条，未命中/不可用 "
                f"{sfx_unresolved} 条（音效独立音量 "
                f"{_config_sfx_volume(config):.2f}）"
            )
        if sfx_unresolved:
            notes.append(
                f"{DEGRADATION_SFX_MISSING}：有 {sfx_unresolved} 条镜头音效未混入成片，"
                "请到音效库补齐或移除对应标签后重新导出"
            )

        weights = _segment_weights(specs)
        total = sum(weights)
        workdir = ff.make_workdir(temp_dir(), prefix=f"export_{job.id[-8:]}_")

        segments: list[Path] = []
        manifest: list[dict] = []
        #: 快速重合片统计：未变更镜头复用缓存片段，只有真正变了的镜头才重新渲染。
        #: 这两个数字会写进 ``EpisodeExport.config_json`` 与成片 notes，
        #: 让「这次为什么这么快」有客观依据，而不是一句模糊的「已优化」。
        reused_shot_count = 0
        rerendered_shot_count = 0
        fast_recompose = bool(config.get("fast_recompose"))
        for index, spec in enumerate(specs):
            if _is_cancelled(db, job_id):
                raise ff.FFmpegCancelled("用户已停止整集合成")
            last = index == len(specs) - 1
            cache_key = _segment_cache_key(spec, config, index=index, last=last)
            segment = None
            if fast_recompose:
                segment = _cached_copy(
                    str(job.episode_id), cache_key,
                    float(spec["segment_duration"]), workdir, index,
                )
            from_cache = segment is not None
            if segment is None:
                segment = _render_segment(
                    db, job, spec, config, workdir, index,
                    font=font, burned=burned, last=last,
                )
                # 渲染成功立刻回填缓存：下一次重合片（哪怕本次失败）也能命中。
                _store_segment(str(job.episode_id), cache_key, segment)
            if from_cache:
                reused_shot_count += 1
            else:
                rerendered_shot_count += 1
            segments.append(segment)
            # 逐镜记录**运行时**多轨事实：音效实际混入条数、BGM 闪避是否生效。
            # 渲染期才发现音效文件丢失时，运行期缺失清单会由 _segment_args 写进
            # spec["runtime_sfx_missing"]，这里必须把它升级成 degradations，
            # 否则「体检时命中、渲染时丢失」会静默变成没有音效的成片。
            degradations = list(spec.get("degradations") or [])
            degradation_labels = list(spec.get("degradation_labels") or [])
            if spec.get("runtime_sfx_missing"):
                for missing in spec["runtime_sfx_missing"]:
                    notes.append(
                        f"镜头 {spec['shot_index']} 的音效「{missing.get('tag')}」"
                        f"未混入成片：{missing.get('reason')}"
                        f"（{DEGRADATION_SFX_MISSING}）"
                    )
                if DEGRADATION_SFX_MISSING not in degradations:
                    degradations.append(DEGRADATION_SFX_MISSING)
                if DEGRADATION_SFX_MISSING not in degradation_labels:
                    degradation_labels.append(
                        DEGRADATION_LABELS[DEGRADATION_SFX_MISSING]
                    )
            # manifest 的 ``sfx`` / ``sfx_count`` 必须反映**成片里真实存在的音效**：
            # 运行期丢失的条目从 resolved 降级为 file_missing（机读状态就是事实），
            # 未命中条数与计数同步更新，避免「体检命中、成片无声」自相矛盾。
            sfx_summary = spec.get("sfx") or {}
            if spec.get("runtime_sfx_missing"):
                sfx_summary = _apply_runtime_sfx_missing(
                    sfx_summary, spec["runtime_sfx_missing"]
                )
            runtime_sfx_count = spec.get("runtime_sfx_count")
            if runtime_sfx_count is None:
                runtime_sfx_count = int(sfx_summary.get("resolved_count") or 0)
            runtime_sfx_count = int(runtime_sfx_count)
            duck = _segment_duck_mode(config, spec)
            if duck == ff.BGM_DUCK_FALLBACK and ff.BGM_DUCK_FALLBACK_NOTE not in notes:
                # 闪避滤镜缺失：BGM 仍以固定音量出声，但必须显式记一笔降级。
                notes.append(
                    f"镜头 {spec['shot_index']}：{ff.BGM_DUCK_FALLBACK_NOTE}"
                    f"（bgm_duck={ff.BGM_DUCK_FALLBACK}）"
                )
            manifest.append(
                {
                    **spec,
                    "rendered_segment": segment.name,
                    "material_used": spec["source_kind"],
                    "cache_key": cache_key,
                    "reused_from_cache": from_cache,
                    # 音效：以渲染期实际混入的条数与逐条状态为准（缓存复用同理，
                    # 缓存命中说明成片与该状态一一对应）。
                    "sfx": sfx_summary,
                    "sfx_count": runtime_sfx_count,
                    "bgm_duck": duck,
                    "degradations": degradations,
                    "degradation_labels": degradation_labels,
                }
            )
            # 与渲染期进度共用同一权重口径（镜头时长），避免「镜头间跳变/停滞」。
            # percent=100 表示「本镜已完整渲染完」，即恰好到该镜的累计时长占比。
            _update_progress(
                db, job_id,
                _segment_progress(weights, index, 100.0),
                (
                    f"已复用第 {index + 1}/{len(specs)} 个镜头缓存片段"
                    if from_cache
                    else f"已完成第 {index + 1}/{len(specs)} 个镜头"
                ),
            )

        _update_progress(db, job_id, (1.0 - CONCAT_WEIGHT) * 100.0, "正在拼接整集成片")
        video = _concat_segments(db, job, segments, workdir, total)

        srt_path: Path | None = None
        cues = _subtitles(specs)
        if cues and subtitle_mode != "off":
            # 字幕中间产物同样落 temp 作用域；导出成功后由 storage.move 搬进成片目录。
            srt_path = _temp_storage().write_text(
                workdir / "episode.srt", ff.build_srt(cues)
            )

        if subtitle_mode == "soft" and srt_path is not None:
            try:
                video = _mux_soft_subtitles(db, job, video, srt_path, workdir, total)
            except ff.FFmpegError as exc:
                notes.append(f"软字幕封装失败，请使用外挂 episode.srt：{exc}")

        _update_progress(db, job_id, 99.0, "正在校验成片时长与画幅")
        info = ff.probe(video)
        if info.duration is None or not info.has_video:
            raise RuntimeError("成片校验失败：ffprobe 未能读到有效视频流")
        if info.duration + 0.5 < total:
            raise RuntimeError(
                f"成片时长异常：期望 {total:.1f} 秒，实际只有 {info.duration:.1f} 秒，"
                "请检查素材是否损坏后重新导出"
            )

        stats = {
            "fast_recompose": fast_recompose,
            "reused_shot_count": reused_shot_count,
            "rerendered_shot_count": rerendered_shot_count,
        }
        if fast_recompose:
            notes.append(
                f"快速重合片：{reused_shot_count} 个未变更镜头直接复用缓存片段，"
                f"仅重渲染 {rerendered_shot_count} 个变更镜头"
            )
        export = _save_export(
            db, job, config, manifest, video, srt_path, info, notes,
            subtitle_mode, stats=stats,
        )

        db.expire_all()
        job = db.get(GenerationJob, job_id)
        if job is None:
            return
        if job.status == "cancelled":  # 合成期间被取消：不写入完成状态
            return
        job.result_asset_id = None
        job.status = "completed"
        job.progress = 100
        job.progress_message = (
            f"整集导出完成（v{export.version}，{info.duration:.1f} 秒"
            + (
                f"，复用 {reused_shot_count} 镜 / 重渲染 {rerendered_shot_count} 镜"
                if fast_recompose else ""
            )
            + "）"
        )
        job.completed_at = datetime.now(timezone.utc)
        db.commit()
    except Exception as exc:
        db.rollback()
        db.expire_all()
        job = db.get(GenerationJob, job_id)
        if job is None:
            return
        cancelled = isinstance(exc, ff.FFmpegCancelled) or job.status == "cancelled"
        if cancelled:
            job.status = "cancelled"
            job.progress_message = "已停止整集合成"
            job.error_message = None
        else:
            job.status = "failed"
            job.progress_message = "整集导出失败"
            job.error_message = str(exc)[:500]
        job.completed_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        # 中间片段无论成败都清掉；成片已搬到 deliverables/，不受影响。
        ff.cleanup_workdir(workdir)
        db.close()


# ------------------------------------------------- 时间轴与单镜局部重做（T5）

#: 单镜可重做的动作 -> 中文名（前端按钮文案与错误提示共用同一套口径）。
REWORK_ACTIONS: dict[str, str] = {
    "image": "重新生成定稿图",
    "video": "重新生成分镜视频",
    "voice": "重新配音",
    "duration": "改镜头时长",
}

#: 参与「是否变更」判定的字段：**渲染相关**的最小集合。
#:
#: 刻意不比较 URL / 缓存键 / 降级标签：那些是派生字段，材质没变时它们会随
#: 实现细节变化（例如缓存键升级），把「没改动」误报成「已改动」会让
#: 快速重合片命中率掉到 0，用户却看不出原因。这组键在历史导出快照里也存在，
#: 因此老版本成片同样能正确比对（向后兼容）。
_CHANGE_KEYS = (
    "asset_id",
    "shot_video_id",
    "voice_id",
    "voice_version",
    "segment_duration",
    "subtitle",
)


def _shot_fingerprint(spec: dict | None) -> dict:
    """渲染指纹（纯函数）：只取会影响成片画面的字段。"""
    if not spec:
        return {}
    return {key: spec.get(key) for key in _CHANGE_KEYS}


def _missing_material_reason(missing: list[dict]) -> str:
    """把缺素材清单折成一句**可操作**的中文原因（供快速重合片入口显示）。

    没有这句原因，前端只能显示一个禁用按钮，作者无从知道「到底哪一镜缺什么」。
    """
    if not missing:
        return ""
    detail = "；".join(
        f"镜头 {item.get('shot_index')} {item.get('reason')}" for item in missing
    )
    return (
        f"还有 {len(missing)} 个镜头缺少画面素材，无法快速重合片：{detail}。"
        "请先为这些镜头选定定稿图或生成分镜视频"
    )


def _latest_export(db: Session, episode_id: str) -> EpisodeExport | None:
    return (
        db.query(EpisodeExport)
        .filter(EpisodeExport.episode_id == episode_id)
        .order_by(EpisodeExport.version.desc(), EpisodeExport.created_at.desc())
        .first()
    )


def _active_shot_jobs(db: Session, shot_ids: list[str]) -> dict[str, GenerationJob]:
    """每个镜头当前进行中的生成任务（图片 / 视频 / 配音各自一个）→ 供 blockers 使用。"""
    if not shot_ids:
        return {}
    jobs = (
        db.query(GenerationJob)
        .filter(
            GenerationJob.target_type.in_(["shot", "video", "voice"]),
            GenerationJob.target_id.in_(shot_ids),
            GenerationJob.status.in_(["pending", "running"]),
        )
        .order_by(GenerationJob.created_at.desc())
        .all()
    )
    return {job.target_id: job for job in jobs}


def _shot_active_job(db: Session, shot_id: str) -> GenerationJob | None:
    """该镜头**任意类型**（图片 / 视频 / 配音）的进行中任务。

    与 :func:`_active_shot_jobs` 的区别只在调用方：这里给「单镜重做」入口做硬拦截，
    因此必须跨类型统一判定，不能依赖各子服务只判自己那一种类型。
    """
    return (
        db.query(GenerationJob)
        .filter(
            GenerationJob.target_type.in_(["shot", "video", "voice"]),
            GenerationJob.target_id == shot_id,
            GenerationJob.status.in_(["pending", "running"]),
        )
        .order_by(GenerationJob.created_at.desc())
        .first()
    )


def _blockers(db: Session, shot: Shot, *, export_running: bool,
              active_job: GenerationJob | None,
              has_image: bool, has_video: bool, has_dialogue: bool) -> list[dict]:
    """逐动作的前置条件（纯计算，不写库）。

    为什么必须逐动作给出原因而不只给一个 ``ready``：前端的四个按钮各自
    需要解释「为什么我现在点不了」，只回一个总开关会逼前端去重复业务规则，
    最终演变成「点了没反应的死按钮」。
    """
    blockers: list[dict] = []

    def add(action: str, ready: bool, reason: str | None, *, url: str | None = None) -> None:
        blockers.append(
            {
                "action": action,
                "label": REWORK_ACTIONS[action],
                "ready": bool(ready),
                "reason": None if ready else reason,
                "url": url,
            }
        )

    busy_reason = (
        f"该镜头已有进行中的{_job_kind_label(active_job)}任务（{active_job.progress}%），"
        "请等它完成或先停止"
        if active_job is not None else None
    )
    export_reason = "该集正在整集导出，请等导出完成或先停止后再重做单个镜头" if export_running else None

    #: 四个动作的统一入口：无论当前能不能点，``url`` 都指向同一个受保护的重做接口。
    #: 旧实现把 image/video 指到 ``/generate`` 与 ``/generate-video``，那两个端点
    #: **没有**「整集导出运行中」的保护，前端按 blockers.url 调用就能绕过 409，
    #: 与 ``rework_shot`` 的规则自相矛盾。统一到 /rework 后，前端不需要为每个动作
    #: 记住不同端点，也不可能绕过导出保护。
    rework_url = f"{settings.api_prefix}/shots/{shot.id}/rework"

    # 重新生成定稿图：只要有镜头记录就能出图，但没有定稿图时不能直接生视频。
    add(
        "image", not export_running and active_job is None,
        export_reason or busy_reason,
        url=rework_url,
    )
    # 重新生成视频：硬前置是「已有定稿图」（模型是图生视频）。
    if not has_image:
        video_reason = f"镜头 {shot.shot_index} 还没有定稿图片，视频是图生视频，请先选图"
    else:
        video_reason = export_reason or busy_reason
    add(
        "video", has_image and not export_running and active_job is None,
        video_reason,
        url=rework_url,
    )
    # 重新配音：硬前置是「镜头有台词」。
    if not has_dialogue:
        voice_reason = f"镜头 {shot.shot_index} 没有台词，无需也无法配音"
    else:
        voice_reason = export_reason or busy_reason
    add(
        "voice", has_dialogue and not export_running and active_job is None,
        voice_reason,
        url=rework_url,
    )
    # 改时长：纯整数编辑，不依赖素材，但导出运行中改会让成片与剧本不一致。
    # 该镜有进行中任务时同样要拦：改时长会让正在按旧时长渲染的任务产出不一致的产物。
    add(
        "duration", not export_running and active_job is None,
        export_reason or busy_reason,
        url=rework_url,
    )
    return blockers


_JOB_KIND_LABELS = {
    "shot": "图片生成",
    "video": "视频生成",
    "voice": "配音",
    "export": "整集导出",
}


def _job_kind_label(job: GenerationJob | None) -> str:
    if job is None:
        return "生成"
    return _JOB_KIND_LABELS.get(str(job.target_type or ""), "生成")


def get_episode_timeline(
    db: Session, episode_id: str, *, prefer_video: bool = True
) -> dict:
    """整集时间轴：逐镜起止时间、预览地址、显式降级、相对最新成片的改动与阻塞项。

    **纯读**接口（不建任务、不写库、不生成文件），供「时间轴 / 单镜重做」
    面板渲染。三条关键语义：

    * ``start_time`` / ``end_time`` 与字幕、拼接共用同一套累计口径
      （``build_manifest`` 的 ``segment_duration`` 逐镜累加），因此时间轴
      点击跳转与成片实际画面对得上；
    * ``changed_since_export`` 相对**最新导出版本**比对，指纹只取渲染相关字段
      （见 ``_CHANGE_KEYS``），``None`` 表示还没有任何导出版本可比对；
    * ``blockers`` 逐动作给出「能不能点 / 为什么不能点」，不让前端出现死按钮。
    """
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")

    manifest = build_manifest(db, episode, prefer_video=prefer_video)
    by_id = {item["shot_id"]: item for item in manifest["shots"]}
    missing_by_id = {item["shot_id"]: item for item in manifest["missing"]}

    export = _latest_export(db, episode_id)
    frozen: dict[str, dict] = {}
    export_config: dict = {}
    if export is not None:
        try:
            frozen_shots = json.loads(export.shot_manifest_json or "[]")
        except json.JSONDecodeError:
            frozen_shots = []
        frozen = {
            str(item.get("shot_id")): item
            for item in frozen_shots
            if isinstance(item, dict) and item.get("shot_id")
        }
        try:
            export_config = json.loads(export.config_json or "{}")
        except json.JSONDecodeError:
            export_config = {}

    active_export = _active_job(db, episode_id)
    export_running = active_export is not None

    shots = (
        db.query(Shot)
        .filter(Shot.episode_id == episode_id)
        .order_by(Shot.shot_index, Shot.id)
        .all()
    )
    active_jobs = _active_shot_jobs(db, [shot.id for shot in shots])

    timeline: list[dict] = []
    for shot in shots:
        spec = by_id.get(shot.id)
        missing = missing_by_id.get(shot.id)
        active_job = active_jobs.get(shot.id)
        has_dialogue = bool((shot.dialogue or "").strip())
        # 直接读 ``build_manifest`` 解析出的**素材是否存在**标记，不再从
        # ``source_kind`` 反推：既有定稿图又有视频的镜头本次会用视频渲染，
        # 但「有没有定稿图」与「用哪个渲染」是两件事，混为一谈会让
        # 「重做分镜视频」被误锁（虚假提示「请先选图」）。
        has_image = bool(spec.get("has_image")) if spec else False
        has_video = bool(spec.get("has_video")) if spec else False
        old = frozen.get(shot.id) if export is not None else None

        if export is None:
            changed = None
            changed_fields: list[str] = []
        else:
            new_fp = _shot_fingerprint(spec)
            old_fp = _shot_fingerprint(old)
            changed_fields = sorted(
                key for key in _CHANGE_KEYS if new_fp.get(key) != old_fp.get(key)
            )
            changed = bool(changed_fields)

        entry = {
            "shot_id": shot.id,
            "shot_index": shot.shot_index,
            "scene": shot.scene,
            "camera": shot.camera,
            "action": shot.action,
            "dialogue": shot.dialogue,
            "subtitle": spec.get("subtitle") if spec else _speaker_line(shot.dialogue),
            "duration": int(shot.duration or 0),
            "segment_duration": spec.get("segment_duration") if spec else None,
            "start_time": spec.get("start_time") if spec else None,
            "end_time": spec.get("end_time") if spec else None,
            "source_kind": spec.get("source_kind") if spec else None,
            "material_missing": spec is None,
            "missing_reason": missing["reason"] if missing else None,
            # 素材**是否存在**（与「本次用哪个渲染」解耦）：素材整体缺失时两项都为
            # False，前端据此如实禁用动作，而不是从 source_kind 反推。
            "has_image": has_image,
            "has_video": has_video,
            "image_url": spec.get("image_url") if spec else None,
            "video_url": spec.get("video_url") if spec else None,
            "voice_url": spec.get("voice_url") if spec else None,
            "image_asset_id": spec.get("image_asset_id") if spec else None,
            "video_asset_id": spec.get("video_asset_id") if spec else None,
            "voice_asset_id": spec.get("voice_asset_id") if spec else None,
            "voice_version": spec.get("voice_version") if spec else None,
            # 素材整体缺失时 ``spec`` 为 None：降级清单留空，缺失原因由
            # ``material_missing`` / ``missing_reason`` 单独表达，绝不混为一谈。
            "degradations": list(spec.get("degradations") or []) if spec else [],
            "degradation_labels": list(spec.get("degradation_labels") or []) if spec else [],
            "changed_since_export": changed,
            "changed_fields": changed_fields,
            "exported_asset_id": old.get("asset_id") if old else None,
            "exported_version": export.version if export else None,
            "active_job": _shot_job_out(active_job) if active_job else None,
            "blockers": _blockers(
                db, shot,
                export_running=export_running,
                active_job=active_job,
                has_image=has_image,
                has_video=has_video,
                has_dialogue=has_dialogue,
            ),
        }
        timeline.append(entry)

    changed_shots = [
        item for item in timeline
        if item["changed_since_export"] is True
    ]
    reason_counts = {
        action: sum(
            1 for item in timeline
            for blocker in item["blockers"]
            if blocker["action"] == action and not blocker["ready"]
        )
        for action in REWORK_ACTIONS
    }
    return {
        "episode_id": episode.id,
        "episode_title": episode.title,
        "prefer_video": bool(prefer_video),
        "total_duration": manifest["total_duration"],
        "shot_count": len(timeline),
        "shots": timeline,
        "missing": manifest["missing"],
        "notes": manifest["notes"],
        "degradations": manifest["degradations"],
        "degradation_labels": manifest["degradation_labels"],
        "exported_version": export.version if export else None,
        "exported_export_id": export.id if export else None,
        "exported_file_url": (
            f"{settings.api_prefix}/episode-exports/{export.id}/file"
            if export else None
        ),
        "changed_shot_count": len(changed_shots),
        # 整集只有这几镜真正变了 → 快速重合片只需重渲染它们
        "changed_shot_ids": [item["shot_id"] for item in changed_shots],
        "active_export_job": _export_job_out(db, active_export) if active_export else None,
        "blocked_action_counts": reason_counts,
        # 快速重合片入口：必须在**真的能导出**时才置为可用。
        # 缺素材（``manifest["missing"]`` 非空）时即使已有成片也不能重合片：
        # 该镜根本没有画面可渲染，硬跑只会让任务排队后失败，属于「假可用」。
        "fast_recompose": {
            "available": (
                export is not None and not export_running and not manifest["missing"]
            ),
            "url": f"{settings.api_prefix}/episodes/{episode.id}/fast-recompose",
            "expected_reused_count": len(timeline) - len(changed_shots) if export else 0,
            "expected_rerendered_count": len(changed_shots) if export else len(timeline),
            "reason": (
                "该集正在整集导出，请等导出完成或先停止"
                if export_running
                else (
                    _missing_material_reason(manifest["missing"])
                    if manifest["missing"]
                    else (None if export else "还没有任何导出版本，请先完整导出一次")
                )
            ),
        },
        "export_config": {
            key: export_config.get(key)
            for key in ("width", "height", "fps", "subtitle_mode", "bgm_asset_id",
                        "prefer_video", "profile_id")
        } if export_config else {},
    }


def _shot_job_out(job: GenerationJob) -> dict:
    """单镜任务的最小可见字段（前端据此显示进度 / 停止按钮）。"""
    return {
        "id": job.id,
        "target_type": job.target_type,
        "status": job.status,
        "progress": max(0, min(100, job.progress or 0)),
        "progress_message": job.progress_message,
        "kind_label": _job_kind_label(job),
        "error_message": job.error_message,
    }


def fast_recompose(
    db: Session,
    episode_id: str,
    *,
    subtitle_mode: str | None = None,
    bgm_asset_id: str | None = None,
    bgm_volume: float | None = None,
    prefer_video: bool | None = None,
    profile_id: str | None = None,
    width: int | None = None,
    height: int | None = None,
    fps: int | None = None,
) -> dict:
    """快速重合片：沿用最新成片的参数，只重渲染变更过的镜头，新增 vN+1 版本。

    参数默认值来自**最新一次导出的冻结快照**（分辨率/帧率/字幕方式/BGM/
    prefer_video/档位），而不是当前全局配置——否则「只改一个镜头的配音」
    会让整集画幅、BGM 全部变掉，用户无法接受这种隐式变化。
    """
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")
    latest = _latest_export(db, episode_id)
    if latest is None:
        raise HTTPException(
            status_code=409,
            detail="该集还没有任何导出版本，无法快速重合片；请先完整导出一次",
        )
    try:
        frozen_config = json.loads(latest.config_json or "{}")
    except json.JSONDecodeError:
        frozen_config = {}
    if not isinstance(frozen_config, dict):
        frozen_config = {}

    created = create_job(
        db,
        episode_id,
        width=width if width is not None else frozen_config.get("width"),
        height=height if height is not None else frozen_config.get("height"),
        fps=fps if fps is not None else frozen_config.get("fps"),
        subtitle_mode=(
            subtitle_mode
            or str(frozen_config.get("subtitle_mode") or "burned")
        ),
        bgm_asset_id=(
            bgm_asset_id if bgm_asset_id is not None
            else frozen_config.get("bgm_asset_id")
        ),
        bgm_volume=(
            bgm_volume if bgm_volume is not None else frozen_config.get("bgm_volume")
        ),
        prefer_video=(
            bool(prefer_video) if prefer_video is not None
            else bool(frozen_config.get("prefer_video", True))
        ),
        profile_id=profile_id or frozen_config.get("profile_id"),
        fast_recompose=True,
    )
    return {
        **created,
        "base_version": latest.version,
        # 新版本号只在完成后才确定，这里不下结论（绝不预告一个可能失败的版本号）。
        "base_export_id": latest.id,
        "fast_recompose": True,
        "notice": (
            f"快速重合片：基于 v{latest.version} 的参数与片段缓存，"
            "只重渲染有变更的镜头；完成后新增一个版本，旧版本原样保留"
        ),
    }


def rework_shot(
    db: Session,
    shot_id: str,
    action: str,
    *,
    prompt: str | None = None,
    negative_prompt: str | None = None,
    seed: int | None = None,
    steps: int | None = None,
    width: int | None = None,
    height: int | None = None,
    fps: int | None = None,
    duration: int | None = None,
    motion_prompt: str | None = None,
    text: str | None = None,
    voice: str | None = None,
    profile_id: str | None = None,
) -> dict:
    """单镜定向重做：``image`` / ``video`` / ``voice`` / ``duration`` 四选一。

    前置条件不满足时**直接中文 4xx**，绝不静默跳过或降级：
        * 整集导出进行中 → 409（此时重做会让成片与素材不一致）；
        * 该镜头已有同类进行中任务 → 409；
        * ``video`` 无定稿图 → 409（视频是图生视频，没有首帧就没有输入）；
        * ``voice`` 无台词 → 400（没有可朗读的文本）；
        * ``duration`` 参数非法 → 400。

    只调用现有服务的建任务入口，不直接写图片/视频/配音表：
    版本与文件落盘由各自服务负责（只增不改），本函数只负责编排与前置校验。
    """
    from app.services import image_generation_service as image_service
    from app.services import video_generation_service as video_service
    from app.services import voice_generation_service as voice_service

    shot = db.get(Shot, shot_id)
    if not shot:
        raise HTTPException(status_code=404, detail="分镜不存在")

    key = str(action or "").strip().lower()
    if key not in REWORK_ACTIONS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"不支持的重做动作：{action or '（空）'}。可选："
                + "、".join(f"{name}（{label}）" for name, label in REWORK_ACTIONS.items())
            ),
        )

    active_export = _active_job(db, shot.episode_id) if shot.episode_id else None
    if active_export is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                "该集正在整集导出（"
                f"{active_export.progress}%：{active_export.progress_message or '排队中'}），"
                "此时重做单个镜头会让成片与素材不一致；请等导出完成或先停止后再重做"
            ),
        )

    # 该镜头**任何类型**的进行中任务都要拦：不仅同类型。
    # 旧实现只在被调用的服务内部各自判同类型（生图判 target_type="shot"、
    # 生视频判 "video"、配音判 "voice"），于是「正在重生成定稿图时调
    # rework action=video/voice」会被放行，与时间轴 blockers 的结论自相矛盾，
    # 还会出现「视频基于一张即将被替换的定稿图渲染」的错乱产物。
    running_job = _shot_active_job(db, shot.id)
    if running_job is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"镜头 {shot.shot_index} 已有进行中的"
                f"{_job_kind_label(running_job)}任务"
                f"（{max(0, min(100, running_job.progress or 0))}%："
                f"{running_job.progress_message or '排队中'}），"
                "同一镜头同时只允许一个生成任务；请等它完成或先停止后再重做"
            ),
        )

    image = _selected_image(db, shot.id)
    video, video_path = _latest_video(db, shot.id)
    has_dialogue = bool((shot.dialogue or "").strip())

    if key == "voice" and not has_dialogue and not (text or "").strip():
        raise HTTPException(
            status_code=400,
            detail=(
                f"镜头 {shot.shot_index} 没有台词，无法配音；"
                "请先在剧本里补上台词，或显式指定要朗读的文本"
            ),
        )
    if key == "video" and image is None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"镜头 {shot.shot_index} 还没有定稿图片，视频是由定稿图生成的，"
                "请先在图像生成与审核阶段选定一张定稿图再重做视频"
            ),
        )

    if key == "duration":
        if duration is None:
            raise HTTPException(
                status_code=400,
                detail="重做镜头时长必须提供整数秒数 duration（例如 4）",
            )
        value = int(duration)
        if value < 1 or value > 600:
            raise HTTPException(
                status_code=400,
                detail=f"镜头时长必须在 1–600 秒之间，收到 {value} 秒",
            )
        previous = int(shot.duration or 0)
        shot.duration = value
        # 时长变了：已生成的视频是按旧时长渲染的，必须标记「下游需复核」，
        # 而不是让作者以为老视频还与新时长匹配。
        marked_outdated = False
        if video is not None or image is not None:
            shot.production_outdated = True
            marked_outdated = True
        db.commit()
        db.refresh(shot)
        notices = [
            f"镜头 {shot.shot_index} 时长已从 {previous} 秒改为 {value} 秒",
        ]
        measured = _selected_voice(db, shot.id)[0]
        if measured is not None and measured.duration:
            needed = float(measured.duration) + VOICE_TAIL_PADDING
            if needed > value:
                notices.append(
                    f"该镜配音实测 {float(measured.duration):.1f} 秒，导出时会自动把这一镜"
                    f"拉长到 {round(needed, 3):.1f} 秒以避免截断台词"
                    "（不会截断人声，但成片节奏会比你设定的更长）"
                )
        if marked_outdated:
            notices.append(
                "该镜头已有图片/视频产物，已标记为「下游需复核」；"
                "如需与新时长一致，请重做分镜视频后再快速重合片"
            )
        return {
            "shot_id": shot.id,
            "shot_index": shot.shot_index,
            "action": key,
            "action_label": REWORK_ACTIONS[key],
            "applied": True,
            "previous_duration": previous,
            "duration": int(shot.duration),
            "job": None,
            "notice": "；".join(notices),
            "shot": _shot_summary(db, shot),
        }

    #: 视频重做时实际采用的生成规格来源（档位 / 本地默认），随回执返回，
    #: 让「为什么这次是 1280x720 20 步」有据可查，而不是靠猜。
    video_defaults: dict | None = None

    if key == "image":
        job = image_service.regenerate_shot(
            db, shot.id,
            prompt=prompt,
            negative_prompt=negative_prompt,
            seed=seed,
            steps=steps,
            width=int(width or image_service.DEFAULT_WIDTH),
            height=int(height or image_service.DEFAULT_HEIGHT),
            profile_id=profile_id,
        )
    elif key == "video":
        # 生成规格缺省值必须**跟着档位走**：旧实现把 512/288/8/8 写死，
        # 指定 profile_id="cloud_hq"（生成规格 1280x720 / 24fps / 20 步）却不手填
        # 参数时，会拿本地档的规格去覆盖云端档，轻则成片糊，重则直接撞上
        # video_parameter_issues 的参数越界 400（32 步 vs 上限 40 之类）。
        video_defaults = _video_generation_defaults(profile_id)
        job = video_service.create_job(
            db, shot.id,
            motion_prompt or video_service.DEFAULT_MOTION_PROMPT,
            negative_prompt or video_service.DEFAULT_NEGATIVE_PROMPT,
            seed,
            int(width if width is not None else video_defaults["width"]),
            int(height if height is not None else video_defaults["height"]),
            None,
            int(fps if fps is not None else video_defaults["fps"]),
            int(steps if steps is not None else video_defaults["steps"]),
            profile_id,
        )
    else:  # voice
        job = voice_service.create_job(db, shot.id, text=text, voice=voice)

    notice = (
        f"已为镜头 {shot.shot_index} 创建{REWORK_ACTIONS[key]}任务；"
        "完成后可点「快速重合片」只重渲染这一镜并生成新版本，旧成片保留"
    )
    if video_defaults is not None:
        notice += (
            f"。本次生成规格：{video_defaults['width']}x{video_defaults['height']}"
            f" / {video_defaults['fps']}fps / {video_defaults['steps']} 步"
            f"（来源：{video_defaults['source_label']}）"
        )
    return {
        "shot_id": shot.id,
        "shot_index": shot.shot_index,
        "action": key,
        "action_label": REWORK_ACTIONS[key],
        "applied": True,
        "job": job,
        "video_defaults": video_defaults,
        "notice": notice,
        "shot": _shot_summary(db, shot),
    }


def _video_generation_defaults(profile_id: str | None = None) -> dict:
    """视频重做的**生成规格**缺省值（纯函数）：跟着成套档位走，不再写死本地档。

    为什么必须由档位决定：``video_size`` / ``video_fps`` / ``video_steps`` 是每个
    Profile 逐条登记并校验过的（``cloud_hq`` 是 1280x720 / 24fps / 20 步，
    ``local_dev`` 是 512x288 / 8fps / 8 步）。把缺省值硬编码成 512x288/8/8，
    就会出现「指定云端档却没手填参数 → 实际按本地档规格生成」的静默降级，
    或者直接撞上该档模型的参数区间报 400。

    ``profile_id`` 为 ``None`` 时按当前生效档位（``settings.profile_name``，
    默认 ``local_dev``）解析——与 ``video_generation_service`` 未传档位时的
    回落口径完全一致，因此默认档行为零变化。

    未知档位名会在这里抛中文 400（由 ``get_profile`` 负责），绝不静默退回默认档。
    """
    profile = resolve_profile(profile_id)
    width, height = profile["video_size"]
    name = str(profile.get("profile_name") or profile.get("name") or "")
    is_default = name == DEFAULT_PROFILE_NAME
    return {
        "width": int(width),
        "height": int(height),
        "fps": int(profile["video_fps"]),
        "steps": int(profile["video_steps"]),
        "profile_id": name or None,
        "source": "profile",
        "source_label": (
            f"档位 {name}（{profile.get('label') or name}"
            + ("，默认档" if is_default else "")
            + "）"
        ),
    }


def _shot_summary(db: Session, shot: Shot) -> dict:
    """重做回执里的镜头现状（前端据此就地刷新这一行，不需要整页重载）。"""
    image = _selected_image(db, shot.id)
    video, video_path = _latest_video(db, shot.id)
    voice, voice_path, fell_back = _selected_voice(db, shot.id)
    return {
        "shot_id": shot.id,
        "shot_index": shot.shot_index,
        "duration": int(shot.duration or 0),
        "production_outdated": bool(shot.production_outdated),
        "image_asset_id": image.asset_id if image else None,
        "image_url": _asset_url(image.asset_id) if image else None,
        "video_asset_id": video.asset_id if (video and video_path) else None,
        "video_url": _asset_url(video.asset_id) if (video and video_path) else None,
        "voice_asset_id": voice.asset_id if voice else None,
        "voice_url": _asset_url(voice.asset_id) if voice_path else None,
        "voice_version": voice.version if voice else None,
        "voice_fell_back": fell_back,
    }


__all__ = [
    "MIN_SEGMENT_SECONDS",
    "PROVIDER_NAME",
    "SUBTITLE_MODES",
    "TARGET_TYPE",
    "VOICE_TAIL_PADDING",
    "DEGRADATION_LABELS",
    "REWORK_ACTIONS",
    "SEGMENT_CACHE_DIR",
    "build_manifest",
    "cancel_job",
    "clear_segment_cache",
    "create_job",
    "fast_recompose",
    "get_export",
    "get_export_file",
    "get_export_out",
    "get_episode_timeline",
    "get_export_subtitle",
    "get_job",
    "get_job_out",
    "list_exports",
    "mix_preview",
    "mix_preview_readiness",
    "preflight",
    "release_preview",
    "resolve_bgm_asset",
    "retry_job",
    "rework_shot",
    "run_job",
    "verify_frozen_bgm",
]
