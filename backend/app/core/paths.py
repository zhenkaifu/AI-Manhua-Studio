"""项目路径常量与**可切换**的数据根目录。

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
"""

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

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

#: 当前生效的媒体根目录。默认等于生产目录，测试会替换成临时目录。
_data_root: Path = DATA_DIR

#: 当前生效的交付根目录。默认等于生产目录，测试会替换成临时目录。
_deliverables_root: Path = DELIVERABLES_DIR

#: 剧本 JSON 落盘目录（``/generate``、``/episodes/import`` 的副产物）。
#: 与 ``data/`` / ``deliverables/`` 一样必须是「函数 + 可替换根目录」：
#: ``episode_service`` 曾经把它写成模块加载期常量，导致测试里的
#: ``OUTPUT_DIR`` 替换失效，每跑一次测试就往作者的 ``output/`` 里丢 JSON。
OUTPUT_DIR = PROJECT_ROOT / "output"

_output_root: Path = OUTPUT_DIR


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


def output_dir() -> Path:
    """当前生效的剧本 JSON 输出目录（生产为 ``<项目根>/output``）。

    同 :func:`data_dir`：必须是函数而不是被 import 的常量，否则测试无法重定向，
    导入剧集会在真实 ``output/`` 里留下垃圾文件。
    """
    return _output_root


def set_output_dir(path: Path | str) -> Path:
    """切换剧本 JSON 输出目录并确保存在，返回切换后的绝对路径。"""
    global _output_root
    root = Path(path).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    _output_root = root
    return root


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
    "PROJECTS_DIR",
    "PROJECT_ROOT",
    "TEMP_DIR",
    "data_dir",
    "deliverables_dir",
    "ensure_dirs",
    "output_dir",
    "projects_dir",
    "set_data_dir",
    "set_deliverables_dir",
    "set_output_dir",
    "temp_dir",
    "use_data_dir",
    "use_deliverables_dir",
    "use_output_dir",
]
