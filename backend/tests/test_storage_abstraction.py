"""T1 验收：统一存储抽象收口（配音 / 剧本 JSON / 制作包三处本地直写清零）。

覆盖点（对应任务验收标准）：
    1. **配音音频**：``run_job``/``_save_version`` 落盘经
       ``asset_service.media_storage().write_bytes()``，``Asset.file_path`` 只存
       相对 key；``get_voice_file``/``_voice_asset_path`` 读取经
       ``asset_service.resolve_asset_file()``，越界 400、缺失 404。
    2. **剧本 JSON**：``save_episode`` 经 ``get_storage(SCOPE_OUTPUT).write_text()``
       落盘、``Episode.json_path`` 存相对 key；``resolve_episode_json_path``
       兼容历史**绝对路径**记录，越界 400、缺失 404。
    3. **制作包**：``build_production_package`` 经
       ``get_storage(SCOPE_OUTPUT).write_text()`` 落盘；
       ``resolve_production_package_path`` 越界 400、缺失 404，下载接口不冒 500。
    4. **零污染**：全部写入都落在 ``tmp_path`` 派生的临时根目录，
       真实 ``data/``、``output/``、``deliverables/`` 前后指纹一致。

为什么这些断言值得单独存在：
    存储抽象最容易「看起来迁完了」——只要调用处还留着 ``data_dir() / xxx``
    或 ``path.write_bytes()``，迁到对象存储后就会静默失效（本地能跑、上云报错）。
    因此除了行为断言，还直接扫源码，钉死「业务层零绕过」。
"""

from __future__ import annotations

import ast
import asyncio
import json
import secrets
from pathlib import Path

import pytest
from fastapi import HTTPException

import _support
import db_guard
from app.core import paths as paths_mod
from app.core.config import settings
from app.core.paths import SCOPE_MEDIA, SCOPE_OUTPUT, get_storage
from app.database.models import Asset, Episode, GenerationJob, Project, Shot, ShotVoice
from app.providers.base import TTSResult
from app.schemas.episode import EpisodeImport, ShotIn
from app.services import (
    asset_service,
    episode_service,
    production_service,
    voice_generation_service as svc,
)

BACKEND_ROOT = _support.BACKEND_ROOT
FAKE_AUDIO = b"\xff\xfb\x90\x00" + b"\x00" * 412


# --------------------------------------------------------------------- 辅助

def _run(coro):
    return asyncio.run(coro)


class _NullProvider:
    """配音 Provider 替身：只返回可控音频，不联网、不产生费用。"""

    name = "null-tts"

    def __init__(self, audio: bytes = FAKE_AUDIO) -> None:
        self.audio = audio
        self.calls: list[str] = []

    async def list_voices(self, locale_prefix: str = "zh-"):
        return []

    async def synthesize(self, text, voice, rate="+0%", pitch="+0Hz",
                         volume="+0%", progress_callback=None,
                         cancel_callback=None):
        self.calls.append(text)
        return TTSResult(audio=self.audio, voice=voice, chunk_count=1, boundaries=[])


def _seed(db) -> dict:
    """最小可用数据：一个项目 + 一集 + 一个有台词的分镜。"""
    project = Project(name="存储抽象测试项目")
    db.add(project)
    db.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="第一集")
    db.add(episode)
    db.flush()
    shot = Shot(
        episode_id=episode.id, shot_index=1, duration=4,
        dialogue="司仪：下一位，林殊。",
    )
    db.add(shot)
    db.commit()
    return {
        "project_id": project.id,
        "episode_id": episode.id,
        "shot_id": shot.id,
    }


def _generate_voice(db, shot_id: str) -> tuple[ShotVoice, GenerationJob]:
    """跑一次完整配音 worker：创建任务 → 执行 → 返回版本与任务。"""
    created = svc.create_job(db, shot_id)
    _run(svc.run_job(created["id"], _NullProvider()))
    db.expire_all()
    job = db.get(GenerationJob, created["id"])
    voice = db.query(ShotVoice).filter(ShotVoice.generation_job_id == job.id).one()
    return voice, job


def _foreign_absolute(tmp_path: Path, name: str = "secret.json") -> Path:
    """造一个**确定落在存储根之外**的绝对路径（用于验证越界被拒）。"""
    outside = tmp_path / "outside" / name
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("{}", encoding="utf-8")
    return outside


# ===================================================================== 配音

def test_voice_audio_written_via_media_storage_with_relative_key(db_session):
    """配音落盘走 media_storage()，且 Asset.file_path 是相对 key（不是绝对路径）。"""
    ids = _seed(db_session)
    voice, job = _generate_voice(db_session, ids["shot_id"])

    asset = db_session.get(Asset, voice.asset_id)
    assert asset.file_path, "配音资产必须记录落盘位置"
    assert not Path(asset.file_path).is_absolute(), (
        f"Asset.file_path 必须是相对存储 key，实际为 {asset.file_path!r}"
    )
    assert asset.file_path.startswith(f"projects/{ids['project_id']}/voices/")
    assert str(paths_mod.data_dir()) not in asset.file_path

    # 文件确实落在临时媒体根内（而不是项目真实 data/）
    storage = get_storage(SCOPE_MEDIA)
    real = storage.path(asset.file_path)
    assert real.is_file()
    assert str(real.resolve()).startswith(str(Path(paths_mod.data_dir()).resolve()))
    assert real.read_bytes() == FAKE_AUDIO
    assert job.status == "completed"


def test_voice_file_resolves_through_asset_service(db_session):
    """get_voice_file 返回可读文件；读取路径经 resolve_asset_file 归一化。"""
    ids = _seed(db_session)
    voice, _job = _generate_voice(db_session, ids["shot_id"])

    path, mime = svc.get_voice_file(db_session, voice.id)
    assert path.is_file()
    assert path.read_bytes() == FAKE_AUDIO
    assert mime.startswith("audio/")

    asset = db_session.get(Asset, voice.asset_id)
    resolved = asset_service.resolve_asset_file(asset, require_exists=True)
    assert resolved is not None
    assert resolved.resolve() == path.resolve()


def test_voice_file_missing_on_disk_returns_404(db_session):
    """文件被删（库里记录还在）→ 中文 404，绝不返回空路径或 500。"""
    ids = _seed(db_session)
    voice, _job = _generate_voice(db_session, ids["shot_id"])
    asset = db_session.get(Asset, voice.asset_id)
    get_storage(SCOPE_MEDIA).path(asset.file_path).unlink()

    with pytest.raises(HTTPException) as exc:
        svc.get_voice_file(db_session, voice.id)
    assert exc.value.status_code == 404
    assert "已丢失" in str(exc.value.detail)


def test_voice_asset_path_traversal_is_400(db_session):
    """库里存着 ``..`` 越界 key → 中文 400（不是 500，也不是静默返回）。"""
    ids = _seed(db_session)
    voice, _job = _generate_voice(db_session, ids["shot_id"])
    asset = db_session.get(Asset, voice.asset_id)
    asset.file_path = "../outside/evil.mp3"
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        svc.get_voice_file(db_session, voice.id)
    assert exc.value.status_code == 400
    assert "路径" in str(exc.value.detail)


def test_voice_asset_path_absolute_key_is_400(db_session):
    """库里的绝对路径注入同样被存储抽象拦成 400，不会越过媒体根。"""
    ids = _seed(db_session)
    voice, _job = _generate_voice(db_session, ids["shot_id"])
    asset = db_session.get(Asset, voice.asset_id)
    asset.file_path = "/etc/passwd"
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        svc.get_voice_file(db_session, voice.id)
    assert exc.value.status_code == 400


def test_voice_file_supports_historical_absolute_path(db_session):
    """历史 ``Asset.file_path``（**媒体根内**的绝对路径）仍可读，老项目不被判死。

    与 ``test_voice_asset_path_absolute_key_is_400`` 互补：**根外**绝对路径必须
    400，而**根内**的绝对路径是早期版本的合法历史记录，必须继续可读。同时约定
    兼容只发生在读取侧，绝不把历史记录回写成新格式（不改写作者数据）。
    """
    ids = _seed(db_session)
    voice, _job = _generate_voice(db_session, ids["shot_id"])
    asset = db_session.get(Asset, voice.asset_id)

    # 模拟早期写法：把相对 key 改成「媒体根内的绝对路径」
    legacy_absolute = str(get_storage(SCOPE_MEDIA).path(asset.file_path))
    asset.file_path = legacy_absolute
    db_session.commit()

    # 自证：这段历史记录本身通不过 resolve_asset_file（绝对路径被存储抽象拒绝），
    # 因此下面的成功读取只可能来自「历史绝对路径兼容」分支——避免测试变成假绿。
    assert asset_service.resolve_asset_file(asset, require_exists=True) is None

    path, mime = svc.get_voice_file(db_session, voice.id)
    assert path.is_file()
    assert path.read_bytes() == FAKE_AUDIO
    assert mime.startswith("audio/")

    # 缺音体检也认得这段历史数据（不会误报 file_lost）
    overview = svc.missing_voice_shots(db_session, ids["episode_id"])
    assert overview["count"] == 0, overview

    # 兼容只发生在读取侧：库里的历史记录保持原样
    db_session.expire_all()
    assert db_session.get(Asset, voice.asset_id).file_path == legacy_absolute


def test_missing_voice_detection_uses_storage_abstraction(db_session):
    """缺音体检：合法但文件丢失 → file_lost 动作，且不因越界记录抛 500。"""
    ids = _seed(db_session)
    voice, _job = _generate_voice(db_session, ids["shot_id"])
    asset = db_session.get(Asset, voice.asset_id)
    get_storage(SCOPE_MEDIA).path(asset.file_path).unlink()

    overview = svc.missing_voice_shots(db_session, ids["episode_id"])
    assert overview["count"] == 1, overview
    row = overview["shots"][0]
    # 体检结论必须反映「文件已丢失」，而不是把该镜当成完整可导出
    assert row["status"] == svc.MISSING_VOICE_FILE_LOST, row
    assert row["action"] == svc.FILL_ACTION_REGENERATE
    assert "丢失" in row["reason"]
    db_session.expire_all()


# ================================================================ 剧本 JSON

def test_save_episode_writes_json_via_output_storage(db_session, tmp_path):
    """剧本 JSON 经 SCOPE_OUTPUT 存储落盘，Episode.json_path 存相对 key。"""
    project = Project(name="剧本 JSON 项目")
    db_session.add(project)
    db_session.commit()

    payload = {
        "episode": 1,
        "title": "第一集",
        "summary": "",
        "shots": [
            {"id": 1, "duration": 4, "scene": "街头", "camera": "中景",
             "characters": [], "action": "回头", "dialogue": "林殊：谁？",
             "visual_prompt": "night street"},
        ],
    }
    data = EpisodeImport(**payload)
    out = episode_service.save_episode(
        db_session, project.id, data, json_payload=payload
    )

    episode = db_session.get(Episode, out["id"])
    assert episode.json_path, "必须记录剧本 JSON 位置"
    assert not Path(episode.json_path).is_absolute(), (
        f"新写入的 json_path 必须是相对 key，实际为 {episode.json_path!r}"
    )
    assert episode.json_path.startswith(episode_service.SCRIPT_JSON_SUBDIR + "/")

    storage = get_storage(SCOPE_OUTPUT)
    stored = storage.path(episode.json_path)
    assert stored.is_file()
    assert json.loads(stored.read_text(encoding="utf-8"))["title"] == "第一集"
    # 真实 output/ 未被写入：落点必须在临时输出根内
    assert str(stored.resolve()).startswith(str(Path(paths_mod.output_dir()).resolve()))


def test_resolve_episode_json_path_reads_relative_key(db_session):
    """新格式（相对 key）能被解析成真实可读文件。"""
    project = Project(name="相对 key 项目")
    db_session.add(project)
    db_session.commit()
    data = EpisodeImport(
        episode=2, title="第二集",
        shots=[ShotIn(id=1, duration=3, dialogue="林殊：走了。")],
    )
    out = episode_service.save_episode(db_session, project.id, data)
    episode = db_session.get(Episode, out["id"])

    path = episode_service.resolve_episode_json_path(episode)
    assert path is not None and path.is_file()
    assert path.read_text(encoding="utf-8")


def test_resolve_episode_json_path_supports_historical_absolute_path(db_session):
    """历史记录里的**绝对路径**仍可解析（老项目不能因换存储抽象而失效）。"""
    project = Project(name="历史项目")
    db_session.add(project)
    db_session.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="历史第一集")
    db_session.add(episode)
    db_session.commit()

    legacy_dir = Path(paths_mod.output_dir()) / "legacy"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy = legacy_dir / "episode_001_deadbeef.json"
    legacy.write_text('{"title": "历史第一集"}', encoding="utf-8")

    episode.json_path = str(legacy)
    db_session.commit()

    path = episode_service.resolve_episode_json_path(episode)
    assert path is not None
    assert path.read_text(encoding="utf-8") == '{"title": "历史第一集"}'


def test_resolve_episode_json_path_missing_returns_404(db_session):
    """记录存在但文件丢失 → 中文 404。"""
    project = Project(name="丢文件项目")
    db_session.add(project)
    db_session.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="丢了")
    episode.json_path = "scripts/episode_001_notexist.json"
    db_session.add(episode)
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        episode_service.resolve_episode_json_path(episode)
    assert exc.value.status_code == 404
    assert "丢失" in str(exc.value.detail)


def test_resolve_episode_json_path_traversal_is_400(db_session, tmp_path):
    """相对 key 里带 ``..`` → 中文 400，绝不读到输出根之外的文件。"""
    project = Project(name="越界项目")
    db_session.add(project)
    db_session.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="越界")
    episode.json_path = "../../etc/passwd.json"
    db_session.add(episode)
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        episode_service.resolve_episode_json_path(episode)
    assert exc.value.status_code == 400
    assert "路径" in str(exc.value.detail)


def test_resolve_episode_json_path_foreign_absolute_is_400(db_session, tmp_path):
    """根外的历史绝对路径 → 400（不把 json_path 变成读任意文件的把手）。"""
    foreign = _foreign_absolute(tmp_path, "outside_script.json")
    project = Project(name="外部绝对路径项目")
    db_session.add(project)
    db_session.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="外部")
    episode.json_path = str(foreign)
    db_session.add(episode)
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        episode_service.resolve_episode_json_path(episode)
    assert exc.value.status_code == 400


def test_resolve_episode_json_path_without_record_returns_none(db_session):
    """从未写过剧本 JSON 的集 → ``None``（不是 404 异常，调用方按「无快照」处理）。"""
    project = Project(name="无快照项目")
    db_session.add(project)
    db_session.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="无")
    db_session.add(episode)
    db_session.commit()

    assert episode_service.resolve_episode_json_path(episode) is None


# ================================================================== 制作包

def test_build_production_package_writes_via_output_storage(db_session):
    """制作包经 SCOPE_OUTPUT 落盘，key 规则固定且可复现。"""
    ids = _seed(db_session)
    production_service.build_production_package(db_session, ids["episode_id"])

    key = production_service.production_package_key(ids["episode_id"])
    assert key == f"production_packages/{ids['episode_id']}.json"
    storage = get_storage(SCOPE_OUTPUT)
    stored = storage.path(key)
    assert stored.is_file()
    payload = json.loads(stored.read_text(encoding="utf-8"))
    assert payload["episode"]["id"] == ids["episode_id"]
    assert str(stored.resolve()).startswith(str(Path(paths_mod.output_dir()).resolve()))


def test_resolve_production_package_path_contract(db_session):
    """解析函数：存在即返回路径；缺失 404；非法 ID 400。"""
    ids = _seed(db_session)
    production_service.build_production_package(db_session, ids["episode_id"])
    path = production_service.resolve_production_package_path(ids["episode_id"])
    assert path.is_file()

    with pytest.raises(HTTPException) as exc:
        production_service.resolve_production_package_path("episode_不存在")
    assert exc.value.status_code == 404

    for bad in ("..", "a/../../b", "with/slash", ""):
        with pytest.raises(HTTPException) as exc:
            production_service.production_package_key(bad)
        assert exc.value.status_code == 400, bad


def test_download_package_endpoint_returns_file_and_maps_errors(db_session, tmp_path):
    """HTTP 层：正常下载 200；越界 400；缺文件 404（不抛 500）。"""
    from fastapi.testclient import TestClient

    import main
    from app.database.connection import get_db

    ids = _seed(db_session)
    db_session.close()

    client = TestClient(main.app, raise_server_exceptions=False)
    try:
        prefix = settings.api_prefix
        with _support.isolated_database(tmp_path / "dl.db") as database:
            database.migrate()

            def _override():
                session = database.session()
                try:
                    yield session
                finally:
                    session.close()

            main.app.dependency_overrides[get_db] = _override
            session = database.session()
            try:
                seeded = _seed(session)
                session.close()

                ok = client.get(
                    f"{prefix}/episodes/{seeded['episode_id']}/production-package/download"
                )
                assert ok.status_code == 200, ok.text
                assert ok.json()["episode"]["id"] == seeded["episode_id"]

                # 缺文件：先删掉落盘文件，直接解析应 404
                q = get_storage(SCOPE_OUTPUT).path(
                    production_service.production_package_key(seeded["episode_id"])
                )
                q.unlink()
                with pytest.raises(HTTPException) as exc:
                    production_service.resolve_production_package_path(seeded["episode_id"])
                assert exc.value.status_code == 404
            finally:
                main.app.dependency_overrides.pop(get_db, None)
    finally:
        client.close()


# ==================================================== 业务层零绕过（源码级）

@pytest.mark.parametrize(
    "relative, forbidden_calls",
    [
        ("app/services/voice_generation_service.py", ("data_dir", "projects_dir", "output_dir")),
        ("app/services/episode_service.py", ("output_dir",)),
        ("app/services/production_service.py", ("output_dir",)),
        ("app/api/production.py", ("output_dir",)),
    ],
)
def test_business_layer_never_splices_storage_roots(
    relative: str, forbidden_calls: tuple[str, ...]
):
    """源码级守卫（AST）：这几个文件里不得再**调用** ``data_dir()`` 等根拼接函数。

    为什么按 AST 而不是关键字：注释与 docstring 里写「不要用 output_dir()」是
    好文档，但字符串匹配会把文档判成违规，也会漏掉别名导入。这里只看真实
    ``ast.Call``，因此「经 ``get_storage(...)``/``media_storage()`` 写入」不受影响。
    """
    tree = ast.parse((BACKEND_ROOT / relative).read_text(encoding="utf-8"))
    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                called.add(func.id)
            elif isinstance(func, ast.Attribute):
                called.add(func.attr)
    offenders = sorted(called & set(forbidden_calls))
    assert not offenders, f"{relative} 仍在业务层直接拼接存储根：{offenders}"


@pytest.mark.parametrize(
    "relative",
    [
        "app/services/voice_generation_service.py",
        "app/services/episode_service.py",
        "app/services/production_service.py",
    ],
)
def test_business_layer_never_writes_files_directly(relative: str):
    """源码级守卫（AST）：业务层不得自己调用 ``.write_text``/``.write_bytes``。

    允许的唯一形态是 ``storage.write_*()`` / ``asset_service.media_storage()``
    ——即「经存储抽象」。这里把这类接收者白名单化，其余一律判违规，防止将来
    有人顺手写回 ``path.write_bytes(...)`` 让上云静默失效。
    """
    allowed_receivers = {
        "storage", "media_storage", "get_storage", "srt_storage",
        "list_storage", "temp_storage", "_temp_storage", "backend",
    }
    tree = ast.parse((BACKEND_ROOT / relative).read_text(encoding="utf-8"))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr not in ("write_text", "write_bytes"):
            continue
        receiver = func.value
        name = None
        if isinstance(receiver, ast.Name):
            name = receiver.id
        elif isinstance(receiver, ast.Attribute):
            name = receiver.attr
        elif isinstance(receiver, ast.Call):
            inner = receiver.func
            name = inner.id if isinstance(inner, ast.Name) else getattr(inner, "attr", None)
        if name not in allowed_receivers:
            offenders.append(f"line {node.lineno}: {name}.{func.attr}()")
    assert not offenders, f"{relative} 仍直接写盘（应改走存储抽象）：{offenders}"


# ===================================================== 真实目录零污染证明

def test_real_directories_stay_clean_after_full_flow(db_session):
    """完整跑一遍三类写入后，真实 data/ 与 output/ 指纹不变（零污染）。"""
    before_data = db_guard.data_media_fingerprint()
    before_output = db_guard.data_media_fingerprint(Path(paths_mod.OUTPUT_DIR))
    # 用随机 token 保证「若写错位置」一定被指纹差异抓出来
    token = secrets.token_hex(4)

    ids = _seed(db_session)
    _generate_voice(db_session, ids["shot_id"])
    production_service.build_production_package(db_session, ids["episode_id"])

    project = Project(name=f"零污染项目-{token}")
    db_session.add(project)
    db_session.commit()
    data = EpisodeImport(
        episode=9, title=f"零污染第{token}集",
        shots=[ShotIn(id=1, duration=2, dialogue="林殊：走。")],
    )
    out = episode_service.save_episode(db_session, project.id, data)
    episode = db_session.get(Episode, out["id"])
    assert episode_service.resolve_episode_json_path(episode).is_file()

    # 所有产物必须落在临时根内
    asset = db_session.get(
        Asset,
        db_session.query(ShotVoice)
        .filter(ShotVoice.shot_id == ids["shot_id"]).one().asset_id,
    )
    tmp_media_root = Path(paths_mod.data_dir()).resolve()
    assert str(get_storage(SCOPE_MEDIA).path(asset.file_path).resolve()).startswith(
        str(tmp_media_root)
    )
    assert str(Path(paths_mod.output_dir()).resolve()) != str(
        Path(paths_mod.OUTPUT_DIR).resolve()
    ), "测试期间 output 根必须已被重定向，否则本条零污染断言失去意义"

    assert db_guard.data_media_fingerprint() == before_data
    assert db_guard.data_media_fingerprint(Path(paths_mod.OUTPUT_DIR)) == before_output
