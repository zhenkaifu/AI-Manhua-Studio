"""测试隔离基础设施：临时 SQLite + 引擎/SessionLocal 注入 + 外部依赖替身。

设计目标（对应 AGENTS.md §2.2 分层约束与数据安全要求）：

1. **绝不触碰生产库**：每个测试用一个独立临时 `.db` 文件，测试结束即丢弃。
   同时把 ``connection.engine`` / ``connection.SessionLocal`` 以及
   ``init_db.engine`` / ``migrations.engine``（值拷贝导入）一并替换，
   避免任何一条漏改的分支回落到 ``data/database/manhua.db``。
2. **不启动 ComfyUI、不调用付费 API**：``generation_worker.start`` 与外部
   Provider 在测试中被替身替换；底层还有 :mod:`db_guard` 的 DBAPI /
   子进程 / socket 级硬防护兜底。
3. **pytest 与 unittest 双栈可用**：本模块不依赖 pytest，因此
   ``python -m unittest discover -s tests`` 也能跑同一批测试
   （:class:`GuardedDatabaseTestCase` 自行安装防护与隔离库）。

本模块只做测试编排，不含业务断言；业务断言写在 ``tests/test_*.py``。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_ROOT.parent
TESTS_DIR = Path(__file__).resolve().parent

# 让 `app.*`、`main`、`db_guard`、`_support` 在两种测试运行器下都可导入。
for _path in (BACKEND_ROOT, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import sqlite3  # noqa: E402  仅用于类型/路径探测，不建立生产连接

from sqlalchemy import create_engine, event, text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

import db_guard  # noqa: E402  测试期硬防护（DBAPI / Popen / socket）
from app.core import paths as _paths_mod  # noqa: E402  媒体根目录（用于重定向到临时目录）
from app.database import connection as _conn_mod  # noqa: E402  模块对象（用于 patch 属性）
from app.database import init_db, migrations, models  # noqa: E402,F401  确保全表注册
from app.database.connection import Base, apply_sqlite_pragmas  # noqa: E402

#: 受保护的生产数据库路径（任何测试都不得连接/写入）
PROTECTED_DB_PATH = db_guard.PROTECTED_DB_PATH

#: 应用启动时（main.lifespan）依次执行的迁移，顺序与生产保持一致
MIGRATION_CHAIN = (
    "migrate_shot_image_versions",
    "migrate_prompt_editing",
    "migrate_generation_progress",
    "migrate_production_system",
    "migrate_story_first_workflow",
    "migrate_voice_generation",
    "migrate_episode_export",
    "migrate_character_default_voice",
    "migrate_autopilot_runs",
)


def run_migration_chain() -> dict[str, Any]:
    """按生产顺序跑完整迁移链，返回各迁移结果，便于断言幂等性。"""
    return {
        name: getattr(migrations, name)()
        for name in MIGRATION_CHAIN
    }


@dataclass
class IsolatedDatabase:
    """一个测试独占的临时 SQLite 数据库、会话工厂与媒体根目录。"""

    path: Path
    engine: Engine
    SessionLocal: sessionmaker
    #: 该测试独占的媒体根目录（图片 / 视频 / 配音都落在这里）
    media_root: Path | None = None

    def session(self) -> Session:
        return self.SessionLocal()

    @contextmanager
    def session_ctx(self) -> Iterator[Session]:
        db = self.session()
        try:
            yield db
        finally:
            db.close()

    def scalar(self, sql: str, params: dict | None = None) -> Any:
        with self.engine.connect() as conn:
            return conn.execute(text(sql), params or {}).scalar()

    def table_names(self) -> set[str]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table'")
            ).all()
        return {r[0] for r in rows}

    def migrate(self) -> dict[str, Any]:
        return run_migration_chain()


def _new_temp_db_path() -> Path:
    directory = Path(tempfile.mkdtemp(prefix="manhua-test-db-"))
    return directory / "test_manhua.db"


@contextmanager
def isolated_database(path: Path | str | None = None) -> Iterator[IsolatedDatabase]:
    """创建临时库并接管全部数据库接入点，退出时彻底还原。

    接管点（缺一不可）：
        ``app.database.connection.engine``       —— 模块级引擎
        ``app.database.connection.SessionLocal`` —— get_db / worker 延迟导入都用它
        ``app.database.init_db.engine``          —— 值拷贝导入
        ``app.database.migrations.engine``       —— 值拷贝导入，迁移直接用它
    """
    db_path = Path(path) if path is not None else _new_temp_db_path()
    db_path = db_path.expanduser().resolve()
    if db_path == PROTECTED_DB_PATH:  # 双保险：绝不允许把测试库指向生产库
        raise RuntimeError("测试隔离库路径不得指向生产数据库 data/database/manhua.db")
    db_path.parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    # 与生产完全一致的 PRAGMA（外键 + busy_timeout），否则测试覆盖不到外键约束
    event.listen(engine, "connect", apply_sqlite_pragmas)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    # 媒体根目录必须一并重定向：services 层用 ``data_dir()`` 取路径，
    # 若仍指向真实 data/，测试会在作者的真实资产目录里留下孤儿文件。
    media_root = db_path.parent / "data"

    # 剧本 JSON 落盘目录同样必须重定向：``episode_service`` 走 ``output_dir()``，
    # 若仍指向真实 ``<项目根>/output``，跑测试就会在作者 output/ 里留下垃圾 JSON。
    output_root = db_path.parent / "output"

    patches = (
        mock.patch.object(_conn_mod, "engine", engine),
        mock.patch.object(_conn_mod, "SessionLocal", session_factory),
        mock.patch.object(init_db, "engine", engine),
        mock.patch.object(migrations, "engine", engine),
        mock.patch.object(_paths_mod, "_data_root", media_root),
        mock.patch.object(_paths_mod, "_output_root", output_root),
    )
    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        _paths_mod.ensure_dirs(media_root)
        output_root.mkdir(parents=True, exist_ok=True)
        isolated = IsolatedDatabase(
            path=db_path, engine=engine, SessionLocal=session_factory,
            media_root=media_root,
        )
        try:
            yield isolated
        finally:
            engine.dispose()


@contextmanager
def installed_guards() -> Iterator[None]:
    """启用 DBAPI / 子进程 / socket 级硬防护（测试期间不得连生产库或外网）。"""
    with db_guard.install_test_guards():
        yield


# ---------------------------------------------------------------- 外部依赖替身

class FakeImageProvider:
    """图片 Provider 替身：不连 ComfyUI、不占显存，返回可控假结果。"""

    name = "fake-image"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.start_calls = 0
        self.stop_calls = 0

    async def generate(self, prompt: str, negative_prompt: str, seed: int, **kwargs):
        self.calls.append({"prompt": prompt, "negative_prompt": negative_prompt, "seed": seed, **kwargs})
        return b"\x89PNG\r\n\x1a\n"

    async def available_models(self) -> dict:
        return {"unet": ["fake_model.safetensors"], "provider": self.name}

    async def stop_if_owned(self, force: bool = False) -> bool:
        self.stop_calls += 1
        return False


def stub_generation_worker() -> mock.MagicMock:
    """替换 generation_worker.start，阻止后台队列循环拉起 ComfyUI。"""
    return mock.MagicMock(name="generation_worker.start")


@contextmanager
def api_client(
    database: IsolatedDatabase,
    *,
    output_dir: Path | str | None = None,
    stub_llm: bool = True,
) -> Iterator[Any]:
    """构造 FastAPI TestClient：真实 lifespan（含迁移），但外部副作用全替身。

    ``output_dir`` 默认指向临时目录，避免 ``/generate`` 等接口写坏真实 output/。
    """
    from fastapi.testclient import TestClient

    import main
    from app.workers import generation_worker

    out_dir = Path(output_dir) if output_dir is not None else database.path.parent / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    fake_llm = mock.AsyncMock(name="generate_episode")

    def _start() -> None:
        """generation_worker.start 是同步函数：替身也必须同步，只记录调用。"""
        return None

    async def _stop() -> None:
        return None

    start_spy = mock.MagicMock(name="generation_worker.start", side_effect=_start)

    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(generation_worker, "start", start_spy))
        stack.enter_context(mock.patch.object(generation_worker, "stop", _stop))
        stack.enter_context(mock.patch.object(main, "OUTPUT_DIR", out_dir))
        # main 的 ``/generate`` 用模块常量，services 用 ``output_dir()``，两者都要指向 tmp。
        stack.enter_context(mock.patch.object(_paths_mod, "_output_root", out_dir))
        if stub_llm:
            stack.enter_context(mock.patch.object(main, "generate_episode", fake_llm))
            stack.enter_context(mock.patch("app.api.episodes.ai_generate_episode", fake_llm))
        with TestClient(main.app) as client:
            client.fake_llm = fake_llm  # type: ignore[attr-defined]
            client.isolated_db = database  # type: ignore[attr-defined]
            client.worker_start_spy = start_spy  # type: ignore[attr-defined]
            yield client


# ---------------------------------------------------------------- unittest 基类

class GuardedDatabaseTestCase(unittest.TestCase):
    """同时支持 pytest 与 unittest discover 的隔离测试基类。

    ``setUp`` 安装外部副作用防护并创建临时库；``addCleanup`` 负责按
    LIFO 顺序关闭会话/引擎并解除防护，测试之间的数据不会互相污染。
    """

    @classmethod
    def setUpClass(cls) -> None:  # pragma: no cover - 供子类扩展
        super().setUpClass()
        if not hasattr(cls, "_class_fingerprint"):
            cls._class_fingerprint = db_guard.protected_fingerprints()

    def setUp(self) -> None:
        super().setUp()
        guard_ctx = installed_guards()
        guard_ctx.__enter__()
        self.addCleanup(guard_ctx.__exit__, None, None, None)

        db_ctx = isolated_database()
        self.db = db_ctx.__enter__()
        self.addCleanup(db_ctx.__exit__, None, None, None)
        self.db.migrate()

    def assertProductionDbUntouched(self) -> None:
        """确认 data/database/ 下受保护文件在测试期间没有任何改动。"""
        self.assertEqual(
            self._class_fingerprint,
            db_guard.protected_fingerprints(),
            "测试期间生产数据库目录被改动，请检查是否有代码绕过了隔离 fixture",
        )


__all__ = [
    "FakeImageProvider",
    "GuardedDatabaseTestCase",
    "IsolatedDatabase",
    "MIGRATION_CHAIN",
    "PROTECTED_DB_PATH",
    "api_client",
    "installed_guards",
    "isolated_database",
    "run_migration_chain",
    "sqlite3",
    "stub_generation_worker",
]
