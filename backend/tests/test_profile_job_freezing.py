"""T3 验收测试：生图 / 生视频任务接入 Profile 快照冻结与执行期防漂移。

覆盖点（逐条对应验收标准，每条都有真实 assert）：

    验收 1 —— 建任务时经 ``freeze_profile_snapshot`` 强校验并冻结快照
        * 生图 ``create_job_for_shot`` / ``create_job_for_entity`` /
          ``regenerate_shot`` / ``create_jobs_for_episode`` 均支持可选 ``profile_id``；
        * 生视频 ``create_job`` / ``create_jobs_for_episode`` 同样支持；
        * 冻结结果写进任务快照（生图：``reference_override.profile_snapshot``；
          生视频：``reference_override.profile_snapshot`` + ``video_model_profile``）。

    验收 2 —— 排队期间切全局 Profile / 环境变量，``run_job`` 仍按冻结快照执行
        * 生图：建任务后把全局 ``settings.profile_name`` / ``image_model`` 改成云端档，
          ``run_job`` 送给 Provider 的 ``model_name`` / 尺寸 / 步数一动不动；
        * 生视频：建任务后改全局视频配置，``run_job`` 送给 Provider 的 ``profile``
          仍是任务里冻结的那一份（模型 / 采样器 / 步数）。

    验收 3 —— 非法 ``profile_id`` / 越界参数在建任务时返回中文 400，不写脏任务
        * 未知档位名 → 400 且 detail 含「未知的算力/模型 Profile」；
        * 越界步数（生图 999 步 / 生视频超出档案能力）→ 400；
        * 被拒之后 ``generation_jobs`` 表**零新增行**（不写脏任务）。

全部离线：``generation_worker.enqueue`` 被替换成同步替身，Provider 是记录参数的
本地替身；数据库、``data/``、``output/`` 都指向 ``tmp_path``（见 conftest）。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import HTTPException

import _support
from app.core import profiles
from app.core.config import settings
from app.database.models import (
    Asset,
    Character,
    Episode,
    GenerationJob,
    Project,
    Shot,
    ShotImage,
)
from app.services import image_generation_service as isvc
from app.services import video_generation_service as vsvc


# ------------------------------------------------------------------ 夹具 / 造数


@pytest.fixture(autouse=True)
def _stub_worker(monkeypatch):
    """建任务只落库、不真跑队列（队列会去拉 ComfyUI）。"""
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue",
        _support.stub_generation_worker(),
        raising=True,
    )


def _seed_episode(db, *, shots: int = 1):
    """建项目 + 集 + 若干镜头（生图任务的最小前置数据）。"""
    project = Project(name="Profile 冻结项目")
    db.add(project)
    db.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="第一集")
    db.add(episode)
    db.flush()
    created = []
    for index in range(1, shots + 1):
        shot = Shot(
            episode_id=episode.id, shot_index=index, duration=3,
            dialogue="林昭：这条街我走过一千次。", action="推门而入", scene="雨夜长街",
        )
        db.add(shot)
        created.append(shot)
    db.commit()
    for shot in created:
        db.refresh(shot)
    return project, episode, created


def _seed_final_image(db, project, shot) -> ShotImage:
    """插入「人工定稿」分镜图：``shot_images.generation_job_id`` 是 NOT NULL。"""
    asset = Asset(
        project_id=project.id, asset_type="shot_image",
        file_path=f"projects/{project.id}/images/{shot.id}.png", mime_type="image/png",
    )
    db.add(asset)
    db.flush()
    image_job = GenerationJob(
        project_id=project.id, episode_id=shot.episode_id, shot_id=shot.id,
        target_type="shot", target_id=shot.id, prompt="定稿图片", seed=1,
        status="completed", progress=100,
    )
    db.add(image_job)
    db.flush()
    image = ShotImage(
        shot_id=shot.id, asset_id=asset.id, generation_job_id=image_job.id,
        variation_index=1, version=1, is_selected=True,
    )
    db.add(image)
    db.commit()
    db.refresh(image)
    return image


def _seed_episode_shot(db) -> tuple[Project, Episode, Shot]:
    """在同一临时库里再建一个项目 + 集 + 镜头（用于需要「另一个镜头」的用例）。"""
    return _seed_episode(db)


def _job_rows(db) -> int:
    return db.query(GenerationJob).count()


class _RecordingImageProvider:
    """记录 ``generate`` 的入参，证明 worker 用的是任务冻结值而非当前配置。"""

    name = "recording-image"

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def generate(self, prompt, negative_prompt, seed, width, height, steps, upscale, **kwargs):
        self.calls.append(
            {
                "prompt": prompt, "negative_prompt": negative_prompt, "seed": seed,
                "width": width, "height": height, "steps": steps, "upscale": upscale,
                **kwargs,
            }
        )
        return b"\x89PNG\r\n\x1a\n"


class _RecordingVideoProvider:
    """记录 ``generate_video`` 的入参（含 ``profile``）。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def generate_video(self, **kwargs):
        self.calls.append(kwargs)
        return b"fake-mp4-bytes"


# ------------------------------------------------------------------ 验收 1：生图冻结


def test_shot_image_job_freezes_profile_snapshot(db_session):
    """``create_job_for_shot(profile_id='local_dev')`` 必须把成套档位冻结进任务。"""
    db = db_session
    _, _, (shot,) = _seed_episode(db)

    created = isvc.create_job_for_shot(db, shot.id, profile_id="local_dev")
    job = db.get(GenerationJob, created["id"])
    snapshot = json.loads(job.reference_override)["profile_snapshot"]

    # 档位名与成套关键字段都被冻结（可 JSON 序列化，不是运行时对象引用）
    assert snapshot["name"] == "local_dev"
    assert snapshot["profile_name"] == "local_dev"
    assert snapshot["freeze_version"] == 1
    assert snapshot["image_model"] == profiles.PROFILE_CATALOG["local_dev"]["image_model"]
    assert snapshot["video_model_profile"]["model_id"] == "ltxv"
    # 任务本身的模型来自档位，而不是散落的默认值
    assert job.generation_model == snapshot["image_model"]
    # 既有输出契约不变：reference_summary 仍只统计参考图
    assert created["reference_summary"] == {"character": [], "scene": [], "count": 0}


def test_cloud_hq_profile_freezes_its_own_model(db_session):
    """``cloud_hq`` 冻结的是 SDXL 动漫底模，不是本地档权重（不静默回退）。"""
    db = db_session
    _, _, (shot,) = _seed_episode(db)

    created = isvc.create_job_for_shot(db, shot.id, profile_id="cloud_hq")
    job = db.get(GenerationJob, created["id"])
    snapshot = json.loads(job.reference_override)["profile_snapshot"]

    assert snapshot["name"] == "cloud_hq"
    assert snapshot["image_model"] == "checkpoint:sdxl:animagineXL_v31.safetensors"
    assert job.generation_model == "checkpoint:sdxl:animagineXL_v31.safetensors"
    assert snapshot["video_model_profile"]["model_id"] == "wan21"


def test_no_profile_argument_keeps_legacy_behaviour(db_session):
    """不传 ``profile_id`` 时行为零变化：不带档位快照、模型沿用默认值。"""
    db = db_session
    _, _, (shot,) = _seed_episode(db)

    created = isvc.create_job_for_shot(db, shot.id)
    job = db.get(GenerationJob, created["id"])
    assert "profile_snapshot" not in json.loads(job.reference_override)
    assert job.generation_model == isvc.DEFAULT_IMAGE_MODEL
    assert job.steps == isvc._default_steps(isvc.DEFAULT_IMAGE_MODEL)


def test_entity_and_regenerate_and_episode_jobs_freeze_profile(db_session):
    """其余三个建任务入口（档案 / 重生成 / 整集）同样支持并冻结档位。"""
    db = db_session
    # 两个镜头：第一个留给 regenerate（会占用 pending 名额），第二个给整集批量。
    project, episode, shots = _seed_episode(db, shots=2)
    character = Character(project_id=project.id, name="林昭")
    db.add(character)
    db.commit()

    entity = isvc.create_job_for_entity(
        db, "character", character.id, profile_id="local_dev"
    )
    entity_job = db.get(GenerationJob, entity["id"])
    assert json.loads(entity_job.reference_override)["profile_snapshot"]["name"] == "local_dev"

    regenerated = isvc.regenerate_shot(db, shots[0].id, profile_id="local_dev")
    regen_job = db.get(GenerationJob, regenerated["id"])
    regen_snapshot = json.loads(regen_job.reference_override)["profile_snapshot"]
    assert regen_snapshot["name"] == "local_dev"
    assert regen_job.generation_model == regen_snapshot["image_model"]

    batch = isvc.create_jobs_for_episode(db, episode.id, profile_id="local_dev")
    # 镜头 1 已有进行中的任务 → 409 被跳过；镜头 2 必须真的建出任务。
    assert batch["created"], "整集批量必须真的建出任务"
    assert batch["skipped"] == 1
    for job_id in batch["created"]:
        frozen = json.loads(db.get(GenerationJob, job_id).reference_override)
        assert frozen["profile_snapshot"]["name"] == "local_dev"


def test_episode_batch_uses_profile_model_default_steps(db_session):
    """整集批量指定 ``cloud_hq`` 时，步数必须按档位的 SDXL 模型推算（不是本地 4 步）。"""
    db = db_session
    _, episode, _ = _seed_episode(db, shots=1)

    batch = isvc.create_jobs_for_episode(db, episode.id, profile_id="cloud_hq")
    assert batch["created"], "整集批量必须真的建出任务"
    job = db.get(GenerationJob, batch["created"][0])
    snapshot = json.loads(job.reference_override)["profile_snapshot"]
    assert job.generation_model == snapshot["image_model"]
    assert job.steps == isvc._default_steps(snapshot["image_model"])
    assert job.steps == 24, "SDXL checkpoint 档的默认步数应与本地 SD1.5 档不同"
    assert job.variations == 1  # 未传 variations 时仍是默认 1，未被快照改写


# ------------------------------------------------------------------ 验收 3：非法输入 400


def test_unknown_image_profile_returns_chinese_400_without_writing_job(db_session):
    """未知档位名：建任务即 400，且**不落库**（不写脏任务）。"""
    db = db_session
    _, _, (shot,) = _seed_episode(db)
    before = _job_rows(db)

    with pytest.raises(HTTPException) as excinfo:
        isvc.create_job_for_shot(db, shot.id, profile_id="不存在的档位")

    assert excinfo.value.status_code == 400
    assert "未知的算力/模型 Profile" in str(excinfo.value.detail)
    assert _job_rows(db) == before


def test_out_of_range_steps_returns_400_without_truncating(db_session):
    """越界参数必须 400 并给出合法范围，绝不静默截断成 40 步。"""
    db = db_session
    _, _, (shot,) = _seed_episode(db)
    before = _job_rows(db)

    with pytest.raises(HTTPException) as excinfo:
        isvc.create_job_for_shot(db, shot.id, steps=999, profile_id="local_dev")

    detail = str(excinfo.value.detail)
    assert excinfo.value.status_code == 400
    assert "步数" in detail and "超出合法范围" in detail
    assert _job_rows(db) == before


def test_unknown_video_profile_returns_400_without_writing_job(db_session):
    """生视频同样在建任务阶段拦截未知档位，且不落库。"""
    db = db_session
    project, _, (shot,) = _seed_episode(db)
    _seed_final_image(db, project, shot)
    before = _job_rows(db)

    with pytest.raises(HTTPException) as excinfo:
        vsvc.create_job(
            db, shot.id, motion_prompt="缓慢推镜", negative_prompt="模糊",
            seed=11, width=512, height=288, duration=3, fps=8, steps=8,
            profile_id="不存在的档位",
        )

    assert excinfo.value.status_code == 400
    assert "未知的算力/模型 Profile" in str(excinfo.value.detail)
    assert _job_rows(db) == before


def test_out_of_range_video_steps_returns_400_without_writing_job(db_session):
    """生视频越界步数同样在建任务阶段 400，不截断、不落库。"""
    db = db_session
    project, _, (shot,) = _seed_episode(db)
    _seed_final_image(db, project, shot)
    before = _job_rows(db)

    with pytest.raises(HTTPException) as excinfo:
        vsvc.create_job(
            db, shot.id, motion_prompt="缓慢推镜", negative_prompt="模糊",
            seed=11, width=512, height=288, duration=3, fps=8, steps=999,
            profile_id="local_dev",
        )

    detail = str(excinfo.value.detail)
    assert excinfo.value.status_code == 400
    # 中文可操作原因 + 合法范围，绝不静默截断成 24 步
    assert "视频参数与模型能力不匹配" in detail
    assert "步" in detail
    assert _job_rows(db) == before


def test_job_out_exposes_frozen_profile_without_breaking_existing_fields(db_session):
    """任务响应新增 ``profile`` 摘要；既有字段（reference_summary 等）一字不改。"""
    db = db_session
    _, _, (shot,) = _seed_episode(db)

    created = isvc.create_job_for_shot(db, shot.id, profile_id="local_dev")
    # 附加字段：档位摘要真实反映冻结内容
    assert created["profile"]["id"] == "local_dev"
    assert created["profile"]["image_model"] == profiles.PROFILE_CATALOG["local_dev"]["image_model"]
    # 既有字段保持原样（仍是三项的参考图摘要，不被快照挤占）
    assert set(created["reference_summary"]) == {"character", "scene", "count"}
    assert created["generation_model"] == profiles.PROFILE_CATALOG["local_dev"]["image_model"]

    # 未指定档位时明确为 None（而不是伪造一个默认档）。
    # 同一镜头已有进行中的任务，因此换一个镜头建「无档位」任务。
    _, _, (second,) = _seed_episode_shot(db)
    plain = isvc.create_job_for_shot(db, second.id)
    assert plain["profile"] is None


def test_video_response_reports_profile_and_step_override(db_session):
    """生视频响应回显冻结档位；步数覆盖档位默认值时显式给出中文说明。"""
    db = db_session
    project, _, (shot,) = _seed_episode(db)
    _seed_final_image(db, project, shot)

    params = dict(
        motion_prompt="缓慢推镜", negative_prompt="模糊", seed=11,
        duration=3, fps=8,
    )
    # 1) 不传档位：保持历史行为，profile 为空
    legacy = vsvc.create_job(db, shot.id, width=512, height=288, steps=8, **params)
    assert legacy["profile"] is None

    # 2) local_dev + 档位默认步数（8）：快照与 job.steps 一致，无覆盖提示
    db.query(GenerationJob).filter(GenerationJob.target_type == "video").update(
        {GenerationJob.status: "cancelled"}
    )
    db.commit()
    default_steps = profiles.PROFILE_CATALOG["local_dev"]["video_steps"]
    frozen = vsvc.create_job(
        db, shot.id, width=512, height=288, steps=default_steps,
        profile_id="local_dev", **params,
    )
    assert frozen["profile"]["id"] == "local_dev"
    assert frozen["profile"]["video_steps"] == default_steps
    assert frozen["profile"]["video_steps_notice"] is None

    # 3) 请求步数覆盖档位默认值：两个数都保留，且给出中文说明（绝不静默改档）
    db.query(GenerationJob).filter(GenerationJob.target_type == "video").update(
        {GenerationJob.status: "cancelled"}
    )
    db.commit()
    overridden = vsvc.create_job(
        db, shot.id, width=512, height=288, steps=default_steps + 2,
        profile_id="local_dev", **params,
    )
    assert overridden["profile"]["video_steps"] == default_steps + 2
    notice = overridden["profile"]["video_steps_notice"]
    assert notice and str(default_steps) in notice and str(default_steps + 2) in notice
    config = json.loads(
        db.get(GenerationJob, overridden["id"]).reference_override
    )
    assert config["profile_snapshot"]["video_steps_declared"] == default_steps
    assert config["profile_snapshot"]["video_model_profile"]["steps"] == default_steps + 2


def test_batch_image_jobs_reject_unknown_profile_with_400(db_session):
    """整集批量：非法档位必须整体 400，而不是「全部 skipped 的 200」。"""
    db = db_session
    _, episode, _ = _seed_episode(db, shots=2)
    before = _job_rows(db)

    with pytest.raises(HTTPException) as excinfo:
        isvc.create_jobs_for_episode(db, episode.id, profile_id="不存在的档位")

    assert excinfo.value.status_code == 400
    assert "未知的算力/模型 Profile" in str(excinfo.value.detail)
    assert _job_rows(db) == before


def test_batch_video_jobs_reject_unknown_profile_with_400(db_session):
    """整集批量视频同样整体 400；越界步数也不许退化成 200「全跳过」。"""
    db = db_session
    project, episode, shots = _seed_episode(db, shots=1)
    _seed_final_image(db, project, shots[0])
    before = _job_rows(db)
    params = dict(
        motion_prompt="缓慢推镜", negative_prompt="模糊", seed=11,
        width=512, height=288, duration=3, fps=8, steps=8,
    )

    with pytest.raises(HTTPException) as excinfo:
        vsvc.create_jobs_for_episode(db, episode.id, profile_id="不存在的档位", **params)
    assert excinfo.value.status_code == 400
    assert "未知的算力/模型 Profile" in str(excinfo.value.detail)

    with pytest.raises(HTTPException) as steps_excinfo:
        vsvc.create_jobs_for_episode(
            db, episode.id, profile_id="local_dev", **{**params, "steps": 999}
        )
    assert steps_excinfo.value.status_code == 400
    assert _job_rows(db) == before


def test_video_profile_accepts_profile_id_and_keeps_legacy_path(db_session):
    """``video_profile`` 的两种入口：按档位解析 / 保持历史配置解析（零变化）。"""
    # 1) 按档位：模型与步数全部来自档位，不读 settings.VIDEO_MODEL_*
    cloud = vsvc.video_profile(profile_id="cloud_hq")
    assert cloud["model_id"] == "wan21"
    assert cloud["steps"] == profiles.PROFILE_CATALOG["cloud_hq"]["video_steps"]

    local = vsvc.video_profile(profile_id="local_dev")
    assert local["model_id"] == "ltxv"
    assert local["steps"] == profiles.PROFILE_CATALOG["local_dev"]["video_steps"]

    # 2) 历史路径：按配置 + 入参步数解析（不传档位时行为与改造前一致）
    legacy = vsvc.video_profile(8)
    assert legacy["steps"] == 8
    # 3) overrides 入口供执行期重建档案使用，同样受兼容性校验
    rebuilt = vsvc.video_profile(overrides={**local, "steps": 6})
    assert rebuilt["steps"] == 6
    assert rebuilt["model_id"] == "ltxv"
    assert "|6step" in rebuilt["model_version"]


# ------------------------------------------------------------------ 验收 2：执行期防漂移


def test_image_run_job_ignores_global_profile_switch(db_session, monkeypatch):
    """建任务后把全局 Profile / 图像模型改成云端档，worker 仍按冻结快照出图。"""
    db = db_session
    _, _, (shot,) = _seed_episode(db)
    created = isvc.create_job_for_shot(
        db, shot.id, width=512, height=288, steps=6, profile_id="local_dev"
    )
    frozen = json.loads(db.get(GenerationJob, created["id"]).reference_override)
    frozen_model = frozen["profile_snapshot"]["image_model"]

    # 排队期间：全局档位与图像模型都切到云端高画质档
    monkeypatch.setattr(settings, "profile_name", "cloud_hq", raising=False)
    monkeypatch.setattr(
        settings, "image_model", "checkpoint:sdxl:animagineXL_v31.safetensors", raising=False
    )

    provider = _RecordingImageProvider()
    asyncio.run(isvc.run_job(created["id"], provider))

    assert len(provider.calls) == 1
    call = provider.calls[0]
    assert call["model_name"] == frozen_model
    assert (call["width"], call["height"], call["steps"]) == (512, 288, 6)
    db.expire_all()
    job = db.get(GenerationJob, created["id"])
    assert job.status == "completed"
    # 冻结的任务字段也没被全局配置改写
    assert job.generation_model == frozen_model


def test_image_snapshot_survives_profile_switch_before_creation_of_next_job(db_session, monkeypatch):
    """新建任务时显式再选 ``local_dev`` 仍冻结本地档（全局已切云端也不影响）。"""
    db = db_session
    monkeypatch.setattr(settings, "profile_name", "cloud_hq", raising=False)
    _, _, (shot,) = _seed_episode(db)

    created = isvc.create_job_for_shot(db, shot.id, profile_id="local_dev")
    snapshot = json.loads(
        db.get(GenerationJob, created["id"]).reference_override
    )["profile_snapshot"]
    assert snapshot["name"] == "local_dev"
    assert snapshot["image_model"] == profiles.PROFILE_CATALOG["local_dev"]["image_model"]


def test_video_job_freezes_profile_and_run_job_uses_it(db_session, monkeypatch):
    """生视频：快照写进任务配置，worker 送进 Provider 的 ``profile`` 不被改配置影响。"""
    db = db_session
    project, _, (shot,) = _seed_episode(db)
    _seed_final_image(db, project, shot)

    created = vsvc.create_job(
        db, shot.id, motion_prompt="缓慢推镜", negative_prompt="模糊",
        seed=11, width=512, height=288, duration=3, fps=8, steps=8,
        profile_id="local_dev",
    )
    job = db.get(GenerationJob, created["id"])
    config = json.loads(job.reference_override)

    assert config["profile_id"] == "local_dev"
    assert config["profile_snapshot"]["name"] == "local_dev"
    frozen_profile = config["video_model_profile"]
    assert frozen_profile["model_id"] == "ltxv"
    # 冻结的档案与实际写入任务的字段同源
    assert job.workflow_name == frozen_profile["workflow_template"]
    assert job.generation_model == f"{frozen_profile['model_id']}:{frozen_profile['model_name']}"

    # 排队期间改全局视频模型配置（换模型 / 换采样器）
    monkeypatch.setattr(settings, "video_model_name", "ltxv-13b-0.9.8-distilled-fp8.safetensors", raising=False)
    monkeypatch.setattr(settings, "video_sampler", "uni_pc", raising=False)

    provider = _RecordingVideoProvider()
    asyncio.run(vsvc.run_job(created["id"], provider))

    assert len(provider.calls) == 1
    profile = provider.calls[0]["profile"]
    assert profile["model_name"] == frozen_profile["model_name"]
    assert profile["sampler"] == frozen_profile["sampler"]
    assert profile["steps"] == frozen_profile["steps"]
    db.expire_all()
    assert db.get(GenerationJob, created["id"]).status == "completed"


def test_video_snapshot_fields_unchanged_after_global_switch(db_session, monkeypatch):
    """冻结快照本身不随全局配置变化（同一快照字段逐项比对）。"""
    db = db_session
    project, _, (shot,) = _seed_episode(db)
    _seed_final_image(db, project, shot)

    created = vsvc.create_job(
        db, shot.id, motion_prompt="缓慢推镜", negative_prompt="模糊",
        seed=11, width=512, height=288, duration=3, fps=8, steps=8,
        profile_id="local_dev",
    )
    before = json.loads(db.get(GenerationJob, created["id"]).reference_override)["profile_snapshot"]

    monkeypatch.setattr(settings, "profile_name", "cloud_hq", raising=False)
    monkeypatch.setattr(settings, "video_model_id", "wan21_i2v", raising=False)

    db.expire_all()
    after = json.loads(db.get(GenerationJob, created["id"]).reference_override)["profile_snapshot"]

    assert before == after
    assert after["name"] == "local_dev"
    assert after["video_model_profile"]["model_id"] == "ltxv"


# ------------------------------------------------------------------ 补强回归：cloud_hq / 全局隔离 / 空串强校验


def test_video_cloud_hq_full_flow_freezes_and_runs_without_drift(db_session, monkeypatch):
    """``vsvc.create_job(profile_id='cloud_hq')`` 按云端档原生规格冻结并在 ``run_job`` 原样执行。"""
    db = db_session
    project, _, (shot,) = _seed_episode(db)
    _seed_final_image(db, project, shot)

    created = vsvc.create_job(
        db, shot.id, motion_prompt="云端高画质缓慢推镜", negative_prompt="模糊",
        seed=23, width=1280, height=720, duration=4, fps=24, steps=20,
        profile_id="cloud_hq",
    )

    assert created["video_model_id"] == "wan21"
    assert created["video_workflow_template"] == "wan21_i2v"
    assert created["profile"]["id"] == "cloud_hq"
    assert created["profile"]["video_model_id"] == "wan21"
    assert created["profile"]["video_steps"] == 20
    assert created["profile"]["video_steps_notice"] is None

    job = db.get(GenerationJob, created["id"])
    config = json.loads(job.reference_override)
    assert job.generation_model == "wan21:wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors"
    assert job.workflow_name == "wan21_i2v"
    assert (job.width, job.height, job.steps) == (1280, 720, 20)
    assert config["profile_id"] == "cloud_hq"
    assert config["profile_snapshot"]["name"] == "cloud_hq"
    frozen_profile = config["profile_snapshot"]["video_model_profile"]
    assert frozen_profile["model_id"] == "wan21"
    assert frozen_profile["model_name"] == "wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors"
    assert frozen_profile["workflow_template"] == "wan21_i2v"
    assert frozen_profile["sampler"] == "uni_pc"
    assert frozen_profile["frame_step"] == 4
    assert frozen_profile["steps"] == 20
    assert frozen_profile["vae_name"] == "wan_2.1_vae.safetensors"
    assert frozen_profile["clip_vision_name"] == "clip_vision_h.safetensors"
    assert config["video_model_profile"] == frozen_profile
    assert "|20step" in config["video_model_version"]

    # 排队期间把全局配置切回本地 LTX 档，执行期必须零漂移
    monkeypatch.setattr(settings, "profile_name", "local_dev", raising=False)
    monkeypatch.setattr(settings, "video_model_id", "ltxv", raising=False)
    monkeypatch.setattr(settings, "video_model_name", "ltxv-2b-0.9.8-distilled-fp8.safetensors", raising=False)
    monkeypatch.setattr(settings, "video_sampler", "euler", raising=False)
    monkeypatch.setattr(settings, "video_steps", 8, raising=False)

    provider = _RecordingVideoProvider()
    asyncio.run(vsvc.run_job(created["id"], provider))

    assert len(provider.calls) == 1
    call = provider.calls[0]
    assert (call["width"], call["height"], call["fps"], call["steps"]) == (1280, 720, 24, 20)
    ran_profile = call["profile"]
    assert ran_profile["model_id"] == "wan21"
    assert ran_profile["model_name"] == "wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors"
    assert ran_profile["workflow_template"] == "wan21_i2v"
    assert ran_profile["sampler"] == "uni_pc"
    assert ran_profile["steps"] == 20
    assert ran_profile["frame_step"] == 4
    assert ran_profile["vae_name"] == "wan_2.1_vae.safetensors"
    assert ran_profile["clip_vision_name"] == "clip_vision_h.safetensors"
    db.expire_all()
    assert db.get(GenerationJob, created["id"]).status == "completed"


def test_video_cloud_hq_rejects_small_size_instead_of_silently_downgrading(db_session):
    """传小尺寸（512×288）调 ``cloud_hq`` 必须按 Wan2.1 能力边界 400 拒绝，绝不静默降级为 ltxv。"""
    db = db_session
    project, episode, (shot,) = _seed_episode(db)
    _seed_final_image(db, project, shot)
    before = _job_rows(db)

    params = dict(
        motion_prompt="缓慢推镜", negative_prompt="模糊", seed=11,
        width=512, height=288, duration=3, fps=8, steps=8, profile_id="cloud_hq",
    )
    with pytest.raises(HTTPException) as excinfo:
        vsvc.create_job(db, shot.id, **params)
    assert excinfo.value.status_code == 400
    assert "Wan2.1" in str(excinfo.value.detail)
    assert "480–1280" in str(excinfo.value.detail)

    with pytest.raises(HTTPException) as batch_excinfo:
        vsvc.create_jobs_for_episode(db, episode.id, **params)
    assert batch_excinfo.value.status_code == 400
    assert "Wan2.1" in str(batch_excinfo.value.detail)
    assert _job_rows(db) == before


def test_batch_video_jobs_cloud_hq_freezes_and_runs_without_drift(db_session, monkeypatch):
    """整集批量视频使用 ``cloud_hq``（1280×720 / 24fps / 20步）全流程冻结并正常执行。"""
    db = db_session
    project, episode, shots = _seed_episode(db, shots=2)
    for shot in shots:
        _seed_final_image(db, project, shot)

    batch = vsvc.create_jobs_for_episode(
        db, episode.id,
        motion_prompt="云端整集推镜", negative_prompt="模糊", seed=17,
        width=1280, height=720, duration=3, fps=24, steps=20,
        profile_id="cloud_hq",
    )
    assert len(batch["created"]) == 2
    assert batch["skipped"] == []

    for item in batch["created"]:
        assert item["video_model_id"] == "wan21"
        assert item["profile"]["id"] == "cloud_hq"
        job = db.get(GenerationJob, item["id"])
        config = json.loads(job.reference_override)
        assert job.workflow_name == "wan21_i2v"
        assert (job.width, job.height, job.steps) == (1280, 720, 20)
        assert config["profile_snapshot"]["video_model_profile"]["model_id"] == "wan21"
        assert config["video_model_profile"]["model_id"] == "wan21"

    monkeypatch.setattr(settings, "profile_name", "local_dev", raising=False)
    monkeypatch.setattr(settings, "video_model_id", "ltxv", raising=False)
    monkeypatch.setattr(settings, "video_sampler", "euler", raising=False)

    provider = _RecordingVideoProvider()
    first_id = batch["created"][0]["id"]
    asyncio.run(vsvc.run_job(first_id, provider))
    assert len(provider.calls) == 1
    assert provider.calls[0]["profile"]["model_id"] == "wan21"
    assert (provider.calls[0]["width"], provider.calls[0]["height"], provider.calls[0]["fps"], provider.calls[0]["steps"]) == (
        1280, 720, 24, 20
    )


def test_video_profile_creation_ignores_global_video_model_settings(db_session, monkeypatch):
    """建任务前篡改全局 ``VIDEO_MODEL_*``，显式指定的档位仍按自身冻结，零污染。"""
    db = db_session
    project, _, shots = _seed_episode(db, shots=2)
    for shot in shots:
        _seed_final_image(db, project, shot)

    # 1) 污染全局配置为 Wan2.1 / 异常字段后，显式建 local_dev 仍冻结纯正 LTX
    monkeypatch.setattr(settings, "profile_name", "cloud_hq", raising=False)
    monkeypatch.setattr(settings, "video_model_id", "wan21", raising=False)
    monkeypatch.setattr(settings, "video_model_name", "polluted-model.safetensors", raising=False)
    monkeypatch.setattr(settings, "video_clip_name", "polluted-clip.safetensors", raising=False)
    monkeypatch.setattr(settings, "video_clip_type", "wan", raising=False)
    monkeypatch.setattr(settings, "video_workflow_template", "wan21_i2v", raising=False)
    monkeypatch.setattr(settings, "video_sampler", "dpmpp_2m", raising=False)
    monkeypatch.setattr(settings, "video_steps", 30, raising=False)
    monkeypatch.setattr(settings, "video_frame_step", 4, raising=False)

    local_created = vsvc.create_job(
        db, shots[0].id, motion_prompt="本地档推镜", negative_prompt="模糊",
        seed=5, width=512, height=288, duration=3, fps=8, steps=8,
        profile_id="local_dev",
    )
    local_cfg = json.loads(db.get(GenerationJob, local_created["id"]).reference_override)
    local_vp = local_cfg["profile_snapshot"]["video_model_profile"]
    assert local_vp["model_id"] == "ltxv"
    assert local_vp["model_name"] == "ltxv-2b-0.9.8-distilled-fp8.safetensors"
    assert local_vp["clip_name"] == "t5xxl_fp8_e4m3fn_scaled.safetensors"
    assert local_vp["clip_type"] == "ltxv"
    assert local_vp["workflow_template"] == "ltxv_i2v"
    assert local_vp["sampler"] == "euler"
    assert local_vp["frame_step"] == 8
    assert local_vp["steps"] == 8

    # 2) 污染全局配置为 LTX 后，显式建 cloud_hq 仍冻结纯正 Wan2.1
    monkeypatch.setattr(settings, "profile_name", "local_dev", raising=False)
    monkeypatch.setattr(settings, "video_model_id", "ltxv", raising=False)
    monkeypatch.setattr(settings, "video_model_name", "polluted-ltx.safetensors", raising=False)
    monkeypatch.setattr(settings, "video_clip_name", "polluted-t5.safetensors", raising=False)
    monkeypatch.setattr(settings, "video_clip_type", "ltxv", raising=False)
    monkeypatch.setattr(settings, "video_workflow_template", "ltxv_i2v", raising=False)
    monkeypatch.setattr(settings, "video_sampler", "euler", raising=False)
    monkeypatch.setattr(settings, "video_steps", 6, raising=False)
    monkeypatch.setattr(settings, "video_frame_step", 8, raising=False)

    cloud_created = vsvc.create_job(
        db, shots[1].id, motion_prompt="云端档推镜", negative_prompt="模糊",
        seed=6, width=1280, height=720, duration=3, fps=24, steps=20,
        profile_id="cloud_hq",
    )
    cloud_cfg = json.loads(db.get(GenerationJob, cloud_created["id"]).reference_override)
    cloud_vp = cloud_cfg["profile_snapshot"]["video_model_profile"]
    assert cloud_vp["model_id"] == "wan21"
    assert cloud_vp["model_name"] == "wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors"
    assert cloud_vp["clip_name"] == "umt5_xxl_fp8_e4m3fn_scaled.safetensors"
    assert cloud_vp["clip_type"] == "wan"
    assert cloud_vp["workflow_template"] == "wan21_i2v"
    assert cloud_vp["sampler"] == "uni_pc"
    assert cloud_vp["frame_step"] == 4
    assert cloud_vp["steps"] == 20


def test_empty_string_profile_id_returns_chinese_400_without_writing_job(db_session):
    """空字符串 / 纯空白 ``profile_id`` 统一返回中文 400（不静默当成未传档位），且不写脏任务。"""
    db = db_session
    project, episode, (shot,) = _seed_episode(db)
    _seed_final_image(db, project, shot)
    character = Character(project_id=project.id, name="林昭")
    db.add(character)
    db.commit()
    before = _job_rows(db)

    video_params = dict(
        motion_prompt="缓慢推镜", negative_prompt="模糊", seed=11,
        width=512, height=288, duration=3, fps=8, steps=8,
    )
    for bad_id in ("", "   "):
        with pytest.raises(HTTPException) as exc:
            vsvc.video_profile(profile_id=bad_id)
        assert exc.value.status_code == 400
        assert "未知的算力/模型 Profile" in str(exc.value.detail)

        with pytest.raises(HTTPException) as exc:
            vsvc.create_job(db, shot.id, profile_id=bad_id, **video_params)
        assert exc.value.status_code == 400
        assert "未知的算力/模型 Profile" in str(exc.value.detail)

        with pytest.raises(HTTPException) as exc:
            vsvc.create_jobs_for_episode(db, episode.id, profile_id=bad_id, **video_params)
        assert exc.value.status_code == 400
        assert "未知的算力/模型 Profile" in str(exc.value.detail)

        with pytest.raises(HTTPException) as exc:
            isvc.create_job_for_shot(db, shot.id, profile_id=bad_id)
        assert exc.value.status_code == 400
        assert "未知的算力/模型 Profile" in str(exc.value.detail)

        with pytest.raises(HTTPException) as exc:
            isvc.create_job_for_entity(db, "character", character.id, profile_id=bad_id)
        assert exc.value.status_code == 400
        assert "未知的算力/模型 Profile" in str(exc.value.detail)

        with pytest.raises(HTTPException) as exc:
            isvc.regenerate_shot(db, shot.id, profile_id=bad_id)
        assert exc.value.status_code == 400
        assert "未知的算力/模型 Profile" in str(exc.value.detail)

        with pytest.raises(HTTPException) as exc:
            isvc.create_jobs_for_episode(db, episode.id, profile_id=bad_id)
        assert exc.value.status_code == 400
        assert "未知的算力/模型 Profile" in str(exc.value.detail)

    assert _job_rows(db) == before
