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

import json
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
from app.services import asset_service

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

    for shot in shots:
        planned = max(MIN_SEGMENT_SECONDS, float(shot.duration or 0))
        video, video_path = _latest_video(db, shot.id) if prefer_video else (None, None)
        image, image_path = None, None
        if video_path is None:
            image = _selected_image(db, shot.id)
            image_path = _asset_path(db.get(Asset, image.asset_id)) if image else None

        if video_path is not None:
            source_kind, asset_id, rel_path, video_id = (
                "video", video.asset_id, video_path, video.id,
            )
            video_count += 1
        elif image_path is not None:
            source_kind, asset_id, rel_path, video_id = (
                "image", image.asset_id, image_path, None,
            )
            image_count += 1
            notes.append(
                f"镜头 {shot.shot_index} 还没有分镜视频，使用定稿图片定格 "
                f"{planned:.1f} 秒（生成视频后重新导出即可用上动态）"
            )
        else:
            missing.append(
                {
                    "shot_id": shot.id,
                    "shot_index": shot.shot_index,
                    "reason": "既没有分镜视频，也没有选定的定稿图片",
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

        plan.append(
            {
                "shot_id": shot.id,
                "shot_index": shot.shot_index,
                "scene": shot.scene,
                "action": shot.action,
                "dialogue": shot.dialogue,
                "subtitle": _speaker_line(shot.dialogue),
                "source_kind": source_kind,
                "asset_id": asset_id,
                "rel_path": asset_service.media_relative(rel_path),
                "shot_video_id": video_id,
                "planned_duration": round(planned, 3),
                "segment_duration": round(max(MIN_SEGMENT_SECONDS, segment), 3),
                "voice_id": voice.id if voice else None,
                "voice_version": voice.version if voice else None,
                "voice_duration": voice_duration,
                "voice_rel_path": (
                    asset_service.media_relative(voice_path) if voice_path else None
                ),
            }
        )

    if missing_voice:
        notes.append(
            "本集还有 "
            f"{len(missing_voice)} 个镜头缺配音（镜头 "
            + "、".join(str(item["shot_index"]) for item in missing_voice)
            + "），成片对应片段将没有声音；可用一键补配接口补齐后重新导出"
        )
    return {
        "shots": plan,
        "notes": notes,
        "missing": missing,
        "missing_voice": missing_voice,
        "total_duration": round(sum(item["segment_duration"] for item in plan), 3),
        "video_count": video_count,
        "image_count": image_count,
        "voice_count": voice_count,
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
    return {
        "bgm": bgm,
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
    prefer_video: bool = True,
) -> dict:
    """创建整集导出任务：体检 → 冻结快照 → 入库 → 交给 worker 异步合成。"""
    episode = db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(status_code=404, detail="剧集不存在")

    mode = (subtitle_mode or "burned").strip().lower()
    if mode not in SUBTITLE_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"字幕方式无效，可选值：{'、'.join(SUBTITLE_MODES)}",
        )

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
    checked_width += checked_width % 2
    checked_height += checked_height % 2

    options = {
        "width": checked_width,
        "height": checked_height,
        "fps": checked_fps,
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
        "fade_seconds": settings.ffmpeg_fade_seconds,
        "prefer_video": bool(prefer_video),
        "planned_duration": manifest["total_duration"],
    }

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
        bgm_input=bgm_index,
        subtitle_input=subtitle_index,
        bgm_volume=float(config.get("bgm_volume") or 0.18),
    )
    args += ["-filter_complex", graph, "-map", f"[{video_label}]",
             "-map", f"[{audio_label}]"]
    return args, video_label, audio_label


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
    subtitle_mode: str,
) -> EpisodeExport:
    """把成片搬进 ``deliverables/`` 并写入 ``EpisodeExport``（版本只增不改）。

    版本号由唯一索引兜底：并发导出发生冲突时回滚、换下一个版本号重试，
    绝不覆盖已有成片目录。
    """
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

        weights = _segment_weights(specs)
        total = sum(weights)
        workdir = ff.make_workdir(temp_dir(), prefix=f"export_{job.id[-8:]}_")

        segments: list[Path] = []
        manifest: list[dict] = []
        for index, spec in enumerate(specs):
            if _is_cancelled(db, job_id):
                raise ff.FFmpegCancelled("用户已停止整集合成")
            segment = _render_segment(
                db, job, spec, config, workdir, index,
                font=font, burned=burned, last=(index == len(specs) - 1),
            )
            segments.append(segment)
            manifest.append(
                {
                    **spec,
                    "rendered_segment": segment.name,
                    "material_used": spec["source_kind"],
                }
            )
            # 与渲染期进度共用同一权重口径（镜头时长），避免「镜头间跳变/停滞」。
            # percent=100 表示「本镜已完整渲染完」，即恰好到该镜的累计时长占比。
            _update_progress(
                db, job_id,
                _segment_progress(weights, index, 100.0),
                f"已完成第 {index + 1}/{len(specs)} 个镜头",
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

        export = _save_export(
            db, job, config, manifest, video, srt_path, info, notes, subtitle_mode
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
            f"整集导出完成（v{export.version}，{info.duration:.1f} 秒）"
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


__all__ = [
    "MIN_SEGMENT_SECONDS",
    "PROVIDER_NAME",
    "SUBTITLE_MODES",
    "TARGET_TYPE",
    "VOICE_TAIL_PADDING",
    "build_manifest",
    "cancel_job",
    "create_job",
    "get_export",
    "get_export_file",
    "get_export_out",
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
    "run_job",
    "verify_frozen_bgm",
]
