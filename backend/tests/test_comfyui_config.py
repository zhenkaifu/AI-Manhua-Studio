"""T2 验收测试：ComfyUI Provider 的远程地址配置化（配置必须真正接线到消费方）。

覆盖点（对应 L2 审查意见「配置存在但未接线」）：
    1. 不配置环境变量时，Provider 仍然指向本地 ``http://127.0.0.1:8188``；
    2. ``COMFYUI_BASE_URL`` 能把 Provider 真正切到云端地址（HTTP + WebSocket 都跟着变）；
    3. 显式 ``COMFYUI_WS_URL`` / https→wss 推导 / 反代路径前缀；
    4. ``COMFYUI_API_KEY`` 进入 HTTP 与 WebSocket 的鉴权头，且不会被 repr 泄露；
    5. 远程地址不会拉起本地 ComfyUI 子进程，而是给出可操作的中文错误；
    6. 远程模式参考图走 ``/upload/image``，本机模式直接落 ``input/`` 并沿用文件名。

T3 追加（视频生成模型解耦与云端模型配置化）：
    7. 视频模型经 ``VIDEO_MODEL_*`` 配置可切换：模型名 / 工作流模板 / 编码器 /
       采样器 / 步数全部进入工作流，业务代码里没有写死的 ``ltxv-2b-...``；
    8. 架构 / 模板 / 编码器 / 采样器不匹配时给出可操作中文错误，绝不静默降级；
    9. 构建工作流**之前**做节点与模型兼容检查（缺节点 / 缺权重分别报错）；
   10. 云端模式下 ``generate_video`` 全程不拉起本地 ComfyUI 子进程；
   11. 帧数量化步长来自档案（非 8 步长也必须满足 ``n * step + 1``）；
   12. 建视频任务时把模型档案与模型版本冻结进快照，worker 按快照生成而非现读配置。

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

    def raise_for_status(self):
        """与 httpx.Response 同名方法：非 2xx 时抛错，供 verify_* 复用。"""
        if self.is_error:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text}")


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



# =====================================================================
# T3：视频生成模型解耦 + 云端模型配置化
# 保证「换模型 = 改配置」而不是「改业务代码」：配置真的进入工作流；架构/模板/
# 编码器/采样器不匹配时给可操作中文错误；节点与权重在**构建工作流之前**校验；
# 云端模式永不拉起本地进程；建任务即冻结模型版本，worker 只认快照。
# =====================================================================

_VIDEO_CONFIG_DEFAULTS = {
    **_CONFIG_DEFAULTS,
    "video_model_id": "ltxv",
    "video_model_name": "",
    "video_clip_name": "",
    "video_clip_type": "",
    "video_workflow_template": "",
    "video_sampler": "",
    "video_steps": 0,
    "video_frame_step": 0,
}


@pytest.fixture()
def video_configure(monkeypatch, tmp_path):
    """替换 workflow_service 与 provider 共用的 settings（含视频模型配置）。"""

    def _configure(**overrides):
        configured = Settings(
            **{**_VIDEO_CONFIG_DEFAULTS, "comfyui_dir": tmp_path / "ComfyUI", **overrides}
        )
        monkeypatch.setattr("app.providers.comfyui_provider.settings", configured, raising=True)
        monkeypatch.setattr("app.services.workflow_service.settings", configured, raising=True)
        return configured

    return _configure


def _workflow(profile, **kwargs):
    """用档案构建工作流，参数默认取「LTX 默认档案可接受」的一组。"""
    args = {
        "source_filename": "ref.png", "prompt": "p", "negative": "n", "seed": 1,
        "width": 512, "height": 288, "frames": 25, "fps": 8, "steps": profile["steps"],
        **kwargs,
    }
    return ComfyUIProvider.build_video_workflow(**args, profile=profile)


def _object_info(*, nodes=None, ckpts=None, clips=None) -> dict:
    """构造最小可用的 ``/object_info``：节点集合 + 两个模型下拉。

    ComfyUI 的结构是「列表的列表」——``required[field][0]`` 才是可选值列表。
    """
    from app.services import workflow_service as wf

    payload = {
        node: {"input": {"required": {}}}
        for node in (nodes or wf.VIDEO_WORKFLOW_TEMPLATES["ltxv_i2v"]["nodes"])
    }
    payload["CheckpointLoaderSimple"] = {
        "input": {"required": {"ckpt_name": [ckpts or ["ltxv-2b-0.9.8-distilled-fp8.safetensors"]]}}
    }
    payload["CLIPLoader"] = {
        "input": {"required": {"clip_name": [clips or ["t5xxl_fp8_e4m3fn_scaled.safetensors"]]}}
    }
    return payload


class _StubClient:
    """只实现 ``GET /object_info`` 的最小 httpx 客户端替身。"""

    def __init__(self, payload: dict):
        self.payload = payload
        self.urls: list[str] = []

    async def get(self, url, **kwargs):
        self.urls.append(url)
        return _FakeResponse(self.payload)


def _no_spawn(monkeypatch) -> list:
    """远程模式守卫：一旦拉起本地进程即断言失败（并记录调用）。"""
    spawned: list = []

    def _fake_popen(*args, **kwargs):  # pragma: no cover - 不应被调用
        spawned.append((args, kwargs))
        raise AssertionError("远程模式下严禁拉起本地 ComfyUI 进程")

    monkeypatch.setattr("app.providers.comfyui_provider.subprocess.Popen", _fake_popen)
    return spawned


def _verify(provider, client, profile) -> dict:
    return asyncio.run(provider.verify_video_profile(client, profile))


# ------------------------------------------------ 7. 多模型配置真的生效

def test_default_profile_matches_hardcoded_ltx_video(video_configure):
    """零配置时必须完全等价于改造前那条硬编码链路（行为不变）。"""
    from app.services import workflow_service as wf

    video_configure()
    profile = wf.resolve_video_profile()
    assert profile["model_id"] == profile["architecture"] == profile["clip_type"] == "ltxv"
    assert profile["model_name"] == "ltxv-2b-0.9.8-distilled-fp8.safetensors"
    assert profile["clip_name"] == "t5xxl_fp8_e4m3fn_scaled.safetensors"
    assert profile["workflow_template"] == "ltxv_i2v"
    assert profile["sampler"] == "euler"
    assert (profile["steps"], profile["frame_step"]) == (8, 8)
    assert profile["model_version"].startswith("ltxv/ltxv:ltxv-2b-0.9.8-distilled")
    assert wf.video_compatibility_issues(profile) == []
    # 默认档案产出的工作流与改造前逐字段一致（无回退风险）
    workflow = _workflow(profile, steps=8)
    assert workflow["1"]["inputs"] == {"ckpt_name": "ltxv-2b-0.9.8-distilled-fp8.safetensors"}
    assert workflow["10"]["inputs"] == {"sampler_name": "euler"}


def test_configured_model_and_sampler_override_flow_into_workflow(video_configure):
    """``VIDEO_MODEL_NAME`` / ``SAMPLER`` / ``STEPS`` 必须真的进入 ComfyUI 工作流。"""
    from app.services import workflow_service as wf

    video_configure(
        video_model_name="ltxv-13b-0.9.8-distilled-fp8.safetensors",
        video_sampler="uni_pc",
        video_steps=6,
    )
    profile = wf.resolve_video_profile()
    assert profile["model_name"] == "ltxv-13b-0.9.8-distilled-fp8.safetensors"
    assert (profile["sampler"], profile["steps"]) == ("uni_pc", 6)

    workflow = _workflow(profile, steps=6)
    assert workflow["1"]["inputs"]["ckpt_name"] == "ltxv-13b-0.9.8-distilled-fp8.safetensors"
    assert workflow["2"]["inputs"]["type"] == "ltxv"
    assert workflow["10"]["inputs"]["sampler_name"] == "uni_pc"
    assert workflow["9"]["inputs"]["steps"] == 6
    # 工作流骨架里不得再出现写死的模型文件名
    assert "ltxv-2b-0.9.8-distilled-fp8.safetensors" not in str(workflow)


def test_encoder_config_reaches_clip_loader(video_configure):
    from app.services import workflow_service as wf

    video_configure(video_clip_name="t5xxl_fp16.safetensors")
    workflow = _workflow(wf.resolve_video_profile())
    assert workflow["2"]["inputs"]["clip_name"] == "t5xxl_fp16.safetensors"


def test_unknown_model_id_is_actionable_and_never_falls_back(video_configure):
    """配置了不存在的档案必须报错并列出可选档案，绝不静默退回默认模型。"""
    from fastapi import HTTPException

    from app.services import workflow_service as wf

    video_configure(video_model_id="wan2.2-ti2v")
    with pytest.raises(HTTPException) as excinfo:
        wf.resolve_video_profile()
    detail = str(excinfo.value.detail)
    assert "未知的视频模型档案" in detail
    assert "ltxv" in detail  # 列出可选档案，作者知道该填什么


def test_alias_environment_variables_switch_model(monkeypatch):
    """``COMFYUI_VIDEO_MODEL_*`` / ``MANHUA_VIDEO_MODEL_*`` 两种写法都生效。"""
    monkeypatch.setenv("COMFYUI_VIDEO_MODEL_NAME", "ltxv-13b-0.9.8-distilled-fp8.safetensors")
    assert Settings().video_model_name == "ltxv-13b-0.9.8-distilled-fp8.safetensors"
    monkeypatch.delenv("COMFYUI_VIDEO_MODEL_NAME")
    monkeypatch.setenv("MANHUA_VIDEO_MODEL_SAMPLER", "uni_pc")
    assert Settings().video_sampler == "uni_pc"


def test_frame_plan_honours_configured_frame_step():
    """帧数量化步长来自档案：非 8 的步长也必须满足 ``frames == n * step + 1``。"""
    from app.services import video_generation_service as vs
    from app.services import workflow_service as wf

    for step in (8, 4, 2):
        plan = vs.frame_plan(3, 8, step)
        assert plan["frames"] % step == 1, (step, plan)
        assert plan["frames"] >= 1 + step
        assert plan["actual_duration"] == pytest.approx(plan["frames"] / 8, abs=1e-3)
        assert wf.plan_video_frames(3, 8, step) == plan

    # step=1 表示「不做量化」，但仍须至少 2 帧
    unit = vs.frame_plan(3, 8, 1)
    assert unit["frames"] == 24 and unit["frames"] >= 2

    # 极短时长不能算出 0 帧；非法步长必须报可操作中文错误
    assert vs.frame_plan(0.1, 8, 8)["frames"] == 9
    with pytest.raises(Exception) as excinfo:
        vs.frame_plan(3, 8, 0)
    assert "帧数量化步长无效" in str(excinfo.value)


# --------------------------- 8. 架构 / 模板 / 编码器 / 采样器兼容性前置检查

def test_template_architecture_mismatch_is_rejected(video_configure):
    """模板与架构不匹配 = 节点类型全错，必须前置拦截并说明该改哪个配置。"""
    from app.services import workflow_service as wf

    video_configure(video_workflow_template="wan_i2v")
    issues = wf.video_compatibility_issues(wf.resolve_video_profile())
    assert any("未知的视频工作流模板" in item and "wan_i2v" in item for item in issues)
    assert any("VIDEO_MODEL_WORKFLOW_TEMPLATE" in item for item in issues)


def test_known_template_but_wrong_architecture_is_rejected(video_configure):
    """模板存在但与档案架构不符时同样必须拒绝（不是「能找到就算通过」）。"""
    from app.services import workflow_service as wf

    video_configure()
    profile = dict(wf.resolve_video_profile(), architecture="wan")  # 模拟手工改错档案
    issues = wf.video_compatibility_issues(profile)
    assert any("不匹配" in item and "wan" in item for item in issues)


def test_clip_type_mismatch_is_rejected(video_configure):
    """CLIPLoader.type 与架构不配套时 ComfyUI 会报难懂的错误，必须前置说明。"""
    from app.services import workflow_service as wf

    video_configure(video_clip_type="wan")
    issues = wf.video_compatibility_issues(wf.resolve_video_profile())
    assert any("文本编码器 type=wan" in item and "VIDEO_MODEL_CLIP_TYPE" in item for item in issues)


def test_unverified_sampler_is_rejected(video_configure):
    """未经验证的采样器（可能产出全噪声）必须显式拒绝并列出可用取值。"""
    from app.services import workflow_service as wf

    video_configure(video_sampler="lcm")
    issues = wf.video_compatibility_issues(wf.resolve_video_profile())
    assert any("采样器 lcm" in item and "euler" in item for item in issues)


def test_loader_model_input_mismatch_is_rejected(video_configure):
    """加载节点与模型清单字段错配必须拒绝：否则预检查的清单与实际装载的不是同一个。"""
    from app.services import workflow_service as wf

    video_configure()
    profile = wf.resolve_video_profile()
    # 默认档案自洽：CheckpointLoaderSimple <-> ckpt_name
    assert wf.video_compatibility_issues(profile) == []

    issues = wf.video_compatibility_issues(dict(profile, model_loader="UNETLoader", model_input="ckpt_name"))
    assert any("unet_name" in item and "ckpt_name" in item for item in issues), issues

    issues = wf.video_compatibility_issues(dict(profile, model_loader="TotallyUnknownLoader"))
    assert any("未知的视频模型加载节点" in item for item in issues), issues


def test_parameter_overflow_is_reported_not_silently_clamped(video_configure):
    """步数 / 分辨率 / 帧率超出模型能力时返回中文说明，绝不自动截断。"""
    from app.services import workflow_service as wf

    video_configure()
    profile = wf.resolve_video_profile()

    assert wf.video_parameter_issues(profile, steps=8, fps=8, width=512, height=288) == []

    too_many_steps = wf.video_parameter_issues(profile, steps=40, fps=8, width=512, height=288)
    assert any("最多支持" in item and "不会" not in item for item in too_many_steps)

    for kwargs, token in (
        ({"steps": 0}, "至少需要"),
        ({"fps": 30}, "帧率范围"),
        ({"width": 1280}, "宽度范围"),
        ({"height": 1280}, "高度范围"),
    ):
        base = {"steps": 8, "fps": 8, "width": 512, "height": 288, **kwargs}
        issues = wf.video_parameter_issues(profile, **base)
        assert any(token in item for item in issues), (kwargs, issues)


def test_profile_snapshot_is_json_safe_and_detached(video_configure):
    """冻结进快照的档案必须可 JSON 序列化，且与运行期档案不共享可变对象。"""
    import json

    from app.services import workflow_service as wf

    video_configure()
    profile = wf.resolve_video_profile()
    snapshot = wf.video_profile_snapshot(profile)

    json.dumps(snapshot)  # 不抛异常即可序列化
    assert snapshot["fps_range"] == [4, 16]
    assert snapshot["model_name"] == profile["model_name"]

    snapshot["supported_samplers"].append("bogus")
    assert "bogus" not in profile["supported_samplers"]


# --------------------------------- 9. 构建工作流之前的节点 / 模型兼容检查

def test_verify_video_profile_reports_missing_nodes(video_configure):
    video_configure()
    from app.services import workflow_service as wf

    client = _StubClient(_object_info(nodes=["CheckpointLoaderSimple", "CLIPLoader"]))
    with pytest.raises(RuntimeError) as excinfo:
        _verify(ComfyUIProvider(), client, wf.resolve_video_profile())
    message = str(excinfo.value)
    assert "缺少" in message and "LTXVImgToVideo" in message
    assert "安装" in message  # 给出可操作下一步


def test_verify_video_profile_reports_missing_checkpoint(video_configure):
    video_configure()
    from app.services import workflow_service as wf

    client = _StubClient(_object_info(ckpts=["some-other-model.safetensors"]))
    with pytest.raises(RuntimeError) as excinfo:
        _verify(ComfyUIProvider(), client, wf.resolve_video_profile())
    assert "缺少视频模型" in str(excinfo.value)
    assert "VIDEO_MODEL_NAME" in str(excinfo.value)


def test_verify_video_profile_reports_missing_clip(video_configure):
    video_configure()
    from app.services import workflow_service as wf

    client = _StubClient(_object_info(clips=["t5xxl_fp16.safetensors"]))
    with pytest.raises(RuntimeError) as excinfo:
        _verify(ComfyUIProvider(), client, wf.resolve_video_profile())
    assert "缺少视频文本编码器" in str(excinfo.value)
    assert "VIDEO_MODEL_CLIP_NAME" in str(excinfo.value)


def test_verify_video_profile_fails_before_any_http_when_config_broken(video_configure):
    """档案自身不兼容时不必浪费远端往返：直接报错，且不发出任何请求。"""
    video_configure(video_clip_type="wan")
    from app.services import workflow_service as wf

    client = _StubClient(_object_info())
    with pytest.raises(RuntimeError) as excinfo:
        _verify(ComfyUIProvider(), client, wf.resolve_video_profile())
    assert "视频模型配置不兼容" in str(excinfo.value)
    assert client.urls == []


def test_verify_video_profile_passes_for_default_setup(video_configure):
    video_configure()
    from app.services import workflow_service as wf

    client = _StubClient(_object_info())
    _verify(ComfyUIProvider(), client, wf.resolve_video_profile())
    assert client.urls == ["http://127.0.0.1:8188/object_info"]


# ------------------------------------ 10. 云端模式严禁拉起本地 ComfyUI 进程

def _remote_sample(tmp_path):
    sample = tmp_path / "ref.png"
    sample.write_bytes(b"png")
    return sample


def _call_video(provider, sample, **kwargs):
    args = {"prompt": "推镜", "negative_prompt": "模糊", "seed": 1, "width": 512,
            "height": 288, "frames": 25, "fps": 8, "steps": 8, **kwargs}
    return asyncio.run(provider.generate_video(source_path=sample, **args))


def test_remote_generate_video_never_spawns_local_process(video_configure, tmp_path, monkeypatch):
    """远程地址 + 连不上：必须报可操作中文错误，且一个子进程都不许拉。"""
    spawned = _no_spawn(monkeypatch)
    video_configure(comfyui_base_url="https://pod.example.com", comfyui_api_key="token-123")

    p = ComfyUIProvider()
    assert p.is_local is False
    with pytest.raises(RuntimeError) as excinfo:
        _call_video(p, _remote_sample(tmp_path))
    message = str(excinfo.value)
    assert "无法连接远程 ComfyUI" in message
    assert "COMFYUI_BASE_URL" in message and "COMFYUI_API_KEY" in message
    assert spawned == []


def test_remote_generate_video_checks_profile_without_spawning(
    video_configure, tmp_path, monkeypatch
):
    """远程可达时也必须走「先校验档案 → 再提交工作流」，且不拉本地进程。"""
    spawned = _no_spawn(monkeypatch)
    video_configure(comfyui_base_url="https://pod.example.com")
    sample = _remote_sample(tmp_path)
    p = ComfyUIProvider()

    async def _reachable(client):
        return True

    monkeypatch.setattr(p, "_reachable", _reachable, raising=True)

    checked: dict = {}

    async def _verify_spy(client, profile):
        checked["template"] = profile["workflow_template"]
        raise RuntimeError("节点自检失败（测试替身）")

    monkeypatch.setattr(p, "verify_video_profile", _verify_spy, raising=True)

    with pytest.raises(RuntimeError) as excinfo:
        _call_video(p, sample)
    assert "节点自检失败" in str(excinfo.value)
    assert checked["template"] == "ltxv_i2v"
    assert spawned == []


def test_remote_rejects_params_beyond_model_capability_before_network(
    video_configure, tmp_path, monkeypatch
):
    """参数超出模型能力时立刻报错（不建连接、不拉进程），绝不静默截断。"""
    spawned = _no_spawn(monkeypatch)
    video_configure(comfyui_base_url="https://pod.example.com")
    sample = _remote_sample(tmp_path)

    with pytest.raises(RuntimeError) as excinfo:
        _call_video(ComfyUIProvider(), sample, steps=40)
    assert "视频参数与模型能力不匹配" in str(excinfo.value)
    assert "最多支持" in str(excinfo.value)
    assert spawned == []


# --------------------- 12. 建任务即冻结模型档案；worker 按快照生成而非现读配置

def _seed_video_shot(db):
    """建项目 + 集 + 镜头 + 定稿图，满足 ``create_job`` 的前置校验。"""
    from app.database.models import Asset, Episode, GenerationJob, Project, Shot, ShotImage

    project = Project(name="视频模型解耦项目")
    db.add(project)
    db.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="第一集")
    db.add(episode)
    db.flush()
    shot = Shot(
        episode_id=episode.id, shot_index=1, duration=3, dialogue="林昭：这条街我走过一千次。",
        action="推门而入", scene="雨夜长街",
    )
    db.add(shot)
    db.flush()
    asset = Asset(project_id=project.id, asset_type="shot_image",
                  file_path="projects/p/shot.png", mime_type="image/png")
    db.add(asset)
    db.flush()
    image_job = GenerationJob(
        project_id=project.id, episode_id=episode.id, shot_id=shot.id,
        target_type="shot", target_id=shot.id, prompt="定稿图片", seed=1,
    )
    db.add(image_job)
    db.flush()
    # variation_index / version 是 NOT NULL，必须显式给出
    db.add(ShotImage(shot_id=shot.id, asset_id=asset.id, generation_job_id=image_job.id,
                     variation_index=1, version=1, is_selected=True))
    db.commit()
    db.refresh(shot)
    return project, episode, shot


_VIDEO_JOB_ARGS = {"motion_prompt": "缓慢推镜", "negative_prompt": "模糊", "seed": 11,
                   "width": 512, "height": 288, "duration": 3, "fps": 8}


def _legacy_video_job(db, episode, shot, image, generation_model):
    """构造「改造前创建、缺 video_model_profile 字段」的历史任务。"""
    import json

    from app.database.models import GenerationJob

    job = GenerationJob(
        project_id=episode.project_id, episode_id=episode.id, shot_id=shot.id,
        target_type="video", target_id=shot.id, status="pending", prompt="推镜",
        negative_prompt="模糊", width=512, height=288, steps=8, seed=1,
        generation_model=generation_model, workflow_name="ltxv_i2v",
        reference_override=json.dumps({
            "source_asset_id": image.asset_id, "frames": 25, "fps": 8, "duration": 3.0,
        }),
    )
    db.add(job)
    db.commit()
    return job


def test_create_video_job_freezes_model_snapshot(video_configure, db_session, monkeypatch):
    """任务快照必须冻结模型档案与模型版本，且响应回显同一口径。"""
    import json

    import _support

    from app.database.models import GenerationJob
    from app.services import video_generation_service as vs

    video_configure(video_model_name="ltxv-13b-0.9.8-distilled-fp8.safetensors", video_steps=6)
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", _support.stub_generation_worker(), raising=True
    )
    db = db_session
    _, _, shot = _seed_video_shot(db)
    created = vs.create_job(db, shot.id, steps=6, **_VIDEO_JOB_ARGS)

    job = db.get(GenerationJob, created["id"])
    config = json.loads(job.reference_override)
    frozen = config["video_model_profile"]
    assert config["video_model_id"] == "ltxv"
    assert frozen["model_name"] == "ltxv-13b-0.9.8-distilled-fp8.safetensors"
    assert frozen["steps"] == 6
    assert frozen["workflow_template"] == "ltxv_i2v"
    assert config["video_model_version"].startswith("ltxv/ltxv:ltxv-13b")
    assert job.workflow_name == "ltxv_i2v"
    assert job.generation_model == "ltxv:ltxv-13b-0.9.8-distilled-fp8.safetensors"

    # 响应与快照同口径（前端可直接展示「用的哪个模型」）
    assert created["video_model_id"] == "ltxv"
    assert created["video_model_version"] == config["video_model_version"]
    assert created["video_workflow_template"] == "ltxv_i2v"
    assert created["video_model_label"] == frozen["label"]


def test_create_video_job_rejects_params_beyond_model_capability(
    video_configure, db_session, monkeypatch
):
    """超出模型能力的步数必须建任务时就报中文错误，绝不静默截断。"""
    import _support
    from fastapi import HTTPException

    from app.database.models import GenerationJob
    from app.services import video_generation_service as vs

    video_configure()
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", _support.stub_generation_worker(), raising=True
    )
    db = db_session
    _, episode, shot = _seed_video_shot(db)

    with pytest.raises(HTTPException) as excinfo:
        vs.create_job(db, shot.id, steps=40, **_VIDEO_JOB_ARGS)
    assert excinfo.value.status_code == 400
    assert "视频参数与模型能力不匹配" in str(excinfo.value.detail)
    assert "最多支持" in str(excinfo.value.detail)
    # 没有任何任务被创建：不会「先建任务再失败」
    assert db.query(GenerationJob).filter(
        GenerationJob.target_type == "video",
        GenerationJob.episode_id == episode.id,
    ).count() == 0


def test_create_video_job_rejects_broken_model_config(video_configure, db_session, monkeypatch):
    """配置写错（编码器 type 不匹配）时建任务即报错，不会排队到 worker 才炸。"""
    import _support
    from fastapi import HTTPException

    from app.services import video_generation_service as vs

    video_configure(video_clip_type="wan")
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", _support.stub_generation_worker(), raising=True
    )
    db = db_session
    _, _, shot = _seed_video_shot(db)

    with pytest.raises(HTTPException) as excinfo:
        vs.create_job(db, shot.id, steps=8, **_VIDEO_JOB_ARGS)
    assert "视频模型配置不兼容" in str(excinfo.value.detail)
    assert "VIDEO_MODEL_CLIP_TYPE" in str(excinfo.value.detail)


class _RecordingVideoProvider:
    """记录 provider 收到的参数，用于验证「worker 按快照生成」。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def generate_video(self, **kwargs):
        self.calls.append(kwargs)
        return b"fake-mp4-bytes"


def test_worker_uses_frozen_model_profile_not_current_config(
    video_configure, db_session, monkeypatch
):
    """排队期间改配置/换模型不得影响已提交任务：worker 必须用快照里的档案。"""
    import _support

    from app.database.models import GenerationJob
    from app.services import video_generation_service as vs

    video_configure(video_model_name="ltxv-13b-0.9.8-distilled-fp8.safetensors", video_steps=6)
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", _support.stub_generation_worker(), raising=True
    )
    db = db_session
    _, _, shot = _seed_video_shot(db)
    created = vs.create_job(db, shot.id, steps=6, **_VIDEO_JOB_ARGS)

    # 排队期间：换回 2B 模型并改采样器
    video_configure(video_model_name="", video_sampler="uni_pc")

    provider = _RecordingVideoProvider()
    asyncio.run(vs.run_job(created["id"], provider))

    assert len(provider.calls) == 1
    profile = provider.calls[0]["profile"]
    assert profile["model_name"] == "ltxv-13b-0.9.8-distilled-fp8.safetensors"
    assert (profile["sampler"], profile["steps"]) == ("euler", 6)

    db.expire_all()
    job = db.get(GenerationJob, created["id"])
    assert job.status == "completed"
    assert "ltxv-13b" in job.progress_message or "LTX-Video" in job.progress_message


def test_legacy_snapshot_without_profile_never_switches_model(
    video_configure, db_session, monkeypatch
):
    """改造前建的任务没有冻结档案：模型名不一致时必须报错，绝不换个模型继续跑。"""
    import _support

    from app.database.models import ShotImage
    from app.services import video_generation_service as vs

    video_configure(video_model_name="ltxv-13b-0.9.8-distilled-fp8.safetensors")
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", _support.stub_generation_worker(), raising=True
    )
    db = db_session
    _, episode, shot = _seed_video_shot(db)
    image = db.query(ShotImage).filter(ShotImage.shot_id == shot.id).one()
    job = _legacy_video_job(db, episode, shot, image, "ltxv:ltxv-2b-0.9.8-distilled-fp8.safetensors")

    provider = _RecordingVideoProvider()
    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(vs.run_job(job.id, provider))
    message = str(excinfo.value)
    assert "没有记录模型版本" in message
    assert "重新生成" in message
    assert provider.calls == []  # 一次生成都不许发出去


def test_legacy_snapshot_with_matching_model_still_runs(video_configure, db_session, monkeypatch):
    """老任务若冻结的模型与当前配置一致，则允许续跑（无需强制重建任务）。"""
    import _support

    from app.database.models import ShotImage
    from app.services import video_generation_service as vs

    video_configure()
    monkeypatch.setattr(
        "app.workers.generation_worker.enqueue", _support.stub_generation_worker(), raising=True
    )
    db = db_session
    _, episode, shot = _seed_video_shot(db)
    image = db.query(ShotImage).filter(ShotImage.shot_id == shot.id).one()
    job = _legacy_video_job(db, episode, shot, image, "ltxv:ltxv-2b-0.9.8-distilled-fp8.safetensors")

    provider = _RecordingVideoProvider()
    asyncio.run(vs.run_job(job.id, provider))
    assert len(provider.calls) == 1
    assert provider.calls[0]["profile"]["model_name"] == "ltxv-2b-0.9.8-distilled-fp8.safetensors"


# ------------------------- 13. 第二个模型档案：验证「换模型 = 只改配置」

#: 第二档案用**不同**的加载节点与清单字段，证明这对组合也是配置驱动的。
_WAN_NODES = dict(
    label="Wan2.2 TI2V 5B", architecture="wan",
    model_name="wan2.2_ti2v_5B_fp16.safetensors",
    model_loader="UNETLoader", model_input="unet_name",
    clip_name="umt5_xxl_fp8_e4m3fn_scaled.safetensors", clip_type="wan",
    workflow_template="wan_ti2v", sampler="uni_pc", steps=20, frame_step=4,
    min_steps=4, max_steps=40, fps_range=(4, 24), size_range=(256, 1024),
    supported_samplers=("uni_pc", "euler"),
)


def _register_second_model(monkeypatch, **catalog_overrides):
    """注册第二档案，并登记它的工作流模板 + 架构映射（作者接入新模型的全部动作）。"""
    from app.services import workflow_service as wf

    monkeypatch.setitem(wf.VIDEO_MODEL_CATALOG, "wan22", {**_WAN_NODES, **catalog_overrides})
    monkeypatch.setitem(wf.VIDEO_WORKFLOW_TEMPLATES, "wan_ti2v", {
        "label": "Wan2.2 TI2V（image -> video）", "architecture": "wan",
        "nodes": tuple(wf.VIDEO_WORKFLOW_TEMPLATES["ltxv_i2v"]["nodes"]),
        "output_node": "13",
    })
    monkeypatch.setitem(wf._ARCHITECTURE_TEMPLATES, "wan", ("wan_ti2v",))
    monkeypatch.setitem(wf._ARCHITECTURE_CLIP_TYPES, "wan", ("wan",))
    return wf


def test_second_model_profile_drives_every_workflow_field(video_configure, monkeypatch):
    """第二档案被选中后，模型名/加载节点/编码器/采样器/步数**全部**跟着换，无残留旧模型。"""
    from app.providers.comfyui_provider import ComfyUIProvider as Provider

    # 复用 ltxv 的工作流模板：证明「同一套节点骨架 + 不同模型档案」也能正确驱动
    # （真正的跨架构模板属于下一期工作，不在此假装支持）。
    wf = _register_second_model(monkeypatch, workflow_template="ltxv_i2v")
    monkeypatch.setitem(wf._ARCHITECTURE_TEMPLATES, "wan", ("ltxv_i2v",))
    video_configure(video_model_id="wan22", video_steps=20)

    profile = wf.resolve_video_profile()
    assert (profile["model_id"], profile["model_loader"], profile["model_input"]) == (
        "wan22", "UNETLoader", "unet_name")
    assert profile["frame_step"] == 4
    assert wf.video_compatibility_issues(profile) == []

    workflow = Provider.build_video_workflow(
        "ref.png", "prompt", "negative", 3, 512, 288, 25, 8, 20, profile=profile
    )
    # 加载节点与清单字段一起切换（不是只换了文件名）
    assert workflow["1"] == {
        "class_type": "UNETLoader",
        "inputs": {"unet_name": "wan2.2_ti2v_5B_fp16.safetensors"},
    }
    assert workflow["2"]["inputs"]["clip_name"] == "umt5_xxl_fp8_e4m3fn_scaled.safetensors"
    assert workflow["10"]["inputs"]["sampler_name"] == "uni_pc"
    assert workflow["9"]["inputs"]["steps"] == 20
    # 旧模型不得以任何形式泄漏进新档案的工作流
    assert "ltxv-2b-0.9.8-distilled-fp8.safetensors" not in str(workflow)
    assert "t5xxl_fp8_e4m3fn_scaled.safetensors" not in str(workflow)

    # 可选清单（单一数据源）必须同时反映两个档案
    ids = [item["id"] for item in wf.video_model_options()]
    assert "wan22" in ids and "ltxv" in ids


def test_second_model_switches_frame_step_and_capability_limits(
    video_configure, monkeypatch
):
    """换档案后帧量子化步长与能力上限也跟着换：解耦是整体生效，不只是换个名字。"""
    from app.services import video_generation_service as vs

    wf = _register_second_model(monkeypatch)
    video_configure(video_model_id="wan22")
    profile = wf.resolve_video_profile()
    assert profile["frame_step"] == 4
    # 取 1.5s@8fps：步长 4 -> 13 帧，步长 8 -> 9 帧（3s 时两者恰好都是 25 帧，无法区分）
    wan_frames = vs.frame_plan(1.5, 8, profile["frame_step"])["frames"]
    ltx_frames = vs.frame_plan(1.5, 8, 8)["frames"]
    assert (wan_frames - 1) % 4 == 0
    assert wan_frames != ltx_frames

    # 能力上限来自新档案：20 步合法，41 步超限并报错（不截断）
    assert wf.video_parameter_issues(profile, steps=20, fps=8, width=512, height=288) == []
    over = wf.video_parameter_issues(profile, steps=41, fps=8, width=512, height=288)
    assert any("最多支持 40 步" in item for item in over), over
    # 新档案 size_range 更宽（1024 合法），默认 ltxv 档案会拒绝
    assert wf.video_parameter_issues(profile, steps=20, fps=8, width=1024, height=288) == []
    ltxv = wf.resolve_video_profile({"model_id": "ltxv"})
    assert any(
        "宽度范围" in item
        for item in wf.video_parameter_issues(ltxv, steps=8, fps=8, width=1024, height=288)
    )


def test_second_model_mismatches_are_still_caught(video_configure, monkeypatch):
    """第二档案同样受兼容性检查约束：架构/模板/清单字段/编码器错配都要被拦。"""
    from app.services import workflow_service as wf

    # 只登记档案、不登记模板 -> 必须报「未知模板」，不能放行
    monkeypatch.setitem(wf.VIDEO_MODEL_CATALOG, "wan22", dict(_WAN_NODES))
    video_configure(video_model_id="wan22")
    issues = wf.video_compatibility_issues(wf.resolve_video_profile())
    assert any("未知的视频工作流模板" in item for item in issues), issues

    wf = _register_second_model(monkeypatch)
    ok = wf.resolve_video_profile()
    assert wf.video_compatibility_issues(ok) == []

    bad_input = dict(ok, model_input="ckpt_name")
    issues = wf.video_compatibility_issues(bad_input)
    assert any("unet_name" in item and "ckpt_name" in item for item in issues), issues

    issues = wf.video_compatibility_issues(dict(ok, clip_type="ltxv"))
    assert any("CLIPLoader.type" in item for item in issues), issues

    issues = wf.video_compatibility_issues(dict(ok, architecture="ltxv"))
    assert any("不匹配" in item and "wan_ti2v" in item for item in issues), issues


def test_unsupported_template_fails_loudly_instead_of_degrading(
    video_configure, monkeypatch
):
    """尚未实现构建器的模板必须**明确报错**，绝不偷偷退回 ltxv 把片子生出来。"""
    from app.providers.comfyui_provider import ComfyUIProvider as Provider

    wf = _register_second_model(monkeypatch)
    video_configure(video_model_id="wan22")
    profile = wf.resolve_video_profile()
    # 档案自身自洽：预检会放行到「构建工作流」这一步，证明拦截发生在构建器
    assert wf.video_compatibility_issues(profile) == []

    with pytest.raises(RuntimeError) as excinfo:
        Provider.build_video_workflow(
            "ref.png", "p", "n", 1, 512, 288, 25, 8, 20, profile=profile
        )
    message = str(excinfo.value)
    assert "wan_ti2v" in message
    assert "VIDEO_WORKFLOW_TEMPLATES" in message  # 告诉作者该去实现哪里


def test_second_model_remote_verify_uses_that_models_manifest_and_spawns_nothing(
    video_configure, monkeypatch
):
    """云端 + 第二档案：预检按该档案的清单字段取值，且全程不拉起本地进程。"""
    spawned = _no_spawn(monkeypatch)
    wf = _register_second_model(monkeypatch)
    video_configure(
        video_model_id="wan22",
        comfyui_base_url="https://pod.example.com:8188",
        comfyui_api_key="token-abc",
    )
    profile = wf.resolve_video_profile()
    assert wf.video_compatibility_issues(profile) == []

    payload = _object_info()
    payload["UNETLoader"] = {
        "input": {"required": {"unet_name": [["wan2.2_ti2v_5B_fp16.safetensors"]]}}
    }
    payload["CLIPLoader"] = {
        "input": {"required": {"clip_name": [["umt5_xxl_fp8_e4m3fn_scaled.safetensors"]]}}
    }
    p = ComfyUIProvider()
    assert p.is_local is False
    _verify(p, _StubClient(payload), profile)  # 清单取自 unet_name 下拉

    # 字段错配 -> 预检在发请求前就拒绝（不是查错下拉框后放行）
    client = _StubClient(payload)
    with pytest.raises(RuntimeError) as excinfo:
        _verify(p, client, dict(profile, model_input="ckpt_name"))
    assert "视频模型配置不兼容" in str(excinfo.value)
    assert client.urls == []

    # 权重缺失 -> 报出安装指引
    missing = _object_info()
    missing["UNETLoader"] = {"input": {"required": {"unet_name": [["other.safetensors"]]}}}
    missing["CLIPLoader"] = payload["CLIPLoader"]
    with pytest.raises(RuntimeError) as excinfo:
        _verify(p, _StubClient(missing), profile)
    assert "缺少视频模型" in str(excinfo.value)
    assert "VIDEO_MODEL_NAME" in str(excinfo.value)

    assert spawned == []


# ------------------------- 14. 档案结构校验：漏字段 / 类型错必须中文可操作

def test_incomplete_catalog_entry_reports_chinese_error_not_keyerror(
    video_configure, monkeypatch
):
    """接入新模型时漏登记字段，必须得到中文 400，而不是英文 KeyError 500。

    这条路径正是作者接入新模型最容易踩的坑：只写了 label 就切
    ``VIDEO_MODEL_ID``，或从云端文档抄字段名少抄一行。
    """
    from fastapi import HTTPException

    from app.services import workflow_service as wf

    video_configure()
    monkeypatch.setitem(wf.VIDEO_MODEL_CATALOG, "half_registered", {"label": "半成品档案"})

    with pytest.raises(HTTPException) as excinfo:
        wf.resolve_video_profile({"model_id": "half_registered"})
    assert excinfo.value.status_code == 400
    detail = str(excinfo.value.detail)
    assert "定义不完整" in detail
    # 缺哪些字段要逐一点名，作者才知道补什么
    for field in ("architecture", "model_name", "workflow_template", "supported_samplers"):
        assert field in detail, (field, detail)
    assert "VIDEO_MODEL_CATALOG" in detail
    # 绝不允许静默退回默认档案把片子生成出来
    assert "ltxv-2b-0.9.8-distilled-fp8.safetensors" not in detail


def test_unknown_model_id_lists_options_even_when_catalog_has_broken_entry(
    video_configure, monkeypatch
):
    """「未知档案」的报错本身不能被同目录里的坏档案带崩（否则作者看不到可选清单）。"""
    from fastapi import HTTPException

    from app.services import workflow_service as wf

    video_configure()
    monkeypatch.setitem(wf.VIDEO_MODEL_CATALOG, "broken", {"label": "Broken"})

    with pytest.raises(HTTPException) as excinfo:
        wf.resolve_video_profile({"model_id": "does-not-exist"})
    detail = str(excinfo.value.detail)
    assert excinfo.value.status_code == 400
    assert "未知的视频模型档案：does-not-exist" in detail
    assert "ltxv" in detail and "broken" in detail
    # 坏档案在清单里也要有可读名字，不能渲染出自家的 KeyError
    assert "Broken" in detail


@pytest.mark.parametrize(
    "mutate, token",
    [
        (lambda p: {k: v for k, v in p.items() if k != "supported_samplers"}, "supported_samplers"),
        (lambda p: {k: v for k, v in p.items() if k != "max_steps"}, "max_steps"),
        (lambda p: dict(p, fps_range=(4,)), "fps_range"),
        (lambda p: dict(p, supported_samplers=()), "supported_samplers"),
        (lambda p: dict(p, steps=True), "steps"),
        (lambda p: dict(p, min_steps="8"), "min_steps"),
    ],
)
def test_profile_structure_issues_are_chinese_and_never_raise(
    video_configure, mutate, token
):
    """残缺 / 错型档案交给校验函数时返回中文说明，绝不抛 KeyError。"""
    from app.services import workflow_service as wf

    video_configure()
    profile = mutate(wf.resolve_video_profile())

    for issues in (
        wf.video_profile_field_issues(profile),
        wf.video_compatibility_issues(profile),
        wf.video_parameter_issues(profile, steps=8, fps=8, width=512, height=288),
    ):
        assert issues, profile
        assert any(token in item for item in issues), (token, issues)


def test_worker_reports_incomplete_snapshot_as_actionable_error(video_configure):
    """worker 拿到残缺快照时给出可操作中文错误，而不是把 KeyError 记进任务面板。"""
    import json

    from app.services import video_generation_service as vs
    from app.services import workflow_service as wf

    video_configure()
    snapshot = json.loads(json.dumps(wf.video_profile_snapshot(wf.resolve_video_profile())))
    snapshot.pop("supported_samplers")

    with pytest.raises(RuntimeError) as excinfo:
        vs._frozen_video_profile({"video_model_profile": snapshot}, None)
    message = str(excinfo.value)
    assert "快照不完整" in message
    assert "supported_samplers" in message
    assert "重新生成" in message


def test_complete_snapshot_still_restores_without_false_positive(video_configure):
    """结构校验不得误伤正常快照：完整快照必须原样通过（防过度校验回归）。"""
    import json

    from app.services import video_generation_service as vs
    from app.services import workflow_service as wf

    video_configure()
    profile = wf.resolve_video_profile()
    snapshot = json.loads(json.dumps(wf.video_profile_snapshot(profile)))

    assert wf.video_profile_field_issues(snapshot) == []
    restored = vs._frozen_video_profile({"video_model_profile": snapshot}, None)
    assert restored["model_name"] == profile["model_name"]
    assert isinstance(restored["supported_samplers"], tuple)


# ---------------------------------- 15. 出片环节缺输出：中文可操作错误，不抛 KeyError

class _PipelineClient:
    """模拟一次完整的视频提交/等待链路：/object_info、/upload、/prompt、/history、/view。"""

    def __init__(self, history_entry: dict):
        self.history_entry = history_entry
        self.urls: list[str] = []

    async def get(self, url, **kwargs):
        self.urls.append(url)
        if url.endswith("/object_info"):
            return _FakeResponse(_object_info())
        if "/history/" in url:
            return _FakeResponse({"prompt-1": self.history_entry})
        return _FakeResponse(_FakeVideoBytes())

    async def post(self, url, **kwargs):
        self.urls.append(url)
        if url.endswith("/prompt"):
            return _FakeResponse({"prompt_id": "prompt-1"})
        return _FakeResponse({})


class _FakeVideoBytes(_FakeResponse):
    """``/view`` 返回体：只要求有 ``.content`` 与 ``raise_for_status``。"""

    content = b"mp4-bytes"


def _drive_video_against(monkeypatch, client, provider, sample):
    """把 provider 的客户端/连通性/进度轮询替换掉，只保留被测的产出解析逻辑。"""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _client():
        yield client

    async def _reachable(_client):
        return True

    async def _verify(_client, _profile):
        return {}

    async def _publish(_client, _local_path, name):
        return name

    monkeypatch.setattr(provider, "_client", _client, raising=True)
    monkeypatch.setattr(provider, "_reachable", _reachable, raising=True)
    monkeypatch.setattr(provider, "verify_video_profile", _verify, raising=True)
    monkeypatch.setattr(provider, "_publish_input", _publish, raising=True)
    monkeypatch.setattr(
        "app.providers.comfyui_provider.asyncio.sleep", _instant_sleep, raising=True
    )
    return _call_video(provider, sample)


async def _instant_sleep(_seconds):
    """跳过轮询等待（不改变被测逻辑，只压缩测试时长）。"""
    return None


def test_missing_output_node_reports_chinese_error(
    video_configure, tmp_path, monkeypatch
):
    """出片节点没出现在 outputs 里时，必须报可操作中文错误而不是 KeyError('13')。"""
    video_configure(comfyui_base_url="https://pod.example.com")
    provider = ComfyUIProvider()
    client = _PipelineClient({"status": {"status_str": "success"}, "outputs": {}})

    with pytest.raises(RuntimeError) as excinfo:
        _drive_video_against(monkeypatch, client, provider, _remote_sample(tmp_path))

    message = str(excinfo.value)
    assert "没有拿到视频输出" in message
    assert "13" in message
    assert "VideoHelperSuite" in message
    # 绝不是把英文 KeyError 抛给作者
    assert "KeyError" not in message
    assert "'gifs'" not in message


def test_output_node_without_video_file_reports_chinese_error(
    video_configure, tmp_path, monkeypatch
):
    """节点执行了但只出图片（无 gifs/videos）时，同样要给中文指引而非 KeyError。"""
    video_configure(comfyui_base_url="https://pod.example.com")
    provider = ComfyUIProvider()
    client = _PipelineClient(
        {
            "status": {"status_str": "success"},
            "outputs": {"13": {"images": [{"filename": "a.png"}]}},
        }
    )

    with pytest.raises(RuntimeError) as excinfo:
        _drive_video_against(monkeypatch, client, provider, _remote_sample(tmp_path))

    message = str(excinfo.value)
    assert "没有产出视频文件" in message
    assert "images" in message  # 明确指出节点实际产出了什么
    assert "video/h264-mp4" in message
    assert "KeyError" not in message
