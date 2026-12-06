"""T5 契约测试：视频面板 / 交付面板依赖的响应字段必须真实存在且语义一致。

为什么需要它（与 ``test_voice_ui_contract.py`` 同一动机）：
    ``VideoProductionPanel.vue`` 与 ``EpisodeDeliveryPanel.vue`` 是模板驱动渲染，
    字段名写错、层级放错**不会报错**——只会静默渲染成「—」「时长未知」或者
    整块 UI 消失，作者查不出原因。本轮实现里就真实踩到过一次：
    完成回执最初读了 ``export.has_bgm``，但该字段只存在于导出**任务**
    payload（``_export_job_out``），成片 payload（``_export_out``）把它冻结在
    ``config`` 里，于是那块提示永远不会显示（正是「死按钮/死 UI」）。

因此这里不做新功能测试，只把**前端真正读取的键**钉成契约：

1. ``GET /episodes/{id}/videos`` 逐镜字段：配音四态 + 建议时长 + ``last_job``；
2. 「无配音绝不编造时长」：``voice_duration`` / ``suggested_duration`` /
   ``suggested_shot_duration`` 一律 ``null``，并给出可操作中文提示；
3. 无台词的镜头是 ``silent`` 而不是被误报成「缺配音」；
4. ``GET /episodes/{id}/exports``：``active_job`` / ``latest_job`` / ``exports``
   三个键齐全，成片的 BGM 参数冻结在 ``config`` 里（前端完成回执与版本列表读它）；
5. BGM 素材上传后的字段（``file_size`` / ``is_audio``）与导出任务回执
   （``has_bgm``）各就各位——两处字段名不同，不能混用；
6. 缺配音镜头清单（``missing_voice`` / ``missing_voice_count`` /
   ``voice_notice`` / ``missing_voice_fill``）与合音预览体检
   （``mix-info`` 的 ``ready`` / ``preview_url`` / ``reasons``）——前端据此
   渲染「缺配音」警示条与「试听合音」按钮，字段缺失会静默变成死 UI。

全部依托 conftest 的 ``client`` / ``db_session`` fixture：临时 SQLite + 临时
媒体根目录，不连真实 ``data/``、不访问网络、不拉起 ComfyUI。
"""

from __future__ import annotations

import io
import wave

import pytest

from app.core.config import settings
from app.database.models import Episode, EpisodeExport, GenerationJob, Project, Shot
from app.services import episode_export_service as export_service
from app.services import voice_generation_service as voice_service
from app.services import video_generation_service as video_service

PREFIX = settings.api_prefix

#: 前端 ``VideoProductionPanel`` 逐镜读取的键（少一个就渲染成「—」或整块不显示）。
VIDEO_SHOT_KEYS = {
    "shot_id",
    "shot_index",
    "description",
    "duration",
    "dialogue",
    "selected_image",
    # 任务状态：active_job 驱动进度/停止，last_job 驱动失败/取消与重试
    "active_job",
    "last_job",
    "videos",
    # 「先配音后生视频」需要的全部事实
    "voice_status",
    "voice_id",
    "voice_version",
    "voice_duration",
    "voice_notice",
    "suggested_duration",
    "suggested_shot_duration",
}


def _wav_bytes(seconds: float = 1.0, freq: int = 330) -> bytes:
    """纯标准库生成一段 ffprobe 能读出真实时长的 WAV。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(44100)
        handle.writeframes(b"\x00\x00" * int(44100 * seconds))
    return buffer.getvalue()


def _seed(client, *, dialogues: tuple[str, ...] = ("林昭：这条街我走过一千次。", "")) -> dict:
    """建项目 + 一集，按台词列表建镜头（台词为空表示无台词镜头）。"""
    project = client.post(f"{PREFIX}/projects", json={"name": "T5 契约"}).json()
    shots = [
        {"id": index + 1, "duration": 4, "dialogue": text}
        for index, text in enumerate(dialogues)
    ]
    episode = client.post(
        f"{PREFIX}/projects/{project['id']}/episodes/import",
        json={"episode": 1, "title": "第一集", "shots": shots},
    ).json()
    return {"project_id": project["id"], "episode_id": episode["id"], "episode": episode}


# ------------------------------------------------------- 1. 视频面板字段契约


def test_episode_videos_exposes_every_key_the_panel_reads(client):
    """视频面板读取的每个键都必须存在（否则模板静默渲染成「—」）。"""
    seeded = _seed(client)
    response = client.get(f"{PREFIX}/episodes/{seeded['episode_id']}/videos")
    assert response.status_code == 200, response.text
    body = response.json()

    assert set(body) >= {"episode_id", "title", "shots"}
    assert len(body["shots"]) == 2
    for shot in body["shots"]:
        missing = VIDEO_SHOT_KEYS - set(shot)
        assert not missing, f"视频接口缺少前端读取的字段：{sorted(missing)}"


def test_unvoiced_shot_never_fabricates_a_duration(client):
    """没有配音时三个时长字段都是 null，并给出可操作中文提示。"""
    seeded = _seed(client)
    body = client.get(f"{PREFIX}/episodes/{seeded['episode_id']}/videos").json()
    voiced_candidate = body["shots"][0]

    # 有台词但没配音 → missing，且绝不编造 0 秒或估算值
    assert voiced_candidate["voice_status"] == video_service.VOICE_STATUS_MISSING
    assert voiced_candidate["voice_duration"] is None
    assert voiced_candidate["suggested_duration"] is None
    assert voiced_candidate["suggested_shot_duration"] is None
    notice = voiced_candidate["voice_notice"] or ""
    assert "还没有配音" in notice
    # 面板据此提示「成片该镜头无人声」，代价必须写清楚
    assert "无人声" in notice


def test_silent_shot_is_not_reported_as_missing_voice(client):
    """无台词镜头是 silent（面板显示「无台词 · 无需配音」），不是缺配音。"""
    seeded = _seed(client)
    body = client.get(f"{PREFIX}/episodes/{seeded['episode_id']}/videos").json()
    silent = body["shots"][1]
    assert silent["voice_status"] == video_service.VOICE_STATUS_SILENT
    assert "无需配音" in (silent["voice_notice"] or "")
    # 无台词镜头同样不能有编造出来的建议时长
    assert silent["suggested_duration"] is None
    assert silent["suggested_shot_duration"] is None


def test_failed_video_job_is_visible_through_last_job(client):
    """失败任务必须仍然可见（``last_job``），否则面板没有重试入口。"""
    seeded = _seed(client)
    db = client.isolated_db.session()
    try:
        shot = db.query(Shot).filter(Shot.episode_id == seeded["episode_id"]).order_by(Shot.shot_index).first()
        from app.database.models import GenerationJob

        db.add(
            GenerationJob(
                project_id=seeded["project_id"],
                episode_id=seeded["episode_id"],
                shot_id=shot.id,
                target_type="video",
                target_id=shot.id,
                status="failed",
                progress=40,
                progress_message="视频生成失败",
                error_message="ComfyUI 连接被拒绝",
                prompt="motion",
                generation_model="ltxv",
                workflow_name="ltxv_i2v",
                seed=1,
                width=512,
                height=288,
                steps=8,
                variations=1,
            )
        )
        db.commit()
    finally:
        db.close()

    body = client.get(f"{PREFIX}/episodes/{seeded['episode_id']}/videos").json()
    failed = body["shots"][0]
    assert failed["active_job"] is None  # 不再是进行中
    assert failed["last_job"] is not None, "失败任务必须通过 last_job 回到前端，否则没有重试入口"
    assert failed["last_job"]["status"] == "failed"
    assert "连接被拒绝" in (failed["last_job"]["error_message"] or "")
    assert failed["last_job"]["id"]  # 前端用它调用 /generation-jobs/{id}/retry


# ------------------------------------------------------- 2. 交付面板字段契约


def test_episode_exports_exposes_job_and_version_keys(client):
    """导出面板读取的三个顶层键必须存在，且没有任务时如实为 null / 空。"""
    seeded = _seed(client)
    body = client.get(f"{PREFIX}/episodes/{seeded['episode_id']}/exports").json()

    assert set(body) >= {
        "episode_id",
        "episode_title",
        "active_job",
        "latest_job",
        "export_count",
        "latest_version",
        "exports",
    }
    assert body["active_job"] is None
    assert body["latest_job"] is None
    assert body["export_count"] == 0
    assert body["latest_version"] is None
    assert body["exports"] == []


def test_export_job_payload_exposes_progress_and_bgm_keys(client):
    """导出任务回执：进度数字 + 阶段文案 + ``has_bgm``（任务层才有这个键）。"""
    seeded = _seed(client)
    db = client.isolated_db.session()
    try:
        job = GenerationJob(
            project_id=seeded["project_id"],
            episode_id=seeded["episode_id"],
            target_type=export_service.TARGET_TYPE,
            target_id=seeded["episode_id"],
            provider=export_service.PROVIDER_NAME,
            status="running",
            progress=42,
            progress_message="正在拼接整集成片",
            prompt="整集导出",
            generation_model="ffmpeg",
            workflow_name="episode_export",
            variations=1,
            seed=0,
            width=640,
            height=360,
            steps=0,
            upscale=1,
            reference_override='{"bgm_rel_path": "projects/x/audio/bgm.wav"}',
        )
        db.add(job)
        db.commit()
        payload = export_service._export_job_out(db, job)
    finally:
        db.close()

    # 前端进度条只在 running 且 progress > 0 时渲染，两个字段都必须真实
    assert payload["status"] == "running"
    assert payload["progress"] == 42
    assert payload["progress_message"] == "正在拼接整集成片"
    assert payload["has_bgm"] is True
    # 没有成片时如实为 None（前端不据此显示版本号）
    assert payload["export_id"] is None
    assert payload["export_version"] is None


def test_create_export_without_assets_is_blocked_with_actionable_detail(client):
    """素材不足时创建导出必须 409 + 可操作中文原因，而不是静默失败。"""
    seeded = _seed(client)
    created = client.post(f"{PREFIX}/episodes/{seeded['episode_id']}/export", json={})
    assert created.status_code == 409, created.text
    detail = created.json()["detail"]
    # 用真实返回文案断言（写测试前已打印确认，不靠猜测）
    assert "还没有任何可分镜的素材" in detail
    assert "分镜图" in detail or "分镜视频" in detail


def test_export_payload_freezes_bgm_inside_config(client):
    """成片的 BGM 参数冻结在 ``config`` 里（前端完成回执/版本列表读它）。

    这条钉的是本轮真实 bug：``has_bgm`` 只在**任务** payload 上，
    成片 payload 没有该键，前端若读 ``export.has_bgm`` 那块提示就永远不会显示。
    """
    seeded = _seed(client)
    db = client.isolated_db.session()
    try:
        job = GenerationJob(
            project_id=seeded["project_id"],
            episode_id=seeded["episode_id"],
            target_type=export_service.TARGET_TYPE,
            target_id=seeded["episode_id"],
            status="completed",
            progress=100,
            progress_message="整集导出完成",
            prompt="整集导出",
            generation_model="ffmpeg",
            workflow_name="episode_export",
            variations=1,
            seed=0,
            width=640,
            height=360,
            steps=0,
            upscale=1,
            reference_override="{}",
        )
        db.add(job)
        db.flush()
        export = EpisodeExport(
            project_id=seeded["project_id"],
            episode_id=seeded["episode_id"],
            generation_job_id=job.id,
            version=1,
            file_path="episodes/x/episode_v1.mp4",
            mime_type="video/mp4",
            file_size=1024,
            duration=3.5,
            width=640,
            height=360,
            fps=8,
            subtitle_mode="burned",
            config_json='{"bgm_asset_id": "asset_bgm", "bgm_volume": 0.25}',
            shot_manifest_json="[]",
        )
        db.add(export)
        db.commit()
        payload = export_service._export_out(db, export)
    finally:
        db.close()

    assert "config" in payload
    assert payload["config"]["bgm_asset_id"] == "asset_bgm"
    assert payload["config"]["bgm_volume"] == pytest.approx(0.25)
    # 明确记录：成片 payload 没有 has_bgm 键，前端不能读它
    assert "has_bgm" not in payload


def test_audio_asset_upload_exposes_size_and_audio_flag(client):
    """BGM 下拉框与试听需要的 ``file_size`` / ``is_audio`` 必须存在。"""
    seeded = _seed(client)
    uploaded = client.post(
        f"{PREFIX}/projects/{seeded['project_id']}/audio-assets",
        files={"file": ("bgm.wav", _wav_bytes(0.5), "audio/wav")},
    )
    assert uploaded.status_code == 200, uploaded.text
    asset = uploaded.json()
    assert asset["file_size"] > 0
    assert asset["is_audio"] is True
    assert asset["mime_type"] == "audio/wav"

    listed = client.get(f"{PREFIX}/projects/{seeded['project_id']}/audio-assets").json()
    assert [item["id"] for item in listed] == [asset["id"]]
    # 前端用 audioFileUrl(id) 试听，走的是通用资产文件端点
    played = client.get(f"{PREFIX}/assets/{asset['id']}/file")
    assert played.status_code == 200
    assert played.headers["content-type"].startswith("audio/")


def test_export_preflight_reports_bgm_reference_health(client):
    """体检返回 ``bgm.ok``，前端据此在点击导出前就给出可操作提示。"""
    seeded = _seed(client)
    uploaded = client.post(
        f"{PREFIX}/projects/{seeded['project_id']}/audio-assets",
        files={"file": ("bgm.wav", _wav_bytes(0.5), "audio/wav")},
    ).json()

    good = client.get(
        f"{PREFIX}/episodes/{seeded['episode_id']}/export/preflight"
        f"?bgm_asset_id={uploaded['id']}"
    ).json()
    assert good["bgm"]["ok"] is True
    assert good["bgm"]["asset_id"] == uploaded["id"]

    # 不存在的素材：体检不抛 4xx 打断页面，而是 ok=False + 中文原因
    bad = client.get(
        f"{PREFIX}/episodes/{seeded['episode_id']}/export/preflight"
        "?bgm_asset_id=asset_not_exist"
    )
    assert bad.status_code == 200
    assert bad.json()["bgm"]["ok"] is False
    assert "不存在" in (bad.json()["bgm"]["detail"] or "")


# ------------------------------------ 6. 缺配音清单 / 合音预览的前端契约


#: 前端「缺配音警示条」与「一键补配」按钮读取的键（少一个就渲染成死 UI）。
MISSING_VOICE_ITEM_KEYS = {
    "shot_id",
    "shot_index",
    "dialogue",
    "status",
    "reason",
    "hint",
    "action",
    "recommended_voice",
    "fill_url",
}


def test_preflight_exposes_every_key_the_missing_voice_banner_reads(client):
    """导出前体检的缺配音字段必须齐全，且文案可直接展示给作者。"""
    seeded = _seed(client)  # 镜头 1 有台词无配音；镜头 2 无台词
    body = client.get(
        f"{PREFIX}/episodes/{seeded['episode_id']}/export/preflight"
    ).json()

    assert body["missing_voice_count"] == 1
    assert body["missing_voice_unmeasured_count"] == 0
    item = body["missing_voice"][0]
    missing = MISSING_VOICE_ITEM_KEYS - set(item)
    assert not missing, f"缺配音清单缺少前端读取的字段：{sorted(missing)}"
    assert item["shot_index"] == 1
    assert item["status"] == voice_service.MISSING_VOICE_NO_VOICE
    assert item["action"] == voice_service.FILL_ACTION_GENERATE
    assert "镜头 1" in item["reason"] and "配音" in item["reason"]
    assert "一键补配" in item["hint"]
    # 无台词镜头绝不进缺配音清单（否则会出现永远点不掉的假警告）
    assert all(entry["shot_index"] != 2 for entry in body["missing_voice"])
    # 提示语与补配入口都必须真实存在（不是死按钮）
    assert "1 个镜头缺配音" in body["voice_notice"]
    assert body["missing_voice_fill"]["available"] is True
    assert body["missing_voice_fill"]["label"]
    assert body["missing_voice_fill"]["url"].endswith("/voices/fill-missing")
    assert body["missing_voice_fill"]["check_url"].endswith("/voices/missing")


def _add_voice(db, shot, *, project_id: str, seconds: float = 0.4):
    """给镜头补一条「已定稿、可播放」的配音（真实 WAV，ffprobe 可读时长）。"""
    from app.database.models import Asset, GenerationJob, ShotVoice

    rel = f"projects/{project_id}/voices/{shot.id}_t5.wav"
    from app.core import paths

    path = paths.data_dir() / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_wav_bytes(seconds))
    asset = Asset(project_id=project_id, asset_type="shot_voice",
                  file_path=rel, mime_type="audio/wav")
    db.add(asset)
    db.commit()
    job = GenerationJob(
        project_id=project_id, episode_id=shot.episode_id, shot_id=shot.id,
        target_type="voice", target_id=shot.id, prompt=shot.dialogue or "", seed=0,
    )
    db.add(job)
    db.commit()
    voice = ShotVoice(
        shot_id=shot.id, asset_id=asset.id, generation_job_id=job.id,
        version=1, text=shot.dialogue or "", voice="zh-CN-YunxiNeural",
        duration=seconds, is_selected=True,
    )
    db.add(voice)
    db.commit()
    return voice


def test_fully_voiced_episode_shows_no_warning_and_no_fill_button(client):
    """整集都有配音时清单为空、``available`` 为 False，前端不会显示假警告。"""
    seeded = _seed(client, dialogues=("林昭：这条街我走过一千次。", "老周：走慢点。"))
    db = client.isolated_db.session()
    try:
        shots = (
            db.query(Shot).filter(Shot.episode_id == seeded["episode_id"])
            .order_by(Shot.shot_index).all()
        )
        for shot in shots:
            _add_voice(db, shot, project_id=seeded["project_id"])
        episode_id = seeded["episode_id"]
    finally:
        db.close()

    body = client.get(f"{PREFIX}/episodes/{episode_id}/export/preflight").json()
    assert body["missing_voice"] == []
    assert body["missing_voice_count"] == 0
    assert body["voice_notice"] is None
    assert body["missing_voice_fill"]["available"] is False

    report = client.get(f"{PREFIX}/episodes/{episode_id}/voices/missing").json()
    assert report["count"] == 0
    assert report["fill_available"] is False
    assert report["notice"] is None
    assert report["voiced_shot_count"] == 2


def test_partially_voiced_episode_lists_only_the_unvoiced_shot(client):
    """只有部分镜头缺配音时，清单必须精确指向缺的那一个（不多不少）。"""
    seeded = _seed(client, dialogues=("林昭：这条街我走过一千次。", "老周：走慢点。"))
    db = client.isolated_db.session()
    try:
        first = (
            db.query(Shot).filter(Shot.episode_id == seeded["episode_id"])
            .order_by(Shot.shot_index).first()
        )
        _add_voice(db, first, project_id=seeded["project_id"])
        episode_id = seeded["episode_id"]
    finally:
        db.close()

    body = client.get(f"{PREFIX}/episodes/{episode_id}/export/preflight").json()
    assert [item["shot_index"] for item in body["missing_voice"]] == [2]
    assert body["missing_voice_count"] == 1
    assert "镜头 2" in body["voice_notice"]


def test_mix_info_contract_matches_what_the_button_reads(client):
    """合音预览按钮依赖的 ``ready`` / ``preview_url`` / ``reasons`` 必须自洽。"""
    seeded = _seed(client)
    db = client.isolated_db.session()
    try:
        shot = (
            db.query(Shot).filter(Shot.episode_id == seeded["episode_id"])
            .order_by(Shot.shot_index).first()
        )
        shot_id = shot.id
    finally:
        db.close()

    body = client.get(f"{PREFIX}/shots/{shot_id}/mix-info").json()
    for key in ("ready", "preview_url", "reasons", "notice", "cpu_only",
                "fill_url", "has_dialogue"):
        assert key in body, f"mix-info 缺少前端读取的字段：{key}"
    # 既没有视频也没有配音：按钮不可点，且原因可展示（绝不是死按钮）
    assert body["ready"] is False
    assert body["preview_url"] is None
    assert len(body["reasons"]) >= 2
    assert all("镜头 1" in reason for reason in body["reasons"])
    assert body["notice"] == body["reasons"][0]
    assert body["fill_url"].endswith("/voices/fill-missing")
    assert body["cpu_only"] is True
