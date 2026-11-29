"""pytest 全局 fixture：临时 SQLite 隔离 + 生产库/外部依赖防护。

为什么需要它（T1a 验收标准）：
    * 用 ``tmp_path`` 为每个测试生成独立数据库，**绝不触碰**
      ``data/database/manhua.db``；
    * 通过 monkeypatch 语义替换 ``engine`` / ``SessionLocal``（含
      ``init_db.engine``、``migrations.engine`` 两处值拷贝导入），
      让 API、service、worker 全部落到临时库；
    * 默认把 ``generation_worker.start`` 与外部 Provider 换成替身，
      测试期间不会拉起 ComfyUI、不会产生云端费用。

并行安全：``tmp_path`` 自带唯一路径；所有替换都在 fixture 作用域内还原。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterator

import pytest

# 兼容 `pytest` 与 `python -m pytest` 两种调用方式下的导入根
BACKEND_ROOT = Path(__file__).resolve().parents[1]
for _path in (BACKEND_ROOT, Path(__file__).resolve().parent):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import _support  # noqa: E402  测试隔离基础设施
import db_guard  # noqa: E402  测试期硬防护


# ------------------------------------------------------------------ 会话级防护

@pytest.fixture(scope="session", autouse=True)
def _guard_external_side_effects() -> Iterator[None]:
    """整个测试会话期间禁止连生产库 / 启动 ComfyUI / 访问外部网络。"""
    with _support.installed_guards():
        yield


@pytest.fixture(scope="session", autouse=True)
def _assert_real_data_dir_untouched() -> Iterator[None]:
    """会话前后比对真实 ``data/`` 指纹。

    这是对「测试必须使用临时目录、严禁污染真实 data/」的硬性兜底：
    任何一条漏改 ``data_dir()`` 的分支都会在这里立刻暴露。
    """
    before = db_guard.data_media_fingerprint()
    yield
    after = db_guard.data_media_fingerprint()
    changed = sorted(
        key
        for key in set(before) | set(after)
        if before.get(key) != after.get(key)
    )
    assert not changed, (
        "测试期间真实 data/ 目录被新增或修改（说明有代码绕过了 media_root 隔离），"
        f"涉及文件：{changed[:10]}（共 {len(changed)} 个）"
    )


@pytest.fixture(scope="session", autouse=True)
def _assert_production_db_untouched() -> Iterator[None]:
    """会话前后比对生产库指纹，任何改动都视为严重失败。"""
    before = db_guard.protected_fingerprints()
    yield
    after = db_guard.protected_fingerprints()
    assert before == after, (
        "测试期间 data/database/ 下受保护文件发生变化，说明有代码绕过了隔离 fixture："
        f"{ {k for k in set(before) | set(after) if before.get(k) != after.get(k)} }"
    )


# ------------------------------------------------------------------ 数据库 fixture

@pytest.fixture()
def isolated_db(tmp_path: Path) -> Iterator[_support.IsolatedDatabase]:
    """为单个测试提供已建表 + 已迁移的临时 SQLite 库，并接管所有接入点。"""
    with _support.isolated_database(tmp_path / "test_manhua.db") as database:
        assert database.path.parent == tmp_path.resolve() or tmp_path.resolve() in database.path.parents
        database.migrate()
        yield database


@pytest.fixture()
def db_session(isolated_db: _support.IsolatedDatabase) -> Iterator:
    """只读/写入临时库的 SQLAlchemy Session（测试结束自动关闭）。"""
    db = isolated_db.session()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture()
def client(tmp_path: Path, isolated_db: _support.IsolatedDatabase):
    """FastAPI TestClient：走真实 lifespan/迁移，但后台 worker 与 LLM 均为替身。"""
    with _support.api_client(isolated_db, output_dir=tmp_path / "output") as test_client:
        yield test_client


@pytest.fixture()
def fake_image_provider() -> _support.FakeImageProvider:
    """图片 Provider 替身，避免任何 ComfyUI 调用。"""
    return _support.FakeImageProvider()
