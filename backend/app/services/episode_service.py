import json
import uuid
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.paths import SCOPE_OUTPUT, TraversalPathError, get_storage
from app.database.models import Episode, Shot
from app.schemas.episode import EpisodeImport

# 注意：``get_storage(SCOPE_OUTPUT)`` 必须在使用时调用，不能在模块加载期取成
# 常量——否则测试无法把剧本 JSON 重定向到 tmp_path，会污染作者真实 output/。
# 业务层也不再自己拼接 ``output_dir()``：落盘与解析都交给存储抽象，迁到对象
# 存储（S3/OSS）时只换后端实现，这里一行都不用改。

#: 剧本 JSON 在 ``SCOPE_OUTPUT`` 里的相对 key 前缀（历史文件为 ``episode_*.json``）。
SCRIPT_JSON_SUBDIR = "scripts"


def _shot_out(s: Shot) -> dict:
    return {
        "id": s.id,
        "episode_id": s.episode_id,
        "shot_index": s.shot_index,
        "duration": s.duration,
        "scene": s.scene,
        "camera": s.camera,
        "characters": json.loads(s.characters_json or "[]"),
        "action": s.action,
        "dialogue": s.dialogue,
        "visual_prompt": s.visual_prompt,
        "custom_prompt": s.custom_prompt,
        "custom_negative_prompt": s.custom_negative_prompt,
        "production_outdated": s.production_outdated,
    }


def _episode_out(db: Session, e: Episode, *, include_shots: bool = False) -> dict:
    """剧集摘要。

    ``include_shots=True`` 时附带按 ``shot_index`` 排序的分镜明细，供
    「新建/导入剧集」这类立刻要操作镜头的入口直接使用；列表接口不查分镜，
    保持原有的轻量返回（``shots`` 为空列表）。
    """
    shots = (
        db.query(Shot)
        .filter(Shot.episode_id == e.id)
        .order_by(Shot.shot_index)
        .all()
    )
    return {
        "id": e.id,
        "project_id": e.project_id,
        "episode_number": e.episode_number,
        "title": e.title,
        "summary": e.summary,
        "plan": json.loads(e.plan_json or "{}"),
        "shot_count": len(shots),
        "total_duration": sum(s.duration for s in shots),
        "shots": [_shot_out(s) for s in shots] if include_shots else [],
        "created_at": e.created_at,
    }


def list_episodes(db: Session, project_id: str) -> list[dict]:
    rows = (
        db.query(Episode)
        .filter(Episode.project_id == project_id)
        .order_by(Episode.created_at)
        .all()
    )
    return [_episode_out(db, e) for e in rows]


def get_episode(db: Session, episode_id: str) -> Episode:
    e = db.get(Episode, episode_id)
    if not e:
        raise HTTPException(status_code=404, detail="剧集不存在")
    return e


def get_episode_detail(db: Session, episode_id: str) -> dict:
    e = get_episode(db, episode_id)
    return _episode_out(db, e, include_shots=True)


def save_episode(
    db: Session,
    project_id: str,
    data: EpisodeImport,
    json_payload: dict | None = None,
) -> dict:
    """把一集剧本（含分镜）写入数据库，同时保留 Phase 1 的 JSON 文件。"""
    e = Episode(
        project_id=project_id,
        episode_number=data.episode,
        title=data.title,
        summary=data.summary,
        source_novel=(data.source_novel or "")[:500] or None,
    )
    db.add(e)
    db.flush()

    for shot in data.shots:
        db.add(
            Shot(
                episode_id=e.id,
                shot_index=shot.id,
                duration=shot.duration,
                scene=shot.scene,
                camera=shot.camera,
                characters_json=json.dumps(shot.characters, ensure_ascii=False),
                action=shot.action,
                dialogue=shot.dialogue,
                visual_prompt=shot.visual_prompt,
            )
        )

    # 保留原始 JSON 文件（Phase 1 的既有行为）：落盘只走存储抽象，
    # 库里只存相对 key，避免把「本地磁盘绝对路径」写进业务数据。
    file_id = uuid.uuid4().hex[:8]
    rel_key = f"{SCRIPT_JSON_SUBDIR}/episode_{data.episode:03d}_{file_id}.json"
    payload = json_payload if json_payload is not None else data.model_dump()
    get_storage(SCOPE_OUTPUT).write_text(
        rel_key, json.dumps(payload, ensure_ascii=False, indent=2)
    )
    e.json_path = rel_key

    db.commit()
    db.refresh(e)
    # 回传落库后的分镜（含真实 shot id），调用方可立即据此配音/生图。
    return _episode_out(db, e, include_shots=True)


def _locate_legacy_json(storage, absolute: Path) -> Path:
    """历史绝对路径 → 当前输出根内的真实路径（越界则抛 :class:`TraversalPathError`）。

    规则：**只认落在当前输出根之内的绝对路径**。若作者换过机器 / 挪过
    ``output`` 目录，则按文件名在当前输出根（含 ``scripts/`` 子目录）里再找一次，
    找到就用新的位置——既救活历史数据，又绝不允许 ``json_path`` 变成读取
    ``output/`` 之外任意文件的把手。
    """
    root = Path(storage.root).expanduser().resolve()
    resolved = absolute.expanduser().resolve()
    if resolved == root or root in resolved.parents:
        return resolved
    for candidate in (root / resolved.name, root / SCRIPT_JSON_SUBDIR / resolved.name):
        if candidate.is_file():
            return candidate
    raise TraversalPathError("剧本 JSON 路径超出输出根目录，已拒绝该请求")


def resolve_episode_json_path(episode: Episode) -> Path | None:
    """把 ``Episode.json_path`` 解析成真实文件路径，兼容历史绝对路径记录。

    为什么要单独一个函数：
        * 本轮起新写入的是 ``scripts/episode_001_ab12cd34.json`` 这样的**相对 key**
          （存储抽象说了算，迁对象存储后仍可用），业务层不再拼 ``output_dir()``；
        * 库里还留着早期版本的**绝对路径**（``<项目根>/output/episode_*.json``），
          作者的历史项目必须还能打开，不能因为换了存储抽象就把老数据判死。

    返回与异常契约（供 API 直接透传，绝不让异常堆栈冒成 500）：
        * 文件存在 → 真实 ``Path``；
        * ``json_path`` 为空 → ``None``（调用方按「本集没有剧本快照」处理）；
        * 路径越界（``..`` / 根外绝对路径）→ 中文 ``HTTPException(400)``；
        * 记录存在但文件已丢失 → 中文 ``HTTPException(404)``。
    """
    raw = (episode.json_path or "").strip()
    if not raw:
        return None
    storage = get_storage(SCOPE_OUTPUT)
    key = Path(raw).as_posix()
    try:
        if Path(key).is_absolute():
            path = _locate_legacy_json(storage, Path(key))
        else:
            path = storage.path(key)
    except TraversalPathError as exc:
        raise HTTPException(
            status_code=400, detail=f"剧本 JSON 路径无效：{exc}"
        ) from None
    if not storage.exists(path):
        raise HTTPException(
            status_code=404, detail="剧本 JSON 文件已丢失，请重新生成或重新导入该集"
        )
    return path


def get_shot(db: Session, shot_id: str) -> Shot:
    s = db.get(Shot, shot_id)
    if not s:
        raise HTTPException(status_code=404, detail="分镜不存在")
    return s


def get_shot_out(db: Session, shot_id: str) -> dict:
    return _shot_out(get_shot(db, shot_id))
