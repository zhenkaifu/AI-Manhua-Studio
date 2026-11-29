"""T2 验收测试：ComfyUI Provider 的远程地址配置化（配置必须真正接线到消费方）。

覆盖点（对应 L2 审查意见「配置存在但未接线」）：
    1. 不配置环境变量时，Provider 仍然指向本地 ``http://127.0.0.1:8188``；
    2. ``COMFYUI_BASE_URL`` 能把 Provider 真正切到云端地址（HTTP + WebSocket 都跟着变）；
    3. 显式 ``COMFYUI_WS_URL`` / https→wss 推导 / 反代路径前缀；
    4. ``COMFYUI_API_KEY`` 进入 HTTP 与 WebSocket 的鉴权头，且不会被 repr 泄露；
    5. 远程地址不会拉起本地 ComfyUI 子进程，而是给出可操作的中文错误；
    6. 远程模式参考图走 ``/upload/image``，本机模式直接落 ``input/`` 并沿用文件名。

全部离线执行：不连真实 ComfyUI、不产生云端费用、不触碰数据库。
异步用例用 ``asyncio.run`` 驱动，因此不依赖 pytest-asyncio 插件。
"""

from __future__ import annotations

import asyncio

import pytest

from app.core.config import DEFAULT_COMFYUI_BASE_URL, Settings
from app.providers.comfyui_provider import ComfyUIProvider

_CONFIG_DEFAULTS = {
    "comfyui_base_url": DEFAULT_COMFYUI_BASE_URL,
    "comfyui_ws_url": "",
    "comfyui_api_key": "",
    "comfyui_auto_start": True,
    "comfyui_request_timeout": 30.0,
    "comfyui_job_timeout_seconds": 1800,
}


@pytest.fixture()
def configure(monkeypatch, tmp_path):
    """返回一个工厂：显式构造 Settings 并替换 Provider 消费的全局 settings。

    显式传参优先级高于环境变量，因此开发机 ``backend/.env`` 不会影响断言。
    """

    def _configure(**overrides):
        values = {**_CONFIG_DEFAULTS, "comfyui_dir": tmp_path / "ComfyUI", **overrides}
        monkeypatch.setattr(
            "app.providers.comfyui_provider.settings", Settings(**values), raising=True
        )
        return ComfyUIProvider()

    return _configure


# --------------------------------------------------------------- 默认值 / 切换

def test_defaults_keep_local_endpoint(configure):
    """未做任何配置时必须保持改造前行为：本机 127.0.0.1:8188。"""
    p = configure()
    assert p.base_url == DEFAULT_COMFYUI_BASE_URL
    assert p.base_url == "http://127.0.0.1:8188"
    assert p.is_local is True
    assert p.ws_endpoint("abc") == "ws://127.0.0.1:8188/ws?clientId=abc"
    assert p.auth_headers == {}


def test_base_url_actually_rewires_http_and_websocket(configure):
    """核心验收：改 COMFYUI_BASE_URL，HTTP 与 WS 必须同时指向云端。"""
    p = configure(comfyui_base_url="https://pod-1234.example.com:8188/")
    assert p.base_url == "https://pod-1234.example.com:8188"  # 结尾斜杠已规范化
    assert p.is_local is False
    assert p.ws_endpoint("cid") == "wss://pod-1234.example.com:8188/ws?clientId=cid"


def test_explicit_ws_url_wins(configure):
    p = configure(
        comfyui_base_url="https://http-only.example.com",
        comfyui_ws_url="wss://ws-only.example.com:9000/custom",
    )
    assert p.ws_endpoint("c1") == "wss://ws-only.example.com:9000/custom?clientId=c1"


def test_ws_url_keeps_reverse_proxy_path_prefix(configure):
    """反代部署（/comfy 前缀）下 WS 也必须落在同一前缀下。"""
    p = configure(comfyui_base_url="https://gateway.example.com/comfy")
    assert p.ws_endpoint("z") == "wss://gateway.example.com/comfy/ws?clientId=z"


def test_ws_endpoint_appends_to_existing_query(configure):
    p = configure(comfyui_ws_url="wss://h.example.com/ws?token=t1")
    assert p.ws_endpoint("q") == "wss://h.example.com/ws?token=t1&clientId=q"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8188",
        "http://localhost:8188",
        "http://0.0.0.0:8188",
        "http://[::1]:8188",
    ],
)
def test_loopback_variants_are_local(configure, url):
    assert configure(comfyui_base_url=url).is_local is True


def test_schemeless_url_is_not_mistaken_for_local(configure):
    """漏写协议的畸形地址不能被当成本机，否则会偷偷拉起本地模型。"""
    assert configure(comfyui_base_url="pod:8188").is_local is False


# --------------------------------------------------------------- 鉴权

def test_api_key_flows_into_http_and_ws_headers(configure):
    p = configure(comfyui_base_url="https://pod.example.com", comfyui_api_key="tok-123")
    expected = {"Authorization": "Bearer tok-123"}
    assert p.auth_headers == expected
    # WS 仅在配置了 Token 时才附加鉴权头
    assert p._ws_kwargs() == {"additional_headers": expected}


def test_no_api_key_adds_no_ws_headers(configure):
    p = configure(comfyui_api_key="")
    assert p.auth_headers == {}
    assert p._ws_kwargs() == {}


def test_api_key_is_never_rendered_in_logs(configure):
    """SecretStr 必须保证 repr/str 不泄露凭据。"""
    from app.providers import comfyui_provider as module

    p = configure(comfyui_api_key="super-secret-token")
    assert p.api_key == "super-secret-token"  # 内部可用
    assert "super-secret-token" not in repr(module.settings)
    assert "super-secret-token" not in str(module.settings)


# --------------------------------------------------------------- 超时配置

def test_timeouts_are_configurable(configure):
    p = configure(comfyui_request_timeout=12.5, comfyui_job_timeout_seconds=7200)
    assert p.request_timeout == 12.5
    assert p.job_timeout_seconds == 7200


def test_timeouts_have_sane_lower_bounds(configure):
    """误配成 0 / 负数时不能退化成「提交即超时」。"""
    p = configure(comfyui_request_timeout=0, comfyui_job_timeout_seconds=0)
    assert p.request_timeout >= 1.0
    assert p.job_timeout_seconds >= 60


# --------------------------------------------------------------- 远程安全：不拉本地进程

def _patch_spawn(monkeypatch) -> list:
    """拦截 subprocess.Popen，返回被调用记录，用于断言「有没有拉起本地进程」。"""
    spawns: list = []
    monkeypatch.setattr(
        "app.providers.comfyui_provider.subprocess.Popen",
        lambda *a, **k: spawns.append((a, k)),
    )
    return spawns


def _patch_unreachable(monkeypatch, p, reachable: bool = False) -> None:
    async def _fake(_client):
        return reachable

    monkeypatch.setattr(p, "_reachable", _fake)


def test_remote_unreachable_never_spawns_local_process(configure, monkeypatch):
    """云端地址连不上时：必须报中文错误，且绝不调用 subprocess.Popen。"""
    spawns = _patch_spawn(monkeypatch)
    p = configure(comfyui_base_url="https://unreachable.example.com:8188")
    _patch_unreachable(monkeypatch, p)

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(p.ensure_running(client=None))

    message = str(excinfo.value)
    assert "无法连接远程 ComfyUI" in message
    assert "COMFYUI_BASE_URL" in message
    assert spawns == [], "远程地址不得触发本地 ComfyUI 进程"


def test_local_auto_start_can_be_disabled(configure, monkeypatch):
    spawns = _patch_spawn(monkeypatch)
    p = configure(comfyui_auto_start=False)
    _patch_unreachable(monkeypatch, p)

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(p.ensure_running(client=None))

    assert "COMFYUI_AUTO_START" in str(excinfo.value)
    assert spawns == []


def test_remote_reachable_returns_without_spawning(configure, monkeypatch):
    """云端可达时也绝不能留下本地进程副作用。"""
    spawns = _patch_spawn(monkeypatch)
    p = configure(comfyui_base_url="https://pod.example.com")
    _patch_unreachable(monkeypatch, p, reachable=True)

    asyncio.run(p.ensure_running(client=None))
    assert spawns == []


def test_schemeless_base_url_gives_actionable_error(configure):
    p = configure(comfyui_base_url="pod:8188")
    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(p.ensure_running(client=None))
    assert "http://" in str(excinfo.value)


# --------------------------------------------------------------- 参考图交接

def test_local_mode_uses_input_dir_and_raw_filename(configure, tmp_path):
    p = configure(comfyui_base_url="http://127.0.0.1:8188")
    assert p._input_dir() == tmp_path / "ComfyUI" / "input"

    sample = tmp_path / "ref.png"
    sample.write_bytes(b"png")
    # 本机模式：文件已在 ComfyUI/input 下，直接返回文件名，不发起上传请求
    published = asyncio.run(p._publish_input(client=None, local_path=sample, name="ref.png"))
    assert published == "ref.png"


class _FakeResponse:
    def __init__(self, payload=None, *, is_error=False, status_code=200, text=""):
        self._payload = payload or {}
        self.is_error = is_error
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._payload


def test_remote_mode_uploads_reference_image(configure, tmp_path):
    """云端 ComfyUI 看不到本机磁盘，必须走 /upload/image 上传并返回服务端文件名。"""
    p = configure(comfyui_base_url="https://pod.example.com")
    sample = tmp_path / "ref.png"
    sample.write_bytes(b"png-bytes")

    captured: dict = {}

    class _Client:
        async def post(self, url, files=None, data=None):
            captured.update({"url": url, "files": files, "data": data})
            return _FakeResponse({"name": "server_ref.png", "subfolder": "manhua", "type": "input"})

    published = asyncio.run(p._publish_input(client=_Client(), local_path=sample, name="ref.png"))

    assert captured["url"] == "https://pod.example.com/upload/image"
    assert captured["files"]["image"][0] == "ref.png"
    assert captured["data"] == {"overwrite": "true", "type": "input"}
    assert published == "manhua/server_ref.png"


def test_remote_upload_failure_raises_actionable_error(configure, tmp_path):
    p = configure(comfyui_base_url="https://pod.example.com")
    sample = tmp_path / "ref.png"
    sample.write_bytes(b"png")

    class _Client:
        async def post(self, *a, **k):
            return _FakeResponse(is_error=True, status_code=401, text="unauthorized")

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(p._publish_input(client=_Client(), local_path=sample, name="ref.png"))

    assert "上传图片到远程 ComfyUI 失败" in str(excinfo.value)
    assert "401" in str(excinfo.value)
