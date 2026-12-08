import asyncio
import json

from app.providers.comfyui_provider import ComfyUIProvider
from app.services import image_generation_service
from app.services.enums import VOICE_TARGET_TYPE

_queue: asyncio.Queue[str] | None = None
_task: asyncio.Task | None = None
_loop_owner: asyncio.AbstractEventLoop | None = None
_provider = ComfyUIProvider()

#: 独立于串行 ``_queue`` 的全自动编排（Autopilot）协程表：run_id -> asyncio.Task。
#: Autopilot 在这里并发编排、把子 GenerationJob 投递到 ``_queue`` 并异步等待终态；
#: 因为完全不占用 ``_queue`` 槽位，派发并等待子任务时绝不会死锁。
_autopilot_tasks: dict[str, asyncio.Task] = {}

#: 配音任务不经过 ComfyUI：Provider 由 services 层按 ``TTS_PROVIDER`` 现取，
#: 因此队列空闲时也不能因为「有配音任务」而去拉起 / 关闭 ComfyUI 进程。
#: 取值来自唯一来源 ``app.services.enums``，与 services 层不可能漂移。
_VOICE_TARGET_TYPE = VOICE_TARGET_TYPE

#: 整集导出任务只调用本地 ffmpeg，同样与 ComfyUI 无关。
_EXPORT_TARGET_TYPE = "export"

#: 不需要 ComfyUI 进程/显存的本地任务类型（配音与整集导出）。
_LOCAL_ONLY_TARGET_TYPES = (_VOICE_TARGET_TYPE, _EXPORT_TARGET_TYPE)


def enqueue(job_id: str) -> None:
    if _queue is not None and _loop_owner is not None and not _loop_owner.is_closed():
        _loop_owner.call_soon_threadsafe(_queue.put_nowait, job_id)


async def _run_autopilot_task(run_id: str) -> None:
    """独立 Task 通道中执行单条 AutopilotRun 编排协程。"""
    current = asyncio.current_task()
    try:
        from app.services import autopilot_service

        await autopilot_service.run_autopilot(run_id)
    except asyncio.CancelledError:
        # 服务优雅停机或用户取消：DB 状态由 autopilot_service 自身语义维护
        raise
    except Exception as e:
        print(f"[generation_worker] autopilot {run_id} 未捕获异常: {e}")
    finally:
        if _autopilot_tasks.get(run_id) is current:
            _autopilot_tasks.pop(run_id, None)


def _spawn_autopilot_task(run_id: str) -> asyncio.Task:
    existing = _autopilot_tasks.get(run_id)
    if existing is not None and not existing.done():
        return existing
    task = asyncio.create_task(_run_autopilot_task(run_id), name=f"autopilot:{run_id}")
    _autopilot_tasks[run_id] = task
    return task


def _cancel_autopilot_in_loop(run_id: str) -> bool:
    task = _autopilot_tasks.get(run_id)
    if task is not None and not task.done():
        task.cancel()
        return True
    return False


def enqueue_autopilot(run_id: str) -> bool:
    """将 AutopilotRun 投递到独立 asyncio.Task 通道（绝不进入串行 _queue，线程安全）。"""
    if _loop_owner is None or _loop_owner.is_closed():
        return False
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is _loop_owner:
        _spawn_autopilot_task(run_id)
    else:
        _loop_owner.call_soon_threadsafe(_spawn_autopilot_task, run_id)
    return True


def cancel_autopilot(run_id: str) -> bool:
    """取消独立通道中正在运行的指定 AutopilotRun（线程安全）。"""
    if _loop_owner is None or _loop_owner.is_closed():
        return False
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is _loop_owner:
        return _cancel_autopilot_in_loop(run_id)
    task = _autopilot_tasks.get(run_id)
    if task is None or task.done():
        return False
    _loop_owner.call_soon_threadsafe(_cancel_autopilot_in_loop, run_id)
    return True


def active_autopilot_ids() -> list[str]:
    """返回当前在独立 Task 通道中尚未结束的 AutopilotRun ID 列表。"""
    return [run_id for run_id, task in _autopilot_tasks.items() if not task.done()]


async def available_models() -> dict:
    return await _provider.available_models()


def _has_active_jobs() -> bool:
    """是否存在尚未完成的「需要 ComfyUI」的任务。

    配音（Edge-TTS）与整集导出（本地 ffmpeg）都不占用显存，所以既不能让它们
    阻止 ComfyUI 关闭，也不能因为它们在队列里就继续占着 ComfyUI 进程。
    """
    from app.database.connection import SessionLocal
    from app.database.models import GenerationJob

    db = SessionLocal()
    try:
        return (
            db.query(GenerationJob.id)
            .filter(
                GenerationJob.status.in_(["pending", "running"]),
                GenerationJob.target_type != _VOICE_TARGET_TYPE,
                GenerationJob.target_type != _EXPORT_TARGET_TYPE,
            )
            .first()
            is not None
        )
    finally:
        db.close()


async def _stop_comfyui_if_idle() -> None:
    if _queue is not None and not _queue.empty():
        return
    if _has_active_jobs():
        return
    if await _provider.stop_if_owned():
        print("[generation_worker] 队列空闲，已关闭本应用启动的 ComfyUI")


async def _loop() -> None:
    assert _queue is not None
    while True:
        try:
            job_id = await asyncio.wait_for(_queue.get(), timeout=10)
        except asyncio.TimeoutError:
            await _stop_comfyui_if_idle()
            continue
        try:
            from app.database.connection import SessionLocal
            from app.database.models import GenerationJob
            from app.services import video_generation_service

            db = SessionLocal()
            try:
                job = db.get(GenerationJob, job_id)
                target_type = job.target_type if job is not None else None
            finally:
                db.close()
            if target_type == _VOICE_TARGET_TYPE:
                # 配音是纯网络 I/O，不需要 ComfyUI 进程与显存。
                from app.services import voice_generation_service

                await voice_generation_service.run_job(job_id)
            elif target_type == _EXPORT_TARGET_TYPE:
                # 整集合成是同步阻塞的 ffmpeg 子进程流。放进线程执行，
                # 否则会卡住整个事件循环（HTTP 请求与其它任务全部停摆）。
                from app.services import episode_export_service

                await asyncio.to_thread(episode_export_service.run_job, job_id)
            elif target_type == "video":
                await video_generation_service.run_job(job_id, _provider)
            else:
                await image_generation_service.run_job(job_id, _provider)
        except Exception as e:
            print(f"[generation_worker] job {job_id} 最终失败: {e}")
        finally:
            _queue.task_done()
            await _stop_comfyui_if_idle()


def _reset_interrupted_autopilot_steps(steps_json: str | None) -> str:
    """服务重启恢复时，保留已 completed 的步骤，将中断在 running 的步骤复位为 pending。"""
    try:
        steps = json.loads(steps_json or "[]")
    except (TypeError, ValueError):
        return steps_json or "[]"
    if not isinstance(steps, list):
        return steps_json or "[]"
    changed = False
    for step in steps:
        if isinstance(step, dict) and step.get("status") == "running":
            step["status"] = "pending"
            changed = True
    return json.dumps(steps, ensure_ascii=False) if changed else (steps_json or "[]")


def start() -> None:
    """FastAPI 启动时调用：创建队列并恢复未完成的子任务与 Autopilot 编排。"""
    global _queue, _task, _loop_owner
    _queue = asyncio.Queue()
    _loop_owner = asyncio.get_running_loop()
    _autopilot_tasks.clear()

    from app.database.connection import SessionLocal
    from app.database.models import AutopilotRun, GenerationJob

    recovered_autopilots: list[str] = []
    db = SessionLocal()
    try:
        stuck = (
            db.query(GenerationJob.id)
            .filter(GenerationJob.status.in_(["pending", "running"]))
            .all()
        )
        for (job_id,) in stuck:
            db.query(GenerationJob).filter(GenerationJob.id == job_id).update(
                {"status": "pending", "progress": 0, "current_variation": 0,
                 "progress_message": "服务重启后重新排队"}
            )
            _queue.put_nowait(job_id)

        interrupted_runs = (
            db.query(AutopilotRun)
            .filter(AutopilotRun.status.in_(["pending", "running"]))
            .order_by(AutopilotRun.created_at.asc(), AutopilotRun.id.asc())
            .all()
        )
        for run in interrupted_runs:
            run.status = "pending"
            run.steps_json = _reset_interrupted_autopilot_steps(run.steps_json)
            recovered_autopilots.append(run.id)

        db.commit()
        if stuck:
            print(f"[generation_worker] 恢复 {len(stuck)} 个未完成任务")
        if recovered_autopilots:
            print(f"[generation_worker] 恢复 {len(recovered_autopilots)} 个未完成 Autopilot 编排")
    finally:
        db.close()

    _task = asyncio.create_task(_loop())
    for run_id in recovered_autopilots:
        _spawn_autopilot_task(run_id)


async def stop() -> None:
    """FastAPI 关闭时等待 Autopilot 协程与串行 worker 结束并关闭 ComfyUI。"""
    global _queue, _task, _loop_owner
    task = _task
    _task = None
    autopilot_tasks = list(_autopilot_tasks.values())
    _autopilot_tasks.clear()
    try:
        for ap_task in autopilot_tasks:
            if not ap_task.done():
                ap_task.cancel()
        if autopilot_tasks:
            await asyncio.gather(*autopilot_tasks, return_exceptions=True)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    finally:
        await _provider.stop_if_owned(force=True)
        _queue = None
        _loop_owner = None
