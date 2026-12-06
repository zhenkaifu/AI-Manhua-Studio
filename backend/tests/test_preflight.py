"""T4 验收测试：启动前环境体检（Preflight Doctor）、Profile/体检 API 与 CLI。

覆盖点（每条都有真实 assert，不写零断言用例）：

    验收 1 —— ``GET /profiles`` 与 ``GET /preflight?profile_id=...`` 返回结构化
    三色报告，且**绝不暴露任何 API Key 明文**：
        1. ``/profiles`` 返回可选项清单与当前生效档位；
        2. ``/preflight`` 返回字段口径完整（overall_status / ready / checked_at /
           profile_summary / checks / counts 三色计数自洽）；
        3. 未知 ``profile_id`` → 400，提示里用请求参数名 ``profile_id``（不是 CLI 的
           ``--profile``），且列出可选项；
        4. 报告序列化后**不含**任何密钥明文（含 DeepSeek Key / ComfyUI Token）。

    验收 2 —— 五大维度体检，缺失项精确到权重文件名 / 节点名 / 环境变量 / 修复命令：
        5. 全绿：注入依赖齐全的环境（临时存储 + 假 ComfyUI 替身 + mock ffmpeg/LLM）
           后 ``overall_status == 'ok'`` 且 ``ready is True``；
        6. 缺中文字体 → ``ffmpeg_and_font`` 为 ``warn``（不阻断），说明里写明降级为
           外挂 ``.srt``；
        7. 缺 Wan2.1 权重 → ``comfyui_runtime`` 为 ``error``，缺失项**逐个点名**权重
           文件名（含 VAE / CLIP Vision），修复指令给到目录与环境变量；
        8. 缺节点 → ``error`` 且逐条点名节点名；
        9. 云端 WebSocket 降级：节点与权重齐备但 WS 不可用 → ``warn``，且摘要必须
           自洽（明确写出「但 WebSocket 不可用」），不得仍写「就绪」；
       10. 云端 WS 握手必须携带 Bearer 鉴权头（与 ``ComfyUIProvider._ws_kwargs``
           同源），否则 401/403 假黄灯；
       11. Ollama 在线但一个模型都没有（``{"models": []}``）→ ``warn``，不得误判
           绿灯；缺模型写入 ``missing_items`` 且修复指令含可复制的
           ``ollama pull <model>``；
       12. 存储探针：某个作用域不可写 → ``error`` 且点名该作用域。

    验收 3 —— CLI ``python -m app.cli.preflight --profile ... [--json]``：
       13. 无红灯退出 0、有红灯退出 1、未知档位退出 2；
       14. ``--json`` 输出可解析且与报告同构、``--help`` 可执行。

全部离线执行：真实网络探针一律被替身/注入对象截断，不连云端、不产生费用。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest import mock

import pytest

from app.core import paths, profiles
from app.services import preflight_service
from app.cli import preflight as preflight_cli

PREFIX = "/api/v1"

#: 体检报告必备字段（HTTP / CLI / 前端共用同一份口径）。
REPORT_FIELDS = (
    "profile_id", "profile_label", "overall_status", "ready", "checked_at",
    "profile_summary", "checks", "counts",
)
#: 单条体检项必备字段。
CHECK_FIELDS = (
    "id", "category", "label", "status", "summary", "detail", "fix_hint",
    "missing_items",
)


# --------------------------------------------------------------------- 替身与夹具


class FakeComfy:
    """ComfyUI 探针替身：不联网、不拉起进程，可声明节点/权重/WS 可用性。"""

    def __init__(
        self,
        object_info: dict,
        *,
        base_url: str = "http://127.0.0.1:8188",
        ws_url: str = "ws://127.0.0.1:8188/ws",
        auth_headers: dict | None = None,
        ws_available: bool = True,
    ) -> None:
        self._object_info = object_info
        self.base_url = base_url
        self.ws_url = ws_url
        self.auth_headers = dict(auth_headers or {})
        self.ws_available = ws_available

    async def object_info(self) -> dict:
        return self._object_info


def _loader_entry(field: str, options: list[str]) -> dict:
    """按 ComfyUI ``/object_info`` 的真实结构构造一个加载节点。"""
    return {"input": {"required": {field: [options]}}}


def _object_info_for(profile: dict, *, overrides: dict | None = None,
                     drop_nodes: tuple[str, ...] = ()) -> dict:
    """构造「当前 Profile 依赖全部齐备」的 ``/object_info``（可注入缺口）。"""
    nodes: dict = {}
    video = profile.get("video_model") or {}
    try:
        video_nodes, video_weights = preflight_service._video_requirements(profile)
    except ValueError:
        video_nodes, video_weights = [], []

    required = list(preflight_service._image_required_nodes(profile)) + list(video_nodes)
    for node in required:
        nodes[node] = {"input": {"required": {}}}
    for node in drop_nodes:
        nodes.pop(node, None)

    weights = preflight_service._dedupe_weights(
        preflight_service._image_weight_requirements(profile) + list(video_weights)
    )
    for entry in weights:
        loader, field, name = entry["loader"], entry["field"], entry["name"]
        if loader not in nodes:
            continue
        existing = nodes[loader]["input"]["required"].get(field, [[]])[0]
        options = list(existing)
        if name not in options:
            options.append(name)
        nodes[loader]["input"]["required"][field] = [options]

    for loader, payload in (overrides or {}).items():
        nodes.setdefault(loader, {"input": {"required": {}}})
        nodes[loader]["input"]["required"].update(payload)
    # 视频档案必须被解析出来（否则本替身只是「假装齐全」，测试会失真）
    assert video_nodes and video_weights, "Profile 未解析出视频节点/权重，替身不成立"
    return nodes


@pytest.fixture()
def storage_sandbox(tmp_path: Path):
    """把四个存储作用域全部指向临时目录：绝不读写真实 data/deliverables/output。"""
    with paths.use_data_dir(tmp_path / "data") as media_root, \
            paths.use_deliverables_dir(tmp_path / "deliverables"), \
            paths.use_output_dir(tmp_path / "output"):
        # temp 作用域是 media 根下的子目录，必须已由 ensure_dirs 建好，
        # 否则存储探针会因为「根不存在」误判不可写。
        assert (media_root / "temp").is_dir()
        yield tmp_path


@pytest.fixture()
def offline_probes(monkeypatch):
    """把 FFmpeg 与 LLM 网络探针都换成可控替身（默认可用），保证离线确定性。"""
    monkeypatch.setattr(
        preflight_service.ffmpeg_provider, "ensure_available",
        lambda: {"ffmpeg": "/usr/local/bin/ffmpeg", "ffprobe": "/usr/local/bin/ffprobe",
                 "version": "ffmpeg version 6.1"},
    )
    monkeypatch.setattr(
        preflight_service.ffmpeg_provider, "resolve_subtitle_font",
        lambda: "/System/Library/Fonts/NotoSansCJK-Regular.ttc",
    )
    monkeypatch.setattr(
        preflight_service, "_probe_ollama",
        mock.AsyncMock(return_value={
            "status": preflight_service.STATUS_OK,
            "note": "Ollama 在线，模型 qwen3:4b 可用",
            "missing": [],
            "reason": preflight_service.OLLAMA_REASON_OK,
        }),
    )
    monkeypatch.setattr(
        preflight_service, "_probe_deepseek",
        mock.AsyncMock(return_value=(preflight_service.STATUS_OK, "连通性正常")),
    )


def _run(report_coro) -> dict:
    return asyncio.run(report_coro)


def _green_report(profile_id: str = "local_dev") -> dict:
    """构造一份「依赖齐全」的报告（用于 API/CLI 的稳定断言）。"""
    profile = profiles.resolve_profile(profile_id)
    fake = FakeComfy(_object_info_for(profile))
    return _run(preflight_service.run_preflight(profile_id, comfy_provider=fake))


# ------------------------------------------------------------------ 验收 1：HTTP


def test_profiles_endpoint_lists_catalog(client):
    response = client.get(f"{PREFIX}/profiles")
    assert response.status_code == 200, response.text
    body = response.json()
    assert {item["name"] for item in body["profiles"]} == set(profiles.PROFILE_CATALOG)
    assert body["default_profile"] in profiles.PROFILE_CATALOG
    assert isinstance(body["profile_configuration_valid"], bool)


def test_preflight_endpoint_returns_three_color_report(client, storage_sandbox, offline_probes,
                                                      monkeypatch):
    """HTTP 层必须原样透出 service 的结构化报告，且字段口径与契约一致。"""
    report = _green_report("local_dev")
    monkeypatch.setattr(
        preflight_service, "run_preflight",
        mock.AsyncMock(return_value=report),
    )

    response = client.get(f"{PREFIX}/preflight", params={"profile_id": "local_dev"})
    assert response.status_code == 200, response.text
    body = response.json()
    for field in REPORT_FIELDS:
        assert field in body, f"报告缺少字段 {field}"
    assert body["overall_status"] in preflight_service.STATUSES
    assert body["ready"] is (body["overall_status"] != preflight_service.STATUS_ERROR)
    for item in body["checks"]:
        for field in CHECK_FIELDS:
            assert field in item, f"体检项缺少字段 {field}"
        assert item["status"] in preflight_service.STATUSES
    counts = body["counts"]
    assert counts["ok"] + counts["warn"] + counts["error"] == len(body["checks"])


def test_preflight_endpoint_rejects_unknown_profile_with_api_param_name(client):
    """400 提示必须用**请求参数名** ``profile_id``；命令行写法要显式标为等价写法。"""
    response = client.get(f"{PREFIX}/preflight", params={"profile_id": "no_such_profile"})
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "no_such_profile" in detail
    assert "profile_id" in detail
    for name in profiles.PROFILE_CATALOG:
        assert name in detail, f"400 提示未列出可选项 {name}"
    # 不得把 CLI 参数直接当成 HTTP 参数名教给前端
    assert "改用 --profile 指定" not in detail


def test_http_report_never_leaks_api_keys(client, storage_sandbox, offline_probes,
                                         monkeypatch):
    """报告（含 detail / fix_hint）序列化后不得出现任何密钥明文。"""
    secret = "sk-super-secret-value-1234567890"
    comfy_token = "comfy-cloud-token-abcdef"
    monkeypatch.setattr(
        preflight_service, "_deepseek_key", lambda: secret,
    )
    profile = profiles.resolve_profile("cloud_hq")
    fake = FakeComfy(
        _object_info_for(profile),
        auth_headers={"Authorization": f"Bearer {comfy_token}"},
    )
    report = _run(preflight_service.run_preflight("cloud_hq", comfy_provider=fake))

    monkeypatch.setattr(
        preflight_service, "run_preflight", mock.AsyncMock(return_value=report),
    )
    text = client.get(f"{PREFIX}/preflight", params={"profile_id": "cloud_hq"}).text
    dumped = json.dumps(report, ensure_ascii=False)
    for blob in (text, dumped):
        assert secret not in blob
        assert comfy_token not in blob
    assert "已脱敏" in dumped


# ------------------------------------------------------- 验收 2：五维体检探针


def test_preflight_all_green_when_dependencies_complete(storage_sandbox, offline_probes):
    profile = profiles.resolve_profile("local_dev")
    fake = FakeComfy(_object_info_for(profile))
    report = _run(preflight_service.run_preflight("local_dev", comfy_provider=fake))

    assert report["overall_status"] == preflight_service.STATUS_OK, json.dumps(
        [(c["id"], c["status"], c["summary"]) for c in report["checks"]], ensure_ascii=False
    )
    assert report["ready"] is True
    assert report["counts"]["error"] == 0
    assert {item["id"] for item in report["checks"]} == {
        "profile_config", "storage_writable", "ffmpeg_and_font",
        "llm_config", "comfyui_runtime",
    }


def test_missing_chinese_font_is_warn_with_srt_fallback_note(storage_sandbox, offline_probes,
                                                            monkeypatch):
    monkeypatch.setattr(
        preflight_service.ffmpeg_provider, "resolve_subtitle_font", lambda: None,
    )
    profile = profiles.resolve_profile("local_dev")
    fake = FakeComfy(_object_info_for(profile))
    report = _run(preflight_service.run_preflight("local_dev", comfy_provider=fake))

    item = next(c for c in report["checks"] if c["id"] == "ffmpeg_and_font")
    assert item["status"] == preflight_service.STATUS_WARN
    assert ".srt" in item["detail"] and "烧录" in item["summary"]
    assert item["missing_items"], "缺字体必须留精确缺失项"
    assert item["fix_hint"], "缺字体必须给修复指令（安装字体或指定路径）"
    # 缺字体是合法降级：整体不能因此判红
    assert report["overall_status"] == preflight_service.STATUS_WARN
    assert report["ready"] is True


def test_missing_wan21_weights_reported_by_exact_filename(storage_sandbox, offline_probes):
    """缺 Wan2.1 权重必须逐个点名文件名（UNET / 文本编码器 / VAE / CLIP Vision）。"""
    profile = profiles.resolve_profile("cloud_hq")
    video = profile["video_model"]
    full = _object_info_for(profile)
    # 清空四个加载器的下拉清单 → 等于四份权重全缺
    for loader, field in (
        (video["model_loader"], video["model_input"]),
        ("CLIPLoader", "clip_name"),
        ("VAELoader", "vae_name"),
        ("CLIPVisionLoader", "clip_vision_name"),
    ):
        full[loader]["input"]["required"][field] = [[]]
    report = _run(preflight_service.run_preflight(
        "cloud_hq", comfy_provider=FakeComfy(full),
    ))

    item = next(c for c in report["checks"] if c["id"] == "comfyui_runtime")
    assert item["status"] == preflight_service.STATUS_ERROR
    missing = "\n".join(item["missing_items"])
    for filename in (
        video["model_name"], video["clip_name"],
        video["vae_name"], video["clip_vision_name"],
    ):
        assert filename in missing, f"缺失项未点名权重 {filename}"
    # 修复指令必须给到目录与环境变量
    assert "models/" in item["fix_hint"]
    assert "VIDEO_MODEL_CLIP_NAME" in item["fix_hint"]
    assert report["overall_status"] == preflight_service.STATUS_ERROR
    assert report["ready"] is False


def test_missing_nodes_reported_by_exact_name(storage_sandbox, offline_probes):
    profile = profiles.resolve_profile("cloud_hq")
    fake = FakeComfy(_object_info_for(profile, drop_nodes=("WanImageToVideo", "CLIPVisionLoader")))
    report = _run(preflight_service.run_preflight("cloud_hq", comfy_provider=fake))

    item = next(c for c in report["checks"] if c["id"] == "comfyui_runtime")
    assert item["status"] == preflight_service.STATUS_ERROR
    missing = "\n".join(item["missing_items"])
    assert "WanImageToVideo" in missing
    assert "CLIPVisionLoader" in missing
    assert "节点" in item["summary"]


def test_lora_loader_hint_is_not_rendered_as_env_var(storage_sandbox, offline_probes):
    """``LoraLoader`` 的说明文字**不得**被拼进「可用环境变量指向：…」。"""
    profile = profiles.resolve_profile("local_dev")
    full = _object_info_for(profile)
    full["LoraLoader"]["input"]["required"]["lora_name"] = [[]]
    report = _run(preflight_service.run_preflight(
        "local_dev", comfy_provider=FakeComfy(full),
    ))

    item = next(c for c in report["checks"] if c["id"] == "comfyui_runtime")
    assert item["status"] == preflight_service.STATUS_ERROR
    assert "lcm-lora-sdv1-5.safetensors" in "\n".join(item["missing_items"])
    if "可用环境变量指向" in item["fix_hint"]:
        env_part = item["fix_hint"].split("可用环境变量指向：", 1)[1].split("；", 1)[0]
        assert "LCM LoRA" not in env_part
        assert "ComfyUIProvider" not in env_part
    # 但仍必须告诉作者「这个文件只能手动装」
    assert "models/loras" in item["fix_hint"]


def test_ws_degraded_summary_must_not_claim_ready(storage_sandbox, offline_probes):
    """节点/权重齐备但 WS 不可用 → warn 且摘要自洽，附明确降级代价。"""
    profile = profiles.resolve_profile("cloud_hq")
    fake = FakeComfy(_object_info_for(profile), ws_available=False)
    report = _run(preflight_service.run_preflight("cloud_hq", comfy_provider=fake))

    item = next(c for c in report["checks"] if c["id"] == "comfyui_runtime")
    assert item["status"] == preflight_service.STATUS_WARN
    assert "WebSocket 不可用" in item["summary"], item["summary"]
    assert "齐备" in item["summary"], item["summary"]
    assert "就绪" not in item["summary"].split("但")[0], (
        "WS 降级时摘要前半段不得写「就绪」，否则与 warn 自相矛盾：" + item["summary"]
    )
    assert "实时进度" in item["detail"] or "实时进度" in item["fix_hint"]
    assert item["fix_hint"], "WS 降级必须给修复指令（放行端口或设置 COMFYUI_WS_URL）"
    assert report["overall_status"] == preflight_service.STATUS_WARN
    assert report["ready"] is True


def _run_ws_failure(
    monkeypatch,
    *,
    profile_id: str,
    base_url: str,
    api_key: str,
    exc: BaseException,
) -> dict:
    """走**真实** WS 探针路径（不注入 comfy_provider），只把握手换成抛异常的替身。

    注入 comfy_provider 会让 ``http_injected`` 为真、WS 由替身声明，从而绕开真实
    握手 —— 本用例要验证的正是真实握手路径，故只替换 ``websockets.connect``
    与 ``_fetch_object_info``（HTTP 侧已由别的用例覆盖）。
    """
    from pydantic import SecretStr

    from app.core.config import settings as app_settings

    class _FakeConnect:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            raise exc

    monkeypatch.setattr(preflight_service.websockets, "connect", _FakeConnect)
    monkeypatch.setattr(app_settings, "comfyui_api_key", SecretStr(api_key))
    monkeypatch.setattr(app_settings, "comfyui_base_url", base_url)
    monkeypatch.setattr(app_settings, "comfyui_ws_url", "")

    profile = profiles.resolve_profile(profile_id)
    object_info = _object_info_for(profile)

    async def _fake_fetch(_provider=None):
        return object_info, base_url

    monkeypatch.setattr(preflight_service, "_fetch_object_info", _fake_fetch)
    return _run(preflight_service.run_preflight(profile_id))


def test_ws_failure_with_token_points_to_auth_not_port(storage_sandbox, offline_probes,
                                                      monkeypatch):
    """带 Bearer 头仍握手失败时，修复文案必须指向鉴权/反代，而不是让用户查端口。"""
    report = _run_ws_failure(
        monkeypatch,
        profile_id="cloud_hq",
        base_url="https://gpu.example.com",
        api_key="cloud-token",
        exc=OSError("HTTP 403 during WebSocket handshake"),
    )
    item = next(c for c in report["checks"] if c["id"] == "comfyui_runtime")
    assert item["status"] == preflight_service.STATUS_WARN
    assert "WebSocket 不可用" in item["summary"]
    assert "Bearer" in item["fix_hint"], item["fix_hint"]
    assert "放行 WS 端口" not in item["fix_hint"], (
        "已带鉴权头却仍失败时，不该把责任推给端口：" + item["fix_hint"]
    )
    assert "cloud-token" not in json.dumps(item, ensure_ascii=False)


def test_ws_failure_without_token_points_to_port(storage_sandbox, offline_probes,
                                                 monkeypatch):
    """无鉴权场景下，修复文案仍应给出「端口 / COMFYUI_WS_URL」引导。"""
    report = _run_ws_failure(
        monkeypatch,
        profile_id="local_dev",
        base_url="http://127.0.0.1:8188",
        api_key="",
        exc=ConnectionRefusedError("connection refused"),
    )
    item = next(c for c in report["checks"] if c["id"] == "comfyui_runtime")
    assert item["status"] == preflight_service.STATUS_WARN
    assert "COMFYUI_WS_URL" in item["fix_hint"]


def test_websocket_probe_forwards_bearer_auth_headers(monkeypatch):
    """云端 ``COMFYUI_API_KEY`` 生效时，WS 握手必须带同一份 Bearer 头。"""
    captured: dict = {}

    class _FakeConnect:
        def __init__(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setattr(preflight_service.websockets, "connect", _FakeConnect)

    ok, note = asyncio.run(preflight_service._probe_websocket(
        "wss://gpu.example.com/ws",
        auth_headers={"Authorization": "Bearer cloud-token"},
    ))
    assert ok is True
    assert captured["kwargs"]["additional_headers"] == {
        "Authorization": "Bearer cloud-token"
    }
    assert "鉴权" in note
    assert "cloud-token" not in note, "说明文案绝不回显 Token"


def test_websocket_probe_omits_headers_when_no_key(monkeypatch):
    captured: dict = {}

    class _FakeConnect:
        def __init__(self, *args, **kwargs):
            captured["kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setattr(preflight_service.websockets, "connect", _FakeConnect)
    ok, _ = asyncio.run(preflight_service._probe_websocket("ws://127.0.0.1:8188/ws"))
    assert ok is True
    assert "additional_headers" not in captured["kwargs"]


def test_ws_auth_headers_follow_provider_property():
    """鉴权头必须与真实 Provider 同源（避免两套读法分叉）。"""

    class _Provider:
        @property
        def auth_headers(self) -> dict:
            return {"Authorization": "Bearer k"}

    assert preflight_service._ws_auth_headers(_Provider()) == {
        "Authorization": "Bearer k"
    }
    # 无 auth_headers 属性的注入替身 → 空（不附加任何头）
    assert preflight_service._ws_auth_headers(object()) == {}
    # 空值/异常 token 不得产生空的 Authorization 头
    class _Blank:
        auth_headers = {"Authorization": "   ", "X-Trace": "t"}

    assert preflight_service._ws_auth_headers(_Blank()) == {"X-Trace": "t"}


def test_ws_auth_headers_match_provider_ws_kwargs(monkeypatch):
    """真实 ``ComfyUIProvider`` 配了 Token 时，探针取到的头必须与 ``_ws_kwargs()``
    完全一致——这是「体检与真实链路同源」的硬约束。"""
    from pydantic import SecretStr

    from app.core.config import settings as app_settings
    from app.providers.comfyui_provider import ComfyUIProvider

    token = "cloud-secret-token"
    monkeypatch.setattr(app_settings, "comfyui_api_key", SecretStr(token))

    provider = ComfyUIProvider()
    headers = preflight_service._ws_auth_headers(provider)

    assert headers == provider._ws_kwargs()["additional_headers"]
    assert headers == {"Authorization": f"Bearer {token}"}
    # 探针说明里绝不能回显 Token 明文
    captured: dict = {}

    class _FakeConnect:
        def __init__(self, *args, **kwargs):
            captured["kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setattr(preflight_service.websockets, "connect", _FakeConnect)
    ok, note = asyncio.run(preflight_service._probe_websocket(
        "wss://gpu.example.com/ws", auth_headers=headers,
    ))
    assert ok is True
    assert captured["kwargs"]["additional_headers"] == headers
    assert token not in note


def test_ws_auth_headers_empty_when_no_key(monkeypatch):
    """未配置 Token 时不附加鉴权头（本机行为零变化）。"""
    from pydantic import SecretStr

    from app.core.config import settings as app_settings
    from app.providers.comfyui_provider import ComfyUIProvider

    monkeypatch.setattr(app_settings, "comfyui_api_key", SecretStr(""))
    provider = ComfyUIProvider()
    assert preflight_service._ws_auth_headers(provider) == {}
    assert provider._ws_kwargs() == {}


def test_ollama_online_with_zero_models_is_warn_not_ok(monkeypatch):
    """刚装好 Ollama、一个模型都没有时必须判黄，并给精确 ``ollama pull``。"""

    class _Response:
        status_code = 200

        @staticmethod
        def json():
            return {"models": []}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def get(self, url):
            return _Response()

    monkeypatch.setattr(preflight_service.httpx, "AsyncClient", lambda **_: _Client())
    result = asyncio.run(preflight_service._probe_ollama("qwen3:4b"))

    assert result["status"] == preflight_service.STATUS_WARN, result
    assert "ollama pull qwen3:4b" in result["note"]
    assert result["missing"], "缺模型必须写入 missing_items"
    assert any("qwen3:4b" in item for item in result["missing"])
    assert result["reason"] == preflight_service.OLLAMA_REASON_MODEL_MISSING


def test_ollama_installed_model_is_ok(monkeypatch):
    class _Response:
        status_code = 200

        @staticmethod
        def json():
            return {"models": [{"name": "qwen3:4b"}]}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def get(self, url):
            return _Response()

    monkeypatch.setattr(preflight_service.httpx, "AsyncClient", lambda **_: _Client())
    result = asyncio.run(preflight_service._probe_ollama("qwen3:4b"))
    assert result["status"] == preflight_service.STATUS_OK
    assert result["missing"] == []
    assert result["reason"] == preflight_service.OLLAMA_REASON_OK


def test_llm_runtime_missing_ollama_model_surfaces_pull_command(
    storage_sandbox, monkeypatch,
):
    """Ollama 在线缺模型时，体检项自身必须带上 missing_items 与可复制修复命令。"""
    monkeypatch.setattr(
        preflight_service.ffmpeg_provider, "ensure_available",
        lambda: {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "version": "v"},
    )
    monkeypatch.setattr(
        preflight_service.ffmpeg_provider, "resolve_subtitle_font", lambda: "/font.ttc",
    )
    monkeypatch.setattr(
        preflight_service, "_probe_ollama",
        mock.AsyncMock(return_value={
            "status": preflight_service.STATUS_WARN,
            "note": "Ollama 在线但未安装模型 qwen3:4b：请执行 `ollama pull qwen3:4b`",
            "missing": ["Ollama 模型 qwen3:4b（修复：`ollama pull qwen3:4b`）"],
            "reason": preflight_service.OLLAMA_REASON_MODEL_MISSING,
        }),
    )
    profile = profiles.resolve_profile("local_dev")
    report = _run(preflight_service.run_preflight(
        "local_dev", comfy_provider=FakeComfy(_object_info_for(profile)),
    ))

    item = next(c for c in report["checks"] if c["id"] == "llm_config")
    assert item["status"] == preflight_service.STATUS_WARN
    assert any("qwen3:4b" in m for m in item["missing_items"]), item["missing_items"]
    assert "ollama pull qwen3:4b" in item["fix_hint"]
    assert "ollama serve" not in item["fix_hint"], (
        "缺模型不该让用户去重启服务，修复指令必须针对真实阻塞项"
    )


@pytest.mark.parametrize(
    ("reason", "missing", "expect_in_hint", "forbidden_in_hint"),
    [
        # 未拉模型：修复指令必须是可复制的 pull 命令，不能让人去重启服务
        (
            preflight_service.OLLAMA_REASON_MODEL_MISSING,
            ["Ollama 模型 qwen3:4b（修复：`ollama pull qwen3:4b`）"],
            "ollama pull qwen3:4b",
            "ollama serve",
        ),
        # 清单不可解析：指向 ollama list / 升级，而不是网络
        (
            preflight_service.OLLAMA_REASON_UNREADABLE_TAGS,
            ["可读的 /api/tags 响应（http://localhost:11434/api/tags）"],
            "ollama list",
            "ollama pull",
        ),
        # 未指定模型名：指向配置项，而不是网络
        (
            preflight_service.OLLAMA_REASON_MODEL_UNSPECIFIED,
            ["Profile 的 llm_model（Ollama 模型名）"],
            "Ollama 模型名",
            "ollama pull",
        ),
        # 服务没起来：这才该提示 ollama serve
        (
            preflight_service.OLLAMA_REASON_SERVICE_DOWN,
            ["本地 Ollama 服务（http://localhost:11434/api/tags）"],
            "ollama serve",
            "ollama pull",
        ),
        # HTTP 错误：指向端口/日志，而不是拉模型
        (
            preflight_service.OLLAMA_REASON_HTTP_ERROR,
            ["本地 Ollama 服务（http://localhost:11434/api/tags，HTTP 500）"],
            "11434",
            "ollama pull",
        ),
    ],
)
def test_llm_fix_hint_targets_real_blocker(
    storage_sandbox, monkeypatch, reason, missing, expect_in_hint, forbidden_in_hint,
):
    """修复指令必须只针对真实阻塞项，且按 reason 码分派（不解析文案）。"""
    monkeypatch.setattr(
        preflight_service.ffmpeg_provider, "ensure_available",
        lambda: {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "version": "v"},
    )
    monkeypatch.setattr(
        preflight_service.ffmpeg_provider, "resolve_subtitle_font", lambda: "/f.ttc",
    )
    monkeypatch.setattr(
        preflight_service, "_probe_ollama", mock.AsyncMock(return_value={
            "status": preflight_service.STATUS_WARN,
            "note": "（替身说明，故意与缺失项文案不重叠）",
            "missing": list(missing),
            "reason": reason,
        }),
    )
    profile = profiles.resolve_profile("local_dev")
    report = _run(preflight_service.run_preflight(
        "local_dev", comfy_provider=FakeComfy(_object_info_for(profile)),
    ))
    item = next(c for c in report["checks"] if c["id"] == "llm_config")
    assert item["status"] == preflight_service.STATUS_WARN
    assert expect_in_hint in item["fix_hint"], item["fix_hint"]
    assert forbidden_in_hint not in item["fix_hint"], item["fix_hint"]
    assert item["missing_items"] == list(missing)


def test_llm_fix_hint_ignores_note_wording(monkeypatch, storage_sandbox):
    """说明文案里出现「Ollama 模型」时，reason=未指定模型 仍须走配置分支。"""
    monkeypatch.setattr(
        preflight_service.ffmpeg_provider, "ensure_available",
        lambda: {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "version": "v"},
    )
    monkeypatch.setattr(
        preflight_service.ffmpeg_provider, "resolve_subtitle_font", lambda: "/f.ttc",
    )
    monkeypatch.setattr(
        preflight_service, "_probe_ollama", mock.AsyncMock(return_value={
            "status": preflight_service.STATUS_WARN,
            # 故意在说明里塞入会与「缺模型」分支冲突的子串
            "note": "Ollama 模型未指定 /api/tags 可读",
            "missing": ["Profile 的 llm_model（Ollama 模型名）"],
            "reason": preflight_service.OLLAMA_REASON_MODEL_UNSPECIFIED,
        }),
    )
    profile = profiles.resolve_profile("local_dev")
    report = _run(preflight_service.run_preflight(
        "local_dev", comfy_provider=FakeComfy(_object_info_for(profile)),
    ))
    item = next(c for c in report["checks"] if c["id"] == "llm_config")
    # 走的是「去填模型名」分支，而不是「去拉模型」或「去重启服务」分支
    assert "Ollama 模型名" in item["fix_hint"], item["fix_hint"]
    assert "ollama pull" not in item["fix_hint"], item["fix_hint"]
    assert "ollama serve" not in item["fix_hint"], item["fix_hint"]


def test_storage_probe_is_isolated_per_scope_and_keeps_others_untouched(
        storage_sandbox, offline_probes, monkeypatch):
    """存储探针必须按作用域隔离，且不得误删 `.preflight` 下的他人文件。

    回归背景：早期实现让四个作用域都写同一个 ``.preflight/`` 前缀，并在 finally 里
    ``delete(".preflight")``。``LocalStorage.delete`` 对目录是 ``rmtree``，于是并发体检
    （设置页请求与 CI 同跑）时后完成者的探针会被先完成者整目录抹掉，
    ``read_text`` 抛 ``FileNotFoundError`` → 报表出现「作用域不可写」的**假红灯**，
    把人骗去查权限与磁盘。这里用两条确定性断言锁定修复：
        1. 每个作用域的探针 key 落在含自身作用域名 + 唯一 token 的**独占子目录**里；
        2. 体检结束后 `.preflight` 下的**他人文件**仍在（不许 rmtree 共享父目录）。
    """
    profile = profiles.resolve_profile("local_dev")
    real_get_storage = preflight_service.get_storage
    written: list[tuple[str, str]] = []

    class _Spy:
        def __init__(self, inner, scope: str) -> None:
            self._inner = inner
            self._scope = scope

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def write_text(self, location, text, encoding="utf-8"):
            written.append((self._scope, str(location)))
            return self._inner.write_text(location, text, encoding=encoding)

    def _spy(scope):
        return _Spy(real_get_storage(scope), scope)

    # 在 media 根的 .preflight/ 下预埋一个「别人的」探针文件（模拟并发体检的另一方）
    foreign = paths.data_dir() / ".preflight" / "other_run" / "probe.txt"
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_text("someone else's probe", encoding="utf-8")

    monkeypatch.setattr(preflight_service, "get_storage", _spy)
    report = _run(preflight_service.run_preflight(
        "local_dev", comfy_provider=FakeComfy(_object_info_for(profile)),
    ))

    item = next(c for c in report["checks"] if c["id"] == "storage_writable")
    assert item["status"] == preflight_service.STATUS_OK, item["detail"]

    # 1) 每个作用域各自独占子目录，且路径中带作用域名（不是共享的 .preflight/probe_*.txt）
    assert {scope for scope, _ in written} == {
        paths.SCOPE_MEDIA, paths.SCOPE_DELIVERABLES, paths.SCOPE_OUTPUT, paths.SCOPE_TEMP,
    }, written
    for scope, key in written:
        assert key.startswith(f".preflight/{scope}_"), key
    parents = {key.rsplit("/", 1)[0] for _, key in written}
    assert len(parents) == len(written), f"探针未按作用域隔离：{parents}"

    # 2) 他人的探针文件必须原样存活（旧实现会把整个 .preflight 目录 rmtree 掉）
    assert foreign.exists(), "体检误删了 .preflight 下其他进程的探针文件"

    # 3) 自己不留残渣：四个作用域根下只剩「他人」的 other_run 目录
    for root in (paths.data_dir(), paths.deliverables_dir(), paths.output_dir(),
                 paths.temp_dir()):
        leftover = {
            child.name for child in (root / ".preflight").glob("*")
        } if (root / ".preflight").is_dir() else set()
        assert leftover <= {"other_run"}, (root, leftover)


def test_storage_scope_unwritable_is_error_with_scope_name(storage_sandbox, offline_probes,
                                                         monkeypatch):
    """任一作用域不可写 → 红灯且点名该作用域。"""
    profile = profiles.resolve_profile("local_dev")
    fake = FakeComfy(_object_info_for(profile))

    real_get_storage = preflight_service.get_storage

    def _broken(scope):
        storage = real_get_storage(scope)
        if scope != paths.SCOPE_OUTPUT:
            return storage

        class _ReadOnly:
            root = getattr(storage, "root", "")

            def write_text(self, *args, **kwargs):
                raise PermissionError("read-only file system")

            def read_text(self, *args, **kwargs):  # pragma: no cover - 不会走到
                return ""

            def delete(self, *args, **kwargs):
                return None

        return _ReadOnly()

    monkeypatch.setattr(preflight_service, "get_storage", _broken)
    report = _run(preflight_service.run_preflight("local_dev", comfy_provider=fake))

    item = next(c for c in report["checks"] if c["id"] == "storage_writable")
    assert item["status"] == preflight_service.STATUS_ERROR
    assert any(paths.SCOPE_OUTPUT in m for m in item["missing_items"]), item["missing_items"]
    assert report["overall_status"] == preflight_service.STATUS_ERROR


# ---------------------------------------------------------------- 验收 3：CLI


def _cli_with_report(monkeypatch, report: dict) -> int:
    monkeypatch.setattr(
        preflight_service, "run_preflight", mock.AsyncMock(return_value=report),
    )
    return preflight_cli.main(["--profile", report["profile_id"]])


def test_cli_exit_zero_without_red(storage_sandbox, offline_probes, capsys):
    profile = profiles.resolve_profile("local_dev")
    report = _green_report("local_dev")
    assert report["overall_status"] == preflight_service.STATUS_OK

    code = preflight_cli.main(
        ["--profile", "local_dev"], comfy_provider=FakeComfy(_object_info_for(profile)),
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "Preflight Doctor" in out
    assert "✅" in out


def test_cli_exit_one_on_red(storage_sandbox, offline_probes, capsys):
    profile = profiles.resolve_profile("cloud_hq")
    full = _object_info_for(profile)
    full["CLIPVisionLoader"]["input"]["required"]["clip_vision_name"] = [[]]
    report = _run(preflight_service.run_preflight(
        "cloud_hq", comfy_provider=FakeComfy(full),
    ))
    assert report["overall_status"] == preflight_service.STATUS_ERROR
    code = preflight_cli.main(
        ["--profile", "cloud_hq"], comfy_provider=FakeComfy(full),
    )
    assert code == 1
    out = capsys.readouterr().out
    assert "❌" in out


def test_cli_json_output_is_parseable_and_matches_report(storage_sandbox, offline_probes,
                                                        capsys):
    profile = profiles.resolve_profile("local_dev")
    code = preflight_cli.main(
        ["--profile", "local_dev", "--json"],
        comfy_provider=FakeComfy(_object_info_for(profile)),
    )
    assert code == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    for field in REPORT_FIELDS:
        assert field in payload
    assert payload["overall_status"] == preflight_service.STATUS_OK
    assert payload["ready"] is True


def test_cli_unknown_profile_exits_two(capsys):
    code = preflight_cli.main(["--profile", "nope"])
    assert code == 2
    assert "nope" in capsys.readouterr().err


def test_cli_skip_llm_network_passes_flag(monkeypatch, storage_sandbox, offline_probes):
    captured: dict = {}

    async def _fake(profile_id=None, *, probe_llm_network=True, comfy_provider=None):
        captured["probe_llm_network"] = probe_llm_network
        return {
            "profile_id": profile_id or "local_dev",
            "profile_label": "",
            "overall_status": preflight_service.STATUS_OK,
            "ready": True,
            "checked_at": "now",
            "profile_summary": {},
            "checks": [],
            "counts": {"ok": 0, "warn": 0, "error": 0},
        }

    monkeypatch.setattr(preflight_service, "run_preflight", _fake)
    assert preflight_cli.main(["--profile", "local_dev", "--skip-llm-network"]) == 0
    assert captured["probe_llm_network"] is False


def test_cli_help_smoke():
    parser = preflight_cli.build_parser()
    help_text = parser.format_help()
    assert "--profile" in help_text
    assert "--json" in help_text
    assert "--skip-llm-network" in help_text


# --------------------------------------------------------------------- 报告文本


def test_format_report_text_lists_missing_and_fix(storage_sandbox, offline_probes):
    profile = profiles.resolve_profile("cloud_hq")
    full = _object_info_for(profile)
    full["VAELoader"]["input"]["required"]["vae_name"] = [[]]
    report = _run(preflight_service.run_preflight(
        "cloud_hq", comfy_provider=FakeComfy(full),
    ))
    text = preflight_service.format_report_text(report)
    assert "缺失：" in text
    assert "修复：" in text
    assert profile["video_model"]["vae_name"] in text
    assert "汇总：ok" in text


# ------------------------------------------------- 探针残渣（回归：T4 复审后修正）


def test_storage_probe_removes_its_own_empty_probe_root(storage_sandbox):
    """探针结束后，**空**的共享 ``.preflight`` 父目录也必须被收掉。

    回归背景：早期实现只 ``delete`` 自己那份 ``.preflight/<scope>_<token>/`` 子目录，
    共享父目录被留在 media / deliverables / output / temp 四个**业务目录**里。虽然
    里面是空的、也不影响导出，但体检是只读诊断，在作者目录里留空壳与它自己
    「不留任何残渣」的声明矛盾；四个根长期累积也容易让人误以为有脏数据。

    修复必须**只能**在父目录为空时 rmdir（非递归）：父目录非空说明还有别人（并发
    体检 / 上一次残留），此时删不得 —— 那条路径由上一个用例的两个断言守护。
    """
    profile = profiles.resolve_profile("local_dev")
    report = _run(preflight_service.run_preflight(
        "local_dev", comfy_provider=FakeComfy(_object_info_for(profile)),
    ))
    item = next(c for c in report["checks"] if c["id"] == "storage_writable")
    assert item["status"] == preflight_service.STATUS_OK, item["detail"]

    for root in (paths.data_dir(), paths.deliverables_dir(), paths.output_dir(),
                 paths.temp_dir()):
        probe_root = root / preflight_service.PREFLIGHT_PROBE_ROOT
        assert not probe_root.exists(), f"{probe_root} 未被清理，体检查在业务目录留了空壳"


def test_storage_probe_keeps_non_empty_probe_root(storage_sandbox):
    """父目录非空时必须保留他人文件与目录本身（不得为了「干净」而 rm -rf）。"""
    profile = profiles.resolve_profile("local_dev")
    foreign = paths.data_dir() / preflight_service.PREFLIGHT_PROBE_ROOT / "other_run"
    foreign.mkdir(parents=True)
    (foreign / "probe.txt").write_text("someone else's probe", encoding="utf-8")

    report = _run(preflight_service.run_preflight(
        "local_dev", comfy_provider=FakeComfy(_object_info_for(profile)),
    ))
    item = next(c for c in report["checks"] if c["id"] == "storage_writable")
    assert item["status"] == preflight_service.STATUS_OK, item["detail"]

    parent = paths.data_dir() / preflight_service.PREFLIGHT_PROBE_ROOT
    assert parent.is_dir(), "父目录里还有别人的文件，绝不能删"
    assert (foreign / "probe.txt").read_text(encoding="utf-8") == "someone else's probe"
