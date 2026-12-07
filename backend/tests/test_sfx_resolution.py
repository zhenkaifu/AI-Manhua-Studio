"""T16 验收：音效资产库与镜头音效解析服务。

逐项钉住验收标准（全部在临时目录 + 临时 SQLite 中执行，不触网、
不写真实 ``data/``）：

1. **音效上传 / 管理**：复用现有音频上传通道（``POST
   /projects/{id}/sfx-assets``），登记为 ``Asset(asset_type="sfx")``，
   标签随表单提交并解析为 ``tags``；非音频 / 空文件 / 非法标签一律给
   可操作中文错误且不落盘。``GET /projects/{id}/sfx-assets`` 只列音效。
2. **镜头音效解析**：``GET /shots/{shot_id}/sfx-resolution`` 把镜头的
   ``sfx_tags`` 解析成真实文件——命中返回 asset 与文件路径；未命中返回
   ``missing`` 并附提示「未找到标签 rain 对应的音效，请上传或移除该标签」；
   文件丢失返回 ``file_missing`` 并提示重新上传；非音频素材返回
   ``not_audio``。空音效库时所有标签显式 ``missing`` 而非报错。
3. **显式降级可见**：解析结果的 ``notes`` 汇总所有未命中提示，导出物
   notes 与前端可直接使用；绝不静默假装有音效。
4. **稳定排序与缓存键**：解析条目按标签字典序排序；同一状态重复解析
   ``cache_key`` 不变，文件变化后键变化（供导出缓存使用）。
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import struct
import wave
from pathlib import Path

import pytest
from starlette.datastructures import Headers, UploadFile

from app.core import paths
from app.core.config import settings
from app.database.models import Asset, Episode, Project, Shot
from app.services import asset_service, sfx_service

PREFIX = settings.api_prefix


# ------------------------------------------------------------------- 素材工具


def write_wav(path: Path, seconds: float = 0.6, freq: int = 440) -> Path:
    """写一段 44.1kHz 立体声正弦波（模拟音效），纯标准库。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    total = int(44100 * seconds)
    frames = bytearray()
    for index in range(total):
        value = int(9000 * math.sin(2 * math.pi * freq * index / 44100))
        frames += struct.pack("<hh", value, value)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(44100)
        handle.writeframes(bytes(frames))
    return path


def wav_bytes(seconds: float = 0.4, freq: int = 440) -> bytes:
    """内存中的 WAV 字节（供 multipart 上传使用）。"""
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
        temp = Path(handle.name)
    try:
        return write_wav(temp, seconds=seconds, freq=freq).read_bytes()
    finally:
        temp.unlink(missing_ok=True)


# ------------------------------------------------------------------- 数据播种


def seed_shot(
    db,
    *,
    project_id: str = "project_sfx",
    episode_id: str = "episode_sfx",
    shot_id: str = "shot_sfx_1",
    sfx_tags: list[str] | None = None,
) -> dict:
    """最小项目 + 一集 + 一个带音效标签的镜头。"""
    if db.get(Project, project_id) is None:
        db.add(Project(id=project_id, name="音效测试项目"))
        db.commit()
    if db.get(Episode, episode_id) is None:
        db.add(Episode(id=episode_id, project_id=project_id,
                       episode_number=1, title="音效测试第一集"))
        db.commit()
    shot = Shot(
        id=shot_id, episode_id=episode_id, shot_index=1, duration=2,
        scene="街道", camera="中景", action="动作", dialogue="角色甲：台词",
        sfx_tags_json=json.dumps(sfx_tags or [], ensure_ascii=False),
    )
    db.add(shot)
    db.commit()
    return {"project_id": project_id, "episode_id": episode_id, "shot_id": shot.id}


def add_sfx_asset(
    db,
    project_id: str,
    *,
    tags: str = "rain",
    asset_type: str = "sfx",
    mime: str = "audio/wav",
    write_file: bool = True,
    seconds: float = 0.4,
) -> Asset:
    """直接入库一条音效 Asset（``prompt`` 列存放标签，写入时已校验格式）。"""
    rel_path = f"projects/{project_id}/audio/seeded_{asset_type}.wav"
    if write_file:
        write_wav(paths.data_dir() / rel_path, seconds=seconds)
    asset = Asset(project_id=project_id, asset_type=asset_type,
                  file_path=rel_path, mime_type=mime, prompt=tags)
    db.add(asset)
    db.commit()
    db.refresh(asset)
    return asset


# ------------------------------------------------------------------ 1. 上传与管理


def test_sfx_upload_registers_sfx_kind_and_parses_tags(client):
    """上传音效 → ``asset_type="sfx"``，标签解析成 ``tags``，落盘在项目音频目录。"""
    db = client.isolated_db.session()
    try:
        db.add(Project(id="project_up", name="音效上传项目"))
        db.commit()
    finally:
        db.close()

    payload = wav_bytes(0.5)
    response = client.post(
        f"{PREFIX}/projects/project_up/sfx-assets",
        files={"file": ("雨声.wav", payload, "audio/wav")},
        data={"tags": "Rain, heavy_rain  rain"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["asset_type"] == "sfx"
    assert body["mime_type"] == "audio/wav"
    assert body["is_audio"] is True
    assert body["file_size"] == len(payload)
    # 标签归一化：小写、去重、保序
    assert body["tags"] == ["rain", "heavy_rain"]

    # 落盘位置与 BGM 同一通道：data/projects/<id>/audio/<随机名>.wav
    rel = Path(body["file_path"])
    assert rel.parts[:3] == ("projects", "project_up", "audio")
    assert rel.suffix == ".wav"
    assert "雨声" not in rel.name
    stored = paths.data_dir() / rel
    assert stored.is_file() and stored.read_bytes() == payload
    assert str(stored.resolve()).startswith(str(paths.data_dir().resolve()))

    # 通用资产文件端点可读回（试听 / 导出混音用）
    fetched = client.get(f"{PREFIX}/assets/{body['id']}/file")
    assert fetched.status_code == 200
    assert fetched.content == payload

    listing = client.get(f"{PREFIX}/projects/project_up/sfx-assets")
    assert listing.status_code == 200
    ids = [item["id"] for item in listing.json()]
    assert body["id"] in ids


def test_sfx_upload_rejects_non_audio_and_invalid_tags(client):
    """非音频、空文件、非法标签都必须给可操作中文错误，且不落盘。"""
    db = client.isolated_db.session()
    try:
        db.add(Project(id="project_rej", name="拒绝项目"))
        db.commit()
    finally:
        db.close()

    wrong_type = client.post(
        f"{PREFIX}/projects/project_rej/sfx-assets",
        files={"file": ("x.png", b"\x89PNG\r\n\x1a\n", "image/png")},
        data={"tags": "rain"},
    )
    assert wrong_type.status_code == 400
    assert "音频" in wrong_type.json()["detail"]

    empty = client.post(
        f"{PREFIX}/projects/project_rej/sfx-assets",
        files={"file": ("x.wav", b"", "audio/wav")},
        data={"tags": "rain"},
    )
    assert empty.status_code == 400
    assert "空文件" in empty.json()["detail"]

    bad_tags = client.post(
        f"{PREFIX}/projects/project_rej/sfx-assets",
        files={"file": ("x.wav", wav_bytes(0.2), "audio/wav")},
        data={"tags": "敲门声"},
    )
    assert bad_tags.status_code == 422
    assert "非法" in bad_tags.json()["detail"]

    unknown = client.post(
        f"{PREFIX}/projects/project_missing/sfx-assets",
        files={"file": ("x.wav", wav_bytes(0.2), "audio/wav")},
        data={"tags": "rain"},
    )
    assert unknown.status_code == 404
    assert "项目不存在" in unknown.json()["detail"]

    audio_dir = paths.data_dir() / "projects" / "project_rej" / "audio"
    assert not audio_dir.exists() or not any(audio_dir.iterdir())


def test_sfx_and_bgm_lists_are_separated(client):
    """音效列表只列 ``sfx``；BGM 下拉框不得混入音效（语义不同）。"""
    seeded = seed_shot(client.isolated_db.session(), project_id="project_sep",
                       episode_id="episode_sep")
    db = client.isolated_db.session()
    try:
        sfx = add_sfx_asset(db, seeded["project_id"], tags="rain")
        bgm = add_sfx_asset(db, seeded["project_id"], tags="theme",
                            asset_type="bgm")
        voice = add_sfx_asset(db, seeded["project_id"], tags="line",
                              asset_type="shot_voice")
        sfx_id, bgm_id, voice_id = sfx.id, bgm.id, voice.id
    finally:
        db.close()

    sfx_list = client.get(f"{PREFIX}/projects/project_sep/sfx-assets")
    assert sfx_list.status_code == 200
    sfx_ids = [item["id"] for item in sfx_list.json()]
    assert sfx_ids == [sfx_id]
    assert sfx_list.json()[0]["tags"] == ["rain"]

    bgm_list = client.get(f"{PREFIX}/projects/project_sep/audio-assets")
    assert bgm_list.status_code == 200
    bgm_ids = [item["id"] for item in bgm_list.json()]
    assert bgm_id in bgm_ids
    assert sfx_id not in bgm_ids
    assert voice_id not in bgm_ids


# ------------------------------------------------------------------ 2. 镜头音效解析


def test_resolution_resolves_hit_and_marks_miss_with_chinese_hint(client):
    """命中返回 asset 与文件路径；未命中显式 missing 并附可操作中文提示。"""
    seeded = seed_shot(client.isolated_db.session(), sfx_tags=["rain", "door"])
    db = client.isolated_db.session()
    try:
        asset = add_sfx_asset(db, seeded["project_id"], tags="rain,storm")
    finally:
        db.close()

    response = client.get(
        f"{PREFIX}/shots/{seeded['shot_id']}/sfx-resolution"
    )
    assert response.status_code == 200, response.text
    body = response.json()

    # 解析条目按标签字典序排序：door 在 rain 之前
    assert [item["tag"] for item in body["items"]] == ["door", "rain"]

    door = body["items"][0]
    assert door["status"] == "missing"
    assert door["asset_id"] is None and door["file_path"] is None
    assert door["message"] == "未找到标签 door 对应的音效，请上传或移除该标签"

    rain = body["items"][1]
    assert rain["status"] == "resolved"
    assert rain["asset_id"] == asset.id
    assert rain["file_path"] == asset.file_path
    assert rain["mime_type"] == "audio/wav"
    assert rain["file_size"] > 0
    assert rain["message"] is None
    assert (paths.data_dir() / rain["file_path"]).is_file()

    # 汇总：显式降级可见，绝不静默
    assert body["ok"] is False
    assert body["resolved_count"] == 1
    assert body["missing_count"] == 1
    assert body["unresolved_count"] == 1
    assert body["notes"] == [door["message"]]


def test_resolution_with_empty_library_marks_all_missing_not_error(client):
    """空音效库：所有标签显式 missing，接口 200，绝不报错或假装命中。"""
    seeded = seed_shot(client.isolated_db.session(),
                       project_id="project_empty",
                       episode_id="episode_empty",
                       sfx_tags=["rain", "door", "wind"])

    response = client.get(f"{PREFIX}/shots/{seeded['shot_id']}/sfx-resolution")
    assert response.status_code == 200, response.text
    body = response.json()

    assert [item["tag"] for item in body["items"]] == ["door", "rain", "wind"]
    assert all(item["status"] == "missing" for item in body["items"])
    assert all(item["asset_id"] is None for item in body["items"])
    assert body["resolved_count"] == 0
    assert body["missing_count"] == 3
    assert body["ok"] is False
    assert len(body["notes"]) == 3
    assert "未找到标签 rain 对应的音效，请上传或移除该标签" in body["notes"]


def test_resolution_marks_file_missing_and_suggests_reupload(client):
    """标签命中但文件被删：状态 file_missing 并提示重新上传。"""
    seeded = seed_shot(client.isolated_db.session(),
                       project_id="project_fm",
                       episode_id="episode_fm",
                       sfx_tags=["rain"])
    db = client.isolated_db.session()
    try:
        asset = add_sfx_asset(db, seeded["project_id"], tags="rain")
        (paths.data_dir() / asset.file_path).unlink()
    finally:
        db.close()

    body = client.get(
        f"{PREFIX}/shots/{seeded['shot_id']}/sfx-resolution"
    ).json()
    assert body["items"][0]["status"] == "file_missing"
    assert body["items"][0]["asset_id"] == asset.id
    # 记录里的相对路径仍透出，便于用户定位是哪条素材
    assert body["items"][0]["file_path"] == asset.file_path
    assert "重新上传" in body["items"][0]["message"]
    assert body["file_missing_count"] == 1
    assert body["ok"] is False


def test_resolution_marks_non_audio_match_as_not_audio(client):
    """标签命中但素材不是音频（历史脏数据）：not_audio，绝不当作音效使用。"""
    seeded = seed_shot(client.isolated_db.session(),
                       project_id="project_na",
                       episode_id="episode_na",
                       sfx_tags=["rain"])
    db = client.isolated_db.session()
    try:
        asset = add_sfx_asset(db, seeded["project_id"], tags="rain",
                              mime="image/png")
    finally:
        db.close()

    body = client.get(
        f"{PREFIX}/shots/{seeded['shot_id']}/sfx-resolution"
    ).json()
    assert body["items"][0]["status"] == "not_audio"
    assert body["items"][0]["asset_id"] == asset.id
    assert "不是音频" in body["items"][0]["message"]
    assert body["not_audio_count"] == 1
    assert body["ok"] is False


def test_resolution_for_shot_without_tags_is_ok(client):
    """没有音效标签的镜头：空解析、ok=True，属于合法状态而不是异常。"""
    seeded = seed_shot(client.isolated_db.session(),
                       project_id="project_none",
                       episode_id="episode_none",
                       sfx_tags=[])
    body = client.get(
        f"{PREFIX}/shots/{seeded['shot_id']}/sfx-resolution"
    ).json()
    assert body["items"] == []
    assert body["tags"] == []
    assert body["ok"] is True
    assert body["notes"] == []
    assert body["unresolved_count"] == 0

    missing = client.get(f"{PREFIX}/shots/shot_not_exist/sfx-resolution")
    assert missing.status_code == 404
    assert "分镜不存在" in missing.json()["detail"]


# ------------------------------------------------------------------ 3. 排序与缓存键


def test_resolution_sorted_by_tag_with_stable_cache_key(client):
    """条目按标签排序；重复解析 cache_key 不变，文件变化后键变化。"""
    seeded = seed_shot(client.isolated_db.session(),
                       project_id="project_key",
                       episode_id="episode_key",
                       sfx_tags=["wind", "door", "rain"])
    db = client.isolated_db.session()
    try:
        asset = add_sfx_asset(db, seeded["project_id"], tags="rain")
        asset_file_path = asset.file_path
    finally:
        db.close()

    url = f"{PREFIX}/shots/{seeded['shot_id']}/sfx-resolution"
    first = client.get(url).json()
    second = client.get(url).json()
    assert [item["tag"] for item in first["items"]] == ["door", "rain", "wind"]
    # 解析是纯只读操作：两次结果（含缓存键）完全一致，可供导出缓存复用
    assert first == second
    assert len(first["cache_key"]) == 40

    # 重新上传（文件大小变化）→ 缓存键必须变化
    write_wav(paths.data_dir() / asset_file_path, seconds=1.2)
    third = client.get(url).json()
    assert third["cache_key"] != first["cache_key"]

    # 服务层与 HTTP 层结果一致
    db = client.isolated_db.session()
    try:
        shot = db.get(Shot, seeded["shot_id"])
        direct = sfx_service.resolve_shot_sfx(db, shot)
    finally:
        db.close()
    assert direct["items"] == third["items"]


def test_parse_sfx_tags_matches_episode_service_convention():
    """上传入口与剧本落库的音效标签口径一致（小写英文短标签）。"""
    assert asset_service.parse_sfx_tags("Rain, door  rain") == ["rain", "door"]
    assert asset_service.parse_sfx_tags(["rain", " door "]) == ["rain", "door"]
    assert asset_service.parse_sfx_tags(None) == []
    assert asset_service.parse_sfx_tags("") == []
    with pytest.raises(Exception) as excinfo:
        asset_service.parse_sfx_tags("敲门声")
    assert "非法" in str(excinfo.value.detail)


# ------------------------------------------------------------------ 4. 边界与原子性


def test_resolution_degrades_traversal_path_to_file_missing_without_400(client):
    """历史脏 Asset 的 file_path 越界时，只读接口恒返 200 且不阻塞其它正常标签。"""
    seeded = seed_shot(
        client.isolated_db.session(),
        project_id="project_trav",
        episode_id="episode_trav",
        shot_id="shot_trav_1",
        sfx_tags=["rain", "door"],
    )
    db = client.isolated_db.session()
    try:
        good_door = add_sfx_asset(db, seeded["project_id"], tags="door")
        bad_rain = Asset(
            project_id=seeded["project_id"],
            asset_type="sfx",
            file_path="../../outside/evil.wav",
            mime_type="audio/wav",
            prompt="rain",
        )
        db.add(bad_rain)
        db.commit()
        db.refresh(bad_rain)
        good_door_id, bad_rain_id = good_door.id, bad_rain.id
    finally:
        db.close()

    response = client.get(f"{PREFIX}/shots/{seeded['shot_id']}/sfx-resolution")
    assert response.status_code == 200, response.text
    body = response.json()

    assert [item["tag"] for item in body["items"]] == ["door", "rain"]

    door, rain = body["items"]
    assert door["status"] == sfx_service.STATUS_RESOLVED
    assert door["asset_id"] == good_door_id
    assert door["file_size"] > 0
    assert door["message"] is None

    assert rain["status"] == sfx_service.STATUS_FILE_MISSING
    assert rain["asset_id"] == bad_rain_id
    assert rain["file_path"] == "../../outside/evil.wav"
    assert rain["file_size"] is None
    assert "路径无效" in rain["message"]
    assert "重新上传" in rain["message"]

    assert body["resolved_count"] == 1
    assert body["file_missing_count"] == 1
    assert body["unresolved_count"] == 1
    assert body["ok"] is False
    assert body["notes"] == [rain["message"]]

    # 项目音效列表接口同样不被单条越界脏数据打成 400
    listing = client.get(f"{PREFIX}/projects/{seeded['project_id']}/sfx-assets")
    assert listing.status_code == 200, listing.text
    listed_by_id = {row["id"]: row for row in listing.json()}
    assert listed_by_id[bad_rain_id]["file_size"] is None
    assert listed_by_id[good_door_id]["file_size"] > 0


def test_resolution_normalizes_mixed_case_and_whitespace_shot_tags(client):
    """镜头侧混合大小写 / 首尾空白 / 纯空白标签归一后正常命中且 cache_key 一致。"""
    db = client.isolated_db.session()
    try:
        dirty = seed_shot(
            db,
            project_id="project_norm",
            episode_id="episode_norm",
            shot_id="shot_norm_dirty",
            sfx_tags=["Door", "  rain ", "   ", "RAIN", "\tDoor\n"],
        )
        clean = seed_shot(
            db,
            project_id="project_norm",
            episode_id="episode_norm",
            shot_id="shot_norm_clean",
            sfx_tags=["door", "rain"],
        )
        door_asset = add_sfx_asset(db, dirty["project_id"], tags="door")
        rain_asset = Asset(
            project_id=dirty["project_id"],
            asset_type="sfx",
            file_path="projects/project_norm/audio/rain_norm.wav",
            mime_type="audio/wav",
            prompt="rain",
        )
        write_wav(paths.data_dir() / rain_asset.file_path, seconds=0.4)
        db.add(rain_asset)
        db.commit()
        db.refresh(rain_asset)
        door_id, rain_id = door_asset.id, rain_asset.id
    finally:
        db.close()

    dirty_resp = client.get(f"{PREFIX}/shots/{dirty['shot_id']}/sfx-resolution")
    clean_resp = client.get(f"{PREFIX}/shots/{clean['shot_id']}/sfx-resolution")
    assert dirty_resp.status_code == 200, dirty_resp.text
    assert clean_resp.status_code == 200, clean_resp.text

    dirty_body = dirty_resp.json()
    clean_body = clean_resp.json()

    # 纯空白被跳过、大小写归一并去重、按字典序排序
    assert dirty_body["tags"] == ["door", "rain"]
    assert [item["tag"] for item in dirty_body["items"]] == ["door", "rain"]
    assert [item["status"] for item in dirty_body["items"]] == [
        sfx_service.STATUS_RESOLVED,
        sfx_service.STATUS_RESOLVED,
    ]
    assert [item["asset_id"] for item in dirty_body["items"]] == [door_id, rain_id]
    assert dirty_body["resolved_count"] == 2
    assert dirty_body["missing_count"] == 0
    assert dirty_body["unresolved_count"] == 0
    assert dirty_body["ok"] is True
    assert dirty_body["notes"] == []
    assert dirty_body["cache_key"] == clean_body["cache_key"]


def test_sfx_upload_single_commit_and_rollback_cleans_orphan_file(
    db_session, monkeypatch
):
    """SFX 入库单次事务写入；commit 失败时自动回滚并删除已落盘文件，不留孤儿。"""
    db_session.add(Project(id="project_atomic", name="原子上传测试项目"))
    db_session.commit()

    payload = wav_bytes(0.3)

    def _make_upload() -> UploadFile:
        return UploadFile(
            file=io.BytesIO(payload),
            filename="rain.wav",
            headers=Headers({"content-type": "audio/wav"}),
        )

    # 1) 失败路径：commit 抛异常 → 回滚库记录并删除已落盘文件
    def _failing_commit():
        raise RuntimeError("模拟数据库提交失败")

    monkeypatch.setattr(db_session, "commit", _failing_commit)
    with pytest.raises(RuntimeError, match="模拟数据库提交失败"):
        asyncio.run(
            asset_service.save_sfx_upload(
                db_session,
                "project_atomic",
                _make_upload(),
                tags="Rain, door",
            )
        )

    monkeypatch.undo()
    assert (
        db_session.query(Asset)
        .filter(Asset.project_id == "project_atomic")
        .count()
        == 0
    )
    audio_dir = paths.data_dir() / "projects" / "project_atomic" / "audio"
    assert not audio_dir.exists() or not any(audio_dir.iterdir())

    # 2) 成功路径：单次 commit 一次性写入 asset_type 与 prompt（无二次回写）
    real_commit = db_session.commit
    commit_calls = 0

    def _counting_commit():
        nonlocal commit_calls
        commit_calls += 1
        return real_commit()

    monkeypatch.setattr(db_session, "commit", _counting_commit)
    saved = asyncio.run(
        asset_service.save_sfx_upload(
            db_session,
            "project_atomic",
            _make_upload(),
            tags="Rain, door",
        )
    )
    assert commit_calls == 1
    assert saved["asset_type"] == "sfx"
    assert saved["prompt"] == "rain,door"
    assert saved["tags"] == ["rain", "door"]
    assert (paths.data_dir() / saved["file_path"]).is_file()


def test_resolution_optional_project_id_ownership_check(client):
    """可选 project_id 校验分镜归属：跨项目返回 404，同项目或不传保持 200。"""
    db = client.isolated_db.session()
    try:
        seeded = seed_shot(
            db,
            project_id="project_own_a",
            episode_id="episode_own_a",
            shot_id="shot_own_a",
            sfx_tags=["rain"],
        )
        db.add(Project(id="project_own_b", name="另一个项目"))
        db.commit()
    finally:
        db.close()

    # 兼容原有单参数调用
    no_param = client.get(f"{PREFIX}/shots/{seeded['shot_id']}/sfx-resolution")
    assert no_param.status_code == 200
    assert no_param.json()["items"][0]["status"] == sfx_service.STATUS_MISSING

    # 匹配所属项目 → 200
    matched = client.get(
        f"{PREFIX}/shots/{seeded['shot_id']}/sfx-resolution",
        params={"project_id": "project_own_a"},
    )
    assert matched.status_code == 200
    assert matched.json()["items"][0]["status"] == sfx_service.STATUS_MISSING

    # 跨项目访问 → 404 中文提示
    cross = client.get(
        f"{PREFIX}/shots/{seeded['shot_id']}/sfx-resolution",
        params={"project_id": "project_own_b"},
    )
    assert cross.status_code == 404
    assert "不属于指定项目" in cross.json()["detail"]

    # 不存在的项目 → 404 中文提示
    unknown_proj = client.get(
        f"{PREFIX}/shots/{seeded['shot_id']}/sfx-resolution",
        params={"project_id": "project_does_not_exist"},
    )
    assert unknown_proj.status_code == 404
    assert "项目不存在" in unknown_proj.json()["detail"]
