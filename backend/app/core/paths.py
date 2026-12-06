"""项目路径常量、可切换数据根目录，以及**统一的文件存储抽象**。

为什么要做成函数而不是直接读常量：
    ``app/services/*`` 里此前都是 ``from app.core.paths import DATA_DIR`` 这种
    「值拷贝」写法，一旦被拷贝，测试就无法再替换它。结果是测试只隔离了
    数据库引擎，媒体文件仍然落到真实 ``data/projects/`` 下——跑一次测试就会
    在作者的真实数据目录里留下孤儿 ``project_*/voices/*.mp3``（历史缺陷）。

因此约定：
    * ``app/services/``、``app/api/`` **必须**通过 :func:`data_dir` /
      :func:`projects_dir` / :func:`temp_dir` / :func:`deliverables_dir` 取值，
      不要 ``import DATA_DIR``；
    * ``DATA_DIR`` 等常量仍然保留，语义是「生产默认值」，仅供日志/兼容使用；
    * 测试用 :func:`use_data_dir` / :func:`use_deliverables_dir` 把媒体根目录与
      成片交付目录分别指向 ``tmp_path``。

为什么还要一层 :class:`StorageBackend`（T5）：
    重构前，图片 / 视频 / 配音 / 成片的读写散落在各个 service 里，写法是
    ``(data_dir() / asset.file_path).write_bytes(...)``——「本地磁盘」这个假设
    被复制了十几遍。要换成 PostgreSQL / Redis / 对象存储（S3、OSS）就无法
    整体替换。现在**所有**文件读写都收敛到 :func:`get_storage` 返回的后端：
        * :class:`LocalStorage` 是默认实现（行为与重构前逐字节一致）；
        * 未来新增 ``S3Storage`` 之类只需实现 :class:`StorageBackend` 协议，
          并在 :func:`register_storage` 注册为 ``STORAGE_BACKEND`` 对应的名字，
          业务层代码**不需要改动**；
        * 业务层禁止再 ``import shutil`` / 直接 ``open()`` 媒体文件，一律经
          存储抽象（:meth:`StorageBackend.relative` 负责「绝对路径 → 相对
          key」，迁到对象存储后就是对象 key）。
"""

import shutil
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Protocol, runtime_checkable

# backend/app/core/paths.py -> 项目根目录是向上第 3 级
PROJECT_ROOT = Path(__file__).resolve().parents[3]

#: 生产环境的数据根目录（默认值，运行期可被 :func:`use_data_dir` 临时替换）
DATA_DIR = PROJECT_ROOT / "data"
DATABASE_DIR = DATA_DIR / "database"
PROJECTS_DIR = DATA_DIR / "projects"
TEMP_DIR = DATA_DIR / "temp"

#: 成片交付目录（整集 MP4 / SRT / 合成清单）。
#: 与 ``data/`` 分开：交付物是「最终产物」，而不是可随时重新生成的中间素材。
DELIVERABLES_DIR = PROJECT_ROOT / "deliverables"

#: 剧本 JSON 落盘目录（``/generate``、``/episodes/import`` 的副产物）。
#: 与 ``data/`` / ``deliverables/`` 一样必须是「函数 + 可替换根目录」：
#: ``episode_service`` 曾经把它写成模块加载期常量，导致测试里的
#: ``OUTPUT_DIR`` 替换失效，每跑一次测试就往作者的 ``output/`` 里丢 JSON。
OUTPUT_DIR = PROJECT_ROOT / "output"

#: 当前生效的媒体根目录。默认等于生产目录，测试会替换成临时目录。
_data_root: Path = DATA_DIR

#: 当前生效的交付根目录。默认等于生产目录，测试会替换成临时目录。
_deliverables_root: Path = DELIVERABLES_DIR

_output_root: Path = OUTPUT_DIR

#: 存储作用域标识。用「作用域」而不是「一个根目录」：媒体、成片交付、剧本
#: JSON、临时中间产物四类数据的生命周期完全不同，迁到对象存储时大概率是四个
#: bucket/前缀。``temp`` 作用域尤其重要：它代表「本地暂存」，即使媒体迁到对象
#: 存储，ffmpeg 这类必须看到真实文件的工具仍然需要本地磁盘（后端实现自行决定
#: 落到哪里，业务层不关心）。
SCOPE_MEDIA = "media"
SCOPE_DELIVERABLES = "deliverables"
SCOPE_OUTPUT = "output"
SCOPE_TEMP = "temp"


class TraversalPathError(ValueError):
    """路径越界（含 ``..`` 或跳出存储根目录）。

    由 ``asset_service.safe_media_path`` 翻译成中文 ``HTTPException(400)``，
    保持重构前「越界即 400 且提示可读」的行为。语音/图片/视频 service 也直接
    复用它来判断库里的相对路径是否可以安全读取。
    """


def _walk(base: Path, pieces: list[str]) -> Path:
    """把分段拼到 ``base`` 下，拒绝 ``..`` 与越界结果（纯函数，无 IO）。"""
    candidate = base
    for piece in pieces:
        if piece == "..":
            raise TraversalPathError("文件路径不能包含上级目录（..），已拒绝该请求")
        candidate = candidate / piece
    resolved = candidate.resolve()
    if resolved == base or base in resolved.parents:
        return resolved
    raise TraversalPathError("文件路径超出存储根目录，已拒绝该请求")


def join_under(base: Path | str, *parts: str) -> Path:
    """把 ``parts`` 拼到 ``base`` 下并保证不越界（纯路径计算，无 IO）。

    这是「本地路径拼接」的唯一实现：``asset_service.safe_media_path`` 与
    :class:`LocalStorage` 都走它，越界时抛 :class:`TraversalPathError`。
    """
    root = Path(base).expanduser().resolve()
    return _walk(root, _split(parts))


def _split(parts: tuple) -> list[str]:
    """把若干路径分段拆成「去空、去 .、统一分隔符」的干净片段列表。"""
    pieces: list[str] = []
    for part in parts:
        text = str(part if part is not None else "").replace("\\", "/")
        for piece in text.split("/"):
            if piece in ("", "."):
                continue
            pieces.append(piece)
    return pieces


@runtime_checkable
class StorageBackend(Protocol):
    """文件读写抽象（**唯一**允许直接碰文件的层）。

    语义约定：
        * ``root`` 是该后端的根目录（对象存储实现可返回逻辑前缀，仅供展示）；
        * 传入的路径既可以是**绝对路径**（已由 :func:`data_dir` 等拼好），也可以
          是**相对 key**（例如 ``projects/p1/generated/x.png``），两种都接受；
        * 写操作必须自动创建父目录；读/探测在文件缺失时返回 ``None``/``False``
          而不是抛底层 ``OSError``——调用方要给可操作的中文提示，而不是 500。
    """

    name: str

    @property
    def root(self) -> Path:  # pragma: no cover - 协议声明
        ...

    def path(self, *parts: str) -> Path:
        """把 ``parts`` 安全地拼到该后端根目录下（禁止 ``..`` 穿越）。"""
        ...

    def exists(self, location: "Path | str") -> bool:
        """是否是一个**文件**（对象存储里就是「对象是否存在」）。"""
        ...

    def is_dir(self, location: "Path | str") -> bool:
        """是否是一个**目录**（对象存储实现可用「前缀下是否还有对象」判断）。"""
        ...

    def read_bytes(self, location: "Path | str") -> bytes: ...

    def read_text(self, location: "Path | str", encoding: str = "utf-8") -> str: ...

    def write_bytes(self, location: "Path | str", data: bytes) -> Path: ...

    def write_text(
        self, location: "Path | str", text: str, encoding: str = "utf-8"
    ) -> Path: ...

    def move(self, source: "Path | str", destination: "Path | str") -> Path: ...

    def ensure_dir(self, location: "Path | str") -> Path:
        """确保目录存在（幂等）。对象存储实现可返回逻辑前缀。"""
        ...

    def delete(self, location: "Path | str") -> None: ...

    def size(self, location: "Path | str") -> "int | None": ...

    def relative(self, location: "Path | str") -> str:
        """绝对路径 → 相对 key（对象存储里就是对象 key）。"""
        ...


class LocalStorage:
    """本地磁盘实现（默认后端）。

    行为刻意与重构前逐行等价：
        * :meth:`path` 用 :func:`_walk` 做「逐段校验 + ``resolve()`` 前缀比对」，
          ``..`` 与越界绝对路径都被拒绝；
        * 绝对路径原样使用（调用方可能已把根目录拼好），相对路径按根目录解析，
          所以 ``storage.write_bytes(data_dir() / rel, blob)`` 与历史写法
          ``(data_dir() / rel).write_bytes(blob)`` 结果完全一致。
    """

    name = "local"

    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    @property
    def root(self) -> Path:
        return self._root

    # -------------------------------------------------------------- 路径
    def path(self, *parts: str) -> Path:
        """相对 ``root`` 的 key → 真实路径；绝对路径与 ``..`` 一律拒绝。"""
        for part in parts:
            text = str(part if part is not None else "").replace("\\", "/")
            if text.startswith("/") or ":" in text.split("/")[0]:
                raise TraversalPathError(
                    "只接受相对存储根目录的路径，已拒绝绝对路径注入"
                )
        base = self._root.expanduser().resolve()
        return _walk(base, _split(parts))

    def resolve(self, location: "Path | str") -> Path:
        """把「绝对或相对」位置统一解析成本地绝对路径（不校验、不落盘）。"""
        candidate = Path(location).expanduser()
        if candidate.is_absolute():
            return candidate
        return self._root / candidate

    def relative(self, location: "Path | str") -> str:
        resolved = self.resolve(location).resolve()
        for base in (self._root.resolve(), Path(self._root).expanduser()):
            try:
                return str(resolved.relative_to(base))
            except ValueError:
                continue
        # 根目录之外的路径（历史数据 / 显式绝对路径）：原样返回，不炸。
        return str(resolved)

    # -------------------------------------------------------------- 读写
    def exists(self, location: "Path | str") -> bool:
        return self.resolve(location).is_file()

    def is_dir(self, location: "Path | str") -> bool:
        return self.resolve(location).is_dir()

    def read_bytes(self, location: "Path | str") -> bytes:
        with self.resolve(location).open("rb") as handle:
            return handle.read()

    def read_text(self, location: "Path | str", encoding: str = "utf-8") -> str:
        return self.resolve(location).read_text(encoding=encoding)

    def write_bytes(self, location: "Path | str", data: bytes) -> Path:
        path = self.resolve(location)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def write_text(
        self, location: "Path | str", text: str, encoding: str = "utf-8"
    ) -> Path:
        path = self.resolve(location)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding=encoding)
        return path

    def move(self, source: "Path | str", destination: "Path | str") -> Path:
        src = self.resolve(source)
        dst = self.resolve(destination)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return dst

    def ensure_dir(self, location: "Path | str") -> Path:
        path = self.resolve(location)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def delete(self, location: "Path | str") -> None:
        """删除文件，或**任意深度**的目录（导出版本目录整体搬迁时用）。"""
        path = self.resolve(location)
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink()

    def size(self, location: "Path | str") -> "int | None":
        path = self.resolve(location)
        try:
            return path.stat().st_size if path.is_file() else None
        except OSError:  # pragma: no cover - 权限/竞争导致取不到大小
            return None

    def __repr__(self) -> str:  # pragma: no cover - 仅调试
        return f"<LocalStorage {self._root}>"


_STORAGE_FACTORIES: dict[str, Callable[[Path], StorageBackend]] = {"local": LocalStorage}

#: 当前生效的后端名（默认本地磁盘；生产可由 ``STORAGE_BACKEND`` 决定）。
_storage_name: str = "local"

#: 每个「后端 + 作用域 + 根目录」的后端实例缓存。
_storage_cache: dict[str, StorageBackend] = {}


def ensure_dirs(root: Path) -> None:
    """确保数据根目录及其子目录存在（幂等）。"""
    for directory in (root, root / "database", root / "projects", root / "temp"):
        directory.mkdir(parents=True, exist_ok=True)


ensure_dirs(_data_root)
_deliverables_root.mkdir(parents=True, exist_ok=True)


def data_dir() -> Path:
    """当前生效的媒体根目录（生产为 ``<项目根>/data``）。"""
    return _data_root


def projects_dir() -> Path:
    """项目媒体目录（图片、视频、配音都按项目分子目录存放）。"""
    return _data_root / "projects"


def temp_dir() -> Path:
    """临时文件目录（参考图暂存、整集合成的中间片段）。"""
    return _data_root / "temp"


def deliverables_dir() -> Path:
    """当前生效的成片交付根目录（生产为 ``<项目根>/deliverables``）。

    与 :func:`data_dir` 一样必须是函数而不是被 import 的常量：测试用
    :func:`use_deliverables_dir` 把它指向 ``tmp_path``，避免整集导出的验收
    测试把真实成片写进作者的 ``deliverables/``。
    """
    return _deliverables_root


def output_dir() -> Path:
    """当前生效的剧本 JSON 输出目录（生产为 ``<项目根>/output``）。

    同 :func:`data_dir`：必须是函数而不是被 import 的常量，否则测试无法重定向，
    导入剧集会在真实 ``output/`` 里留下垃圾文件。
    """
    return _output_root


def set_data_dir(path: Path | str) -> Path:
    """切换媒体根目录并确保子目录存在，返回切换后的绝对路径。

    仅供测试与运维脚本使用；生产代码不应在运行期调用。
    """
    global _data_root
    root = Path(path).expanduser().resolve()
    ensure_dirs(root)
    _data_root = root
    return root


def set_deliverables_dir(path: Path | str) -> Path:
    """切换成片交付根目录并确保存在，返回切换后的绝对路径。"""
    global _deliverables_root
    root = Path(path).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    _deliverables_root = root
    return root


def set_output_dir(path: Path | str) -> Path:
    """切换剧本 JSON 输出目录并确保存在，返回切换后的绝对路径。"""
    global _output_root
    root = Path(path).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    _output_root = root
    return root


def _scope_root(scope: str) -> Path:
    """作用域 → 当前生效的根目录（随运行期重定向而变化）。"""
    if scope == SCOPE_MEDIA:
        return data_dir()
    if scope == SCOPE_DELIVERABLES:
        return deliverables_dir()
    if scope == SCOPE_OUTPUT:
        return output_dir()
    if scope == SCOPE_TEMP:
        return temp_dir()
    raise ValueError(f"未知的存储作用域：{scope}")


def register_storage(name: str, factory: Callable[[Path], StorageBackend]) -> None:
    """注册一个存储后端实现（``factory(Path) -> StorageBackend``）。

    这是为 PostgreSQL / Redis / 对象存储预留的唯一扩展点：新增后端时只需在
    启动阶段调用本函数，并把配置里的存储后端名指向它，业务层（services）
    不需要任何改动。
    """
    _STORAGE_FACTORIES[name] = factory
    _storage_cache.clear()


def set_storage_backend(name: str) -> None:
    """切换当前生效的存储后端（测试用；生产由配置决定）。"""
    global _storage_name
    if name not in _STORAGE_FACTORIES:
        raise ValueError(
            f"未知的存储后端：{name}（可用：{', '.join(sorted(_STORAGE_FACTORIES))}）"
        )
    _storage_name = name
    _storage_cache.clear()


def storage_backend_name() -> str:
    """当前生效的存储后端名字（日志/诊断用，不含任何凭据）。"""
    return _storage_name


def get_storage(scope: str = SCOPE_MEDIA) -> StorageBackend:
    """取当前生效的存储后端（按作用域缓存）。

    缓存键带上解析后的根目录：``use_data_dir`` / ``set_deliverables_dir``
    这类运行期重定向之后必须拿到指向新根的实例，否则测试会写进真实 ``data/``。
    """
    root = _scope_root(scope)
    key = f"{_storage_name}:{scope}:{root}"
    backend = _storage_cache.get(key)
    if backend is None:
        factory = _STORAGE_FACTORIES.get(_storage_name)
        if factory is None:  # pragma: no cover - set_storage_backend 已拦截
            raise ValueError(f"未知的存储后端：{_storage_name}")
        backend = factory(root)
        _storage_cache[key] = backend
    return backend


@contextmanager
def use_output_dir(path: Path | str) -> Iterator[Path]:
    """在 ``with`` 作用域内把剧本 JSON 输出目录指向 ``path``，退出后还原。"""
    global _output_root
    previous = _output_root
    root = set_output_dir(path)
    try:
        yield root
    finally:
        _output_root = previous


@contextmanager
def use_data_dir(path: Path | str) -> Iterator[Path]:
    """在 ``with`` 作用域内把媒体根目录指向 ``path``，退出后原样还原。

    测试用：让配音/图片/视频的落盘、读取都发生在 ``tmp_path`` 下，
    绝不污染真实 ``data/``。
    """
    global _data_root
    previous = _data_root
    root = set_data_dir(path)
    try:
        yield root
    finally:
        _data_root = previous


@contextmanager
def use_deliverables_dir(path: Path | str) -> Iterator[Path]:
    """在 ``with`` 作用域内把成片交付根目录指向 ``path``，退出后原样还原。"""
    global _deliverables_root
    previous = _deliverables_root
    root = set_deliverables_dir(path)
    try:
        yield root
    finally:
        _deliverables_root = previous


__all__ = [
    "DATA_DIR",
    "DATABASE_DIR",
    "DELIVERABLES_DIR",
    "LocalStorage",
    "PROJECTS_DIR",
    "PROJECT_ROOT",
    "SCOPE_DELIVERABLES",
    "SCOPE_MEDIA",
    "SCOPE_OUTPUT",
    "SCOPE_TEMP",
    "StorageBackend",
    "TraversalPathError",
    "TEMP_DIR",
    "data_dir",
    "deliverables_dir",
    "ensure_dirs",
    "get_storage",
    "join_under",
    "output_dir",
    "projects_dir",
    "register_storage",
    "set_data_dir",
    "set_deliverables_dir",
    "set_output_dir",
    "set_storage_backend",
    "storage_backend_name",
    "temp_dir",
    "use_data_dir",
    "use_deliverables_dir",
    "use_output_dir",
]
