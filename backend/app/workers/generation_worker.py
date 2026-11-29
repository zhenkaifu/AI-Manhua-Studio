import asyncio

from app.providers.comfyui_provider import ComfyUIProvider
from app.services import image_generation_service

_queue: asyncio.Queue[str] | None = None
_task: asyncio.Task | None = None
_loop_owner: asyncio.AbstractEventLoop | None = None
_provider = ComfyUIProvider()

#: 配音任务不经过 ComfyUI：Provider 由 services 层按 ``TTS_PROVIDER`` 现取，
#: 因此队列空闲时也不能因为「有配音任务」而去拉起 / 关闭 ComfyUI 进程。
_VOICE_TARGET_TYPE = "voice"


def enqueue(job_id: str) -> None:
    if _queue is not None and _loop_owner is not None and not _loop_owner.is_closed():
        _loop_owner.call_soon_threadsafe(_queue.put_nowait, job_id)


async def available_models() -> dict:
    return await _provider.available_models()


def _has_active_jobs() -> bool:
    """是否存在尚未完成的「需要 ComfyUI」的任务（配音任务不算）。"""
    from app.database.connection import SessionLocal
    from app.database.models import GenerationJob

    db = SessionLocal()
    try:
        return (
            db.query(GenerationJob.id)
            .filter(
                GenerationJob.status.in_(["pending", "running"]),
                GenerationJob.target_type != _VOICE_TARGET_TYPE,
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
            elif target_type == "video":
                await video_generation_service.run_job(job_id, _provider)
            else:
                await image_generation_service.run_job(job_id, _provider)
        except Exception as e:
            print(f"[generation_worker] job {job_id} 最终失败: {e}")
        finally:
            _queue.task_done()
            await _stop_comfyui_if_idle()


def start() -> None:
    """FastAPI 启动时调用：创建队列并恢复未完成的任务。"""
    global _queue, _task, _loop_owner
    _queue = asyncio.Queue()
    _loop_owner = asyncio.get_running_loop()

    from app.database.connection import SessionLocal
    from app.database.models import GenerationJob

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
        db.commit()
        if stuck:
            print(f"[generation_worker] 恢复 {len(stuck)} 个未完成任务")
    finally:
        db.close()

    _task = asyncio.create_task(_loop())


async def stop() -> None:
    """FastAPI 关闭时等待 worker 结束并关闭它启动的 ComfyUI。"""
    global _queue, _task, _loop_owner
    task = _task
    _task = None
    try:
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
