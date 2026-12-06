"""「小说直出」全自动编排器（Autopilot）核心服务。

把「小说原文 / 文档 -> Story Bible -> 剧集规划 -> 单集剧本 -> 关键资产与参考图
-> 分镜 -> 逐镜定稿图 -> 逐镜配音与时长同步 -> 逐镜动画视频 -> 整集导出 MP4」
串成一条**可观测、可取消、可断点续跑、可重启恢复**的 10 步流水线。

架构红线（对应 AGENTS.md 与 T7 防死锁约束）：
    1. **不占串行队列**：编排协程运行在 ``generation_worker`` 的独立
       ``asyncio.Task`` 通道（``_autopilot_tasks``）里，通过现有
       ``image_generation_service`` / ``voice_generation_service`` /
       ``video_generation_service`` / ``episode_export_service`` 把耗时子任务
       投递到 ``generation_worker._queue``，随后异步轮询 ``GenerationJob``
       终态——编排协程绝不阻塞串行队列，因此等待子任务永不死锁；
    2. **不持有跨 await 的 DB 会话**：每次读写状态打开短生命周期的
       ``SessionLocal()``，提交后立即关闭，避免 SQLite 锁库或会话过期；
    3. **冻结 Profile 快照**：创建 ``AutopilotRun`` 时调用
       ``profiles.freeze_profile_snapshot`` 深拷贝并持久化到
       ``profile_snapshot_json``，未知档位直接 400，排队期间切档不漂移；
    4. **真断点续跑**：``steps_json`` 里已 ``completed`` 的步骤在 ``resume_run``
       或服务重启恢复时直接跳过；逐镜步骤（出图 / 配音 / 视频）还会跳过已有
       定稿产物的镜头，不白烧算力、不覆盖作者已确认的历史版本；
    5. **保留作者原文**：所有上传或粘贴的小说原文都会完整保存到 Stage 1
       与 Stage 3，绝不截断成摘要。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core import profiles
from app.database import connection as db_connection
from app.database.models import (
    AUTOPILOT_TERMINAL_STATUSES,
    AutopilotRun,
    Character,
    Episode,
    EpisodeExport,
    GenerationJob,
    ProductionState,
    Project,
    Prop,
    Scene,
    Shot,
    ShotImage,
    ShotVideo,
    ShotVoice,
)
from app.schemas.project import ProjectCreate
from app.services import (
    episode_export_service,
    episode_service,
    image_generation_service,
    production_service,
    project_service,
    video_generation_service,
    voice_generation_service,
    workflow_service,
)

#: 10 步全自动流水线的唯一顺序定义（key, 中文名称）。
AUTOPILOT_STEPS: tuple[tuple[str, str], ...] = (
    ("ingest_novel", "导入小说与解析章节"),
    ("story_bible", "整理故事设定"),
    ("episode_plan", "生成剧集规划"),
    ("script", "改编单集剧本"),
    ("assets", "提取关键资产与参考图"),
    ("storyboard", "生成分镜脚本"),
    ("shot_images", "逐镜生成与定稿图片"),
    ("shot_voices", "逐镜生成角色配音"),
    ("shot_videos", "逐镜动画化生成视频"),
    ("export_episode", "整集合成与导出成片"),
)
AUTOPILOT_STEP_KEYS: tuple[str, ...] = tuple(key for key, _ in AUTOPILOT_STEPS)

#: 轮询子 GenerationJob 状态的间隔（秒）；测试可 monkeypatch 加速。
JOB_POLL_INTERVAL_SECONDS: float = 0.25

#: 单个子 GenerationJob 的默认最长等待时间（秒）。
DEFAULT_JOB_TIMEOUT_SECONDS: float = 3600.0


class _RunCancelled(Exception):
    """内部控制流信号：当前 AutopilotRun 已被用户取消。"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _open_session() -> Session:
    """动态获取 ``SessionLocal``，确保测试隔离替换 ``connection.SessionLocal`` 生效。"""
    return db_connection.SessionLocal()


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _step_out(
    key: str,
    label: str,
    *,
    status: str = "pending",
    started_at: str | None = None,
    finished_at: str | None = None,
    duration_seconds: float | None = None,
    summary: str | None = None,
    artifacts: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """构造单步状态字典（同时用于持久化 ``steps_json`` 与 API 响应）。"""
    return {
        "key": key,
        "label": label,
        "status": status,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": duration_seconds,
        "summary": summary,
        "artifacts": dict(artifacts or {}),
        "error": error,
    }


def initial_steps(completed_keys: set[str] | None = None) -> list[dict[str, Any]]:
    """初始化 10 步状态列表；``completed_keys`` 中的步骤标记为已完成（复用上游产物）。"""
    done = completed_keys or set()
    now_iso = _iso(utcnow())
    steps: list[dict[str, Any]] = []
    for key, label in AUTOPILOT_STEPS:
        if key in done:
            steps.append(
                _step_out(
                    key,
                    label,
                    status="completed",
                    started_at=now_iso,
                    finished_at=now_iso,
                    duration_seconds=0.0,
                    summary="复用项目已有上游产物",
                )
            )
        else:
            steps.append(_step_out(key, label))
    return steps


def _parse_steps(raw: str | None) -> list[dict[str, Any]]:
    """安全反序列化 ``steps_json``，并自动补齐缺失的固定步骤。"""
    try:
        loaded = json.loads(raw or "[]")
    except (TypeError, ValueError):
        loaded = []
    by_key = {
        str(item.get("key")): item
        for item in loaded
        if isinstance(item, dict) and item.get("key")
    }
    normalized: list[dict[str, Any]] = []
    for key, label in AUTOPILOT_STEPS:
        item = by_key.get(key)
        if item is None:
            normalized.append(_step_out(key, label))
        else:
            normalized.append(
                _step_out(
                    key,
                    str(item.get("label") or label),
                    status=str(item.get("status") or "pending"),
                    started_at=item.get("started_at"),
                    finished_at=item.get("finished_at"),
                    duration_seconds=item.get("duration_seconds"),
                    summary=item.get("summary"),
                    artifacts=item.get("artifacts") if isinstance(item.get("artifacts"), dict) else {},
                    error=item.get("error"),
                )
            )
    return normalized


def _parse_snapshot(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def run_out(run: AutopilotRun) -> dict[str, Any]:
    """序列化 ``AutopilotRun`` 为面向前端与 API 的标准字典。"""
    steps = _parse_steps(run.steps_json)
    completed_steps = sum(1 for item in steps if item["status"] == "completed")
    return {
        "id": run.id,
        "project_id": run.project_id,
        "episode_id": run.episode_id,
        "profile_id": run.profile_id,
        "profile_snapshot": _parse_snapshot(run.profile_snapshot_json),
        "status": run.status,
        "current_step": run.current_step,
        "steps": steps,
        "completed_steps": completed_steps,
        "total_steps": len(steps),
        "current_shot_index": run.current_shot_index,
        "total_shots": run.total_shots,
        "export_id": run.export_id,
        "error_message": run.error_message,
        "created_at": _iso(run.created_at),
        "updated_at": _iso(run.updated_at),
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
    }


def get_run(db: Session, run_id: str) -> AutopilotRun:
    run = db.get(AutopilotRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"全自动运行不存在：{run_id}")
    return run


def get_run_out(db: Session, run_id: str) -> dict[str, Any]:
    return run_out(get_run(db, run_id))


def list_runs(
    db: Session,
    *,
    project_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    query = db.query(AutopilotRun)
    if project_id:
        query = query.filter(AutopilotRun.project_id == project_id)
    if status:
        query = query.filter(AutopilotRun.status == status)
    total = query.count()
    rows = (
        query.order_by(AutopilotRun.created_at.desc(), AutopilotRun.id.desc())
        .limit(max(1, min(int(limit), 200)))
        .all()
    )
    return {
        "runs": [run_out(row) for row in rows],
        "total": total,
    }


def _ensure_no_active_run(
    db: Session,
    project_id: str,
    episode_id: str | None = None,
) -> None:
    """防止同一项目/剧集并排启动两个活跃编排导致产物互相覆盖。"""
    query = db.query(AutopilotRun).filter(
        AutopilotRun.project_id == project_id,
        AutopilotRun.status.in_(["pending", "running"]),
    )
    if episode_id:
        query = query.filter(
            (AutopilotRun.episode_id == episode_id) | (AutopilotRun.episode_id.is_(None))
        )
    existing = query.first()
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail=f"该项目已有进行中的全自动编排任务（{existing.id}），请等待完成或先取消后再启动",
        )


def start_run(
    db: Session,
    *,
    novel_text: str,
    project_name: str | None = None,
    novel_name: str | None = None,
    project_id: str | None = None,
    episode_id: str | None = None,
    visual_style: str | None = None,
    profile_id: str | None = None,
    enqueue: bool = True,
) -> dict[str, Any]:
    """从小说正文启动一条新的「小说直出」全自动编排运行。

    流程：
        1. 校验小说正文非空、校验并冻结 Profile 快照（未知档位直接 400）；
        2. 新建或复用 ``Project``，完整保存小说原文到 Stage 1 与 Stage 3；
        3. 创建 ``AutopilotRun``（10 步初始状态）并落库；
        4. 通过 ``generation_worker.enqueue_autopilot`` 投递到独立 Task 通道。
    """
    cleaned = (novel_text or "").replace("\r\n", "\r").replace("\r", "\n").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="小说内容不能为空，请粘贴或上传小说正文")

    # 校验并冻结 Profile 快照：未知档位立刻 400，绝不静默降级
    snapshot = profiles.freeze_profile_snapshot(profile_id)
    frozen_profile_id = str(snapshot.get("name") or profile_id or profiles.DEFAULT_PROFILE_NAME)

    resolved_novel_name = (novel_name or project_name or "未命名小说").strip() or "未命名小说"
    parsed_novel = production_service.parse_novel(cleaned, resolved_novel_name)

    if project_id:
        project = project_service.get_project(db, project_id)
        _ensure_no_active_run(db, project.id, episode_id)
    else:
        resolved_project_name = (project_name or resolved_novel_name).strip() or "未命名漫剧项目"
        create_payload = ProjectCreate(
            name=resolved_project_name,
            description="由小说直出全自动编排器（Autopilot）创建",
            visual_style=(visual_style or "Chinese 2.5D Donghua").strip() or "Chinese 2.5D Donghua",
        )
        project = project_service.create_project(db, create_payload)

    target_episode_id: str | None = None
    if episode_id:
        ep = episode_service.get_episode(db, episode_id)
        if ep.project_id != project.id:
            raise HTTPException(status_code=400, detail="指定的剧集不属于当前项目")
        target_episode_id = ep.id

    # 原文完整保留到 Stage 1（故事设定）和 Stage 3（小说章节）
    stage1_state = workflow_service.get_state(db, project.id, 1)
    stage1_data = workflow_service.content(stage1_state)
    if not str(stage1_data.get("original_text", "")).strip():
        stage1_data = {
            **stage1_data,
            "original_text": cleaned,
            "source_document": {
                "name": resolved_novel_name,
                "character_count": len(cleaned),
            },
        }
        workflow_service.save_content(
            db, project.id, 1, stage1_data, note="Autopilot 导入小说原文"
        )

    project.novel_name = resolved_novel_name
    db.commit()
    workflow_service.save_content(
        db, project.id, 3, {"novel": parsed_novel}, note="Autopilot 导入小说章节"
    )

    run = AutopilotRun(
        project_id=project.id,
        episode_id=target_episode_id,
        profile_id=frozen_profile_id,
        profile_snapshot_json=json.dumps(snapshot, ensure_ascii=False),
        status="pending",
        current_step=AUTOPILOT_STEPS[0][0],
        steps_json=json.dumps(initial_steps(), ensure_ascii=False),
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    if enqueue:
        from app.workers import generation_worker

        generation_worker.enqueue_autopilot(run.id)

    return run_out(run)


def _select_next_episode(
    db: Session,
    project: Project,
    *,
    episode_id: str | None = None,
    novel_text: str | None = None,
) -> Episode:
    """定位或创建「下一集」要制作的 Episode。"""
    if episode_id:
        ep = episode_service.get_episode(db, episode_id)
        if ep.project_id != project.id:
            raise HTTPException(status_code=400, detail="指定的剧集不属于当前项目")
        return ep

    episodes = (
        db.query(Episode)
        .filter(Episode.project_id == project.id)
        .order_by(Episode.episode_number.asc(), Episode.created_at.asc())
        .all()
    )

    # 先找尚未产出整集导出（EpisodeExport）的第一集
    exported_ids = {
        row[0]
        for row in db.query(EpisodeExport.episode_id)
        .filter(EpisodeExport.project_id == project.id)
        .distinct()
        .all()
    }
    for ep in episodes:
        if ep.id not in exported_ids:
            return ep

    # 已有剧集都已导出：若提供了新小说正文，创建下一集并追加章节
    cleaned = (novel_text or "").replace("\r\n", "\r").replace("\r", "\n").strip()
    if cleaned:
        next_num = (max((ep.episode_number for ep in episodes), default=0)) + 1
        ep = Episode(
            project_id=project.id,
            episode_number=next_num,
            title=f"第 {next_num} 集",
            source_novel=cleaned,
        )
        db.add(ep)
        db.commit()
        db.refresh(ep)
        return ep

    # 否则尝试从 Stage 2 规划同步可能尚未建表的剧集
    stage2_state = workflow_service.get_state(db, project.id, 2, create=False)
    if stage2_state is not None:
        plan = workflow_service.content(stage2_state)
        if isinstance(plan.get("episodes"), list) and plan["episodes"]:
            production_service.sync_plan_episodes(db, project.id, plan)
            refreshed = (
                db.query(Episode)
                .filter(Episode.project_id == project.id)
                .order_by(Episode.episode_number.asc(), Episode.created_at.asc())
                .all()
            )
            for ep in refreshed:
                if ep.id not in exported_ids:
                    return ep

    raise HTTPException(
        status_code=409,
        detail="该项目规划的剧集已全部完成导出，请补充新的剧集规划或传入下一集小说正文后再启动",
    )


def start_next_episode(
    db: Session,
    project_id: str,
    *,
    episode_id: str | None = None,
    novel_text: str | None = None,
    profile_id: str | None = None,
    enqueue: bool = True,
) -> dict[str, Any]:
    """对已有项目启动下一集的全自动制作，自动复用项目级 Story Bible / 规划。"""
    project = project_service.get_project(db, project_id)

    # 若未显式传 profile_id，沿用该项目最近一次 AutopilotRun 的档位（否则走系统默认）
    effective_profile_id = profile_id
    if not effective_profile_id:
        last_run = (
            db.query(AutopilotRun)
            .filter(AutopilotRun.project_id == project.id)
            .order_by(AutopilotRun.created_at.desc(), AutopilotRun.id.desc())
            .first()
        )
        if last_run and last_run.profile_id:
            effective_profile_id = last_run.profile_id

    snapshot = profiles.freeze_profile_snapshot(effective_profile_id)
    frozen_profile_id = str(snapshot.get("name") or effective_profile_id or profiles.DEFAULT_PROFILE_NAME)

    target_episode = _select_next_episode(
        db, project, episode_id=episode_id, novel_text=novel_text
    )
    _ensure_no_active_run(db, project.id, target_episode.id)

    # 如果传了新正文，保留并更新到 Stage 3 章节中（不丢失既有章节）
    cleaned = (novel_text or "").replace("\r\n", "\r").replace("\r", "\n").strip()
    if cleaned:
        stage3 = workflow_service.get_state(db, project.id, 3)
        stage3_data = workflow_service.content(stage3)
        parsed = production_service.parse_novel(cleaned, project.novel_name or project.name)
        existing_novel = stage3_data.get("novel")
        if isinstance(existing_novel, dict) and isinstance(existing_novel.get("chapters"), list):
            base_idx = len(existing_novel["chapters"])
            for offset, ch in enumerate(parsed["chapters"], 1):
                ch["id"] = f"chapter_{base_idx + offset:03d}"
            existing_novel["chapters"].extend(parsed["chapters"])
            existing_novel["text"] = (existing_novel.get("text") or "") + "\n\n" + cleaned
            existing_novel["character_count"] = len(existing_novel["text"])
            workflow_service.save_content(
                db, project.id, 3, {"novel": existing_novel}, note="Autopilot 追加下一集原文"
            )
        else:
            workflow_service.save_content(
                db, project.id, 3, {"novel": parsed}, note="Autopilot 导入下一集原文"
            )

    # 项目级已完成的前置步骤在下一集中可直接复用，跳过重复跑 LLM
    completed_keys: set[str] = set()
    stage3_state = workflow_service.get_state(db, project.id, 3, create=False)
    if stage3_state is not None and workflow_service.content(stage3_state).get("novel"):
        completed_keys.add("ingest_novel")
    stage1_state = workflow_service.get_state(db, project.id, 1, create=False)
    if stage1_state is not None and isinstance(
        workflow_service.content(stage1_state).get("story_bible"), dict
    ):
        completed_keys.add("story_bible")
    stage2_state = workflow_service.get_state(db, project.id, 2, create=False)
    if stage2_state is not None and workflow_service.content(stage2_state).get("episodes"):
        completed_keys.add("episode_plan")

    steps = initial_steps(completed_keys=completed_keys)
    first_pending = next((s["key"] for s in steps if s["status"] != "completed"), AUTOPILOT_STEPS[0][0])

    run = AutopilotRun(
        project_id=project.id,
        episode_id=target_episode.id,
        profile_id=frozen_profile_id,
        profile_snapshot_json=json.dumps(snapshot, ensure_ascii=False),
        status="pending",
        current_step=first_pending,
        steps_json=json.dumps(steps, ensure_ascii=False),
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    if enqueue:
        from app.workers import generation_worker

        generation_worker.enqueue_autopilot(run.id)

    return run_out(run)


def cancel_run(db: Session, run_id: str) -> dict[str, Any]:
    """取消一个 pending/running 的 AutopilotRun，同时取消其后台 Task 与关联活跃子任务。"""
    run = get_run(db, run_id)
    if run.status in AUTOPILOT_TERMINAL_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"该全自动运行已处于终态（{run.status}），无法取消",
        )

    now = utcnow()
    now_iso = _iso(now)
    steps = _parse_steps(run.steps_json)
    for step in steps:
        if step["status"] == "running":
            step["status"] = "cancelled"
            step["finished_at"] = now_iso
            step["error"] = "用户取消运行"

    run.status = "cancelled"
    run.error_message = "用户取消运行"
    run.finished_at = now
    run.steps_json = json.dumps(steps, ensure_ascii=False)

    # 联级取消该项目/剧集下仍在排队或运行中的子 GenerationJob
    job_query = db.query(GenerationJob).filter(
        GenerationJob.project_id == run.project_id,
        GenerationJob.status.in_(["pending", "running"]),
    )
    if run.episode_id:
        job_query = job_query.filter(
            (GenerationJob.episode_id == run.episode_id) | (GenerationJob.episode_id.is_(None))
        )
    for job in job_query.all():
        job.status = "cancelled"
        job.progress_message = "已随 Autopilot 取消"
        job.completed_at = now

    db.commit()
    db.refresh(run)

    from app.workers import generation_worker

    generation_worker.cancel_autopilot(run.id)
    return run_out(run)


def resume_run(db: Session, run_id: str, *, enqueue: bool = True) -> dict[str, Any]:
    """从断点恢复一个失败或取消的 AutopilotRun（已完成步骤直接跳过）。"""
    run = get_run(db, run_id)
    if run.status in ("pending", "running"):
        raise HTTPException(status_code=409, detail="该全自动运行仍在进行中，无需恢复")
    if run.status == "completed":
        raise HTTPException(status_code=409, detail="该全自动运行已完成，无需恢复")

    _ensure_no_active_run(db, run.project_id, run.episode_id)

    steps = _parse_steps(run.steps_json)
    next_step_key: str | None = None
    for step in steps:
        if step["status"] == "completed":
            continue
        step["status"] = "pending"
        step["started_at"] = None
        step["finished_at"] = None
        step["duration_seconds"] = None
        step["error"] = None
        if next_step_key is None:
            next_step_key = step["key"]

    run.status = "pending"
    run.current_step = next_step_key
    run.error_message = None
    run.finished_at = None
    run.steps_json = json.dumps(steps, ensure_ascii=False)
    db.commit()
    db.refresh(run)

    if enqueue:
        from app.workers import generation_worker

        generation_worker.enqueue_autopilot(run.id)

    return run_out(run)


# ------------------------------------------------------------ 运行期状态辅助


def _is_cancelled_in_db(run_id: str) -> bool:
    db = _open_session()
    try:
        run = db.get(AutopilotRun, run_id)
        return run is None or run.status == "cancelled"
    finally:
        db.close()


def _check_not_cancelled(run_id: str) -> None:
    if _is_cancelled_in_db(run_id):
        raise _RunCancelled("运行已取消")


def _update_run_fields(run_id: str, **fields: Any) -> None:
    db = _open_session()
    try:
        run = db.get(AutopilotRun, run_id)
        if run is None:
            return
        for key, value in fields.items():
            setattr(run, key, value)
        db.commit()
    finally:
        db.close()


def _update_step(
    run_id: str,
    step_key: str,
    *,
    status: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    duration_seconds: float | None = None,
    summary: str | None = None,
    artifacts: dict[str, Any] | None = None,
    error: str | None = None,
    current_shot_index: int | None = None,
    total_shots: int | None = None,
    episode_id: str | None = None,
    export_id: str | None = None,
) -> None:
    db = _open_session()
    try:
        run = db.get(AutopilotRun, run_id)
        if run is None:
            return
        steps = _parse_steps(run.steps_json)
        for step in steps:
            if step["key"] != step_key:
                continue
            if status is not None:
                step["status"] = status
            if started_at is not None:
                step["started_at"] = started_at
            if finished_at is not None:
                step["finished_at"] = finished_at
            if duration_seconds is not None:
                step["duration_seconds"] = duration_seconds
            if summary is not None:
                step["summary"] = summary
            if artifacts is not None:
                step["artifacts"] = artifacts
            if error is not None or status in ("running", "completed"):
                step["error"] = error
            break
        run.steps_json = json.dumps(steps, ensure_ascii=False)
        run.current_step = step_key
        if current_shot_index is not None:
            run.current_shot_index = current_shot_index
        if total_shots is not None:
            run.total_shots = total_shots
        if episode_id is not None:
            run.episode_id = episode_id
        if export_id is not None:
            run.export_id = export_id
        db.commit()
    finally:
        db.close()


async def wait_for_job(
    run_id: str,
    job_id: str,
    *,
    poll_interval: float | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """在独立 Autopilot Task 中异步等待单个 ``GenerationJob`` 到达终态。

    绝不在等待期间持有 DB Session，也不占用 ``generation_worker._queue``；
    当用户取消 ``AutopilotRun`` 时，立即把仍在排队/运行中的子任务也置为取消。
    """
    interval = JOB_POLL_INTERVAL_SECONDS if poll_interval is None else max(0.005, float(poll_interval))
    timeout = DEFAULT_JOB_TIMEOUT_SECONDS if timeout_seconds is None else float(timeout_seconds)
    deadline = time.monotonic() + timeout

    while True:
        db = _open_session()
        try:
            run = db.get(AutopilotRun, run_id)
            job = db.get(GenerationJob, job_id)
            if run is None or run.status == "cancelled":
                if job is not None and job.status in ("pending", "running"):
                    job.status = "cancelled"
                    job.progress_message = "已随 Autopilot 取消"
                    job.completed_at = utcnow()
                    db.commit()
                raise _RunCancelled("运行已取消")
            if job is None:
                raise RuntimeError(f"子生成任务不存在：{job_id}")
            if job.status == "completed":
                return {
                    "id": job.id,
                    "status": job.status,
                    "target_type": job.target_type,
                    "target_id": job.target_id,
                    "result_asset_id": job.result_asset_id,
                }
            if job.status == "failed":
                detail = (job.error_message or "").strip() or "子任务执行失败"
                raise RuntimeError(f"子任务 {job.id}（{job.target_type}）失败：{detail}")
            if job.status == "cancelled":
                raise _RunCancelled(f"子任务 {job.id} 已被取消")
        finally:
            db.close()

        if time.monotonic() >= deadline:
            raise TimeoutError(f"等待子任务 {job_id} 超时（>{int(timeout)} 秒）")

        await asyncio.sleep(interval)


# ------------------------------------------------------------ 10 步执行器


def _load_run_context(run_id: str) -> dict[str, Any]:
    db = _open_session()
    try:
        run = db.get(AutopilotRun, run_id)
        if run is None:
            raise RuntimeError(f"全自动运行不存在：{run_id}")
        return {
            "run_id": run.id,
            "project_id": run.project_id,
            "episode_id": run.episode_id,
            "profile_id": run.profile_id,
            "profile_snapshot": _parse_snapshot(run.profile_snapshot_json),
        }
    finally:
        db.close()


async def _step_ingest_novel(run_id: str) -> tuple[str, dict[str, Any]]:
    ctx = _load_run_context(run_id)
    db = _open_session()
    try:
        project_id = ctx["project_id"]
        stage3 = workflow_service.get_state(db, project_id, 3)
        stage3_data = workflow_service.content(stage3)
        novel = stage3_data.get("novel")
        if not isinstance(novel, dict) or not novel.get("chapters"):
            stage1 = workflow_service.get_state(db, project_id, 1)
            original_text = str(workflow_service.content(stage1).get("original_text") or "").strip()
            if not original_text:
                raise RuntimeError("项目缺少小说原文，无法开始编排")
            project = project_service.get_project(db, project_id)
            novel = production_service.parse_novel(
                original_text, project.novel_name or project.name
            )
            workflow_service.save_content(
                db, project_id, 3, {"novel": novel}, note="Autopilot 解析小说章节"
            )
        chapter_count = len(novel.get("chapters") or [])
        char_count = int(novel.get("character_count") or len(novel.get("text") or ""))
        return (
            f"已解析 {chapter_count} 章（共 {char_count} 字）",
            {"chapter_count": chapter_count, "character_count": char_count},
        )
    finally:
        db.close()


async def _step_story_bible(run_id: str) -> tuple[str, dict[str, Any]]:
    ctx = _load_run_context(run_id)
    db = _open_session()
    try:
        project_id = ctx["project_id"]
        stage1 = workflow_service.get_state(db, project_id, 1)
        data = workflow_service.content(stage1)
        bible = data.get("story_bible")
        has_bible = isinstance(bible, dict) and any(
            bool(v) for v in bible.values()
        )
        if not has_bible:
            await production_service.analyze_story(db, project_id)
            stage1 = workflow_service.get_state(db, project_id, 1)
            data = workflow_service.content(stage1)
            bible = data.get("story_bible") or {}
        title = str(bible.get("title") or "")
        return (
            f"故事设定已就绪{f'（{title}）' if title else ''}",
            {"title": title},
        )
    finally:
        db.close()


async def _step_episode_plan(run_id: str) -> tuple[str, dict[str, Any]]:
    ctx = _load_run_context(run_id)
    db = _open_session()
    try:
        project_id = ctx["project_id"]
        episode_id = ctx["episode_id"]
        stage2 = workflow_service.get_state(db, project_id, 2)
        plan = workflow_service.content(stage2)
        episodes = (
            db.query(Episode)
            .filter(Episode.project_id == project_id)
            .order_by(Episode.episode_number.asc(), Episode.created_at.asc())
            .all()
        )
        if not episodes:
            await production_service.generate_episode_plan(db, project_id)
            episodes = (
                db.query(Episode)
                .filter(Episode.project_id == project_id)
                .order_by(Episode.episode_number.asc(), Episode.created_at.asc())
                .all()
            )
            stage2 = workflow_service.get_state(db, project_id, 2)
            plan = workflow_service.content(stage2)
        if not episodes:
            raise RuntimeError("剧集规划未生成任何剧集记录")

        chosen = (
            next((ep for ep in episodes if ep.id == episode_id), None)
            or episodes[0]
        )
        run = db.get(AutopilotRun, run_id)
        if run is not None and run.episode_id != chosen.id:
            run.episode_id = chosen.id
            db.commit()
        return (
            f"共规划 {len(episodes)} 集，本次制作第 {chosen.episode_number} 集「{chosen.title}」",
            {
                "episode_count": len(episodes),
                "episode_id": chosen.id,
                "episode_number": chosen.episode_number,
                "major_event_count": len(plan.get("major_events") or []),
            },
        )
    finally:
        db.close()


async def _step_script(run_id: str) -> tuple[str, dict[str, Any]]:
    ctx = _load_run_context(run_id)
    episode_id = ctx["episode_id"]
    if not episode_id:
        raise RuntimeError("尚未确定目标剧集，无法改编剧本")
    db = _open_session()
    try:
        project_id = ctx["project_id"]
        stage4 = workflow_service.get_state(db, project_id, 4, episode_id)
        script_data = workflow_service.content(stage4)
        if not script_data.get("scenes"):
            await production_service.generate_script(db, project_id, episode_id)
            stage4 = workflow_service.get_state(db, project_id, 4, episode_id)
            script_data = workflow_service.content(stage4)

        if stage4.status != "APPROVED":
            workflow_service.approve(
                db, project_id, 4, episode_id, note="Autopilot 无人值守自动确认剧本"
            )
        scenes = script_data.get("scenes") or []
        total_duration = int(script_data.get("total_duration") or 0)
        return (
            f"本集剧本完成：{len(scenes)} 场，约 {total_duration} 秒",
            {"episode_id": episode_id, "scene_count": len(scenes), "total_duration": total_duration},
        )
    finally:
        db.close()


async def _step_assets(run_id: str) -> tuple[str, dict[str, Any]]:
    ctx = _load_run_context(run_id)
    project_id = ctx["project_id"]
    profile_id = ctx["profile_id"]

    # 1. 提取关键资产
    db = _open_session()
    try:
        await production_service.extract_assets_from_scripts(db, project_id)
        missing_targets: list[tuple[str, str]] = []
        for kind, model in (("character", Character), ("scene", Scene), ("prop", Prop)):
            rows = (
                db.query(model)
                .filter(model.project_id == project_id, model.reference_asset_id.is_(None))
                .order_by(model.created_at.asc())
                .all()
            )
            for entity in rows:
                missing_targets.append((kind, entity.id))
    finally:
        db.close()

    # 2. 为缺失参考图的资产派发子 GenerationJob 并等待完成（不阻塞串行队列）
    created_jobs: list[str] = []
    for kind, entity_id in missing_targets:
        _check_not_cancelled(run_id)
        db = _open_session()
        try:
            try:
                job_out = image_generation_service.create_job_for_entity(
                    db, kind, entity_id, profile_id=profile_id
                )
                job_id = str(job_out["id"])
            except HTTPException as exc:
                if exc.status_code == 409:
                    existing = (
                        db.query(GenerationJob)
                        .filter(
                            GenerationJob.target_type == kind,
                            GenerationJob.target_id == entity_id,
                            GenerationJob.status.in_(["pending", "running"]),
                        )
                        .first()
                    )
                    job_id = existing.id if existing else ""
                else:
                    raise
        finally:
            db.close()

        if job_id:
            created_jobs.append(job_id)
            await wait_for_job(run_id, job_id)

    return (
        f"关键资产已就绪（新生成参考图 {len(created_jobs)} 张）",
        {"generated_reference_jobs": created_jobs},
    )


async def _step_storyboard(run_id: str) -> tuple[str, dict[str, Any]]:
    ctx = _load_run_context(run_id)
    project_id = ctx["project_id"]
    episode_id = ctx["episode_id"]
    if not episode_id:
        raise RuntimeError("尚未确定目标剧集，无法生成分镜")

    db = _open_session()
    try:
        shots = (
            db.query(Shot)
            .filter(Shot.episode_id == episode_id)
            .order_by(Shot.shot_index.asc(), Shot.id.asc())
            .all()
        )
        if not shots:
            await production_service.generate_storyboard(db, project_id, episode_id)
            shots = (
                db.query(Shot)
                .filter(Shot.episode_id == episode_id)
                .order_by(Shot.shot_index.asc(), Shot.id.asc())
                .all()
            )
        if not shots:
            raise RuntimeError("分镜生成未产出任何镜头")
        total = len(shots)
        run = db.get(AutopilotRun, run_id)
        if run is not None:
            run.total_shots = total
            db.commit()
        return (
            f"已生成 {total} 个分镜镜头",
            {"episode_id": episode_id, "total_shots": total},
        )
    finally:
        db.close()


async def _step_shot_images(run_id: str) -> tuple[str, dict[str, Any]]:
    ctx = _load_run_context(run_id)
    episode_id = ctx["episode_id"]
    profile_id = ctx["profile_id"]
    snapshot = ctx["profile_snapshot"]
    if not episode_id:
        raise RuntimeError("尚未确定目标剧集，无法生成分镜图片")

    db = _open_session()
    try:
        shots = (
            db.query(Shot)
            .filter(Shot.episode_id == episode_id)
            .order_by(Shot.shot_index.asc(), Shot.id.asc())
            .all()
        )
        shot_ids = [(s.id, s.shot_index) for s in shots]
    finally:
        db.close()

    if not shot_ids:
        raise RuntimeError("本集没有镜头，无法生成分镜图片")

    total = len(shot_ids)
    generated = 0
    reused = 0
    video_size = snapshot.get("video_size") or [512, 288]
    img_width = int(video_size[0]) if len(video_size) >= 2 else 512
    img_height = int(video_size[1]) if len(video_size) >= 2 else 288

    for idx, (shot_id, shot_index) in enumerate(shot_ids, 1):
        _check_not_cancelled(run_id)
        _update_run_fields(run_id, current_shot_index=idx, total_shots=total)

        job_id = ""
        db = _open_session()
        try:
            selected = (
                db.query(ShotImage)
                .filter(ShotImage.shot_id == shot_id, ShotImage.is_selected.is_(True))
                .first()
            )
            if selected is not None:
                reused += 1
                continue

            latest_img = (
                db.query(ShotImage)
                .filter(ShotImage.shot_id == shot_id)
                .order_by(ShotImage.created_at.desc(), ShotImage.id.desc())
                .first()
            )
            if latest_img is not None:
                image_generation_service.select_image(db, latest_img.id)
                reused += 1
                continue

            try:
                job_out = image_generation_service.create_job_for_shot(
                    db,
                    shot_id,
                    variations=1,
                    width=img_width,
                    height=img_height,
                    profile_id=profile_id,
                )
                job_id = str(job_out["id"])
            except HTTPException as exc:
                if exc.status_code == 409:
                    existing = (
                        db.query(GenerationJob)
                        .filter(
                            GenerationJob.shot_id == shot_id,
                            GenerationJob.target_type == "shot",
                            GenerationJob.status.in_(["pending", "running"]),
                        )
                        .first()
                    )
                    job_id = existing.id if existing else ""
                else:
                    raise
        finally:
            db.close()

        if job_id:
            await wait_for_job(run_id, job_id)
            generated += 1

        # 自动定稿最新生成的候选图
        db = _open_session()
        try:
            selected = (
                db.query(ShotImage)
                .filter(ShotImage.shot_id == shot_id, ShotImage.is_selected.is_(True))
                .first()
            )
            if selected is None:
                candidate = (
                    db.query(ShotImage)
                    .filter(ShotImage.shot_id == shot_id)
                    .order_by(ShotImage.created_at.desc(), ShotImage.id.desc())
                    .first()
                )
                if candidate is None:
                    raise RuntimeError(f"镜头 {shot_index} 图片任务完成但未产出候选图")
                image_generation_service.select_image(db, candidate.id)
        finally:
            db.close()

    return (
        f"共 {total} 镜定稿图就绪（新生成 {generated} 镜，复用 {reused} 镜）",
        {"total_shots": total, "generated": generated, "reused": reused},
    )


async def _step_shot_voices(run_id: str) -> tuple[str, dict[str, Any]]:
    ctx = _load_run_context(run_id)
    episode_id = ctx["episode_id"]
    if not episode_id:
        raise RuntimeError("尚未确定目标剧集，无法生成配音")

    db = _open_session()
    try:
        shots = (
            db.query(Shot)
            .filter(Shot.episode_id == episode_id)
            .order_by(Shot.shot_index.asc(), Shot.id.asc())
            .all()
        )
        shot_rows = [(s.id, s.shot_index, (s.dialogue or "").strip()) for s in shots]
    finally:
        db.close()

    total = len(shot_rows)
    generated = 0
    reused = 0
    silent = 0

    for idx, (shot_id, _shot_index, dialogue) in enumerate(shot_rows, 1):
        _check_not_cancelled(run_id)
        _update_run_fields(run_id, current_shot_index=idx, total_shots=total)

        if not dialogue:
            silent += 1
            continue

        job_id = ""
        db = _open_session()
        try:
            selected = (
                db.query(ShotVoice)
                .filter(ShotVoice.shot_id == shot_id, ShotVoice.is_selected.is_(True))
                .first()
            )
            if selected is not None:
                reused += 1
                continue

            latest_voice = (
                db.query(ShotVoice)
                .filter(ShotVoice.shot_id == shot_id)
                .order_by(ShotVoice.created_at.desc(), ShotVoice.id.desc())
                .first()
            )
            if latest_voice is not None:
                voice_generation_service.select_voice(db, latest_voice.id)
                reused += 1
                continue

            try:
                job_out = voice_generation_service.create_job(db, shot_id)
                job_id = str(job_out["id"])
            except HTTPException as exc:
                if exc.status_code == 409:
                    existing = (
                        db.query(GenerationJob)
                        .filter(
                            GenerationJob.target_type == "voice",
                            GenerationJob.target_id == shot_id,
                            GenerationJob.status.in_(["pending", "running"]),
                        )
                        .first()
                    )
                    job_id = existing.id if existing else ""
                else:
                    raise
        finally:
            db.close()

        if job_id:
            await wait_for_job(run_id, job_id)
            generated += 1

        db = _open_session()
        try:
            selected = (
                db.query(ShotVoice)
                .filter(ShotVoice.shot_id == shot_id, ShotVoice.is_selected.is_(True))
                .first()
            )
            if selected is None:
                candidate = (
                    db.query(ShotVoice)
                    .filter(ShotVoice.shot_id == shot_id)
                    .order_by(ShotVoice.created_at.desc(), ShotVoice.id.desc())
                    .first()
                )
                if candidate is not None:
                    voice_generation_service.select_voice(db, candidate.id)
        finally:
            db.close()

    # 用实测配音时长同步镜头时长，确保下游视频与配音对齐
    db = _open_session()
    try:
        voice_generation_service.sync_episode_durations(db, episode_id, dry_run=False)
    finally:
        db.close()

    return (
        f"配音就绪：新配 {generated} 镜，复用 {reused} 镜，无台词 {silent} 镜",
        {"total_shots": total, "generated": generated, "reused": reused, "silent": silent},
    )


async def _step_shot_videos(run_id: str) -> tuple[str, dict[str, Any]]:
    ctx = _load_run_context(run_id)
    episode_id = ctx["episode_id"]
    profile_id = ctx["profile_id"]
    snapshot = ctx["profile_snapshot"]
    if not episode_id:
        raise RuntimeError("尚未确定目标剧集，无法生成分镜视频")

    video_size = snapshot.get("video_size") or [512, 288]
    width = int(video_size[0]) if len(video_size) >= 2 else 512
    height = int(video_size[1]) if len(video_size) >= 2 else 288
    fps = int(snapshot.get("video_fps") or 8)
    steps = int(snapshot.get("video_steps") or 8)

    db = _open_session()
    try:
        shots = (
            db.query(Shot)
            .filter(Shot.episode_id == episode_id)
            .order_by(Shot.shot_index.asc(), Shot.id.asc())
            .all()
        )
        shot_rows = [(s.id, s.shot_index, s.action or s.visual_prompt or "subtle cinematic motion") for s in shots]
    finally:
        db.close()

    if not shot_rows:
        raise RuntimeError("本集没有镜头，无法生成分镜视频")

    total = len(shot_rows)
    generated = 0
    reused = 0

    for idx, (shot_id, _shot_index, motion_prompt) in enumerate(shot_rows, 1):
        _check_not_cancelled(run_id)
        _update_run_fields(run_id, current_shot_index=idx, total_shots=total)

        job_id = ""
        db = _open_session()
        try:
            existing_video = (
                db.query(ShotVideo)
                .filter(ShotVideo.shot_id == shot_id)
                .order_by(ShotVideo.created_at.desc(), ShotVideo.id.desc())
                .first()
            )
            if existing_video is not None:
                reused += 1
                continue

            try:
                job_out = video_generation_service.create_job(
                    db,
                    shot_id=shot_id,
                    motion_prompt=motion_prompt,
                    negative_prompt="",
                    seed=None,
                    width=width,
                    height=height,
                    duration=None,
                    fps=fps,
                    steps=steps,
                    profile_id=profile_id,
                )
                job_id = str(job_out["id"])
            except HTTPException as exc:
                if exc.status_code == 409:
                    existing = (
                        db.query(GenerationJob)
                        .filter(
                            GenerationJob.target_type == "video",
                            GenerationJob.target_id == shot_id,
                            GenerationJob.status.in_(["pending", "running"]),
                        )
                        .first()
                    )
                    job_id = existing.id if existing else ""
                else:
                    raise
        finally:
            db.close()

        if job_id:
            await wait_for_job(run_id, job_id)
            generated += 1

    return (
        f"共 {total} 镜视频就绪（新生成 {generated} 镜，复用 {reused} 镜）",
        {"total_shots": total, "generated": generated, "reused": reused},
    )


async def _step_export_episode(run_id: str) -> tuple[str, dict[str, Any]]:
    ctx = _load_run_context(run_id)
    episode_id = ctx["episode_id"]
    profile_id = ctx["profile_id"]
    if not episode_id:
        raise RuntimeError("尚未确定目标剧集，无法导出成片")

    _check_not_cancelled(run_id)

    db = _open_session()
    try:
        try:
            job_out = episode_export_service.create_job(
                db,
                episode_id,
                profile_id=profile_id,
                prefer_video=True,
            )
            job_id = str(job_out["id"])
        except HTTPException as exc:
            if exc.status_code == 409:
                existing = (
                    db.query(GenerationJob)
                    .filter(
                        GenerationJob.target_type == "export",
                        GenerationJob.episode_id == episode_id,
                        GenerationJob.status.in_(["pending", "running"]),
                    )
                    .first()
                )
                if existing is None:
                    raise
                job_id = existing.id
            else:
                raise
    finally:
        db.close()

    await wait_for_job(run_id, job_id)

    db = _open_session()
    try:
        export_row = (
            db.query(EpisodeExport)
            .filter(EpisodeExport.generation_job_id == job_id)
            .order_by(EpisodeExport.created_at.desc(), EpisodeExport.id.desc())
            .first()
        )
        if export_row is None:
            export_row = (
                db.query(EpisodeExport)
                .filter(EpisodeExport.episode_id == episode_id)
                .order_by(EpisodeExport.created_at.desc(), EpisodeExport.id.desc())
                .first()
            )
        export_id = export_row.id if export_row is not None else None
        run = db.get(AutopilotRun, run_id)
        if run is not None and export_id is not None:
            run.export_id = export_id
            db.commit()
        return (
            f"整集成片导出完成{f'（版本 {export_id}）' if export_id else ''}",
            {"job_id": job_id, "export_id": export_id},
        )
    finally:
        db.close()


_STEP_HANDLERS = {
    "ingest_novel": _step_ingest_novel,
    "story_bible": _step_story_bible,
    "episode_plan": _step_episode_plan,
    "script": _step_script,
    "assets": _step_assets,
    "storyboard": _step_storyboard,
    "shot_images": _step_shot_images,
    "shot_voices": _step_shot_voices,
    "shot_videos": _step_shot_videos,
    "export_episode": _step_export_episode,
}


async def run_autopilot(run_id: str) -> None:
    """10 步断点续跑状态机主入口（由 ``generation_worker`` 的独立 Task 通道驱动）。

    关键语义：
        * 已处于 ``completed`` / ``failed`` / ``cancelled`` 的运行直接退出；
        * ``steps_json`` 里已 ``completed`` 的步骤自动跳过；
        * 任意步骤抛异常时精确停在该步并记录中文 ``error_message``；
        * 若因服务关闭收到 ``asyncio.CancelledError`` 且 DB 中尚未标记为
          ``cancelled``，保留 ``running`` 状态以便重启时自动续跑。
    """
    db = _open_session()
    try:
        run = db.get(AutopilotRun, run_id)
        if run is None or run.status in AUTOPILOT_TERMINAL_STATUSES:
            return
        run.status = "running"
        if run.started_at is None:
            run.started_at = utcnow()
        run.error_message = None
        db.commit()
        steps_snapshot = _parse_steps(run.steps_json)
    finally:
        db.close()

    step_status_by_key = {item["key"]: item["status"] for item in steps_snapshot}

    for key, label in AUTOPILOT_STEPS:
        if step_status_by_key.get(key) == "completed":
            continue

        try:
            _check_not_cancelled(run_id)
        except _RunCancelled:
            return

        started_dt = utcnow()
        t0 = time.monotonic()
        _update_step(
            run_id,
            key,
            status="running",
            started_at=_iso(started_dt),
            error=None,
        )

        handler = _STEP_HANDLERS[key]
        try:
            summary, artifacts = await handler(run_id)
        except _RunCancelled:
            # 用户取消已在 cancel_run 或 wait_for_job 处理
            return
        except asyncio.CancelledError:
            # 服务优雅停机：若 DB 中不是用户主动 cancelled，则保留 running 供重启续跑
            if _is_cancelled_in_db(run_id):
                return
            raise
        except HTTPException as exc:
            elapsed = round(time.monotonic() - t0, 3)
            err_msg = f"步骤「{label}」失败：{exc.detail}"
            finished_dt = utcnow()
            _update_step(
                run_id,
                key,
                status="failed",
                finished_at=_iso(finished_dt),
                duration_seconds=elapsed,
                error=err_msg,
            )
            _update_run_fields(
                run_id,
                status="failed",
                current_step=key,
                error_message=err_msg,
                finished_at=finished_dt,
            )
            return
        except Exception as exc:  # noqa: BLE001 - 状态机必须记录任何步骤失败
            elapsed = round(time.monotonic() - t0, 3)
            err_msg = f"步骤「{label}」失败：{exc}"
            finished_dt = utcnow()
            _update_step(
                run_id,
                key,
                status="failed",
                finished_at=_iso(finished_dt),
                duration_seconds=elapsed,
                error=err_msg,
            )
            _update_run_fields(
                run_id,
                status="failed",
                current_step=key,
                error_message=err_msg,
                finished_at=finished_dt,
            )
            return

        elapsed = round(time.monotonic() - t0, 3)
        finished_dt = utcnow()
        _update_step(
            run_id,
            key,
            status="completed",
            finished_at=_iso(finished_dt),
            duration_seconds=elapsed,
            summary=summary,
            artifacts=artifacts,
            error=None,
        )

    # 全部 10 步完成后，若期间未被取消，则标记 completed
    db = _open_session()
    try:
        run = db.get(AutopilotRun, run_id)
        if run is None or run.status == "cancelled":
            return
        run.status = "completed"
        run.current_step = AUTOPILOT_STEPS[-1][0]
        run.error_message = None
        run.finished_at = utcnow()
        db.commit()
    finally:
        db.close()


__all__ = [
    "AUTOPILOT_STEPS",
    "AUTOPILOT_STEP_KEYS",
    "DEFAULT_JOB_TIMEOUT_SECONDS",
    "JOB_POLL_INTERVAL_SECONDS",
    "cancel_run",
    "get_run",
    "get_run_out",
    "initial_steps",
    "list_runs",
    "resume_run",
    "run_autopilot",
    "run_out",
    "start_next_episode",
    "start_run",
    "wait_for_job",
]
