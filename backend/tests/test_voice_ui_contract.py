"""T4 契约测试：前端配音面板依赖的响应字段必须真实存在且语义一致。

为什么需要它：
    前端（``ShotVoicePanel.vue`` / ``EpisodeVoicePanel.vue``）是模板驱动渲染，
    字段名写错或层级放错**不会报错**——只会静默渲染成「—」或空白，作者看到
    一个「时长未知」的卡片却查不出原因（本轮 T4 就踩到过一次：
    ``/episodes/{id}/voices`` 只在嵌套 ``timing`` 里给 ``shot_duration`` /
    ``voice_fell_back``，扁平层并没有这两个键）。

因此这里不做「新增功能」测试，只把**前端真正读取的键**钉成契约：
    1. 单镜 ``/shots/{id}/voices``：扁平时长字段 + 推荐音色来源 + downstream；
    2. 整集 ``/episodes/{id}/voices``：逐镜扁平时长字段**且**嵌套 timing 里有
       ``shot_duration`` / ``voice_fell_back``（缺任何一个前端就显示「—」）；
    3. 没有配音时一律 ``null`` + 可操作提示，绝不返回 0 冒充实测值；
    4. 「按角色默认音色」链路：``voice`` 传 ``null`` 时必须命中角色默认音色，
       与前端的「声音策略 = 按角色默认音色」保持一致；
    5. 同步接口两段式（先预览、后写入）与前端的「确认写入」按钮契约一致。

全部依托 conftest 的临时库与 Provider 替身：不连真实 ``data/``、不访问网络。
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.database.models import Character, Shot
from app.services import voice_generation_service as svc

#: 前端 ``EpisodeVoicePanel`` 逐镜读取的扁平字段（少一个就会渲染成「—」）。
EPISODE_SHOT_FLAT_KEYS = {
    "shot_id",
    "shot_index",
    "duration",
    "dialogue",
    "speaker",
    "default_text",
    "has_dialogue",
    "recommended_voice",
    "recommended_voice_source",
    "character_id",
    "character_name",
    "voice_notice",
    "character_default_voice",
    "global_default_voice",
    "voices",
    "selected_voice_id",
    "active_job",
    "last_job",
    "downstream",
    "timing",
    "voice_duration",
    "suggested_duration",
    "suggested_shot_duration",
    "duration_delta",
    "needs_sync",
}

#: 前端从嵌套 ``timing`` 里补读的字段（扁平层没有，必须从这里取）。
EPISODE_SHOT_TIMING_KEYS = {
    "shot_duration",
    "voice_fell_back",
    "voice_is_selected",
}


@pytest.fixture()
def ui_client(client, monkeypatch):
    """TestClient + 可实测时长的 TTS 替身；worker 由测试手动驱动。"""
    from tests.test_voice_duration_sync import MeasuredVoiceProvider, _run

    fake = MeasuredVoiceProvider()
    monkeypatch.setattr(svc, "get_voice_provider", lambda *a, **k: fake)
    client.voice_provider = fake
    client.drive_job = lambda job_id: _run(svc.run_job(job_id, fake))
    return client


def _seed(client, *, character_voice: str | None = None) -> dict:
    """建一个项目 + 一集两镜，可选给说话人建角色档案与默认音色。"""
    db = client.isolated_db.session()
    try:
        from app.database.models import Episode, Project

        project = Project(name="T4 契约")
        db.add(project)
        db.flush()
        episode = Episode(project_id=project.id, episode_number=1, title="第一集")
        db.add(episode)
        db.flush()
        first = Shot(episode_id=episode.id, shot_index=1, duration=2,
                     dialogue="林殊：下一位，华夏区。")
        second = Shot(episode_id=episode.id, shot_index=2, duration=6,
                      dialogue="旁白：夜色渐深。")
        db.add_all([first, second])
        db.flush()
        character_id = None
        if character_voice:
            character = Character(
                project_id=project.id, name="林殊", default_voice=character_voice
            )
            db.add(character)
            db.flush()
            character_id = character.id
        db.commit()
        return {
            "episode_id": episode.id,
            "shot_id": first.id,
            "other_shot_id": second.id,
            "character_id": character_id,
        }
    finally:
        db.close()


def test_shot_voices_shape_before_and_after_generation(ui_client):
    """单镜接口：未配音给 null，配音后给实测值；绝不出现假 0。"""
    ids = _seed(ui_client)
    prefix = settings.api_prefix

    empty = ui_client.get(f"{prefix}/shots/{ids['shot_id']}/voices")
    assert empty.status_code == 200, empty.text
    body = empty.json()
    # 未配音：时长字段为 null（不是 0），并给出可操作提示
    assert body["voice_duration"] is None
    assert body["suggested_shot_duration"] is None
    assert body["duration_delta"] is None
    assert body["needs_sync"] is False
    assert body["timing"]["voice_duration"] is None
    assert body["downstream"] == {
        "has_images": False,
        "has_videos": False,
        "needs_review": False,
        "production_outdated": False,
    }
    # 推荐音色字段齐全（前端用来渲染「声音来自哪里」）
    assert body["recommended_voice"] == body["global_default_voice"]
    assert body["recommended_voice_source"] == "global"
    assert body["global_default_voice"]

    # voice-timing 接口同样给 null + notice（前端卡片显示「—」而不是 0 秒）
    timing = ui_client.get(f"{prefix}/shots/{ids['shot_id']}/voice-timing").json()
    assert timing["voice_duration"] is None
    assert timing["notice"]
    assert timing["shot_duration"] == 2

    ui_client.voice_provider.seconds = 2.45
    created = ui_client.post(f"{prefix}/shots/{ids['shot_id']}/generate-voice", json={})
    assert created.status_code == 200, created.text
    ui_client.drive_job(created.json()["id"])

    body = ui_client.get(f"{prefix}/shots/{ids['shot_id']}/voices").json()
    assert body["voice_duration"] == pytest.approx(2.45, abs=0.05)
    assert body["suggested_shot_duration"] == 3
    assert body["duration_delta"] == 1
    assert body["needs_sync"] is True
    assert body["timing"]["shot_duration"] == 2
    # 首个版本自动成为定稿；前端据此显示「使用已定稿配音」
    assert body["selected_voice_id"]
    assert body["timing"]["voice_is_selected"] is True
    assert body["timing"]["voice_fell_back"] is False


def test_episode_voices_exposes_every_key_the_frontend_reads(ui_client):
    """整集接口：前端读取的每个键都必须存在，且 timing 嵌套层含 shot_duration。"""
    ids = _seed(ui_client, character_voice="zh-CN-YunjianNeural")
    prefix = settings.api_prefix

    ui_client.voice_provider.seconds = 2.45
    created = ui_client.post(f"{prefix}/shots/{ids['shot_id']}/generate-voice", json={})
    ui_client.drive_job(created.json()["id"])

    payload = ui_client.get(f"{prefix}/episodes/{ids['episode_id']}/voices").json()
    assert len(payload["shots"]) == 2

    for shot in payload["shots"]:
        missing_flat = EPISODE_SHOT_FLAT_KEYS - set(shot)
        assert not missing_flat, f"整集接口缺少前端读取的字段：{sorted(missing_flat)}"
        missing_nested = EPISODE_SHOT_TIMING_KEYS - set(shot["timing"])
        assert not missing_nested, (
            "整集接口的 timing 缺少前端补读字段（会导致卡片显示「—」）："
            f"{sorted(missing_nested)}"
        )
        # 两个口径必须自解释：剧本时长在 timing 里，扁平层是 duration
        assert shot["timing"]["shot_duration"] == shot["duration"]

    voiced, silent = payload["shots"]
    assert voiced["voice_duration"] == pytest.approx(2.45, abs=0.05)
    assert voiced["needs_sync"] is True
    assert voiced["timing"]["shot_duration"] == 2
    # 第二镜没有配音：null 而不是 0（前端显示「时长未知」）
    assert silent["voice_duration"] is None
    assert silent["duration_delta"] is None
    assert silent["needs_sync"] is False
    assert silent["timing"]["shot_duration"] == 6

    # 汇总口径：只统计「有实测配音」的镜头，前端提示文案依赖这一点
    assert payload["voiced_count"] == 1
    assert payload["needs_sync_count"] == 1
    assert payload["shot_total_duration"] == 2
    assert payload["episode_total_duration"] == 8
    assert payload["voice_tail_padding"] == pytest.approx(svc.VOICE_TAIL_PADDING)


def test_character_default_voice_is_used_when_voice_is_null(ui_client):
    """前端「按角色默认音色」模式传 ``voice: null``，必须命中角色档案音色。"""
    ids = _seed(ui_client, character_voice="zh-CN-YunjianNeural")
    prefix = settings.api_prefix

    shot = ui_client.get(f"{prefix}/shots/{ids['shot_id']}/voices").json()
    assert shot["recommended_voice_source"] == "character"
    assert shot["recommended_voice"] == "zh-CN-YunjianNeural"
    assert shot["character_name"] == "林殊"
    assert shot["character_default_voice"] == "zh-CN-YunjianNeural"
    # 前端下拉默认选中它 → 与随后真正生成的配音一致
    assert shot["recommended_voice"] == shot["character_default_voice"]

    created = ui_client.post(
        f"{prefix}/shots/{ids['shot_id']}/generate-voice", json={"voice": None}
    )
    assert created.status_code == 200, created.text
    assert created.json()["voice"] == "zh-CN-YunjianNeural"

    # 只读解析接口（角色档案改音色后前端即时刷新提示用）
    resolution = ui_client.get(f"{prefix}/shots/{ids['shot_id']}/voice-resolution").json()
    assert resolution["voice"] == "zh-CN-YunjianNeural"
    assert resolution["source"] == "character"
    assert resolution["character_id"] == ids["character_id"]
    # 全局默认音色仍单独暴露，前端用它提示「档案没设置时回退到哪里」
    assert resolution["global_default_voice"]


def test_episode_wide_character_mode_keeps_per_role_voices(ui_client):
    """整集「按角色默认音色」：不同角色的镜头拿到各自音色，不被统一覆盖。"""
    ids = _seed(ui_client, character_voice="zh-CN-YunjianNeural")
    prefix = settings.api_prefix

    # 第二镜的说话人「旁白」没有角色档案 → 回退全局默认
    result = ui_client.post(
        f"{prefix}/episodes/{ids['episode_id']}/generate-voices", json={"voice": None, "text": None}
    )
    assert result.status_code == 200, result.text
    body = result.json()
    assert len(body["created"]) == 2
    voices = {item["shot_id"]: item["voice"] for item in body["created"]}
    assert voices[ids["shot_id"]] == "zh-CN-YunjianNeural"
    assert voices[ids["other_shot_id"]] != "zh-CN-YunjianNeural"

    overview = ui_client.get(f"{prefix}/episodes/{ids['episode_id']}/voices").json()
    first, second = overview["shots"]
    assert first["recommended_voice_source"] == "character"
    assert second["recommended_voice_source"] == "global"


def test_sync_two_step_contract_matches_ui_flow(ui_client):
    """前端「预览 → 确认写入」两段式：预览不落库，写入后才变，且幂等。"""
    ids = _seed(ui_client)
    prefix = settings.api_prefix

    ui_client.voice_provider.seconds = 2.45
    created = ui_client.post(f"{prefix}/shots/{ids['shot_id']}/generate-voice", json={})
    ui_client.drive_job(created.json()["id"])

    preview = ui_client.post(f"{prefix}/shots/{ids['shot_id']}/voice-duration/sync")
    assert preview.status_code == 200, preview.text
    body = preview.json()
    # 前端 canApplySync 只认这两个组合：applied=False 且算出 new_duration
    assert body["applied"] is False
    assert body["dry_run"] is True
    assert body["new_duration"] == 3
    assert body["previous_duration"] == 2
    assert "预览未写入" in body["skipped_reason"]

    db = ui_client.isolated_db.session()
    try:
        assert db.get(Shot, ids["shot_id"]).duration == 2
    finally:
        db.close()

    applied = ui_client.post(
        f"{prefix}/shots/{ids['shot_id']}/voice-duration/sync?apply=true"
    ).json()
    assert applied["applied"] is True
    assert applied["new_duration"] == 3
    assert applied["marked_outdated"] is None  # 没有下游产物
    assert applied["timing"]["shot_duration"] == 3
    assert applied["timing"]["needs_sync"] is False

    # 幂等：再点一次不会再改，前端应提示「已一致」而不是静默成功
    again = ui_client.post(
        f"{prefix}/shots/{ids['shot_id']}/voice-duration/sync?apply=true"
    ).json()
    assert again["applied"] is False
    assert again["skipped_reason"]


def test_episode_sync_preview_lists_every_shot_reason(ui_client):
    """整集同步逐镜给原因：前端每一行都能显示「为什么没改」。"""
    ids = _seed(ui_client)
    prefix = settings.api_prefix

    ui_client.voice_provider.seconds = 2.45
    created = ui_client.post(f"{prefix}/shots/{ids['shot_id']}/generate-voice", json={})
    ui_client.drive_job(created.json()["id"])

    preview = ui_client.post(
        f"{prefix}/episodes/{ids['episode_id']}/voice-duration/sync"
    ).json()
    assert preview["dry_run"] is True
    assert preview["applied_count"] == 0
    assert {item["shot_id"] for item in preview["shots"]} == {
        ids["shot_id"],
        ids["other_shot_id"],
    }
    reasons = {item["shot_id"]: item["skipped_reason"] for item in preview["shots"]}
    assert "预览未写入" in reasons[ids["shot_id"]]
    # 没有配音的镜头必须给出「为什么不能同步」，而不是空字符串
    assert reasons[ids["other_shot_id"]]
    assert "实测配音时长" in reasons[ids["other_shot_id"]]

    applied = ui_client.post(
        f"{prefix}/episodes/{ids['episode_id']}/voice-duration/sync?apply=true"
    ).json()
    assert applied["applied_shot_ids"] == [ids["shot_id"]]
    assert applied["skipped_shot_ids"] == [ids["other_shot_id"]]
    assert applied["applied_count"] == 1
