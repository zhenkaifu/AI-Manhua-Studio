"""回归测试：删除镜头 / 删除项目时的外键级联顺序。

背景
----
线上报错：

    (sqlite3.IntegrityError) FOREIGN KEY constraint failed
    [SQL: DELETE FROM generation_jobs WHERE generation_jobs.shot_id IN (?, ?)]
    [parameters: ('shot_4b2812a39abc', 'shot_0cb7d7d00b02')]

根因：``generation_jobs`` 被多张"版本表"引用（``shot_images`` /
``shot_videos`` / ``shot_voices``），而重新生成分镜与删除项目的删除列表是
在 ``shot_voices`` 落地之前写死的。SQLite 开着 ``PRAGMA foreign_keys=ON``，
于是删除父表 ``generation_jobs`` 时被残留的子表行拦下，整次分镜生成回滚。

这些测试都用**真实的** SQLite 外键约束（测试基础设施沿用生产 pragma），
并把子表行真的建出来，因此能锁定"漏删哪张表"这类回归——如果再次漏删，
下面的断言会以同样的 IntegrityError 失败。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.database.models import (
    Asset,
    AutopilotRun,
    Episode,
    EpisodeExport,
    GenerationJob,
    ProductionState,
    Project,
    Shot,
    ShotEntityLink,
    ShotImage,
    ShotVideo,
    ShotVoice,
)
from app.services import production_service, project_service, shot_cleanup, workflow_service


# --------------------------------------------------------------- 数据准备辅助

def _make_project_with_episode(db):
    project = Project(name="级联清理测试项目")
    db.add(project)
    db.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="第一集")
    db.add(episode)
    db.flush()
    return project, episode


def _make_shot(db, episode, shot_index: int, dialogue: str | None = "云希：你终于来了。"):
    shot = Shot(
        episode_id=episode.id,
        shot_index=shot_index,
        duration=4,
        scene="门厅",
        camera="medium shot",
        action="推门而入",
        dialogue=dialogue,
        visual_prompt="a dim hallway",
    )
    db.add(shot)
    db.flush()
    return shot


def _make_job(db, project, episode, shot, seed: int):
    job = GenerationJob(
        project_id=project.id,
        episode_id=episode.id,
        shot_id=shot.id,
        target_type="shot",
        target_id=shot.id,
        status="completed",
        prompt="p",
        seed=seed,
    )
    db.add(job)
    db.flush()
    return job


def _make_asset(db, project, name: str) -> Asset:
    """Asset 只有 file_path（相对 data/），这里仅需满足外键，不真写盘。"""
    asset = Asset(
        project_id=project.id,
        asset_type="shot_image",
        file_path=f"projects/{project.id}/{name}.png",
        mime_type="image/png",
    )
    db.add(asset)
    db.flush()
    return asset


def _fill_all_dependents(db, project, episode):
    """为两个镜头建满**全部**版本表行，模拟真实生产数据的完整状态。

    刻意覆盖 shot_voices（P1 新表）与 shot_videos：这两个正是线上报错里
    被漏删、导致 generation_jobs 删除失败的引用方。
    """
    shots = [_make_shot(db, episode, index) for index in (1, 2)]
    rows = {"shots": shots, "jobs": [], "voices": [], "images": [], "videos": [], "links": []}
    for offset, shot in enumerate(shots):
        job = _make_job(db, project, episode, shot, seed=100 + offset)
        asset = _make_asset(db, project, f"shot{shot.shot_index}")
        rows["jobs"].append(job)
        rows["images"].append(
            ShotImage(
                shot_id=shot.id,
                asset_id=asset.id,
                generation_job_id=job.id,
                variation_index=0,
                version=1,
            )
        )
        rows["videos"].append(
            ShotVideo(shot_id=shot.id, asset_id=asset.id, generation_job_id=job.id)
        )
        rows["voices"].append(
            ShotVoice(
                shot_id=shot.id,
                asset_id=asset.id,
                generation_job_id=job.id,
                version=1,
                text="云希：你终于来了。",
                voice="zh-CN-YunxiNeural",
                duration=2.0,
            )
        )
        rows["links"].append(
            ShotEntityLink(
                shot_id=shot.id,
                entity_type="character",
                entity_id=None,
                mention_text="云希",
                match_method="exact",
            )
        )
    db.add_all(
        rows["images"] + rows["videos"] + rows["voices"] + rows["links"]
    )
    db.commit()
    return rows


def _count(db, model) -> int:
    return db.query(model).count()


# ----------------------------------------------------------- shot_cleanup 本身

def test_purge_shot_dependents_removes_every_version_table(db_session):
    """统一清理入口必须覆盖全部镜头版本表，否则 generation_jobs 删不掉。"""
    project, episode = _make_project_with_episode(db_session)
    rows = _fill_all_dependents(db_session, project, episode)
    shot_ids = [shot.id for shot in rows["shots"]]

    removed = shot_cleanup.purge_shot_dependents(db_session, shot_ids)
    db_session.commit()

    # 返回值是一份可观测的清理清单（便于日志排查），键名即表名。
    assert set(removed) == {
        "shot_voices", "shot_videos", "shot_images", "shot_entity_links", "generation_jobs",
    }
    for table in ("shot_voices", "shot_videos", "shot_images", "shot_entity_links", "generation_jobs"):
        assert removed[table] == 2, f"{table} 应删除 2 行，实际 {removed[table]}"
        assert _count(db_session, {
            "shot_voices": ShotVoice,
            "shot_videos": ShotVideo,
            "shot_images": ShotImage,
            "shot_entity_links": ShotEntityLink,
            "generation_jobs": GenerationJob,
        }[table]) == 0

    # 镜头父表行本函数不动，由调用方删除（事务边界留给调用方）。
    assert _count(db_session, Shot) == 2


def test_purge_shot_dependents_is_idempotent_and_ignores_empty_input(db_session):
    """空入参与重复调用都必须是安全的空操作（防 Worker 重试时炸第二次）。"""
    assert shot_cleanup.purge_shot_dependents(db_session, []) == {}
    assert shot_cleanup.purge_shot_dependents(db_session, ["", None]) == {}

    project, episode = _make_project_with_episode(db_session)
    rows = _fill_all_dependents(db_session, project, episode)
    shot_ids = [shot.id for shot in rows["shots"]]

    shot_cleanup.purge_shot_dependents(db_session, shot_ids)
    db_session.commit()
    again = shot_cleanup.purge_shot_dependents(db_session, shot_ids)
    db_session.commit()
    assert set(again.values()) == {0}


def test_purge_shot_dependents_keeps_episode_export_rows(db_session):
    """整集导出记录是「只增不改」的交付物，绝不能被镜头清理顺手删掉。"""
    project, episode = _make_project_with_episode(db_session)
    rows = _fill_all_dependents(db_session, project, episode)
    export_job = GenerationJob(
        project_id=project.id,
        episode_id=episode.id,
        shot_id=None,
        target_type="episode_export",
        target_id=episode.id,
        status="completed",
        prompt="export",
        seed=7,
    )
    db_session.add(export_job)
    db_session.flush()
    export = EpisodeExport(
        project_id=project.id,
        episode_id=episode.id,
        generation_job_id=export_job.id,
        version=1,
        file_path=f"{episode.id}/v1/episode.mp4",
    )
    db_session.add(export)
    db_session.commit()

    shot_cleanup.purge_shot_dependents(db_session, [shot.id for shot in rows["shots"]])
    db_session.commit()

    assert _count(db_session, EpisodeExport) == 1
    assert db_session.query(GenerationJob).filter(
        GenerationJob.id == export_job.id
    ).count() == 1


# ------------------------------------------------- 分镜重生成（线上报错现场）

class _FakeLLM:
    """只回分镜 JSON 的 LLM 替身；不联网、不产生费用。"""

    def __init__(self, shots):
        self._shots = shots
        self.prompts: list[str] = []

    async def generate_json(self, system, prompt):
        self.prompts.append(prompt)
        return {"shots": self._shots}


def _prepare_approved_script(db, project, episode):
    """把剧集剧本阶段置为 APPROVED，让分镜生成通过前置校验。"""
    state = workflow_service.get_state(db, project.id, 4, episode.id)
    state.content_json = json.dumps(
        {
            "title": "第一集",
            "summary": "云希推门而入。",
            "scenes": [
                {
                    "scene_number": 1,
                    "location": "门厅",
                    "time_environment": "夜",
                    "duration_seconds": 8,
                    "characters": ["云希"],
                    "narrative": "云希推门而入。",
                    "plot_beats": ["推门", "入内"],
                    "action": "推门",
                    "dialogue": [{"character": "云希", "line": "你终于来了。"}],
                }
            ],
        },
        ensure_ascii=False,
    )
    state.status = "APPROVED"
    db.commit()
    return state


def test_regenerate_storyboard_drops_stale_shots_with_voice_rows(db_session, monkeypatch):
    """线上报错现场复现：旧镜头带配音/视频/出图行时重新生成分镜必须成功。

    修复前这里会抛 ``(sqlite3.IntegrityError) FOREIGN KEY constraint failed``
    （DELETE FROM generation_jobs WHERE shot_id IN (...)），整次生成回滚。
    """
    project, episode = _make_project_with_episode(db_session)
    _prepare_approved_script(db_session, project, episode)
    rows = _fill_all_dependents(db_session, project, episode)
    stale_ids = [shot.id for shot in rows["shots"]]

    # 新分镜只留 1 个镜头（index=1 复用），index=2 成为 stale。
    llm = _FakeLLM([
        {
            "id": 1,
            "duration": 8,
            "scene": "门厅",
            "camera": "medium shot",
            "characters": ["云希"],
            "action": "推门而入",
            "dialogue": "云希：你终于来了。",
            "visual_prompt": "a dim hallway, cinematic",
        }
    ])
    monkeypatch.setattr(production_service, "get_llm_provider", lambda: llm)

    result = asyncio.run(
        production_service.generate_storyboard(db_session, project.id, episode.id)
    )

    # 生成成功（没有 IntegrityError 冒泡成 HTTPException 502）。
    assert result is not None
    remaining = db_session.query(Shot).filter(Shot.episode_id == episode.id).all()
    assert [shot.shot_index for shot in remaining] == [1]
    assert remaining[0].id == stale_ids[0], "被复用的镜头应保留原 id（历史素材不失效）"

    # 被淘汰镜头的全部子版本行与生成任务都已清空，不留悬空外键。
    for model in (ShotVoice, ShotVideo, ShotImage, ShotEntityLink):
        assert db_session.query(model).filter(model.shot_id == stale_ids[1]).count() == 0
    assert db_session.query(GenerationJob).filter(
        GenerationJob.shot_id == stale_ids[1]
    ).count() == 0

    # 保留镜头的历史素材不受影响。
    assert db_session.query(ShotVoice).filter(
        ShotVoice.shot_id == stale_ids[0]
    ).count() == 1


def test_regenerate_storyboard_still_refuses_when_stale_shot_has_active_job(db_session, monkeypatch):
    """既有强校验不能被这次修复削弱：旧镜头有排队任务时仍要拒绝。"""
    from fastapi import HTTPException

    project, episode = _make_project_with_episode(db_session)
    _prepare_approved_script(db_session, project, episode)
    rows = _fill_all_dependents(db_session, project, episode)
    rows["jobs"][1].status = "running"
    db_session.commit()

    llm = _FakeLLM([
        {
            "id": 1, "duration": 8, "scene": "门厅", "camera": "medium shot",
            "characters": ["云希"], "action": "推门而入", "dialogue": "x",
            "visual_prompt": "a dim hallway",
        }
    ])
    monkeypatch.setattr(production_service, "get_llm_provider", lambda: llm)

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            production_service.generate_storyboard(db_session, project.id, episode.id)
        )
    assert excinfo.value.status_code == 502
    assert "排队" in str(excinfo.value.detail)

    # 拒绝后旧数据必须原样保留（不能留下半删状态）。
    assert db_session.query(Shot).filter(Shot.episode_id == episode.id).count() == 2


# --------------------------------------------------------- 删除项目（同一坑）

def test_delete_project_with_full_shot_dependents(db_session):
    """删项目同样会漏删 shot_voices / shot_videos / episode_exports / autopilot_runs。

    修复前：删除 generation_jobs 时被 shot_voices 外键拦下，
    报 ``FOREIGN KEY constraint failed``，项目永远删不掉。
    """
    project, episode = _make_project_with_episode(db_session)
    rows = _fill_all_dependents(db_session, project, episode)

    export_job = GenerationJob(
        project_id=project.id,
        episode_id=episode.id,
        shot_id=None,
        target_type="episode_export",
        target_id=episode.id,
        status="completed",
        prompt="export",
        seed=9,
    )
    db_session.add(export_job)
    db_session.flush()
    export = EpisodeExport(
        project_id=project.id,
        episode_id=episode.id,
        generation_job_id=export_job.id,
        version=1,
        file_path=f"{episode.id}/v1/episode.mp4",
    )
    db_session.add(export)
    db_session.flush()
    run = AutopilotRun(
        project_id=project.id,
        episode_id=episode.id,
        status="completed",
        export_id=export.id,
        steps_json="[]",
        profile_snapshot_json="{}",
    )
    db_session.add(run)
    db_session.commit()

    project_service.delete_project(db_session, project.id)

    assert db_session.get(Project, project.id) is None
    for model in (
        Episode, Shot, GenerationJob, ShotImage, ShotVideo, ShotVoice,
        ShotEntityLink, EpisodeExport, AutopilotRun, ProductionState,
    ):
        assert db_session.query(model).count() == 0, f"{model.__tablename__} 未被清理"


def test_delete_project_isolates_other_projects(db_session):
    """删项目不得影响其他项目的数据（防止修 bug 顺手扩大删除范围）。"""
    doomed, doomed_episode = _make_project_with_episode(db_session)
    _fill_all_dependents(db_session, doomed, doomed_episode)

    keeper = Project(name="幸免项目")
    db_session.add(keeper)
    db_session.flush()
    keeper_episode = Episode(project_id=keeper.id, episode_number=1, title="一")
    db_session.add(keeper_episode)
    db_session.flush()
    keeper_rows = _fill_all_dependents(db_session, keeper, keeper_episode)

    project_service.delete_project(db_session, doomed.id)

    assert db_session.get(Project, keeper.id) is not None
    assert db_session.query(Shot).filter(
        Shot.episode_id == keeper_episode.id
    ).count() == 2
    # 幸免项目有 2 个镜头 → 每张版本表各 2 行、2 个生成任务，全部原样保留。
    for model in (ShotVoice, ShotVideo, ShotImage, ShotEntityLink):
        assert db_session.query(model).count() == 2, model.__tablename__
        assert db_session.query(model).filter(
            model.shot_id.in_([s.id for s in keeper_rows["shots"]])
        ).count() == 2
    assert db_session.query(GenerationJob).filter(
        GenerationJob.project_id == keeper.id
    ).count() == 2
    assert db_session.query(Episode).filter(
        Episode.project_id == keeper.id
    ).count() == 1
