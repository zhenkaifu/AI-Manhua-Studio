"""测试期安全防护：禁止触碰生产库、禁止拉起 ComfyUI、禁止外部网络请求。

为什么需要这一层：
    仅替换 SQLAlchemy 的 ``engine`` 并不足以保证安全。``app/services/`` 与
    ``app/workers/`` 内部是**延迟导入** ``SessionLocal``，``migrations.py`` 与
    ``init_db.py`` 则是**值拷贝**导入 ``engine``。任何一个漏改的分支都可能
    悄悄连上 ``data/database/manhua.db``（真实作者数据）。

因此测试基线在此处再加一层 DBAPI 级“硬防护”：
    1. ``sqlite3.connect`` 命中生产库路径时直接抛错；
    2. 任何指向 ComfyUI 的子进程启动被拒绝（避免占用显存/拉起本地服务）；
    3. 任何非回环的外部网络连接被拒绝（避免真实付费 LLM/TTS 调用）；
    4. 会话前后对 ``data/database/`` 做指纹比对，确认生产数据未被修改。

本模块只用标准库，可被 pytest / unittest 单独导入做单元测试。
"""

from __future__ import annotations

import hashlib
import socket
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

# backend/tests/db_guard.py -> backend -> 项目根
BACKEND_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_ROOT.parent

#: 受保护的生产数据库（严禁测试连接/写入）
PROTECTED_DB_PATH = (PROJECT_ROOT / "data" / "database" / "manhua.db").resolve()
#: 受保护的目录，测试前后比对指纹
PROTECTED_DB_DIR = PROTECTED_DB_PATH.parent
#: 作者真实媒体目录（图片 / 视频 / 配音 / 临时文件），测试期间**不得新增或修改**
PROTECTED_DATA_DIR = (PROJECT_ROOT / "data").resolve()

#: 代表“非文件数据库”的目标，不需要做路径校验
_MEMORY_TARGETS = frozenset({"", ":memory:", ":memory"})

#: 允许访问的网络地址（回环，便于本地可控假服务）
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "0.0.0.0", ""})

#: 命中即视为 ComfyUI 启动命令的标记
_COMFYUI_MARKERS = ("ComfyUI", "comfyui")

# 在打补丁之前捕获真实实现，防护函数内部必须调用它们。
_REAL_SQLITE_CONNECT = sqlite3.connect
_REAL_POPEN = subprocess.Popen
_REAL_SOCKET_CONNECT = socket.socket.connect


def normalize_sqlite_target(target: Any) -> Path | None:
    """把 sqlite 连接目标规范化为绝对路径；内存库/空值等返回 ``None``。

    兼容以下形态（SQLAlchemy 与 stdlib 都会出现）：
        ``Path("x.db")`` / ``"x.db"`` / ``"file:x.db?mode=ro"`` / ``b"x.db"``
        / ``":memory:"`` / ``""`` / ``None``
    """
    if target is None:
        return None
    if isinstance(target, bytes):
        target = target.decode("utf-8", "replace")
    if isinstance(target, Path):
        return target.expanduser().resolve()
    if not isinstance(target, str):
        return None

    value = target.strip()
    if value in _MEMORY_TARGETS or value.startswith("file::memory:"):
        return None
    if value.startswith("file:"):
        value = value[len("file:") :]
    value = value.split("?", 1)[0]
    if not value or value in _MEMORY_TARGETS:
        return None

    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def is_protected_database(target: Any) -> bool:
    """判断连接目标是否就是受保护的生产库。"""
    resolved = normalize_sqlite_target(target)
    return resolved is not None and resolved == PROTECTED_DB_PATH


def guarded_sqlite_connect(database: Any = ":memory:", *args: Any, **kwargs: Any):
    """拦截直连生产库的 ``sqlite3.connect``（SQLAlchemy 也走这条路径）。"""
    if is_protected_database(database):
        raise RuntimeError(
            "测试禁止连接生产数据库 data/database/manhua.db。"
            "请使用 conftest.py 提供的临时 SQLite 隔离 fixture（isolated_db / db_session / client）。"
        )
    return _REAL_SQLITE_CONNECT(database, *args, **kwargs)


def guarded_popen(*args: Any, **kwargs: Any):
    """拒绝启动 ComfyUI 子进程，避免测试期间拉起本地模型服务。"""
    command = args[0] if args else kwargs.get("args")
    if isinstance(command, (list, tuple)):
        text = " ".join(str(part) for part in command)
    else:
        text = str(command)
    cwd = kwargs.get("cwd")
    if cwd is not None:
        text = f"{text} {cwd}"
    if any(marker in text for marker in _COMFYUI_MARKERS):
        raise RuntimeError(
            "测试禁止启动 ComfyUI 子进程（会占用显存并拉起本地模型服务）。"
        )
    return _REAL_POPEN(*args, **kwargs)


def guarded_socket_connect(self: socket.socket, address: Any, *args: Any, **kwargs: Any):
    """只允许回环地址连接，阻断真实云端付费 API 调用。"""
    if self.family in (socket.AF_INET, socket.AF_INET6):
        host = address[0] if isinstance(address, (tuple, list)) and address else address
        if isinstance(host, str) and host not in _LOOPBACK_HOSTS:
            raise RuntimeError(
                f"测试禁止访问外部网络地址 {host}。"
                "外部 LLM / ComfyUI / TTS 必须使用本地可控假实现。"
            )
    return _REAL_SOCKET_CONNECT(self, address, *args, **kwargs)


def file_fingerprint(path: Path) -> dict[str, Any] | None:
    """返回文件指纹（大小 + mtime + sha256）；文件不存在返回 ``None``。"""
    path = Path(path)
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            digest.update(chunk)
    stat = path.stat()
    return {
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": digest.hexdigest(),
    }


def protected_fingerprints(directory: Path | None = None) -> dict[str, Any]:
    """对受保护目录下所有文件取指纹，用于测试前后一致性校验。"""
    directory = Path(directory) if directory is not None else PROTECTED_DB_DIR
    if not directory.is_dir():
        return {}
    return {
        str(path.relative_to(directory)): file_fingerprint(path)
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def data_media_fingerprint(directory: Path | None = None) -> dict[str, tuple[int, int]]:
    """对整个 ``data/`` 取轻量指纹（相对路径 -> 大小 + mtime）。

    只用 ``stat``，不做内容哈希：``data/projects`` 可能有上百 MB 素材，
    每个测试会话前后各扫一次即可，目的是**发现是否有测试绕过了媒体目录隔离**
    而在作者真实数据目录里新增/修改文件。
    """
    directory = Path(directory) if directory is not None else PROTECTED_DATA_DIR
    if not directory.is_dir():
        return {}
    result: dict[str, tuple[int, int]] = {}
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:  # 扫描期间被并发删除/替换，忽略即可
            continue
        result[str(path.relative_to(directory))] = (stat.st_size, stat.st_mtime_ns)
    return result


@contextmanager
def install_test_guards() -> Iterator[None]:
    """启用全部测试期防护（进入测试会话时调用一次）。"""
    patchers = [
        mock.patch.object(sqlite3, "connect", guarded_sqlite_connect),
        mock.patch.object(sqlite3.dbapi2, "connect", guarded_sqlite_connect),
        mock.patch.object(subprocess, "Popen", guarded_popen),
        mock.patch.object(socket.socket, "connect", guarded_socket_connect),
    ]
    for patcher in patchers:
        patcher.start()
    try:
        yield
    finally:
        for patcher in reversed(patchers):
            patcher.stop()
