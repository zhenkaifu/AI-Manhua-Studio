"""镜头音效（SFX）标签解析服务（T16）。

分镜上的 ``sfx_tags``（如 ``["rain", "door"]``）在导出前必须解析成项目
音效库里的**真实音频文件**。解析是只读的：不创建任务、不改任何记录，
导出侧可以把结果（含 ``notes`` / ``cache_key``）冻结进任务快照。

显式降级原则（绝不静默假装有音效）：
    * 标签在项目音效库中没有命中 → ``missing``，附提示
      「未找到标签 rain 对应的音效，请上传或移除该标签」；
    * 命中但文件已被删除 / 移动 → ``file_missing``，提示重新上传；
    * 命中但素材不是音频（历史脏数据）→ ``not_audio``，提示更换素材；
    * 以上全部汇总进 ``notes``，导出物 notes 与前端都直接可见。

空音效库**不是错误**：所有标签显式 ``missing``，接口照常返回 200。

结果按标签字典序排序，且提供 ``cache_key``（标签 + 状态 + 资产 + 文件
指纹的 sha1），导出缓存可以直接拿它做键。
"""

from __future__ import annotations

import hashlib
import json

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.database.models import Asset, Episode, Shot
from app.services import asset_service

#: 解析状态枚举（写进数据库快照 / 前端条件渲染，不是自由文本）。
STATUS_RESOLVED = "resolved"      # 命中音效库且文件可用
STATUS_MISSING = "missing"        # 音效库中没有该标签
STATUS_FILE_MISSING = "file_missing"  # 命中但文件已丢失
STATUS_NOT_AUDIO = "not_audio"    # 命中但素材不是音频

ALL_STATUSES = (STATUS_RESOLVED, STATUS_MISSING, STATUS_FILE_MISSING, STATUS_NOT_AUDIO)

#: 各状态对应的中文提示模板（``{tag}`` 会被替换为实际标签）。
_MESSAGES = {
    STATUS_MISSING: "未找到标签 {tag} 对应的音效，请上传或移除该标签",
    STATUS_FILE_MISSING: "标签 {tag} 对应的音效文件已丢失，请重新上传",
    STATUS_NOT_AUDIO: "标签 {tag} 对应的素材不是音频文件，请更换为音频素材",
}


def load_shot_sfx_tags(shot: Shot | None) -> list[str]:
    """读出镜头登记的音效标签（strip + lower 归一化、跳过空串、去重保序）。

    历史库列可能为 NULL、脏 JSON 或手工写入的混合大小写 / 首尾空白标签
    （如 ``"Door"``、``" rain "``、``"  "``）：
    * 脏 JSON 按空数组兜底，绝不让脏数据把解析接口打成 500；
    * 字符串标签与素材端 :func:`asset_service.parse_sfx_tags`、
      ``episode_service.normalize_sfx_tags`` 保持同一词法口径（``strip().lower()``），
      避免大小写或空白引发假 ``missing`` 与脏 ``cache_key``。
    """
    if shot is None:
        return []
    raw = getattr(shot, "sfx_tags_json", None)
    try:
        data = json.loads(raw) if raw else []
    except Exception:  # pragma: no cover - 脏 JSON 兜底
        return []
    if not isinstance(data, list):
        return []
    tags: list[str] = []
    for item in data:
        if not isinstance(item, str):
            continue
        value = item.strip().lower()
        if value and value not in tags:
            tags.append(value)
    return tags


def _project_sfx_by_tag(db: Session, project_id: str) -> dict[str, Asset]:
    """项目音效库的标签 → 资产映射（一个标签取最新登记的素材）。

    多个素材登记同一标签时按 ``created_at desc, id desc`` 取第一个，
    保证结果确定、可复现，而不是随查询顺序漂移。
    """
    rows = (
        db.query(Asset)
        .filter(
            Asset.project_id == project_id,
            Asset.asset_type == asset_service.SFX_ASSET_TYPE,
        )
        .order_by(Asset.created_at.desc(), Asset.id.desc())
        .all()
    )
    mapping: dict[str, Asset] = {}
    for asset in rows:
        for tag in asset_service.sfx_tags_of(asset):
            mapping.setdefault(tag, asset)
    return mapping


def _resolution_cache_key(items: list[dict]) -> str:
    """解析结果的稳定指纹：标签 + 状态 + 资产 + 文件大小。

    供导出缓存做键：同一镜头在音效库与文件不变时键不变；重新上传、
    换文件、改标签都会改变键，缓存随之失效。
    """
    fingerprint = json.dumps(
        [
            [
                item["tag"],
                item["status"],
                item["asset_id"],
                item["file_path"],
                item["file_size"],
            ]
            for item in items
        ],
        ensure_ascii=False,
    )
    return hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()


def _item(
    tag: str,
    status: str,
    asset: Asset | None,
    file_size: int | None,
    *,
    message: str | None = None,
) -> dict:
    resolved_message = message
    if resolved_message is None:
        template = _MESSAGES.get(status)
        resolved_message = template.format(tag=tag) if template else None
    return {
        "tag": tag,
        "status": status,
        "asset_id": asset.id if asset is not None else None,
        "file_path": asset.file_path if asset is not None else None,
        "mime_type": asset.mime_type if asset is not None else None,
        "file_size": file_size,
        "message": resolved_message,
    }


def resolve_shot_sfx(db: Session, shot: Shot) -> dict:
    """把一个镜头的 ``sfx_tags`` 解析成音效库命中结果（只读）。

    返回结构::

        {
          "shot_id", "shot_index", "tags": [...],          # 按标签排序
          "items": [ {"tag", "status", "asset_id", "file_path",
                      "mime_type", "file_size", "message"} ],
          "resolved_count", "missing_count",
          "file_missing_count", "not_audio_count",
          "unresolved_count", "ok", "notes", "cache_key",
        }

    ``ok`` 只在「没有标签」或「全部命中且文件可用」时为 True；任何
    missing / file_missing / not_audio 都会让 ``ok=False`` 并在 ``notes``
    里给出逐标签的可操作中文提示。
    """
    tags = sorted(load_shot_sfx_tags(shot))
    episode = db.get(Episode, shot.episode_id) if shot.episode_id else None
    project_id = episode.project_id if episode is not None else ""
    by_tag = _project_sfx_by_tag(db, project_id)

    items: list[dict] = []
    notes: list[str] = []
    counts = {status: 0 for status in ALL_STATUSES}
    for tag in tags:
        asset = by_tag.get(tag)
        if asset is None:
            status = STATUS_MISSING
            item = _item(tag, status, None, None)
        elif not (asset.mime_type or "").lower().startswith("audio/"):
            # 上传白名单保证新素材一定是音频；这里防的是历史脏数据。
            status = STATUS_NOT_AUDIO
            item = _item(tag, status, asset, None)
        else:
            invalid_path_message: str | None = None
            try:
                path = asset_service.resolve_asset_file(asset, require_exists=True)
            except HTTPException:
                # 只读解析接口不得被单条历史脏路径（如 ../ 越界）打成 400
                # 而阻塞其余正常标签：降级为 file_missing 并附明确中文提示。
                path = None
                invalid_path_message = (
                    f"标签 {tag} 对应的音效文件路径无效或已丢失，请重新上传"
                )
            if path is None:
                status = STATUS_FILE_MISSING
                item = _item(
                    tag, status, asset, None, message=invalid_path_message
                )
            else:
                status = STATUS_RESOLVED
                item = _item(
                    tag, status, asset, asset_service.media_storage().size(path)
                )
        counts[status] += 1
        if item["message"]:
            notes.append(item["message"])
        items.append(item)

    unresolved = counts[STATUS_MISSING] + counts[STATUS_FILE_MISSING] + counts[STATUS_NOT_AUDIO]
    return {
        "shot_id": shot.id,
        "shot_index": shot.shot_index,
        "tags": tags,
        "items": items,
        "resolved_count": counts[STATUS_RESOLVED],
        "missing_count": counts[STATUS_MISSING],
        "file_missing_count": counts[STATUS_FILE_MISSING],
        "not_audio_count": counts[STATUS_NOT_AUDIO],
        "unresolved_count": unresolved,
        "ok": unresolved == 0,
        "notes": notes,
        "cache_key": _resolution_cache_key(items),
    }


def resolve_episode_sfx(db: Session, episode_id: str) -> dict:
    """整集所有镜头的音效解析结果（按镜头号排序，只读）。

    导出前体检 / 导出 notes 汇总用；单个镜头的结构见
    :func:`resolve_shot_sfx`。
    """
    shots = (
        db.query(Shot)
        .filter(Shot.episode_id == episode_id)
        .order_by(Shot.shot_index, Shot.id)
        .all()
    )
    resolutions = [resolve_shot_sfx(db, shot) for shot in shots]
    notes = [note for resolution in resolutions for note in resolution["notes"]]
    return {
        "episode_id": episode_id,
        "shots": resolutions,
        "ok": all(resolution["ok"] for resolution in resolutions),
        "unresolved_count": sum(r["unresolved_count"] for r in resolutions),
        "notes": notes,
    }


__all__ = [
    "ALL_STATUSES",
    "STATUS_FILE_MISSING",
    "STATUS_MISSING",
    "STATUS_NOT_AUDIO",
    "STATUS_RESOLVED",
    "load_shot_sfx_tags",
    "resolve_episode_sfx",
    "resolve_shot_sfx",
]
