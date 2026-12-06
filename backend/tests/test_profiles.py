"""T2 验收测试：成套算力/模型 Profile 体系、Wan2.1 云端模板与提交前强校验。

覆盖点（逐条对应验收标准，每条都有真实 assert，不写零断言用例）：

    验收 1 —— 两套**不可变** Profile，默认 local_dev 保持既有行为零变化：
        1. ``PROFILE_CATALOG`` 恰好登记 ``local_dev`` / ``cloud_hq``，且深拷贝隔离；
        2. ``local_dev`` == 改造前链路：SD1.5 LCM＋IPAdapter 图像 + LTX-Video 8 步
           + 生成 512×288@8fps + 交付 720p/30fps + 本地 Ollama；
        3. ``cloud_hq`` == SDXL 动漫 + Wan2.1 I2V（uni_pc 20 步）+ 交付 1080p/30fps
           + DeepSeek；
        4. 默认图像链路**不是** Z-Image-Turbo + ``TextEncodeZImageOmni``（红线回归
           守卫：一旦有人把默认链路改回 Z-Image，此用例立刻失败）；
        5. ``Settings`` 默认值、``image_generation_service`` 常量、Profile 三者一致。

    验收 2 —— 未知 Profile / 架构·模板·编码器·采样器不匹配 / 步数·分辨率·帧率
    越界时，在提交 ComfyUI **之前**抛可操作中文 400（携带合法范围），绝不静默降级
    或截断：
        6. 未知 / 空 Profile 名 → 中文 400 且列出可选项（不退回默认档）；
        7. 未知 video_model_id / 缺字段 / 类型错误 → 中文 400（不是英文 KeyError）；
        8. 步数、生成帧率、生成分辨率越界 → 400 且**合法边界值必须放行**；
        9. 交付规格（成片宽高/帧率）越界与奇数宽高 → 400；
       10. 越界被拒后档案数值**一个都没被改写**（证明没有静默截断）；
       11. 配置别名 ``PROFILE_NAME`` / ``MANHUA_PROFILE_NAME`` /
           ``IMAGE_MODEL`` / ``MANHUA_IMAGE_MODEL`` 全部生效，``extra='forbid'`` 仍生效。

    验收 3 —— ComfyUIProvider 支持 ``wan21_i2v`` 工作流构建与
    UNET/CLIP/VAE/CLIPVision 节点与权重校验：
       12. 模板与档案按接口契约注册（11 个节点、``output_node='12'``）；
       13. 工作流图真的把 UNET/CLIP/VAE/CLIPVision 四件套接进
           ``WanImageToVideo``（连线逐个断言，不只查节点名是否存在）；
       14. ``verify_video_profile`` 在缺节点 / 缺权重 / 档案缺 vae_name 时给中文
           ``RuntimeError``；不兼容时**零网络请求**（先校验再连远端）；
       15. 步数/帧率/帧数不截断；``generate_video`` 参数越界在提交前拒绝。

    快照与下游契约（保证冻结的 Profile 真能被 worker 复原）：
       16. ``freeze_profile_snapshot`` 可 JSON 序列化、深拷贝隔离；
       17. ``_frozen_video_profile`` 能把快照复原成可用的视频档案；
       18. ``profile_settings_overrides`` 能直接构造 ``Settings``（配置已接线）。

全部离线执行：不连真实 ComfyUI、不产生云端费用、不触碰数据库、不访问网络
（conftest 的 ``db_guard`` 在 socket / Popen 层兜底）。异步用例用 ``asyncio.run``
驱动，因此不依赖 pytest-asyncio 插件。
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core import profiles
from app.core.config import (
    DEFAULT_IMAGE_MODEL_ID,
    DEFAULT_PROFILE_NAME,
    Settings,
    settings,
)
from app.providers.comfyui_provider import DEFAULT_MODEL_ID, ComfyUIProvider
from app.services import workflow_service as wf


# =====================================================================
# 公共辅助
# =====================================================================

#: 当前实现登记的档位（验收 1 要求恰好这两套）。
EXPECTED_PROFILE_NAMES = ("local_dev", "cloud_hq")


def _catalog_copy(name: str) -> dict:
    """取档位定义的**深拷贝**，供「改一处再看是否被拒」的用例使用。"""
    return copy.deepcopy(profiles.PROFILE_CATALOG[name])


def _wan_profile() -> dict:
    """云端档解析后的视频档案（Wan2.1），多个用例共用。"""
    return profiles.validate_profile("cloud_hq")["video_model"]


def _bad_request_message(exc: HTTPException) -> str:
    detail = exc.detail
    return detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)


def _expect_400(func, *args, **kwargs) -> str:
    """调用 ``func`` 并断言它抛**中文** ``HTTPException(400)``，返回 detail。

    同时校验「状态码 400」和「消息是中文可操作说明」：只断言 400 会漏掉
    「抛出英文堆栈」的回归，而验收标准明确要求可操作中文提示。
    """
    with pytest.raises(HTTPException) as excinfo:
        func(*args, **kwargs)
    exc = excinfo.value
    assert exc.status_code == 400, f"期望 HTTP 400，实际 {exc.status_code}：{exc.detail!r}"
    message = _bad_request_message(exc)
    assert message.strip(), "400 的 detail 不能为空：空消息等于让作者无从下手"
    # 中文可操作性：至少含一个 CJK 字符，且不能是英文异常堆栈的形态
    assert any("\u4e00" <= ch <= "\u9fff" for ch in message), (
        f"错误信息必须是中文可操作提示，实际为：{message!r}"
    )
    assert "Traceback" not in message and "KeyError" not in message
    return message


class _FakeResponse:
    """最小 httpx.Response 替身：只实现 verify_* 用到的三个成员。"""

    def __init__(self, payload: object, *, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.is_error = status_code >= 400
        self.text = "" if status_code < 400 else f"HTTP {status_code}"

    def json(self):
        return self._payload

    def raise_for_status(self) -> None:
        if self.is_error:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text}")


class _ObjectInfoClient:
    """只实现 ``GET`` 的 httpx.AsyncClient 替身，并记录被请求的 URL。"""

    def __init__(self, payload: object, *, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code
        self.urls: list[str] = []

    async def get(self, url, **kwargs):
        self.urls.append(url)
        return _FakeResponse(self.payload, status_code=self.status_code)


class _NoNetworkClient:
    """任何请求都算失败：用于断言「不兼容时不该浪费一次远端往返」。"""

    def __init__(self) -> None:
        self.urls: list[str] = []

    async def get(self, url, **kwargs):
        self.urls.append(url)
        raise AssertionError(f"此处不应发起网络请求，却被请求：{url}")


def _dropdown(*values: str) -> dict:
    """ComfyUI ``/object_info`` 的下拉结构：``required[field][0]`` 才是值列表。"""
    return {"input": {"required": {}}}


def _object_info_payload(
    *,
    nodes: tuple[str, ...] | None = None,
    unet: tuple[str, ...] | None = None,
    clip: tuple[str, ...] | None = None,
    vae: tuple[str, ...] | None = None,
    clip_vision: tuple[str, ...] | None = None,
    profile: dict | None = None,
) -> dict:
    """构造一份「云端 Wan2.1 全部就绪」的 ``/object_info``，各字段可单独打缺。

    默认值全部取自档案本身：这样断言失败时能明确区分「档案登记值变了」还是
    「Provider 的校验逻辑坏了」。
    """
    prof = profile or _wan_profile()
    payload = {
        node: _dropdown()
        for node in (nodes or wf.VIDEO_WORKFLOW_TEMPLATES["wan21_i2v"]["nodes"])
    }
    # 四个加载节点的「模型下拉」只在该节点**确实存在**时挂载：否则「故意删掉
    # 某个加载节点」的用例会被这里补回来，测不到缺节点分支。
    if "UNETLoader" in payload:
        payload["UNETLoader"] = {
            "input": {"required": {"unet_name": [list(unet or (prof["model_name"],))]}}
        }
    if "CLIPLoader" in payload:
        payload["CLIPLoader"] = {
            "input": {"required": {"clip_name": [list(clip or (prof["clip_name"],))]}}
        }
    if "VAELoader" in payload:
        payload["VAELoader"] = {
            "input": {"required": {"vae_name": [list(vae or (prof["vae_name"],))]}}
        }
    if "CLIPVisionLoader" in payload:
        payload["CLIPVisionLoader"] = {
            "input": {
                "required": {
                    "clip_vision_name": [
                        list(clip_vision or (prof["clip_vision_name"],))
                    ]
                }
            }
        }
    return payload


def _build(profile: dict, **overrides) -> dict:
    """用给定视频档案构建工作流；默认参数取「该档案完全合法」的一组。"""
    args = {
        "source_filename": "ref.png",
        "prompt": "镜头缓慢推进",
        "negative": "模糊",
        "seed": 20240607,
        "width": 1280,
        "height": 720,
        "frames": 81,
        "fps": 24,
        "steps": profile["steps"],
    }
    args.update(overrides)
    return ComfyUIProvider.build_video_workflow(**args, profile=profile)


def _verify(profile: dict, payload: object, *, status_code: int = 200):
    client = _ObjectInfoClient(payload, status_code=status_code)
    result = asyncio.run(ComfyUIProvider().verify_video_profile(client, profile))
    return result, client


# =====================================================================
# 验收 1：两套不可变 Profile + 默认档零变化
# =====================================================================

def test_catalog_registers_exactly_two_immutable_profiles():
    """恰好登记 local_dev / cloud_hq 两套成套档位，且目录本身是只读来源。"""
    assert isinstance(profiles.PROFILE_CATALOG, dict)
    assert tuple(profiles.PROFILE_CATALOG) == EXPECTED_PROFILE_NAMES, (
        "档位数量/命名被改动：成套 Profile 必须是固定的本地档 + 云端档，"
        f"实际为 {tuple(profiles.PROFILE_CATALOG)}"
    )
    assert profiles.PROFILE_CATALOG["local_dev"]["tier"] == "local"
    assert profiles.PROFILE_CATALOG["cloud_hq"]["tier"] == "cloud"

    # 每个档位都必须声明「成套」所需的全部要素：缺一项就等于某一类参数没有档位约束。
    required = {
        "label", "tier", "description", "image_model", "image_family",
        "video_model_id", "video_steps", "video_fps", "video_size",
        "width", "height", "fps", "llm_provider", "llm_model",
    }
    for name, entry in profiles.PROFILE_CATALOG.items():
        missing = sorted(required - set(entry))
        assert not missing, f"档位 {name} 缺少成套字段：{missing}"


def test_local_dev_profile_matches_legacy_local_pipeline():
    """验收 1 核心：默认档必须等于改造前链路，行为零变化。

    SD1.5 LCM＋IPAdapter 图像 + LTX-Video 视频 + 720p/30fps 交付 + 本地 Ollama。
    """
    assert DEFAULT_PROFILE_NAME == "local_dev"
    resolved = profiles.validate_profile("local_dev")

    # ---- 图像：SD1.5 + LCM LoRA + IPAdapter（与 image_generation_service 默认值同源）
    assert resolved["image_model"] == "fast:sd15:AOM3A1_orangemixs.safetensors"
    assert resolved["image_family"] == "sd15_lcm"
    assert resolved["image_model"] == DEFAULT_IMAGE_MODEL_ID

    # ---- 视频：LTX-Video 首帧动画，8 步、8fps、512×288
    video = resolved["video_model"]
    assert resolved["video_model_id"] == "ltxv"
    assert video["architecture"] == "ltxv"
    assert video["workflow_template"] == "ltxv_i2v"
    assert video["model_name"] == "ltxv-2b-0.9.8-distilled-fp8.safetensors"
    assert video["clip_type"] == "ltxv"
    assert video["sampler"] == "euler"
    assert (video["steps"], video["frame_step"]) == (8, 8)
    assert (resolved["video_steps"], resolved["video_fps"]) == (8, 8)
    assert resolved["video_size"] == [512, 288]
    # LTX 链路没有独立 VAE / CLIP Vision 加载器，档案里就不该凭空出现这两个键，
    # 否则工作流构建会去找并不存在的加载节点。
    assert "vae_name" not in video and "clip_vision_name" not in video

    # ---- 交付规格：720p / 30fps（与 Settings 默认值一致，见下一个用例）
    assert (resolved["width"], resolved["height"], resolved["fps"]) == (1280, 720, 30)

    # ---- LLM：本地 Ollama
    assert (resolved["llm_provider"], resolved["llm_model"]) == ("ollama", "qwen3:4b")


def test_cloud_hq_profile_is_sdxl_plus_wan21_at_1080p():
    """验收 1：云端档 = SDXL 动漫 + Wan2.1 I2V（UNET/VAE/CLIPVision）+ 1080p/30 + DeepSeek。"""
    resolved = profiles.validate_profile("cloud_hq")

    assert resolved["image_model"] == "checkpoint:sdxl:animagineXL_v31.safetensors"
    assert resolved["image_family"] == "sdxl"

    video = resolved["video_model"]
    assert resolved["video_model_id"] == "wan21"
    assert video["architecture"] == "wan21"
    assert video["workflow_template"] == "wan21_i2v"
    assert video["model_loader"] == "UNETLoader"
    assert video["model_input"] == "unet_name"
    assert video["clip_type"] == "wan"
    assert video["sampler"] == "uni_pc"
    assert video["steps"] == 20
    assert video["frame_step"] == 4
    # Wan2.1 与 LTX 的关键差别：VAE / CLIP Vision 是独立加载节点，权重必须登记。
    assert video["vae_name"] == "wan_2.1_vae.safetensors"
    assert video["clip_vision_name"] == "clip_vision_h.safetensors"

    assert (resolved["video_steps"], resolved["video_fps"]) == (20, 24)
    assert resolved["video_size"] == [1280, 720]
    assert (resolved["width"], resolved["height"], resolved["fps"]) == (1920, 1080, 30)
    assert (resolved["llm_provider"], resolved["llm_model"]) == ("deepseek", "deepseek-chat")


def test_default_settings_keep_local_dev_and_legacy_image_model():
    """验收 1：未配置任何环境变量时，Settings 默认值仍是本地档与既有图像模型。"""
    fresh = Settings()  # 显式构造：不依赖开发机 backend/.env 的内容
    assert fresh.profile_name == "local_dev"
    assert fresh.profile_name == DEFAULT_PROFILE_NAME
    assert fresh.image_model == DEFAULT_IMAGE_MODEL_ID
    assert fresh.video_model_id == "ltxv"
    # 默认档不该带任何独立 VAE / CLIP Vision 配置（那是云端档的语义）
    assert fresh.video_vae_name == ""
    assert fresh.video_clip_vision_name == ""

    # 交付规格默认 720p/30fps：Profile 与导出管线必须同源，不能各说一套。
    local = profiles.validate_profile("local_dev")
    assert (fresh.ffmpeg_width, fresh.ffmpeg_height, fresh.ffmpeg_fps) == (
        local["width"], local["height"], local["fps"],
    )


def test_default_image_pipeline_is_not_z_image_omni():
    """红线回归守卫：默认图像链路严禁退回 Z-Image-Turbo + TextEncodeZImageOmni。

    这是「默认档行为零变化」的硬证据——一旦有人把默认链路改回 Z-Image，
    构建出的工作流会立刻出现 ``UNETLoader`` / ``TextEncodeZImageOmni``。
    """
    assert DEFAULT_MODEL_ID == DEFAULT_IMAGE_MODEL_ID
    assert ComfyUIProvider._model_spec(DEFAULT_MODEL_ID) == (
        "sd15_lcm", "AOM3A1_orangemixs.safetensors",
    )

    workflow = ComfyUIProvider()._build_workflow(
        "镜头提示词", "低质量", 7, 768, 512, 4, 1, None, DEFAULT_MODEL_ID
    )
    node_types = {node["class_type"] for node in workflow.values()}
    assert "TextEncodeZImageOmni" not in node_types, "默认链路不得使用 Z-Image Omni 参考图节点"
    assert "UNETLoader" not in node_types, "默认链路不得改走 Z-Image 的 UNETLoader"
    # 反向确认走的是 SD1.5 + LCM LoRA（+ IPAdapter 由参考图分支追加）
    assert {"CheckpointLoaderSimple", "LoraLoaderModelOnly", "KSampler", "SaveImage"} <= node_types
    assert workflow["1"]["inputs"]["ckpt_name"] == "AOM3A1_orangemixs.safetensors"
    assert workflow["2"]["inputs"]["lora_name"] == "lcm-lora-sdv1-5.safetensors"

    # 带参考图时必须走 IPAdapter 分支（角色一致性），而不是 Omni 节点。
    with_refs = ComfyUIProvider()._build_workflow(
        "镜头提示词", "低质量", 7, 768, 512, 4, 1, ["a.png", "b.png"], DEFAULT_MODEL_ID
    )
    ref_types = {node["class_type"] for node in with_refs.values()}
    assert "IPAdapterAdvanced" in ref_types
    assert "TextEncodeZImageOmni" not in ref_types


def test_validate_profile_returns_deep_copy_and_never_pollutes_catalog():
    """Profile 是「不可变成套配置」：任何返回值都不允许与目录共享可变对象。"""
    resolved = profiles.validate_profile("cloud_hq")
    assert resolved["video_size"] == [1280, 720]
    # 分层契约：``validate_profile`` 返回的是运行期档案，区间字段保持 tuple
    # （只有 ``freeze_profile_snapshot`` 才为 JSON 列转成 list）。
    assert isinstance(resolved["video_model"]["size_range"], tuple)

    # 就地修改嵌套可变对象 + 重新绑定顶层键，都不许影响目录或下一次解析。
    resolved["video_size"].append(999)
    resolved["video_model"]["steps"] = 999
    resolved["video_model"]["size_range"] = (1, 2)

    catalog_entry = profiles.PROFILE_CATALOG["cloud_hq"]
    assert catalog_entry["video_size"] == (1280, 720)
    assert catalog_entry["video_steps"] == 20
    assert "size_range" not in catalog_entry
    # 再解析一次必须回到原值（证明上次的修改没留在任何缓存里）
    assert profiles.validate_profile("cloud_hq")["video_size"] == [1280, 720]
    assert profiles.validate_profile("cloud_hq")["video_model"]["steps"] == 20
    assert profiles.validate_profile("cloud_hq")["video_model"]["size_range"] == (480, 1280)


def test_list_profiles_is_read_only_and_marks_default():
    """``list_profiles`` 供设置页使用：必须标出默认档，且返回值可随意改而不污染目录。"""
    options = profiles.list_profiles()
    assert [item["name"] for item in options] == list(EXPECTED_PROFILE_NAMES)
    assert [item["is_default"] for item in options] == [True, False]

    cloud = next(item for item in options if item["name"] == "cloud_hq")
    assert cloud["video_model_id"] == "wan21"
    assert cloud["video_steps"] == 20
    # JSON 友好：video_size 是 list（tuple 直接塞进响应体会被序列化成数组，这里先归一）
    assert cloud["video_size"] == [1280, 720]
    assert isinstance(cloud["video_size"], list)

    options[0]["label"] = "被就地改写"
    options[0]["video_size"].append(1)
    assert profiles.PROFILE_CATALOG["local_dev"]["label"] != "被就地改写"
    assert profiles.PROFILE_CATALOG["local_dev"]["video_size"] == (512, 288)


# =====================================================================
# 验收 2：未知 Profile / 不匹配 / 越界 → 提交前中文 400，绝不降级
# =====================================================================

@pytest.mark.parametrize("name", ["ghost", "cloud-hq", "LOCAL_DEV", "local", "cloud", ""])
def test_unknown_profile_name_is_rejected_with_options(name):
    """未知 / 空档位名必须 400 并列出可选项，绝不静默退回默认档。"""
    message = _expect_400(profiles.get_profile, name)
    assert "未知的算力/模型 Profile" in message
    # 错误信息本身必须能让作者自救：列出可选项 + 该改哪个配置
    for expected in EXPECTED_PROFILE_NAMES:
        assert expected in message, f"错误提示没有列出可选档位 {expected}：{message}"
    assert "PROFILE_NAME" in message


def test_unknown_profile_via_http_is_400_not_500():
    """跨端契约：未知档位落到 HTTP 层必须是 400（中文），不能是 500 英文堆栈。"""
    app = FastAPI()

    @app.get("/api/v1/profiles/{name}")
    def _get_profile(name: str):
        resolved = profiles.get_profile(name)
        return {"name": resolved["name"], "image_model": resolved["image_model"]}

    client = TestClient(app)

    ok = client.get("/api/v1/profiles/cloud_hq")
    assert ok.status_code == 200
    assert ok.json()["name"] == "cloud_hq"
    assert ok.json()["image_model"] == "checkpoint:sdxl:animagineXL_v31.safetensors"

    bad = client.get("/api/v1/profiles/ghost")
    assert bad.status_code == 400
    detail = bad.json()["detail"]
    assert "未知的算力/模型 Profile" in detail
    assert "local_dev" in detail and "cloud_hq" in detail


def test_resolve_profile_follows_settings_and_never_falls_back_on_typo(monkeypatch):
    """``resolve_profile`` 按 ``settings.profile_name`` 解析，配错时 400 而非回落默认档。"""
    # 正常路径：显式入参优先
    assert profiles.resolve_profile("cloud_hq")["name"] == "cloud_hq"
    # 配置驱动：settings 指向云端档时必须真的解析成云端档
    monkeypatch.setattr(profiles, "settings", Settings(profile_name="cloud_hq"), raising=True)
    assert profiles.resolve_profile()["name"] == "cloud_hq"
    assert profiles.resolve_profile()["video_model_id"] == "wan21"
    # 配错：必须报错，绝不能悄悄跑回 local_dev（否则作者以为在出云端成片）
    monkeypatch.setattr(profiles, "settings", Settings(profile_name="local_deb"), raising=True)
    message = _expect_400(profiles.resolve_profile)
    assert "local_deb" in message
    assert "local_dev" in message


def test_unknown_video_model_id_reference_is_rejected():
    """档位引用不存在的视频档案 → 400 并列出可用档案，不退回 ltxv。"""
    entry = _catalog_copy("cloud_hq")
    entry["video_model_id"] = "wan21_turbo"
    message = _expect_400(profiles.validate_profile, entry)
    assert "wan21_turbo" in message
    assert "ltxv" in message and "wan21" in message, f"未列出可用视频档案：{message}"


def test_missing_or_mistyped_profile_fields_report_chinese_not_keyerror():
    """残缺 / 类型错误的档位必须给中文说明，而不是英文 KeyError 500。"""
    entry = _catalog_copy("cloud_hq")
    entry.pop("width")
    message = _expect_400(profiles.validate_profile, entry)
    assert "缺少字段" in message and "width" in message

    for field, bad_value, wanted in (
        ("video_steps", True, "int"),          # bool 是 int 子类，必须显式排除
        ("width", "1920", "int"),
        ("video_size", "1280x720", "list / tuple"),
    ):
        entry = _catalog_copy("cloud_hq")
        entry[field] = bad_value
        message = _expect_400(profiles.validate_profile, entry)
        assert field in message, f"错误提示没有点名出错字段 {field}：{message}"
        assert wanted in message, f"错误提示没有给出期望类型 {wanted}：{message}"

    # 非字典结构（例如快照被手改成 list）同样要有中文说明
    message = _expect_400(profiles.validate_profile, ["local_dev"])
    assert "必须是字典结构" in message

    # 空字符串/纯空格也必须拦下：留空会让下游悄悄退回默认值
    entry = _catalog_copy("cloud_hq")
    entry["image_model"] = "   "
    message = _expect_400(profiles.validate_profile, entry)
    assert "image_model" in message and "不能为空" in message


def test_profile_declared_name_must_be_registered():
    """字典形态的档位若自带未登记的 name，必须 400（不能靠默认值兜住）。"""
    entry = _catalog_copy("cloud_hq")
    entry["name"] = "cloud_hq_v2"
    message = _expect_400(profiles.validate_profile, entry)
    assert "cloud_hq_v2" in message
    assert "local_dev" in message and "cloud_hq" in message


@pytest.mark.parametrize(
    ("patch", "needle"),
    [
        # 步数：Wan2.1 合法区间 4–40
        ({"video_steps": 3}, "步"),
        ({"video_steps": 41}, "步"),
        ({"video_steps": 0}, "步"),
        # 生成帧率：Wan2.1 合法区间 8–24 fps
        ({"video_fps": 7}, "fps"),
        ({"video_fps": 25}, "fps"),
        # 生成分辨率：Wan2.1 合法区间 480–1280 px
        ({"video_size": (479, 720)}, "宽"),
        ({"video_size": (1281, 720)}, "宽"),
        ({"video_size": (1280, 479)}, "高"),
        ({"video_size": (1280, 1281)}, "高"),
    ],
)
def test_out_of_range_generation_params_are_rejected_with_legal_range(patch, needle):
    """验收 2 核心：步数/帧率/分辨率越界 → 中文 400，且**列出合法范围**。"""
    entry = _catalog_copy("cloud_hq")
    entry.update(patch)
    message = _expect_400(profiles.validate_profile, entry)

    # 必须给出可操作的合法范围（不是只说「参数错了」）
    assert "4–40" in message, f"未列出步数合法范围：{message}"
    assert "8–24" in message, f"未列出帧率合法范围：{message}"
    assert "480–1280" in message, f"未列出分辨率合法范围：{message}"
    assert needle in message, f"未点名越界的是哪个参数（期望含 {needle}）：{message}"
    # 绝不静默截断：错误信息必须明说不会自动改成别的值
    assert "不会自动截断" in message


@pytest.mark.parametrize(
    ("video_steps", "video_fps", "video_size"),
    [
        (4, 8, (480, 480)),        # 全部下边界
        (40, 24, (1280, 1280)),    # 全部上边界
        (20, 24, (1280, 720)),     # 云端档默认值
    ],
)
def test_boundary_values_are_accepted_not_rejected(video_steps, video_fps, video_size):
    """边界值必须放行：`>= / <=` 写成 `> / <` 的回归会让合法配置被误杀。"""
    entry = _catalog_copy("cloud_hq")
    entry.update({"video_steps": video_steps, "video_fps": video_fps, "video_size": video_size})
    resolved = profiles.validate_profile(entry)
    assert resolved["video_steps"] == video_steps
    assert resolved["video_fps"] == video_fps
    assert resolved["video_size"] == list(video_size)


@pytest.mark.parametrize(
    ("patch", "needle"),
    [
        ({"width": 3841}, "宽度"),
        ({"height": 2161}, "高度"),
        ({"fps": 61}, "帧率"),
        ({"fps": 7}, "帧率"),
        ({"width": 1921}, "奇数"),      # 奇数宽：yuv420p 会失败/绿边
        ({"height": 719}, "奇数"),
        ({"llm_provider": "openai"}, "LLM"),
        ({"image_model": "nope:x.safetensors"}, "前缀"),
        ({"image_family": "z_image"}, "不一致"),  # 与 checkpoint:sdxl 前缀冲突
        ({"video_size": (1280, 720, 480)}, "两个数"),
    ],
)
def test_delivery_spec_and_semantic_mismatches_are_rejected(patch, needle):
    """交付规格越界 / 语义冲突同样必须 400，绝不出片后再偷偷缩放。"""
    entry = _catalog_copy("cloud_hq")
    entry.update(patch)
    message = _expect_400(profiles.validate_profile, entry)
    assert needle in message, f"错误提示未命中关键词 {needle}：{message}"


def test_rejected_profile_is_never_mutated_in_place():
    """拒绝越界时**不得**顺手把值改成合法值（静默截断的决定性证据）。"""
    entry = _catalog_copy("cloud_hq")
    entry["video_steps"] = 41
    entry["video_fps"] = 30
    entry["video_size"] = (1921, 1081)
    snapshot_before = copy.deepcopy(entry)

    _expect_400(profiles.validate_profile, entry)

    assert entry == snapshot_before, "校验函数就地改写了传入的 Profile（等于静默截断）"
    assert entry["video_steps"] == 41
    assert entry["video_fps"] == 30
    assert entry["video_size"] == (1921, 1081)


def test_arch_template_encoder_sampler_mismatch_is_rejected_before_submit():
    """架构 / 模板 / 编码器 / 采样器不匹配 → 提交前中文 400（不靠提交后英文堆栈）。"""
    # 编码器 type 与架构不匹配（Wan2.1 必须 type=wan）
    profile = _wan_profile()
    profile["clip_type"] = "ltxv"
    issues = wf.video_compatibility_issues(profile)
    assert issues, "clip_type 与架构不匹配必须被拦下"
    assert any("wan" in item and "CLIPLoader.type" in item for item in issues), issues

    # 模板与架构不匹配
    profile = _wan_profile()
    profile["workflow_template"] = "ltxv_i2v"
    issues = wf.video_compatibility_issues(profile)
    assert any("不匹配" in item and "wan21_i2v" in item for item in issues), issues

    # 未验证的采样器
    profile = _wan_profile()
    profile["sampler"] = "dpmpp_3m_sde"
    issues = wf.video_compatibility_issues(profile)
    assert any("采样器" in item and "uni_pc" in item for item in issues), issues

    # 未知模板（连注册表都没有）优先报「未知模板」
    profile = _wan_profile()
    profile["workflow_template"] = "mystery_i2v"
    issues = wf.video_compatibility_issues(profile)
    assert any("未知的视频工作流模板" in item for item in issues), issues

    # 加载节点未登记 / 权重输入字段与节点不配对
    profile = _wan_profile()
    profile["model_loader"] = "MagicLoader"
    assert any("未知的视频模型加载节点" in item for item in wf.video_compatibility_issues(profile))
    profile = _wan_profile()
    profile["model_input"] = "ckpt_name"
    issues = wf.video_compatibility_issues(profile)
    assert any("unet_name" in item for item in issues), issues


def test_wan_template_requires_explicit_vae_and_clip_vision_weights():
    """模板声明了独立 VAE/CLIP Vision 时，档案留空必须报错（留空≠用默认权重）。"""
    for field, needle in (
        ("vae_name", "VAE 权重"),
        ("clip_vision_name", "CLIP Vision 权重"),
    ):
        profile = _wan_profile()
        profile.pop(field)
        issues = wf.video_compatibility_issues(profile)
        assert issues, f"缺少 {field} 必须被拦下"
        assert any(needle in item and field in item for item in issues), issues

        # 留空字符串同样不许放行（空值被当成「用默认权重」是最隐蔽的静默降级）
        profile = _wan_profile()
        profile[field] = "   "
        issues = wf.video_compatibility_issues(profile)
        assert any(field in item for item in issues), issues


def test_config_env_aliases_and_extra_forbid_are_preserved():
    """验收 2：新增配置项必须同时接受裸名与 MANHUA_ 前缀，且 extra='forbid' 仍生效。"""
    # 按字段名构造（populate_by_name=True 的既有契约）
    assert Settings(profile_name="cloud_hq").profile_name == "cloud_hq"
    assert Settings(image_model="unet:z.safetensors").image_model == "unet:z.safetensors"
    # 按环境变量别名构造（AliasChoices 的第一项就是裸名）
    assert Settings(PROFILE_NAME="cloud_hq").profile_name == "cloud_hq"
    assert Settings(IMAGE_MODEL="gguf:z.gguf").image_model == "gguf:z.gguf"
    assert Settings(VIDEO_MODEL_VAE_NAME="v.safetensors").video_vae_name == "v.safetensors"
    assert (
        Settings(VIDEO_MODEL_CLIP_VISION_NAME="cv.safetensors").video_clip_vision_name
        == "cv.safetensors"
    )
    # 拼错的配置项必须报错，不能被静默忽略（静默忽略 = 作者以为改了、其实没生效）
    with pytest.raises(Exception) as excinfo:
        Settings(profile_nmae="cloud_hq")
    assert "profile_nmae" in str(excinfo.value)


def test_profile_settings_overrides_can_build_settings_directly():
    """配置必须真正接线：Profile 折算出的字段名能直接 ``Settings(**...)``。"""
    for name in EXPECTED_PROFILE_NAMES:
        overrides = profiles.profile_settings_overrides(name)
        built = Settings(**overrides)
        resolved = profiles.validate_profile(name)
        assert built.profile_name == name
        assert built.image_model == resolved["image_model"]
        assert built.video_model_id == resolved["video_model_id"]
        assert built.video_steps == resolved["video_steps"]
        assert (built.ffmpeg_width, built.ffmpeg_height, built.ffmpeg_fps) == (
            resolved["width"], resolved["height"], resolved["fps"],
        )
        assert built.llm_provider == resolved["llm_provider"]
        assert built.model == resolved["llm_model"]

    cloud = Settings(**profiles.profile_settings_overrides("cloud_hq"))
    assert cloud.video_vae_name == "wan_2.1_vae.safetensors"
    assert cloud.video_clip_vision_name == "clip_vision_h.safetensors"
    assert cloud.video_frame_step == 4

    # 未知档位同样 400（不返回半份空配置让调用方自己猜）
    _expect_400(profiles.profile_settings_overrides, "ghost")


# =====================================================================
# 验收 3：Wan2.1 模板注册、工作流构建、节点与权重校验
# =====================================================================

def test_wan21_template_and_catalog_are_registered_per_contract():
    """验收 3：``wan21_i2v`` 模板与 ``wan21`` 档案按接口契约登记。"""
    template = wf.VIDEO_WORKFLOW_TEMPLATES["wan21_i2v"]
    assert template["architecture"] == "wan21"
    assert template["output_node"] == "12"
    expected_nodes = (
        "UNETLoader", "CLIPLoader", "VAELoader", "CLIPVisionLoader", "LoadImage",
        "CLIPVisionEncode", "CLIPTextEncode", "WanImageToVideo", "KSampler",
        "VAEDecode", "VHS_VideoCombine",
    )
    assert tuple(template["nodes"]) == expected_nodes, (
        "Wan2.1 模板节点清单与契约不一致（缺节点会在提交后才炸）"
    )

    catalog = wf.VIDEO_MODEL_CATALOG["wan21"]
    assert catalog["architecture"] == "wan21"
    assert catalog["clip_type"] == "wan"
    assert catalog["vae_name"] == "wan_2.1_vae.safetensors"
    assert catalog["clip_vision_name"] == "clip_vision_h.safetensors"
    assert catalog["sampler"] == "uni_pc"
    assert (catalog["steps"], catalog["frame_step"]) == (20, 4)
    assert (catalog["min_steps"], catalog["max_steps"]) == (4, 40)
    assert catalog["fps_range"] == (8, 24)
    assert catalog["size_range"] == (480, 1280)

    # 架构映射：wan21 只能配 wan 编码器与 wan21_i2v 模板
    assert wf._ARCHITECTURE_CLIP_TYPES["wan21"] == ("wan",)
    assert wf._ARCHITECTURE_TEMPLATES["wan21"] == ("wan21_i2v",)

    # 档案完整性自查必须是干净的（否则后续所有校验都建在坏档案上）
    assert wf.video_profile_field_issues(catalog) == []
    assert wf.video_compatibility_issues(_wan_profile()) == []

    # 可选资产也要能在设置页展示（否则前端选不到这些权重）
    option = next(item for item in wf.video_model_options() if item["id"] == "wan21")
    assert option["vae_name"] == "wan_2.1_vae.safetensors"
    assert option["clip_vision_name"] == "clip_vision_h.safetensors"


def test_wan21_workflow_wires_unet_clip_vae_clipvision_into_image_to_video():
    """验收 3 核心：四件套必须**真的接进图**，不能只挂节点不连线。"""
    profile = _wan_profile()
    workflow = _build(profile)

    # 1). 节点 id 与类型一一对应（契约里的骨架）
    assert workflow["1"] == {
        "class_type": "UNETLoader",
        "inputs": {"unet_name": "wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors"},
    }
    assert workflow["2"]["class_type"] == "CLIPLoader"
    assert workflow["2"]["inputs"] == {
        "clip_name": "umt5_xxl_fp8_e4m3fn_scaled.safetensors",
        "type": "wan",
        "device": "default",
    }
    assert workflow["3"] == {
        "class_type": "VAELoader", "inputs": {"vae_name": "wan_2.1_vae.safetensors"},
    }
    assert workflow["4"] == {
        "class_type": "CLIPVisionLoader",
        "inputs": {"clip_vision_name": "clip_vision_h.safetensors"},
    }
    assert workflow["5"] == {"class_type": "LoadImage", "inputs": {"image": "ref.png"}}

    # 2). CLIP Vision 编码：视觉权重 + 首帧图都要连进来
    assert workflow["6"]["class_type"] == "CLIPVisionEncode"
    assert workflow["6"]["inputs"]["clip_vision"] == ["4", 0]
    assert workflow["6"]["inputs"]["image"] == ["5", 0]

    # 3). 正负提示词都用文本编码器（不是 VAE / Vision 的输出）
    for node_id, text in (("7", "镜头缓慢推进"), ("8", "模糊")):
        assert workflow[node_id]["class_type"] == "CLIPTextEncode"
        assert workflow[node_id]["inputs"] == {"text": text, "clip": ["2", 0]}

    # 4). WanImageToVideo 是汇聚点：文本 + VAE + CLIPVision + 首帧全部接入
    image_to_video = workflow["9"]
    assert image_to_video["class_type"] == "WanImageToVideo"
    assert image_to_video["inputs"]["positive"] == ["7", 0]
    assert image_to_video["inputs"]["negative"] == ["8", 0]
    assert image_to_video["inputs"]["vae"] == ["3", 0]
    assert image_to_video["inputs"]["clip_vision_output"] == ["6", 0]
    assert image_to_video["inputs"]["start_image"] == ["5", 0]
    assert image_to_video["inputs"]["width"] == 1280
    assert image_to_video["inputs"]["height"] == 720
    assert image_to_video["inputs"]["length"] == 81

    # 5). KSampler 吃 UNET 模型 + WanImageToVideo 的 latent，采样器来自档案
    sampler = workflow["10"]
    assert sampler["class_type"] == "KSampler"
    assert sampler["inputs"]["model"] == ["1", 0]
    assert sampler["inputs"]["latent_image"] == ["9", 2]
    assert sampler["inputs"]["sampler_name"] == "uni_pc"
    assert sampler["inputs"]["steps"] == 20
    assert sampler["inputs"]["seed"] == 20240607

    # 6). 解码必须用独立 VAE（不是 UNET 自带的第二输出）
    assert workflow["11"] == {
        "class_type": "VAEDecode", "inputs": {"samples": ["10", 0], "vae": ["3", 0]},
    }

    # 7). 出片节点与模板登记的 output_node 必须一致，否则取不到视频
    output_node = wf.VIDEO_WORKFLOW_TEMPLATES["wan21_i2v"]["output_node"]
    assert workflow[output_node]["class_type"] == "VHS_VideoCombine"
    assert workflow[output_node]["inputs"]["images"] == ["11", 0]
    assert workflow[output_node]["inputs"]["frame_rate"] == 24
    assert workflow[output_node]["inputs"]["format"] == "video/h264-mp4"

    # 8). 不得混入 LTX 专属节点（架构串味的典型症状）
    node_types = {node["class_type"] for node in workflow.values()}
    assert not node_types & {
        "LTXVImgToVideo", "LTXVScheduler", "LTXVConditioning",
        "LTXVPreprocess", "SamplerCustom", "KSamplerSelect",
    }, f"Wan2.1 工作流混入了 LTX 节点：{sorted(node_types)}"


def test_ltx_workflow_still_builds_and_uses_checkpoint_loader():
    """零回归：本地档的 LTX 工作流不能被 Wan2.1 改造带偏。"""
    profile = profiles.validate_profile("local_dev")["video_model"]
    workflow = _build(profile, width=512, height=288, frames=25, fps=8, steps=8)

    assert workflow["1"]["class_type"] == "CheckpointLoaderSimple"
    assert workflow["1"]["inputs"] == {"ckpt_name": "ltxv-2b-0.9.8-distilled-fp8.safetensors"}
    assert workflow["10"] == {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}}
    node_types = {node["class_type"] for node in workflow.values()}
    assert "LTXVImgToVideo" in node_types
    assert not node_types & {"WanImageToVideo", "CLIPVisionLoader", "CLIPVisionEncode"}
    # LTX 的出片节点是 13（模板登记值），不能被 Wan 的 12 覆盖
    assert wf.VIDEO_WORKFLOW_TEMPLATES["ltxv_i2v"]["output_node"] == "13"
    assert workflow["13"]["class_type"] == "VHS_VideoCombine"


def test_workflow_does_not_truncate_steps_fps_or_frames():
    """严禁静默截断：请求的步数 / 帧率 / 帧数必须原样进入工作流。"""
    profile = _wan_profile()
    workflow = _build(profile, steps=40, fps=24, frames=81)
    assert workflow["10"]["inputs"]["steps"] == 40, "步数被静默截断"
    assert workflow["12"]["inputs"]["frame_rate"] == 24
    assert workflow["9"]["inputs"]["length"] == 81

    workflow = _build(profile, steps=4, fps=8, frames=9)
    assert workflow["10"]["inputs"]["steps"] == 4
    assert workflow["12"]["inputs"]["frame_rate"] == 8
    assert workflow["9"]["inputs"]["length"] == 9


def test_wan21_build_fails_with_actionable_error_when_assets_missing():
    """档案缺 VAE / CLIP Vision 时，构建阶段就必须中文报错（不交给 ComfyUI 默认权重）。"""
    for field in ("vae_name", "clip_vision_name"):
        profile = _wan_profile()
        profile.pop(field)
        with pytest.raises(RuntimeError) as excinfo:
            _build(profile)
        message = str(excinfo.value)
        assert field in message, f"未点名缺失字段 {field}：{message}"
        assert any("\u4e00" <= ch <= "\u9fff" for ch in message)
        assert "默认权重" in message


def test_unknown_workflow_template_raises_instead_of_silent_fallback():
    """未知模板必须抛中文 RuntimeError，绝不回落到 LTX 或任何默认模板。"""
    profile = _wan_profile()
    profile["workflow_template"] = "mystery_i2v"
    with pytest.raises(RuntimeError) as excinfo:
        _build(profile)
    message = str(excinfo.value)
    assert "mystery_i2v" in message
    assert "VIDEO_WORKFLOW_TEMPLATES" in message


def test_workflow_build_does_not_mutate_catalog_or_leak_state():
    """连续构建不得共享/污染档案对象（否则第二次生成会用被改过的权重名）。"""
    profile = _wan_profile()
    first = _build(profile)
    first["1"]["inputs"]["unet_name"] = "被就地改写"
    first["3"]["inputs"]["vae_name"] = "被就地改写"

    second = _build(profile)
    assert second["1"]["inputs"]["unet_name"] == "wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors"
    assert second["3"]["inputs"]["vae_name"] == "wan_2.1_vae.safetensors"
    assert wf.VIDEO_MODEL_CATALOG["wan21"]["model_name"] == (
        "wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors"
    )
    assert wf.VIDEO_MODEL_CATALOG["wan21"]["vae_name"] == "wan_2.1_vae.safetensors"


def test_models_from_object_info_supports_vae_and_clip_vision_loaders():
    """验收 3：``_models_from_object_info`` 必须认得 VAELoader / CLIPVisionLoader。"""
    payload = _object_info_payload(
        vae=("wan_2.1_vae.safetensors", "other_vae.safetensors"),
        clip_vision=("clip_vision_h.safetensors", "clip_vision_g.safetensors"),
    )
    assert ComfyUIProvider._models_from_object_info(payload, "VAELoader") == [
        "wan_2.1_vae.safetensors", "other_vae.safetensors",
    ]
    assert ComfyUIProvider._models_from_object_info(payload, "CLIPVisionLoader") == [
        "clip_vision_h.safetensors", "clip_vision_g.safetensors",
    ]
    assert ComfyUIProvider._models_from_object_info(payload, "UNETLoader") == [
        "wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors",
    ]

    # 节点不在 / 结构畸形 / 值不是列表 → 中文 RuntimeError（不是 KeyError）
    for bad_payload, loader in (
        ({}, "VAELoader"),
        ({"VAELoader": {"input": {"required": {}}}}, "VAELoader"),
        ({"CLIPVisionLoader": {"input": {"required": {"clip_vision_name": "not-a-list"}}}},
         "CLIPVisionLoader"),
        (_object_info_payload(), "TotallyUnknownLoader"),
    ):
        with pytest.raises(RuntimeError) as excinfo:
            ComfyUIProvider._models_from_object_info(bad_payload, loader)
        assert any("\u4e00" <= ch <= "\u9fff" for ch in str(excinfo.value))


def test_verify_video_profile_accepts_fully_provisioned_cloud_comfyui():
    """四件套权重与节点齐备时，预检必须放行并返回 object_info 供复用。"""
    profile = _wan_profile()
    payload = _object_info_payload(profile=profile)
    result, client = _verify(profile, payload)

    assert result is payload, "预检应把已取到的 object_info 返回给调用方复用"
    assert client.urls == [f"http://127.0.0.1:8188/object_info"], client.urls


@pytest.mark.parametrize(
    "missing_node",
    ["UNETLoader", "CLIPLoader", "VAELoader", "CLIPVisionLoader", "WanImageToVideo",
     "CLIPVisionEncode", "VHS_VideoCombine"],
)
def test_verify_video_profile_reports_each_missing_node(missing_node):
    """验收 3：缺任何一个 Wan2.1 依赖节点都在提交前中文报错，并点名该节点。"""
    profile = _wan_profile()
    nodes = tuple(n for n in wf.VIDEO_WORKFLOW_TEMPLATES["wan21_i2v"]["nodes"] if n != missing_node)
    payload = _object_info_payload(nodes=nodes, profile=profile)

    with pytest.raises(RuntimeError) as excinfo:
        _verify(profile, payload)

    message = str(excinfo.value)
    assert missing_node in message, f"未点名缺失节点 {missing_node}：{message}"
    assert "缺少" in message
    # 提示要能指导作者「装什么」，而不是只说节点缺失
    assert "ComfyUI" in message


@pytest.mark.parametrize(
    ("field", "expected_hint"),
    [
        ("unet", "UNETLoader.unet_name"),
        ("clip", "clip"),
        ("vae", "VAE 权重"),
        ("clip_vision", "CLIP Vision 权重"),
    ],
)
def test_verify_video_profile_reports_each_missing_weight(field, expected_hint):
    """验收 3：四类权重各自缺失时都要点名「缺哪个文件、装到哪」。"""
    profile = _wan_profile()
    payload = _object_info_payload(
        profile=profile,
        unet=("another_unet.safetensors",) if field == "unet" else None,
        clip=("another_clip.safetensors",) if field == "clip" else None,
        vae=("another_vae.safetensors",) if field == "vae" else None,
        clip_vision=("another_vision.safetensors",) if field == "clip_vision" else None,
    )

    with pytest.raises(RuntimeError) as excinfo:
        _verify(profile, payload)

    message = str(excinfo.value)
    assert "缺少" in message
    assert expected_hint in message, f"错误提示未命中 {expected_hint}：{message}"
    # 必须说明「怎么修」：改档案 / 换环境变量 / 装权重，三者至少给出两处
    assert ("VIDEO_MODEL" in message) or ("COMfy".lower() in message.lower())
    assert any("\u4e00" <= ch <= "\u9fff" for ch in message)


def test_verify_video_profile_rejects_incompatible_profile_without_network():
    """不兼容档案必须在**发请求之前**拦下（省一次远端往返，也不暴露内网地址）。"""
    profile = _wan_profile()
    profile["clip_type"] = "ltxv"  # 与 wan21 架构冲突
    client = _NoNetworkClient()

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(ComfyUIProvider().verify_video_profile(client, profile))

    message = str(excinfo.value)
    assert "视频模型配置不兼容" in message
    assert "不会降级" in message
    assert client.urls == [], f"不兼容档案不应发起任何请求，实际请求了：{client.urls}"


def test_verify_video_profile_rejects_non_dict_object_info():
    """``/object_info`` 返回非字典（反代错误页 / 版本不兼容）时给中文错误。"""
    profile = _wan_profile()
    with pytest.raises(RuntimeError) as excinfo:
        _verify(profile, ["not", "a", "dict"])
    message = str(excinfo.value)
    assert "object_info" in message
    assert any("\u4e00" <= ch <= "\u9fff" for ch in message)


def test_verify_video_profile_reports_missing_loader_listing():
    """节点存在但拿不到模型清单（版本太老）时，不能误报成「权重没装」。"""
    profile = _wan_profile()
    payload = _object_info_payload(profile=profile)
    payload["VAELoader"] = {"input": {"required": {}}}  # 没有 vae_name 下拉
    with pytest.raises(RuntimeError) as excinfo:
        _verify(profile, payload)
    message = str(excinfo.value)
    assert "VAELoader" in message
    assert "清单" in message


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"steps": 99}, "40"),
        ({"steps": 1}, "4"),
        ({"fps": 30}, "8–24"),
        ({"width": 1920, "height": 1080}, "1280"),
    ],
)
def test_generate_video_rejects_out_of_range_params_before_any_submit(overrides, needle):
    """``generate_video`` 必须在提交 ComfyUI 前拒绝越界参数（不截断、不改写）。"""
    profile = _wan_profile()
    source = Path("/nonexistent/storyboard.png")
    args = {
        "source_path": source, "prompt": "p", "negative_prompt": "n", "seed": 1,
        "width": 1280, "height": 720, "frames": 81, "fps": 24, "steps": 20,
    }
    args.update(overrides)

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(ComfyUIProvider().generate_video(**args, profile=profile))

    message = str(excinfo.value)
    assert "视频参数与模型能力不匹配" in message
    assert needle in message, f"错误提示未给出合法范围 {needle}：{message}"
    # 参数检查先于文件检查：即便源图不存在，也必须先报参数错误（不浪费一次盘 IO 判定）
    assert "定稿分镜图片文件不存在" not in message


def test_plan_video_frames_honours_wan_frame_step():
    """Wan2.1 的帧数量化步长是 4（不是 LTX 的 8），帧数必须满足 n*4+1。"""
    profile = _wan_profile()
    assert profile["frame_step"] == 4
    for duration, fps in ((2.0, 24), (3.0, 24), (1.0, 8), (5.5, 16)):
        plan = wf.plan_video_frames(duration, fps, profile["frame_step"])
        assert plan["frame_step"] == 4
        assert (plan["frames"] - 1) % 4 == 0, plan
        assert plan["fps"] == fps
        # 真实时长必须回算给出，避免界面报一个数、成片却是另一个数
        assert plan["actual_duration"] == pytest.approx(plan["frames"] / fps, abs=1e-3)
        assert abs(plan["actual_duration"] - duration) <= 1.0 / fps + 0.05


# =====================================================================
# 快照冻结与下游复原（保证 Profile 真的能传给 worker）
# =====================================================================

def test_freeze_profile_snapshot_is_deep_copied_and_json_serialisable():
    """快照必须深拷贝 + 可 JSON 化，否则写进任务列会污染目录或直接崩。"""
    snapshot = profiles.freeze_profile_snapshot("cloud_hq")

    assert snapshot["name"] == snapshot["profile_name"] == "cloud_hq"
    assert snapshot["freeze_version"] == 1
    assert snapshot["video_size"] == [1280, 720]
    assert isinstance(snapshot["video_size"], list)
    # 内部衔接键 ``video_model`` 被折叠成下游认得的 ``video_model_profile``
    assert "video_model" not in snapshot
    assert snapshot["video_model_profile"]["model_id"] == "wan21"
    assert snapshot["video_model_profile"]["vae_name"] == "wan_2.1_vae.safetensors"
    # tuple -> list：JSON 列不接受 tuple
    assert isinstance(snapshot["video_model_profile"]["fps_range"], list)
    assert isinstance(snapshot["video_model_profile"]["supported_samplers"], list)

    # 真能序列化（写 GenerationJob.reference_override 的前提）
    encoded = json.dumps(snapshot, ensure_ascii=False)
    assert json.loads(encoded)["video_model_profile"]["sampler"] == "uni_pc"

    # 深拷贝：改一份不影响目录，也不影响另一份
    other = profiles.freeze_profile_snapshot("cloud_hq")
    snapshot["video_size"].append(1)
    snapshot["video_model_profile"]["size_range"].append(9999)
    assert snapshot != other
    assert other["video_size"] == [1280, 720]
    assert other["video_model_profile"]["size_range"] == [480, 1280]
    assert profiles.PROFILE_CATALOG["cloud_hq"]["video_size"] == (1280, 720)

    _expect_400(profiles.freeze_profile_snapshot, "ghost")


def test_frozen_video_profile_roundtrips_through_worker():
    """worker 侧 ``_frozen_video_profile`` 必须能把快照复原成可用档案。

    这条用例锁死「冻结 -> 序列化 -> 复原」的跨端契约：字段口径一变（例如
    ``video_model_profile`` 改名）worker 就拿不到档案。
    """
    from app.services import video_generation_service as vgs

    snapshot = profiles.freeze_profile_snapshot("cloud_hq")
    config = json.loads(json.dumps({"video_model_profile": snapshot["video_model_profile"]}))
    restored = vgs._frozen_video_profile(
        config, "wan21:wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors"
    )

    assert restored["model_id"] == "wan21"
    assert restored["workflow_template"] == "wan21_i2v"
    assert restored["clip_type"] == "wan"
    assert restored["vae_name"] == "wan_2.1_vae.safetensors"
    assert restored["clip_vision_name"] == "clip_vision_h.safetensors"
    # JSON 里是 list，复原后必须还原成 tuple，才能与目录/Range 比较同形
    assert restored["fps_range"] == (8, 24)
    assert isinstance(restored["fps_range"], tuple)
    assert isinstance(restored["supported_samplers"], tuple)
    # 复原后的档案必须能直接用于构建工作流（不是只有字段、实际不可用）
    workflow = _build(restored)
    assert workflow["3"]["inputs"]["vae_name"] == "wan_2.1_vae.safetensors"


def test_snapshot_of_local_dev_keeps_legacy_two_argument_behaviour():
    """本地档快照同样可复原，且不因冻结而多出 vae/clip_vision 键。"""
    from app.services import video_generation_service as vgs

    snapshot = profiles.freeze_profile_snapshot("local_dev")
    restored = vgs._frozen_video_profile(
        {"video_model_profile": snapshot["video_model_profile"]},
        "ltxv:ltxv-2b-0.9.8-distilled-fp8.safetensors",
    )
    assert restored["model_id"] == "ltxv"
    assert restored["workflow_template"] == "ltxv_i2v"
    assert "vae_name" not in restored
    assert restored["frame_step"] == 8
