"""T7 验收测试：Autopilot 防死锁 Worker 调度、重启断点恢复与全部 7 个 HTTP API 路由。

覆盖验收标准：
    1. ``generation_worker`` 使用独立 ``asyncio.Task`` 通道（``_autopilot_tasks``）
       调度 Autopilot 编排，与串行 ``_queue`` 完全解耦，派发并等待子
       ``GenerationJob`` 时绝不死锁；
    2. ``main.lifespan`` 自动执行 ``migrate_autopilot_runs()``，服务重启时
       ``generation_worker.start()`` 自动将中断的 ``pending`` / ``running``
       ``AutopilotRun`` 重新入队并跳过已完成步骤从断点续跑；
    3. 全部 7 个 REST API 端点行为与错误边界：
       - ``POST /api/v1/autopilot/start``
       - ``POST /api/v1/autopilot/upload``
       - ``GET  /api/v1/autopilot/runs``
       - ``GET  /api/v1/autopilot/runs/{id}``
       - ``POST /api/v1/autopilot/runs/{id}/cancel``
       - ``POST /api/v1/autopilot/runs/{id}/resume``
       - ``POST /api/v1/projects/{pid}/autopilot/next-episode``
"""

from __future__ import annotations

import asyncio
import json
from unittest import mock

import pytest
from sqlalchemy import text

from app.database.models import AutopilotRun, Episode, EpisodeExport, GenerationJob, Project
from app.services import autopilot_service, image_generation_service, workflow_service
from app.workers import generation_worker


SAMPLE_NOVEL = (
    "第一章 夜雨孤灯\n\n"
    "林渊站在青石巷口，雨水顺着笠檐滴落。他握紧怀中那枚微温的玉佩，听见巷尾传来急促的脚步声。\n"
    "「师兄，长老有令，今夜子时前必须回到宗门！」苏晚撑着油纸伞疾步走来。\n"
    "林渊抬头望向黑沉沉的天幕，低声道：「这一局，我们不能退。」\n"
)


def _new_job(
    *,
    project_id: str,
    target_type: str,
    target_id: str,
    status: str = "pending",
    episode_id: str | None = None,
) -> GenerationJob:
    """构造满足全部 NOT NULL 约束的测试 GenerationJob。"""
    return GenerationJob(
        project_id=project_id,
        episode_id=episode_id,
        target_type=target_type,
        target_id=target_id,
        status=status,
        prompt="test prompt",
        negative_prompt="",
        seed=42,
    )


# ------------------------------------------------------------------ 1. 防死锁独立通道


def test_autopilot_independent_task_channel_no_deadlock(isolated_db, fake_image_provider):
    """Autopilot 跑在独立 asyncio.Task 通道里，派发并等待串行 _queue 子任务绝不死锁。"""

    async def scenario() -> None:
        executed_subjobs: list[str] = []
        observed_queue_contained_run_id: list[bool] = []

        async def fake_image_run_job(job_id: str, provider) -> None:
            # 模拟串行队列执行子 GenerationJob
            await asyncio.sleep(0.01)
            executed_subjobs.append(job_id)
            with isolated_db.session_ctx() as db:
                job = db.get(GenerationJob, job_id)
                assert job is not None
                job.status = "completed"
                job.progress = 100
                db.commit()

        # 构造一条只剩最后 2 步待跑的 AutopilotRun，其中两步都会向串行 _queue
        # 派发真实 GenerationJob 并 await wait_for_job()
        with isolated_db.session_ctx() as db:
            run_data = autopilot_service.start_run(
                db,
                novel_text=SAMPLE_NOVEL,
                project_name="防死锁测试项目",
                profile_id="local_dev",
                enqueue=False,
            )
            run_id = run_data["id"]
            project_id = run_data["project_id"]
            completed_prefix = set(autopilot_service.AUTOPILOT_STEP_KEYS[:-2])
            run = db.get(AutopilotRun, run_id)
            assert run is not None
            run.steps_json = json.dumps(
                autopilot_service.initial_steps(completed_keys=completed_prefix),
                ensure_ascii=False,
            )
            run.current_step = autopilot_service.AUTOPILOT_STEP_KEYS[-2]
            db.commit()

        async def dispatch_and_wait_step(rid: str) -> tuple[str, dict]:
            # 验证当前 Autopilot 位于 _autopilot_tasks，且不在串行 _queue 中
            assert rid in generation_worker.active_autopilot_ids()
            q = generation_worker._queue
            assert q is not None
            observed_queue_contained_run_id.append(rid in list(q._queue))  # type: ignore[attr-defined]

            # 连续派发 2 个子 GenerationJob 并同步 await 它们走完串行 _queue
            job_ids: list[str] = []
            for idx in range(2):
                with isolated_db.session_ctx() as db:
                    job = _new_job(
                        project_id=project_id,
                        target_type="shot",
                        target_id=f"fake_shot_{idx}",
                        status="pending",
                    )
                    db.add(job)
                    db.commit()
                    db.refresh(job)
                    job_ids.append(job.id)
                generation_worker.enqueue(job.id)
                result = await autopilot_service.wait_for_job(rid, job.id, poll_interval=0.01)
                assert result["status"] == "completed"
            return "子任务全部通过串行队列完成", {"job_ids": job_ids}

        patched_handlers = dict(autopilot_service._STEP_HANDLERS)
        patched_handlers["shot_videos"] = dispatch_and_wait_step
        patched_handlers["export_episode"] = dispatch_and_wait_step

        with (
            mock.patch.object(generation_worker, "_provider", fake_image_provider),
            mock.patch.object(image_generation_service, "run_job", side_effect=fake_image_run_job),
            mock.patch.object(autopilot_service, "_STEP_HANDLERS", patched_handlers),
            mock.patch.object(autopilot_service, "JOB_POLL_INTERVAL_SECONDS", 0.01),
        ):
            generation_worker.start()
            try:
                # 若 start() 自动恢复了 pending run，直接等待其完成；
                # 这里故意验证不会死锁且在 3 秒内跑通 4 个串行子任务
                task = generation_worker._autopilot_tasks.get(run_id)
                assert task is not None
                await asyncio.wait_for(task, timeout=3.0)
            finally:
                await generation_worker.stop()

        assert len(executed_subjobs) == 4
        assert observed_queue_contained_run_id == [False, False]
        with isolated_db.session_ctx() as db:
            final_run = db.get(AutopilotRun, run_id)
            assert final_run is not None
            assert final_run.status == "completed"
            assert all(
                s["status"] == "completed"
                for s in autopilot_service.run_out(final_run)["steps"]
            )

    asyncio.run(scenario())


def test_concurrent_autopilot_runs_share_serial_queue_without_deadlock(
    isolated_db, fake_image_provider
):
    """两条 AutopilotRun 并发跑在独立 Task 通道中，共享串行 _queue 均无死锁完成。"""

    async def scenario() -> None:
        done_jobs: list[str] = []

        async def fake_image_run_job(job_id: str, provider) -> None:
            await asyncio.sleep(0.01)
            done_jobs.append(job_id)
            with isolated_db.session_ctx() as db:
                job = db.get(GenerationJob, job_id)
                assert job is not None
                job.status = "completed"
                db.commit()

        run_ids: list[str] = []
        project_by_run: dict[str, str] = {}
        with isolated_db.session_ctx() as db:
            for idx in range(2):
                out = autopilot_service.start_run(
                    db,
                    novel_text=f"第{idx + 1}章 风起\n\n主角踏入秘境。",
                    project_name=f"并发编排项目_{idx + 1}",
                    enqueue=False,
                )
                rid = out["id"]
                run_ids.append(rid)
                project_by_run[rid] = out["project_id"]
                run = db.get(AutopilotRun, rid)
                assert run is not None
                # 只留最后一步执行
                run.steps_json = json.dumps(
                    autopilot_service.initial_steps(
                        completed_keys=set(autopilot_service.AUTOPILOT_STEP_KEYS[:-1])
                    ),
                    ensure_ascii=False,
                )
                run.current_step = autopilot_service.AUTOPILOT_STEP_KEYS[-1]
                db.commit()

        async def last_step(rid: str) -> tuple[str, dict]:
            with isolated_db.session_ctx() as db:
                job = _new_job(
                    project_id=project_by_run[rid],
                    target_type="shot",
                    target_id=f"shot_{rid}",
                    status="pending",
                )
                db.add(job)
                db.commit()
                db.refresh(job)
                jid = job.id
            generation_worker.enqueue(jid)
            await autopilot_service.wait_for_job(rid, jid, poll_interval=0.01)
            return "并发完成", {"job_id": jid}

        patched_handlers = dict(autopilot_service._STEP_HANDLERS)
        patched_handlers["export_episode"] = last_step

        with (
            mock.patch.object(generation_worker, "_provider", fake_image_provider),
            mock.patch.object(image_generation_service, "run_job", side_effect=fake_image_run_job),
            mock.patch.object(autopilot_service, "_STEP_HANDLERS", patched_handlers),
        ):
            generation_worker.start()
            try:
                tasks = [generation_worker._autopilot_tasks[rid] for rid in run_ids]
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=3.0)
            finally:
                await generation_worker.stop()

        assert len(done_jobs) == 2
        with isolated_db.session_ctx() as db:
            for rid in run_ids:
                row = db.get(AutopilotRun, rid)
                assert row is not None
                assert row.status == "completed"

    asyncio.run(scenario())


# ------------------------------------------------------------------ 2. lifespan 迁移与重启恢复


def test_lifespan_runs_migrate_autopilot_runs_automatically(isolated_db, tmp_path):
    """验证 FastAPI lifespan 启动时会自动执行 migrate_autopilot_runs() 建表。"""
    import _support

    # 先显式删除表，模拟老库升级启动
    with isolated_db.engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS autopilot_runs"))
    assert "autopilot_runs" not in isolated_db.table_names()

    with _support.api_client(isolated_db, output_dir=tmp_path / "output") as test_client:
        assert "autopilot_runs" in isolated_db.table_names()
        resp = test_client.get("/api/v1/autopilot/runs")
        assert resp.status_code == 200
        assert resp.json() == {"runs": [], "total": 0}


def test_worker_restart_recovers_pending_and_running_runs_from_checkpoint(
    isolated_db, fake_image_provider
):
    """服务重启时自动将 pending / running 的 AutopilotRun 重新入队并从断点续跑，不重跑已完成步骤与终态记录。"""

    async def scenario() -> None:
        executed_steps: dict[str, list[str]] = {}

        with isolated_db.session_ctx() as db:
            # 1) 中断在 running（前 4 步 completed，第 5 步 assets 停在 running）
            r1 = autopilot_service.start_run(
                db, novel_text=SAMPLE_NOVEL, project_name="断点恢复_running", enqueue=False
            )["id"]
            row1 = db.get(AutopilotRun, r1)
            assert row1 is not None
            steps1 = autopilot_service.initial_steps(
                completed_keys=set(autopilot_service.AUTOPILOT_STEP_KEYS[:4])
            )
            steps1[4]["status"] = "running"
            row1.status = "running"
            row1.current_step = autopilot_service.AUTOPILOT_STEP_KEYS[4]
            row1.steps_json = json.dumps(steps1, ensure_ascii=False)

            # 2) 中断在 pending（前 7 步 completed）
            r2 = autopilot_service.start_run(
                db, novel_text=SAMPLE_NOVEL, project_name="断点恢复_pending", enqueue=False
            )["id"]
            row2 = db.get(AutopilotRun, r2)
            assert row2 is not None
            steps2 = autopilot_service.initial_steps(
                completed_keys=set(autopilot_service.AUTOPILOT_STEP_KEYS[:7])
            )
            row2.status = "pending"
            row2.current_step = autopilot_service.AUTOPILOT_STEP_KEYS[7]
            row2.steps_json = json.dumps(steps2, ensure_ascii=False)

            # 3) 终态 failed：重启不应自动重跑
            r_failed = autopilot_service.start_run(
                db, novel_text=SAMPLE_NOVEL, project_name="终态_failed", enqueue=False
            )["id"]
            row_failed = db.get(AutopilotRun, r_failed)
            assert row_failed is not None
            row_failed.status = "failed"
            row_failed.error_message = "历史失败"

            # 4) 终态 completed：重启不应自动重跑
            r_done = autopilot_service.start_run(
                db, novel_text=SAMPLE_NOVEL, project_name="终态_completed", enqueue=False
            )["id"]
            row_done = db.get(AutopilotRun, r_done)
            assert row_done is not None
            row_done.status = "completed"

            db.commit()

        def make_handler(step_key: str):
            async def _handler(rid: str) -> tuple[str, dict]:
                executed_steps.setdefault(rid, []).append(step_key)
                await asyncio.sleep(0.005)
                return f"完成 {step_key}", {"step": step_key}

            return _handler

        fake_handlers = {key: make_handler(key) for key in autopilot_service.AUTOPILOT_STEP_KEYS}

        with (
            mock.patch.object(generation_worker, "_provider", fake_image_provider),
            mock.patch.object(autopilot_service, "_STEP_HANDLERS", fake_handlers),
        ):
            generation_worker.start()
            try:
                assert r1 in generation_worker._autopilot_tasks
                assert r2 in generation_worker._autopilot_tasks
                assert r_failed not in generation_worker._autopilot_tasks
                assert r_done not in generation_worker._autopilot_tasks

                await asyncio.wait_for(
                    asyncio.gather(
                        generation_worker._autopilot_tasks[r1],
                        generation_worker._autopilot_tasks[r2],
                    ),
                    timeout=3.0,
                )
            finally:
                await generation_worker.stop()

        # 精确从断点步骤续跑，已完成步骤绝不重跑
        assert executed_steps[r1] == list(autopilot_service.AUTOPILOT_STEP_KEYS[4:])
        assert executed_steps[r2] == list(autopilot_service.AUTOPILOT_STEP_KEYS[7:])
        assert r_failed not in executed_steps
        assert r_done not in executed_steps

        with isolated_db.session_ctx() as db:
            assert db.get(AutopilotRun, r1).status == "completed"
            assert db.get(AutopilotRun, r2).status == "completed"
            assert db.get(AutopilotRun, r_failed).status == "failed"
            assert db.get(AutopilotRun, r_done).status == "completed"

    asyncio.run(scenario())


def test_graceful_stop_preserves_running_state_for_next_restart(
    isolated_db, fake_image_provider
):
    """服务 stop() 优雅停机取消协程时保留 running 状态，下次 start() 自动断点恢复至完成。"""

    async def scenario() -> None:
        entered_step = asyncio.Event()
        allow_finish = False
        ran_steps: list[str] = []

        with isolated_db.session_ctx() as db:
            run_id = autopilot_service.start_run(
                db, novel_text=SAMPLE_NOVEL, project_name="停机再重启项目", enqueue=False
            )["id"]
            row = db.get(AutopilotRun, run_id)
            assert row is not None
            row.steps_json = json.dumps(
                autopilot_service.initial_steps(
                    completed_keys=set(autopilot_service.AUTOPILOT_STEP_KEYS[:-2])
                ),
                ensure_ascii=False,
            )
            db.commit()

        async def blocking_step(rid: str) -> tuple[str, dict]:
            ran_steps.append("shot_videos")
            entered_step.set()
            if not allow_finish:
                await asyncio.sleep(60)
            return "视频完成", {}

        async def final_step(rid: str) -> tuple[str, dict]:
            ran_steps.append("export_episode")
            return "导出完成", {}

        fake_handlers = dict(autopilot_service._STEP_HANDLERS)
        fake_handlers["shot_videos"] = blocking_step
        fake_handlers["export_episode"] = final_step

        with (
            mock.patch.object(generation_worker, "_provider", fake_image_provider),
            mock.patch.object(autopilot_service, "_STEP_HANDLERS", fake_handlers),
        ):
            # 第一次启动并停在 shot_videos，随后模拟服务停机 stop()
            generation_worker.start()
            await asyncio.wait_for(entered_step.wait(), timeout=2.0)
            await generation_worker.stop()

            # 停机后不应被误标记为 cancelled 或 failed
            with isolated_db.session_ctx() as db:
                mid = db.get(AutopilotRun, run_id)
                assert mid is not None
                assert mid.status == "running"

            # 第二次启动：模拟服务重启，允许完成并自动恢复
            allow_finish = True
            generation_worker.start()
            try:
                task = generation_worker._autopilot_tasks.get(run_id)
                assert task is not None
                await asyncio.wait_for(task, timeout=3.0)
            finally:
                await generation_worker.stop()

        assert ran_steps == ["shot_videos", "shot_videos", "export_episode"]
        with isolated_db.session_ctx() as db:
            final_row = db.get(AutopilotRun, run_id)
            assert final_row is not None
            assert final_row.status == "completed"

    asyncio.run(scenario())


# ------------------------------------------------------------------ 3. 全部 7 个 REST API 路由


def test_api_start_get_list_and_validations(client):
    """覆盖 POST /autopilot/start、GET /autopilot/runs、GET /autopilot/runs/{id} 与校验边界。"""
    with mock.patch.object(generation_worker, "enqueue_autopilot", return_value=True) as spy_enqueue:
        # 1) 空正文 400
        resp_empty = client.post("/api/v1/autopilot/start", json={"novel_text": "   "})
        assert resp_empty.status_code == 400

        # 2) 未知 profile_id 400（不静默降级）
        resp_bad_profile = client.post(
            "/api/v1/autopilot/start",
            json={"novel_text": SAMPLE_NOVEL, "profile_id": "nonexistent_profile"},
        )
        assert resp_bad_profile.status_code == 400

        # 3) 正常启动
        resp = client.post(
            "/api/v1/autopilot/start",
            json={
                "novel_text": SAMPLE_NOVEL,
                "project_name": "夜雨孤灯",
                "profile_id": "local_dev",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        run_id = data["id"]
        project_id = data["project_id"]

        assert data["status"] == "pending"
        assert data["profile_id"] == "local_dev"
        assert data["profile_snapshot"]["name"] == "local_dev"
        assert data["total_steps"] == len(autopilot_service.AUTOPILOT_STEPS)
        assert data["completed_steps"] == 0
        assert data["current_step"] == "ingest_novel"
        spy_enqueue.assert_called_once_with(run_id)

        # 验证原文完整保存在 Stage 1 与 Stage 3，未被截断
        with client.isolated_db.session_ctx() as db:
            s1 = workflow_service.content(workflow_service.get_state(db, project_id, 1))
            s3 = workflow_service.content(workflow_service.get_state(db, project_id, 3))
            assert s1["original_text"] == SAMPLE_NOVEL.strip()
            assert SAMPLE_NOVEL.strip() in s3["novel"]["text"]

        # 4) 同项目已有活跃运行再启动 -> 409
        resp_dup = client.post(
            "/api/v1/autopilot/start",
            json={"novel_text": SAMPLE_NOVEL, "project_id": project_id},
        )
        assert resp_dup.status_code == 409

        # 5) GET /autopilot/runs/{id}
        resp_get = client.get(f"/api/v1/autopilot/runs/{run_id}")
        assert resp_get.status_code == 200
        assert resp_get.json()["id"] == run_id

        # 不存在的 id -> 404
        assert client.get("/api/v1/autopilot/runs/autopilot_missing").status_code == 404

        # 6) GET /autopilot/runs 列表与过滤
        resp_list = client.get("/api/v1/autopilot/runs", params={"project_id": project_id})
        assert resp_list.status_code == 200
        listed = resp_list.json()
        assert listed["total"] == 1
        assert listed["runs"][0]["id"] == run_id

        resp_empty_status = client.get("/api/v1/autopilot/runs", params={"status": "completed"})
        assert resp_empty_status.status_code == 200
        assert resp_empty_status.json()["total"] == 0


def test_api_upload_starts_autopilot_and_rejects_invalid_files(client):
    """覆盖 POST /autopilot/upload：支持 TXT/MD 文档上传、拒绝非法后缀与空文档。"""
    with mock.patch.object(generation_worker, "enqueue_autopilot", return_value=True) as spy_enqueue:
        # 1) 正常上传 .txt
        resp = client.post(
            "/api/v1/autopilot/upload",
            files={"file": ("青云录.txt", SAMPLE_NOVEL.encode("utf-8"), "text/plain")},
            data={"profile_id": "cloud_hq"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["profile_id"] == "cloud_hq"
        assert body["profile_snapshot"]["name"] == "cloud_hq"
        assert body["status"] == "pending"
        spy_enqueue.assert_called_once_with(body["id"])

        with client.isolated_db.session_ctx() as db:
            proj = db.get(Project, body["project_id"])
            assert proj is not None
            assert proj.name == "青云录"
            assert proj.novel_name == "青云录"

        # 2) 不支持的格式 -> 422
        resp_bad = client.post(
            "/api/v1/autopilot/upload",
            files={"file": ("malware.exe", b"MZ\x90\x00", "application/octet-stream")},
        )
        assert resp_bad.status_code == 422

        # 3) 空文件 -> 400
        resp_blank = client.post(
            "/api/v1/autopilot/upload",
            files={"file": ("empty.md", b"   \n  ", "text/markdown")},
        )
        assert resp_blank.status_code == 400


def test_api_cancel_and_resume_checkpoint_semantics(client):
    """覆盖 POST /autopilot/runs/{id}/cancel 与 POST /autopilot/runs/{id}/resume。"""
    with (
        mock.patch.object(generation_worker, "enqueue_autopilot", return_value=True) as spy_enqueue,
        mock.patch.object(generation_worker, "cancel_autopilot", return_value=True) as spy_cancel,
    ):
        start_resp = client.post(
            "/api/v1/autopilot/start",
            json={"novel_text": SAMPLE_NOVEL, "project_name": "取消与恢复测试"},
        )
        assert start_resp.status_code == 200
        run_id = start_resp.json()["id"]
        project_id = start_resp.json()["project_id"]

        # 构造运行中现场：前 3 步 completed，第 4 步 script 正在 running，外加一条 pending 子任务
        with client.isolated_db.session_ctx() as db:
            run = db.get(AutopilotRun, run_id)
            assert run is not None
            steps = autopilot_service.initial_steps(
                completed_keys={"ingest_novel", "story_bible", "episode_plan"}
            )
            steps[3]["status"] = "running"
            run.status = "running"
            run.current_step = "script"
            run.steps_json = json.dumps(steps, ensure_ascii=False)

            subjob = _new_job(
                project_id=project_id,
                target_type="shot",
                target_id="shot_1",
                status="pending",
            )
            db.add(subjob)
            db.commit()
            subjob_id = subjob.id

        # 进行中不能 resume -> 409
        assert client.post(f"/api/v1/autopilot/runs/{run_id}/resume").status_code == 409

        # 取消：置 cancelled、联级取消子任务、触发 generation_worker.cancel_autopilot
        cancel_resp = client.post(f"/api/v1/autopilot/runs/{run_id}/cancel")
        assert cancel_resp.status_code == 200
        cancelled = cancel_resp.json()
        assert cancelled["status"] == "cancelled"
        assert cancelled["steps"][3]["status"] == "cancelled"
        assert cancelled["completed_steps"] == 3
        spy_cancel.assert_called_once_with(run_id)

        with client.isolated_db.session_ctx() as db:
            job_row = db.get(GenerationJob, subjob_id)
            assert job_row is not None
            assert job_row.status == "cancelled"

        # 终态再取消 -> 409
        assert client.post(f"/api/v1/autopilot/runs/{run_id}/cancel").status_code == 409

        # 从断点恢复：前 3 步保持 completed，第 4 步复位 pending，重新入队
        resume_resp = client.post(f"/api/v1/autopilot/runs/{run_id}/resume")
        assert resume_resp.status_code == 200
        resumed = resume_resp.json()
        assert resumed["status"] == "pending"
        assert resumed["current_step"] == "script"
        assert resumed["completed_steps"] == 3
        assert resumed["error_message"] is None
        assert resumed["steps"][0]["status"] == "completed"
        assert resumed["steps"][3]["status"] == "pending"
        assert spy_enqueue.call_count == 2
        assert spy_enqueue.call_args_list[-1].args == (run_id,)

        # 404 校验
        assert client.post("/api/v1/autopilot/runs/not_found/cancel").status_code == 404
        assert client.post("/api/v1/autopilot/runs/not_found/resume").status_code == 404


def test_api_next_episode_reuses_project_steps_and_handles_exhausted_episodes(client):
    """覆盖 POST /projects/{pid}/autopilot/next-episode：复用前置产物、继承 Profile、追加新集。"""
    with mock.patch.object(generation_worker, "enqueue_autopilot", return_value=True) as spy_enqueue:
        # 先启动第 1 集（使用 cloud_hq），并模拟第 1 集已完成导出 + 规划了第 2 集
        first = client.post(
            "/api/v1/autopilot/start",
            json={
                "novel_text": SAMPLE_NOVEL,
                "project_name": "长篇连载",
                "profile_id": "cloud_hq",
            },
        ).json()
        project_id = first["project_id"]
        first_run_id = first["id"]

        with client.isolated_db.session_ctx() as db:
            # 填充 Stage 1 Story Bible 与 Stage 2 规划
            s1 = workflow_service.content(workflow_service.get_state(db, project_id, 1))
            s1["story_bible"] = {"title": "长篇连载", "genre": "玄幻"}
            workflow_service.save_content(db, project_id, 1, s1)
            workflow_service.save_content(
                db,
                project_id,
                2,
                {"episodes": [{"episode_number": 1, "title": "第一集"}, {"episode_number": 2, "title": "第二集"}]},
            )

            ep1 = Episode(project_id=project_id, episode_number=1, title="第一集")
            ep2 = Episode(project_id=project_id, episode_number=2, title="第二集")
            db.add_all([ep1, ep2])
            db.flush()

            export_job = _new_job(
                project_id=project_id,
                episode_id=ep1.id,
                target_type="export",
                target_id=ep1.id,
                status="completed",
            )
            db.add(export_job)
            db.flush()
            db.add(
                EpisodeExport(
                    project_id=project_id,
                    episode_id=ep1.id,
                    generation_job_id=export_job.id,
                    version=1,
                    file_path="episode_1/v1/episode.mp4",
                )
            )
            first_run = db.get(AutopilotRun, first_run_id)
            assert first_run is not None
            first_run.episode_id = ep1.id
            first_run.status = "completed"
            db.commit()
            ep2_id = ep2.id

        # 1) 启动下一集（不传 body）：自动命中第 2 集、继承 cloud_hq、复用前 3 步
        resp_next = client.post(f"/api/v1/projects/{project_id}/autopilot/next-episode")
        assert resp_next.status_code == 200
        next_run = resp_next.json()
        assert next_run["episode_id"] == ep2_id
        assert next_run["profile_id"] == "cloud_hq"
        assert next_run["current_step"] == "script"
        assert next_run["completed_steps"] == 3
        assert [s["key"] for s in next_run["steps"] if s["status"] == "completed"] == [
            "ingest_novel",
            "story_bible",
            "episode_plan",
        ]
        assert spy_enqueue.call_args_list[-1].args == (next_run["id"],)

        # 模拟第 2 集也已完成导出
        with client.isolated_db.session_ctx() as db:
            run2 = db.get(AutopilotRun, next_run["id"])
            assert run2 is not None
            run2.status = "completed"
            job2 = _new_job(
                project_id=project_id,
                episode_id=ep2_id,
                target_type="export",
                target_id=ep2_id,
                status="completed",
            )
            db.add(job2)
            db.flush()
            db.add(
                EpisodeExport(
                    project_id=project_id,
                    episode_id=ep2_id,
                    generation_job_id=job2.id,
                    version=1,
                    file_path="episode_2/v1/episode.mp4",
                )
            )
            db.commit()

        # 2) 所有集都已导出且未提供新正文 -> 409
        resp_exhausted = client.post(f"/api/v1/projects/{project_id}/autopilot/next-episode")
        assert resp_exhausted.status_code == 409

        # 3) 传入新小说正文 -> 自动创建第 3 集并追加章节到 Stage 3
        ep3_text = "第三章 破晓\n\n晨光破云，古剑发出清越长鸣。"
        resp_ep3 = client.post(
            f"/api/v1/projects/{project_id}/autopilot/next-episode",
            json={"novel_text": ep3_text, "profile_id": "local_dev"},
        )
        assert resp_ep3.status_code == 200
        run3 = resp_ep3.json()
        assert run3["profile_id"] == "local_dev"
        with client.isolated_db.session_ctx() as db:
            ep3 = db.get(Episode, run3["episode_id"])
            assert ep3 is not None
            assert ep3.episode_number == 3
            s3 = workflow_service.content(workflow_service.get_state(db, project_id, 3))
            assert "晨光破云" in s3["novel"]["text"]

        # 4) 不存在的项目 -> 404
        assert (
            client.post("/api/v1/projects/proj_missing/autopilot/next-episode").status_code
            == 404
        )
