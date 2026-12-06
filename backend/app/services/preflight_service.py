"""启动前环境体检（Preflight Doctor）：本地与云端共用的一键体检。

为什么需要它（比「任务失败后再看堆栈」强在哪）：
    端到端出片链路横跨 ComfyUI（节点 + 权重 + 编码器 + VAE + CLIP Vision）、
    FFmpeg（含中文字体）、LLM（DeepSeek API 或本地 Ollama）与四类存储作用域。
    这些依赖中**任何一项缺失**，失败都会发生在流水线深处（例如排队 10 分钟后
    在 `SamplerCustom` 处抛英文堆栈），作者根本无从定位。体检把这些「必然失败」
    提前到开跑之前，并且：

        1. 每个缺失项都点名到**具体文件名 / 节点名 / 环境变量**，附可复制的修复命令；
        2. 三色语义固定：``ok``（可开工）/ ``warn``（可开工但有合法降级，例如缺中文
           字体 → 成片无烧录字幕、改挂外挂 ``.srt``）/ ``error``（不修就跑不通）；
        3. **绝不输出任何 API Key 明文**（含长度提示即可，连前后缀都不给）。

设计取舍：
    * ``comfyui_runtime`` 探针**不自动拉起**本地 ComfyUI 进程。体检的职责是「如实
      报告现状」，自动拉起会让「服务没开」这个红灯永远看不到，也会在无显存的机器上
      造成体检即占卡的副作用。是否拉起由真正的生成入口决定。
    * 所有网络探针都可关闭（``probe_llm_network=False``），保证无网环境也能出完整
      报告；离线时连通性项判为 ``warn`` 而不是 ``error``——「没连上」不等于「配置错」。
    * 探针可注入（``comfy_provider``），因此整份体检报告离线可单测，不依赖真实
      ComfyUI / 云端 GPU / 付费 API。

分层约束（AGENTS.md §2.2）：本模块只读配置、只调 provider 与存储抽象，不碰数据库、
不写业务数据；业务层的所有写盘仍必须经过 ``get_storage(scope)``。
"""

from __future__ import annotations

import inspect
import os
import uuid
from datetime import datetime, timezone
from typing import TypedDict
from urllib.parse import urlsplit

import httpx
import websockets

from app.core import profiles
from app.core.config import settings
from app.core.paths import (
    SCOPE_DELIVERABLES,
    SCOPE_MEDIA,
    SCOPE_OUTPUT,
    SCOPE_TEMP,
    get_storage,
    storage_backend_name,
)
from app.providers import ffmpeg_provider
from app.providers.comfyui_provider import (
    CLIP_MODEL,
    CLIP_MODEL_LIGHT,
    VAE_MODEL,
    ComfyUIProvider,
)

#: 三色状态。刻意用英文常量：前端、CLI、HTTP 三处共用同一套取值。
STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_ERROR = "error"

STATUSES = (STATUS_OK, STATUS_WARN, STATUS_ERROR)


class CheckItem(TypedDict):
    """单条体检项的契约（HTTP / CLI / 前端三处共用同一份字段口径）。

    刻意用 ``TypedDict`` 而不是 dataclass / pydantic 模型：报告最终要直接
    JSON 序列化给前端，dict 是零转换的形态；同时保留具名类型让消费方写得清楚，
    ``CheckItem(**fields)`` 在运行期就是一个普通 dict，不会引入额外构造开销。
    """

    #: 稳定标识（``profile_config`` / ``storage_writable`` / ``ffmpeg_and_font``
    #: / ``llm_config`` / ``comfyui_runtime``）；前端按 id 定位而不是按文案匹配。
    id: str
    #: 维度（``profile`` / ``storage`` / ``media`` / ``llm`` / ``comfyui``）。
    category: str
    #: 中文名（报告里的分组标题）。
    label: str
    #: 三色状态：``ok`` | ``warn`` | ``error``。
    status: str
    #: 一句话结论。
    summary: str
    #: 细节（可多行；不含任何密钥）。
    detail: str
    #: 可复制的修复指令。
    fix_hint: str
    #: 精确缺失项（文件名 / 节点名 / 环境变量名）。
    missing_items: list[str]

#: 存储探针的共享父目录名（四个作用域根下各一个）。
#: 抽成常量是为了让「写探针」与「清理空壳」用同一个字面量，避免两处各写一份而漂移。
PREFLIGHT_PROBE_ROOT = ".preflight"

#: 体检维度（前端据此分组展示，顺序即展示顺序）。
CATEGORY_PROFILE = "profile"
CATEGORY_STORAGE = "storage"
CATEGORY_MEDIA = "media"
CATEGORY_LLM = "llm"
CATEGORY_COMFYUI = "comfyui"

#: 四个存储作用域 -> 中文名（缺失可写性时据此给出人话提示）。
_STORAGE_SCOPES: tuple[tuple[str, str], ...] = (
    (SCOPE_MEDIA, "媒体素材（图片 / 视频 / 配音）"),
    (SCOPE_DELIVERABLES, "成片交付（整集 MP4 / SRT）"),
    (SCOPE_OUTPUT, "剧本 JSON 输出"),
    (SCOPE_TEMP, "临时中间产物（ffmpeg 合成片段）"),
)

#: 图像架构族 -> 该族工作流真正会提交的 ComfyUI 节点。
#:
#: 与 ``ComfyUIProvider._build_workflow`` 逐节点对应：少一个节点就必然在提交后
#: 抛 ``Node X not found``，因此体检必须按族精确列举，不能只查一个通用集合。
_IMAGE_FAMILY_NODES: dict[str, tuple[str, ...]] = {
    "sd15_lcm": (
        "CheckpointLoaderSimple", "LoraLoader", "LoraLoaderModelOnly",
        "IPAdapterUnifiedLoader", "IPAdapterAdvanced",
        "CLIPTextEncode", "EmptyLatentImage", "KSampler", "VAEDecode", "SaveImage",
    ),
    "sdxl": (
        "CheckpointLoaderSimple", "CLIPTextEncode", "EmptyLatentImage",
        "KSampler", "VAEDecode", "SaveImage",
    ),
    "sdxl_turbo": (
        "CheckpointLoaderSimple", "CLIPTextEncode", "EmptyLatentImage",
        "KSampler", "VAEDecode", "SaveImage",
    ),
    "sd15": (
        "CheckpointLoaderSimple", "CLIPTextEncode", "EmptyLatentImage",
        "KSampler", "VAEDecode", "SaveImage",
    ),
    "z_image": (
        "CLIPLoader", "VAELoader", "ModelSamplingAuraFlow", "CLIPTextEncode",
        "EmptyLatentImage", "KSampler", "VAEDecode", "SaveImage",
    ),
}

#: 加载节点 -> 权重应放置的 ComfyUI 子目录（修复指令里点名到目录，作者可直接照做）。
_LOADER_DIRS: dict[str, str] = {
    "CheckpointLoaderSimple": "models/checkpoints",
    "UNETLoader": "models/diffusion_models",
    "UnetLoaderGGUF": "models/unet",
    "CLIPLoader": "models/text_encoders",
    "VAELoader": "models/vae",
    "CLIPVisionLoader": "models/clip_vision",
    "LoraLoader": "models/loras",
}

#: 加载节点 -> 覆盖该权重名的环境变量（`.env` 里改一行即可指向已安装文件）。
#: **只放真正的环境变量名**：任何「说明性文字」混进来都会被拼进
#: 「可用环境变量指向：…」，让作者去 `.env` 里找一个并不存在的变量。
_LOADER_ENV_HINTS: dict[str, str] = {
    "CheckpointLoaderSimple": "IMAGE_MODEL / VIDEO_MODEL_NAME",
    "UNETLoader": "VIDEO_MODEL_NAME",
    "UnetLoaderGGUF": "VIDEO_MODEL_NAME",
    "CLIPLoader": "VIDEO_MODEL_CLIP_NAME",
    "VAELoader": "VIDEO_MODEL_VAE_NAME",
    "CLIPVisionLoader": "VIDEO_MODEL_CLIP_VISION_NAME",
}

#: 权重名被 Provider 写死的加载节点 -> 只能人工安装的说明（**不是环境变量**）。
_LOADER_MANUAL_HINTS: dict[str, str] = {
    "LoraLoader": (
        "LCM LoRA 名由 ComfyUIProvider 固定、无法用环境变量改名，"
        "请直接把该文件安装到 models/loras"
    ),
}

#: 看起来像「占位符」的 Key 片段：占位符等同于未配置，必须判红而不是放行。
_PLACEHOLDER_TOKENS: tuple[str, ...] = (
    "your", "xxx", "changeme", "change-me", "placeholder", "todo",
    "dummy", "<", "sk-***",
)


# --------------------------------------------------------------------- 工具


def _now() -> str:
    """体检时间戳（UTC，ISO 8601）。跨机器/跨时区比对报告时没有歧义。"""
    return datetime.now(timezone.utc).isoformat()


def _item(
    check_id: str,
    category: str,
    label: str,
    status: str,
    summary: str,
    detail: str = "",
    fix_hint: str = "",
    missing_items: list[str] | None = None,
) -> dict:
    """构造一条 ``CheckItem``（字段固定，避免各探针各写一套口径）。

    字段契约（与前端、CLI 共用）：
        ``id`` 稳定标识 / ``category`` 维度 / ``label`` 中文名 /
        ``status`` ok|warn|error / ``summary`` 一句话结论 /
        ``detail`` 细节（可为多行）/ ``fix_hint`` 可复制的修复指令 /
        ``missing_items`` 精确缺失项（文件名、节点名、环境变量名）。
    """
    if status not in STATUSES:  # pragma: no cover - 编程错误兜底
        raise ValueError(f"未知的体检状态：{status}")
    return {
        "id": check_id,
        "category": category,
        "label": label,
        "status": status,
        "summary": summary,
        "detail": detail or "",
        "fix_hint": fix_hint or "",
        "missing_items": list(missing_items or []),
    }


def _looks_like_placeholder(secret: str) -> bool:
    """判断密钥是否只是占位符（``your-key-here`` / ``sk-xxx`` / ``<TODO>``）。

    占位符必须和「空」同等对待：放行只会让剧本阶段抛 401，还容易被误解成
    「网络问题」。只做布尔判断，不返回任何密钥内容。
    """
    text = (secret or "").strip().lower()
    if not text:
        return False
    return any(token in text for token in _PLACEHOLDER_TOKENS)


def _as_object_info(payload: object) -> dict:
    """把 ``/object_info`` 的响应体规范化成节点字典（类型不对时抛中文错误）。"""
    if isinstance(payload, dict):
        return payload
    raise RuntimeError(
        "ComfyUI 返回了无效的 /object_info 响应（不是 JSON 对象），无法核对节点与权重"
    )


def _response_payload(response: object) -> dict:
    """从 httpx 响应（或替身对象）里取出 JSON 体。

    兼容替身：真实 ``httpx.Response`` 有 ``raise_for_status`` / ``json()``；
    单测里的假 client 可能只实现 ``get()`` 并直接返回 dict。
    """
    if isinstance(response, dict):
        return _as_object_info(response)
    raise_for_status = getattr(response, "raise_for_status", None)
    if callable(raise_for_status):
        raise_for_status()
    json_method = getattr(response, "json", None)
    if callable(json_method):
        return _as_object_info(json_method())
    raise RuntimeError("ComfyUI 客户端返回了不可解析的响应，无法核对节点与权重")  # pragma: no cover


def _provider_base_url(provider: object) -> str:
    """取 ComfyUI HTTP 根地址（去掉结尾斜杠，避免拼出 ``//object_info``）。"""
    raw = str(getattr(provider, "base_url", "") or settings.comfyui_base_url or "")
    return raw.strip().rstrip("/")


async def _fetch_object_info(comfy_provider: object | None = None) -> tuple[dict, str]:
    """取 ComfyUI 的 ``/object_info`` 节点清单（**不自动拉起本地进程**）。

    支持三种注入形态，便于离线单测与上层复用：
        1. 对象自带 ``async def object_info()`` → 直接调用（最省事的替身）；
        2. 对象是 httpx 客户端替身（有 ``async def get(url)``）→ 调 ``get``；
        3. 对象是 :class:`ComfyUIProvider`（或只看 ``base_url``/``auth_headers``）
           → 本模块自建 httpx 客户端发一次 GET。

    刻意**不**调用 ``ComfyUIProvider.ensure_running``：体检要如实报告「服务没开」，
    自动拉起会让这个红灯永远消失，还会在无显存的机器上造成体检测试即占卡。
    """
    provider = comfy_provider if comfy_provider is not None else ComfyUIProvider()
    base_url = _provider_base_url(provider)

    explicit = getattr(provider, "object_info", None)
    if callable(explicit):
        payload = explicit()
        if inspect.isawaitable(payload):
            payload = await payload
        return _as_object_info(payload), base_url

    getter = getattr(provider, "get", None)
    if callable(getter):
        response = getter(base_url + "/object_info")
        if inspect.isawaitable(response):
            response = await response
        return _response_payload(response), base_url

    headers = dict(getattr(provider, "auth_headers", {}) or {})
    timeout = float(getattr(provider, "request_timeout", 10.0) or 10.0)
    async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
        response = await client.get(base_url + "/object_info")
        response.raise_for_status()
        return _as_object_info(response.json()), base_url


def _derived_ws_url(base_url: str) -> str:
    """由 HTTP 地址推导 WebSocket 地址（与 ``ComfyUIProvider.ws_url`` 同规则）。"""
    parts = urlsplit(base_url)
    scheme = "wss" if parts.scheme == "https" else "ws"
    return f"{scheme}://{parts.netloc}{parts.path.rstrip('/')}/ws"


def _ws_auth_headers(provider: object) -> dict[str, str]:
    """取 WebSocket 握手要带的鉴权头（与 ``ComfyUIProvider.auth_headers`` 同源）。

    必须与真实链路一致：``ComfyUIProvider._ws_kwargs()`` 在配置了
    ``COMFYUI_API_KEY`` 时会给 ``websockets.connect`` 传 ``additional_headers``。
    体检若漏传，云端会出现「HTTP ``/object_info`` 通了、``/ws`` 401/403」的假黄灯，
    作者会被误导去排查端口与反向代理——这比直接报错更浪费时间。

    只返回字段本身，**绝不回显**任何 Key 内容（说明文案里也只写「已携带鉴权头」）。
    任何取值异常都退化为「无鉴权」，交由 HTTP 探针给出真正的可达性结论。
    """
    try:
        headers = getattr(provider, "auth_headers", None)
    except Exception:  # noqa: BLE001 - 属性计算异常按「无鉴权」处理
        return {}
    if not isinstance(headers, dict):
        return {}
    return {
        str(name): str(value)
        for name, value in headers.items()
        if str(name).strip() and str(value).strip()
    }


async def _probe_websocket(
    ws_url: str,
    *,
    timeout: float = 5.0,
    auth_headers: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """尝试一次 WebSocket 握手（连上即关），返回 (是否可用, 说明)。

    为什么要真连一次：ComfyUI 的进度推送走 ``/ws``，云端常见故障是「HTTP 反代通了
    但 WS 端口没放行」——只看 URL 形态永远发现不了，作者会在生成任务里卡在
    「进度条不动」而拿不到任何错误。握手成功后立刻关闭，不订阅任何消息、不占连接。

    任何异常都只返回 ``False`` + 说明，绝不抛出：WS 不通属于**降级**（进度推送失效，
    任务仍可跑完，只是看不到实时进度），由调用方判为黄灯而不是红灯。
    """
    #: 仅在确实配置了凭据时才附加鉴权头：无鉴权场景的握手参数与改造前逐字节一致。
    connect_kwargs: dict = {}
    auth_note = ""
    if auth_headers:
        connect_kwargs["additional_headers"] = dict(auth_headers)
        auth_note = "，已携带 Bearer 鉴权头"
    try:
        async with websockets.connect(
            ws_url,
            open_timeout=timeout,
            close_timeout=timeout,
            max_size=None,
            **connect_kwargs,
        ):
            return True, f"握手成功（{ws_url}{auth_note}）"
    except Exception as exc:  # noqa: BLE001 - 网络/DNS/协议异常都算「WS 不可用」
        return False, f"握手失败（{ws_url}{auth_note}）：{type(exc).__name__}: {exc}"


def _image_weight_requirements(profile: dict) -> list[dict]:
    """按图像架构族列出**必需的图像权重**（loader / 字段 / 文件名 / 中文名）。"""
    family = str(profile.get("image_family") or "")
    image_model = str(profile.get("image_model") or "").strip()
    filename = image_model.rsplit(":", 1)[-1] if ":" in image_model else image_model
    if family == "sd15_lcm":
        return [
            {
                "loader": "CheckpointLoaderSimple", "field": "ckpt_name",
                "name": filename, "label": "图像底模（SD1.5 动漫 checkpoint）",
            },
            {
                "loader": "LoraLoader", "field": "lora_name",
                "name": "lcm-lora-sdv1-5.safetensors", "label": "LCM 加速 LoRA",
            },
        ]
    if family in ("sdxl", "sdxl_turbo", "sd15"):
        return [{
            "loader": "CheckpointLoaderSimple", "field": "ckpt_name",
            "name": filename, "label": "图像底模（checkpoint）",
        }]
    if family == "z_image":
        is_gguf = image_model.startswith("gguf:")
        return [
            {
                "loader": "UnetLoaderGGUF" if is_gguf else "UNETLoader",
                "field": "unet_name",
                "name": filename,
                "label": "图像 UNET（Z-Image）",
            },
            {
                "loader": "CLIPLoader", "field": "clip_name",
                "name": CLIP_MODEL_LIGHT if is_gguf else CLIP_MODEL,
                "label": "图像文本编码器（Qwen3）",
            },
            {
                "loader": "VAELoader", "field": "vae_name",
                "name": VAE_MODEL, "label": "图像 VAE（Z-Image AE）",
            },
        ]
    return []  # pragma: no cover - profile_issues 已提前拦截未知架构


def _image_required_nodes(profile: dict) -> list[str]:
    """按图像架构族列出必需的 ComfyUI 节点（与工作流图逐节点对应）。"""
    family = str(profile.get("image_family") or "")
    nodes = list(_IMAGE_FAMILY_NODES.get(family, ()))
    if family == "z_image":
        image_model = str(profile.get("image_model") or "")
        unet_node = "UnetLoaderGGUF" if image_model.startswith("gguf:") else "UNETLoader"
        nodes.insert(0, unet_node)
    return nodes


def _video_requirements(profile: dict) -> tuple[list[str], list[dict]]:
    """解析当前 Profile 的视频档案，返回 (必需节点, 必需权重)。

    视频档案的节点清单来自 ``VIDEO_WORKFLOW_TEMPLATES``（模板即契约）；权重来自
    ``video_model``（档案已把权重名 / 编码器 / VAE / CLIP Vision 全部显式登记，
    因此这里不做任何「没登记就用默认值」的兜底——那是最隐蔽的静默降级）。
    """
    from app.services import workflow_service

    video = profile.get("video_model") or {}
    template_name = str(video.get("workflow_template") or "")
    template = workflow_service.VIDEO_WORKFLOW_TEMPLATES.get(template_name)
    if template is None:
        raise ValueError(
            f"视频工作流模板 {template_name or '（空）'} 未在 "
            "workflow_service.VIDEO_WORKFLOW_TEMPLATES 登记；"
            "请在 VIDEO_MODEL_CATALOG 该档案里填写已登记的模板名"
        )
    nodes = list(template.get("nodes") or ())
    weights: list[dict] = []
    model_name = str(video.get("model_name") or "").strip()
    if model_name:
        weights.append({
            "loader": str(video.get("model_loader") or "CheckpointLoaderSimple"),
            "field": str(video.get("model_input") or "ckpt_name"),
            "name": model_name,
            "label": f"视频模型权重（{video.get('label') or video.get('model_id') or '视频档案'}）",
        })
    clip_name = str(video.get("clip_name") or "").strip()
    if clip_name:
        weights.append({
            "loader": "CLIPLoader", "field": "clip_name",
            "name": clip_name, "label": "视频文本编码器",
        })
    for key, loader, label in (
        ("vae_name", "VAELoader", "视频 VAE 权重"),
        ("clip_vision_name", "CLIPVisionLoader", "视频 CLIP Vision 权重"),
    ):
        value = str(video.get(key) or "").strip()
        if value:
            weights.append({
                "loader": loader, "field": {"vae_name": "vae_name"}.get(key, "clip_vision_name"),
                "name": value, "label": label,
            })
    return nodes, weights


def _dedupe_weights(weights: list[dict]) -> list[dict]:
    """按 (loader, 字段, 文件名) 去重：图像与视频可能共用同一份文本编码器。

    不去重会让同一个缺失文件在报告里出现两次，作者会误以为缺两个文件。
    """
    seen: set[tuple[str, str, str]] = set()
    unique: list[dict] = []
    for entry in weights:
        key = (entry["loader"], entry["field"], entry["name"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(entry)
    return unique


# ------------------------------------------------------------------ 各维度探针


def _check_profile(profile_id: str | None) -> tuple[dict, dict | None]:
    """探针 1：Profile 自检（未知档位 / 字段缺失 / 参数越界一律红灯）。"""
    requested = (profile_id or "").strip() or str(getattr(settings, "profile_name", "") or "")
    try:
        resolved = profiles.resolve_profile(profile_id)
    except Exception as exc:  # noqa: BLE001 - HTTPException/KeyError 都要翻译成可读红灯
        detail = getattr(exc, "detail", None) or str(exc)
        return (
            _item(
                "profile_config", CATEGORY_PROFILE, "算力 / 模型 Profile", STATUS_ERROR,
                "Profile 解析失败，无法确定本次出片用的成套模型",
                detail=str(detail),
                fix_hint=(
                    "在 backend/.env 里把 PROFILE_NAME 改成已登记档位（可选："
                    + "、".join(profiles.PROFILE_CATALOG)
                    + "），或执行 `python -m app.cli.preflight --profile local_dev` 逐项确认"
                ),
                missing_items=[f"Profile：{requested or '（空）'}"],
            ),
            None,
        )

    name = str(resolved.get("name") or requested)
    video = resolved.get("video_model") or {}
    size = resolved.get("video_size") or (0, 0)
    detail = "\n".join((
        f"档位：{name}（{resolved.get('label')}，tier={resolved.get('tier')}）",
        f"图像模型：{resolved.get('image_model')}（架构 {resolved.get('image_family')}）",
        f"视频模型：{video.get('model_id')} / {video.get('architecture')} / "
        f"{video.get('model_name')} / {video.get('sampler')} {video.get('steps')} 步",
        f"视频生成规格：{size[0]}×{size[1]} @ {resolved.get('video_fps')}fps",
        f"成片交付规格：{resolved.get('width')}×{resolved.get('height')} @ {resolved.get('fps')}fps",
        f"大模型：{resolved.get('llm_provider')} / {resolved.get('llm_model')}",
    ))
    return (
        _item(
            "profile_config", CATEGORY_PROFILE, "算力 / 模型 Profile", STATUS_OK,
            f"Profile 自检通过：{resolved.get('label') or name}",
            detail=detail,
        ),
        resolved,
    )


def _check_storage() -> dict:
    """探针 2：四个存储作用域的可写性（写 → 读回 → 删除，全经存储抽象）。

    必须走 :func:`get_storage` 而不是直接 ``open()``：存储后端将来可能换成对象
    存储，体检要验证的正是「当前后端能否落盘」，绕过抽象就测了个假的东西。
    探针文件放在各作用域根下**按作用域隔离**的 ``.preflight/<scope>_<token>/``
    子目录里，验证后立即删除；共享的 ``.preflight`` 父目录**仅在已空时**才 rmdir，
    因此既不留残渣，也不会误删并发体检（或上一次残留）留在里面的东西。
    """
    backend_name = storage_backend_name()
    lines: list[str] = []
    missing: list[str] = []
    for scope, label in _STORAGE_SCOPES:
        try:
            storage = get_storage(scope)
            root = getattr(storage, "root", None)
            token = uuid.uuid4().hex[:12]
            #: 探针目录**按作用域 + 本次调用隔离**：四个作用域可能共享同一个根（例如把
            #: media / temp / output 都挂在一个卷上），并发体检（设置页请求与 CI 同时跑）
            #: 时若都写同一个 ``.preflight/`` 前缀，先结束的那个会把目录整个删掉，另一个
            #: 的 ``read_text`` 立刻 ``FileNotFoundError`` → 报出「作用域不可写」的**假红灯**，
            #: 把人骗去查权限与磁盘。因此这里用唯一子目录，并且只清理自己那一份。
            probe_dir = f"{PREFLIGHT_PROBE_ROOT}/{scope}_{token}"
            probe_key = f"{probe_dir}/probe.txt"
            payload = f"preflight:{scope}:{token}"
            try:
                storage.write_text(probe_key, payload)
                read_back = storage.read_text(probe_key)
                if read_back != payload:
                    raise OSError("写入后读回内容不一致")
            finally:
                # 成功或失败都必须清理：体检是只读诊断，不得在作者目录里留残渣。
                # 只（递归）删本次探针文件与它独占的子目录，**绝不**对共享的
                # ``.preflight`` 父目录用 ``delete``（那对目录是 rmtree，会误伤
                # 并发体检的其他人）；父目录的收尾见下方「仅空目录才 rmdir」。
                # 清理动作本身的异常绝不可改变「是否可写」的结论。
                for target in (probe_key, probe_dir):
                    try:
                        storage.delete(target)
                    except Exception:  # noqa: BLE001 - 清理失败不影响可写性判定
                        pass
                # 自己那份删完后，若共享的 ``.preflight`` 目录已经空了就顺手收掉：
                # 只对**空目录**做 rmdir（非递归），能删掉说明没有别人的东西，
                # 既不在作者的四个业务目录里留下空壳，也不会像 rmtree 那样误伤
                # 并发体检（目录非空时 rmdir 抛 OSError，被下面的 except 吞掉）。
                try:
                    parent = storage.path(PREFLIGHT_PROBE_ROOT)
                    if parent.is_dir() and not any(parent.iterdir()):
                        parent.rmdir()
                except Exception:  # noqa: BLE001 - 清理失败不影响可写性判定
                    pass
            lines.append(f"{label}（{scope}）：可写 · 根目录 {root}")
        except Exception as exc:  # noqa: BLE001 - 权限/只读/后端异常统一红灯
            lines.append(f"{label}（{scope}）：不可写 · {type(exc).__name__}: {exc}")
            missing.append(f"{scope} 作用域不可写")

    if missing:
        return _item(
            "storage_writable", CATEGORY_STORAGE, "存储作用域可写性", STATUS_ERROR,
            f"有 {len(missing)} 个存储作用域不可写，导出与落盘必然失败",
            detail=f"存储后端：{backend_name}\n" + "\n".join(lines),
            fix_hint=(
                "请检查各作用域根目录的权限与剩余磁盘空间；"
                "媒体根目录由 data/ 决定、成片目录由 deliverables/ 决定、"
                "剧本 JSON 由 output/ 决定（均可用测试/运维脚本重定向）。"
                "云端部署时确认挂载卷可写且未被只读挂载"
            ),
            missing_items=missing,
        )
    return _item(
        "storage_writable", CATEGORY_STORAGE, "存储作用域可写性", STATUS_OK,
        f"4 个存储作用域均可写（后端：{backend_name}）",
        detail=f"存储后端：{backend_name}\n" + "\n".join(lines),
    )


def _check_ffmpeg_and_font() -> dict:
    """探针 3：FFmpeg / ffprobe 可用性与中文字体（缺字体为 **warn**）。

    缺字体属于「合法但影响体验」的降级：导出会改挂外挂 ``.srt``、成片无烧录字幕。
    按项目红线，这种降级不阻断流程，但必须显式暴露给作者，因此这里判黄并写明代价。
    """
    missing: list[str] = []
    lines: list[str] = []
    status = STATUS_OK
    summary = "FFmpeg 与中文字体均可用，可烧录字幕"

    try:
        info = ffmpeg_provider.ensure_available()
        lines.append(f"ffmpeg：{info.get('ffmpeg')}（{info.get('version') or '版本未知'}）")
        lines.append(f"ffprobe：{info.get('ffprobe')}")
    except Exception as exc:  # noqa: BLE001 - FFmpegUnavailable/OSError 均须红灯
        status = STATUS_ERROR
        summary = "缺少 FFmpeg / ffprobe，无法合成整集成片"
        lines.append(f"ffmpeg 探测失败：{exc}")
        missing.append("ffmpeg 或 ffprobe 可执行文件")

    font = ""
    try:
        font = ffmpeg_provider.resolve_subtitle_font() or ""
    except Exception as exc:  # noqa: BLE001 - 字体探测异常不应吞掉报告
        lines.append(f"字体探测异常：{exc}")
        font = ""

    if font:
        lines.append(f"中文字体：{font}")
    else:
        missing.append("可用中文字体（FFMPEG_SUBTITLE_FONT 或系统 Noto Sans CJK）")
        lines.append(
            "中文字体：未找到。字幕将**无法烧录**，整集导出会显式降级为外挂 .srt 文件"
            "（成片画面无字幕，播放器可加载该文件）"
        )
        if status == STATUS_OK:
            status = STATUS_WARN
            summary = "缺少中文字体：字幕不能烧录，导出将降级为外挂 .srt"

    fix_hint = ""
    if status == STATUS_ERROR:
        fix_hint = (
            "macOS 执行 `brew install ffmpeg`；Ubuntu 执行 `apt install ffmpeg`；"
            "或在 backend/.env 设置 FFMPEG_BIN / FFMPEG_PROBE_BIN 指向可执行文件"
        )
    elif status == STATUS_WARN:
        fix_hint = (
            "安装中文字体后重试即可恢复烧录字幕：Ubuntu 执行 `apt install fonts-noto-cjk`，"
            "或在 backend/.env 设置 FFMPEG_SUBTITLE_FONT=/path/to/NotoSansCJK-Regular.ttc"
        )

    return _item(
        "ffmpeg_and_font", CATEGORY_MEDIA, "FFmpeg 与中文字体", status,
        summary, detail="\n".join(lines), fix_hint=fix_hint, missing_items=missing,
    )


def _deepseek_key() -> str:
    """取 DeepSeek Key（环境变量优先，再读 Settings；仅用于内部判空/探测）。"""
    raw: object = (
        os.getenv("DEEPSEEK_API_KEY")
        or os.getenv("MANHUA_DEEPSEEK_API_KEY")
        or getattr(settings, "deepseek_api_key", "")
        or ""
    )
    if hasattr(raw, "get_secret_value"):
        raw = raw.get_secret_value()
    return str(raw).strip()


def _non_secret_fingerprint(secret: str) -> str:
    """密钥的**脱敏**描述：只给长度与前后是否空白，绝不回显任何字符。

    连前 4 位都不输出：部分服务商的 Key 前缀即租户标识，属于敏感信息。
    """
    return f"已配置（{len(secret)} 字符，已脱敏）"


async def _probe_deepseek(key: str) -> tuple[str, str]:
    """探测 DeepSeek 连通性：返回 (status, 说明)。401/403 视为配置错误。"""
    base = (getattr(settings, "deepseek_base_url", "") or "https://api.deepseek.com").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{base}/models", headers={"Authorization": f"Bearer {key}"}
            )
    except Exception as exc:  # noqa: BLE001 - 离线/超时/DNS 失败均为网络性 warn
        return STATUS_WARN, f"连通性探测失败（{type(exc).__name__}），网络恢复后重试即可"
    code = int(getattr(response, "status_code", 0) or 0)
    if code == 200:
        return STATUS_OK, f"连通性正常（{base}）"
    if code in (401, 403):
        return STATUS_ERROR, f"鉴权被拒绝（HTTP {code}）：Key 无效或已过期，请更换 DEEPSEEK_API_KEY"
    return STATUS_WARN, f"探测返回 HTTP {code}，服务可能临时不可用，稍后重试"


def _ollama_tags_url() -> str:
    """由 ``settings.ollama_url``（``/api/chat``）推导 ``/api/tags`` 探测地址。"""
    parts = urlsplit(str(getattr(settings, "ollama_url", "") or "http://localhost:11434/api/chat"))
    path = parts.path or "/api/chat"
    if path.endswith("/api/chat"):
        path = path[: -len("/api/chat")] + "/api/tags"
    elif path.endswith("/chat"):
        path = path[: -len("/chat")] + "/tags"
    else:  # pragma: no cover - 非常规配置，退化为 /api/tags
        path = "/api/tags"
    return f"{parts.scheme or 'http'}://{parts.netloc}{path}"


#: Ollama 探测结论（结构化）：状态 + 说明 + 精确缺失项 + 是否「服务在线」。
#:
#: 刻意不用裸 ``(status, note)`` 元组：缺模型时上游必须把模型名写进
#: ``missing_items``、并给出可复制的 ``ollama pull <model>``，元组塞不下这些信息，
#: 只能在上游重新解析自己生成的文案（脆弱且容易漏）。
class OllamaProbe(TypedDict):
    status: str
    note: str
    missing: list[str]
    #: 机器可读的**唯一原因码**：上游据此选择修复指令，绝不靠解析自己写的文案
    #: （子串会重叠：「Ollama 模型」也出现在「未指定模型」的说明里）。
    reason: str


#: ``OllamaProbe.reason`` 的合法取值。
OLLAMA_REASON_OK = "ok"
OLLAMA_REASON_SERVICE_DOWN = "service_down"
OLLAMA_REASON_HTTP_ERROR = "http_error"
OLLAMA_REASON_UNREADABLE_TAGS = "unreadable_tags"
OLLAMA_REASON_MODEL_MISSING = "model_missing"
OLLAMA_REASON_MODEL_UNSPECIFIED = "model_unspecified"


async def _probe_ollama(model: str) -> OllamaProbe:
    """探测本地 Ollama：**连通 + 目标模型真的已 pull** 才算绿。

    三类结论必须严格区分（混为一谈会让新手拿到假绿灯）：
        * 连不上 → ``warn``（未 ``ollama serve`` 或端口不对）；
        * 连上但 ``/api/tags`` 解析不出可用清单（含空 ``{"models": []}``，
          即「刚装好 Ollama、一个模型都没拉」）→ ``warn`` + 精确 ``ollama pull``；
        * 连上且清单里有目标模型 → ``ok``。
    """
    url = _ollama_tags_url()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url)
    except Exception as exc:  # noqa: BLE001 - 离线/超时/DNS 均属「服务没起来」
        return {
            "status": STATUS_WARN,
            "note": (
                f"无法连接本地 Ollama（{type(exc).__name__}）：请先启动 `ollama serve`，"
                f"探测地址 {url}"
            ),
            "missing": [f"本地 Ollama 服务（{url}）"],
            "reason": OLLAMA_REASON_SERVICE_DOWN,
        }
    code = int(getattr(response, "status_code", 0) or 0)
    if code != 200:
        return {
            "status": STATUS_WARN,
            "note": f"Ollama 返回 HTTP {code}（地址 {url}），请检查服务状态",
            "missing": [f"本地 Ollama 服务（{url}，HTTP {code}）"],
            "reason": OLLAMA_REASON_HTTP_ERROR,
        }

    #: 解析结果与「清单为空」必须分开记：``names`` 为空既可能是 JSON 解析失败，
    #: 也可能是刚装好 Ollama 还没 pull 任何模型——前者是异常，后者是新手最常见
    #: 的就绪前状态，两者都必须判黄（而不是「模型可用」的绿灯）。
    names: list[str] = []
    parse_error = ""
    try:
        payload = response.json()
        for entry in (payload or {}).get("models") or ():
            name = str((entry or {}).get("name") or "").strip()
            if name:
                names.append(name)
    except Exception as exc:  # noqa: BLE001 - 解析失败要如实报告，不能当成「无模型」
        parse_error = f"{type(exc).__name__}: {exc}"

    target = (model or "").strip()
    if target and any(
        item == target or item.startswith(target + ":") for item in names
    ):
        return {
            "status": STATUS_OK,
            "note": f"Ollama 在线（{url}），模型 {target} 可用",
            "missing": [],
            "reason": OLLAMA_REASON_OK,
        }

    installed = f"已安装：{'、'.join(names[:5])}" if names else "当前一个模型都没有"
    if parse_error:
        return {
            "status": STATUS_WARN,
            "note": (
                f"Ollama 在线（{url}）但模型清单无法解析（{parse_error}），"
                "无法确认模型是否已安装；请执行 `ollama list` 人工确认"
            ),
            "missing": [f"可读的 /api/tags 响应（{url}）"]
            + ([f"模型 {target}"] if target else []),
            "reason": OLLAMA_REASON_UNREADABLE_TAGS,
        }
    if not target:
        return {
            "status": STATUS_WARN,
            "note": f"Ollama 在线（{url}），但 Profile / 配置未指定模型名",
            "missing": ["Profile 的 llm_model（Ollama 模型名）"],
            "reason": OLLAMA_REASON_MODEL_UNSPECIFIED,
        }
    return {
        "status": STATUS_WARN,
        "note": (
            f"Ollama 在线但未安装模型 {target}：请执行 `ollama pull {target}`（{installed}）"
        ),
        #: 精确缺失项：写进 missing_items 前端/终端才能一眼看到「到底缺哪个模型」。
        "missing": [f"Ollama 模型 {target}（修复：`ollama pull {target}`）"],
        "reason": OLLAMA_REASON_MODEL_MISSING,
    }


def _check_llm_config(profile: dict) -> dict:
    """探针 4：LLM 配置是否可用（**只判空/判占位，绝不回显任何密钥**）。"""
    provider = str(profile.get("llm_provider") or "").strip() or str(settings.llm_provider or "")
    model = str(profile.get("llm_model") or "").strip() or str(settings.model or "")
    if provider == "deepseek":
        key = _deepseek_key()
        if not key:
            return _item(
                "llm_config", CATEGORY_LLM, "大模型配置", STATUS_ERROR,
                "未配置 DeepSeek API Key，剧本与设定阶段必然失败",
                detail=f"Provider：deepseek · 模型：{model} · Key：未配置",
                fix_hint=(
                    "在 backend/.env 写入 DEEPSEEK_API_KEY=（你的 Key），"
                    "或改用本地档 PROFILE_NAME=local_dev（走 Ollama，无需云端 Key）"
                ),
                missing_items=["环境变量 DEEPSEEK_API_KEY"],
            )
        if _looks_like_placeholder(key):
            return _item(
                "llm_config", CATEGORY_LLM, "大模型配置", STATUS_ERROR,
                "DeepSeek API Key 仍是占位符，等同于未配置",
                detail=f"Provider：deepseek · 模型：{model} · Key：{_non_secret_fingerprint(key)}",
                fix_hint="把 backend/.env 里的 DEEPSEEK_API_KEY 换成真实 Key（当前值是示例占位符）",
                missing_items=["有效的 DEEPSEEK_API_KEY（当前为占位符）"],
            )
        return _item(
            "llm_config", CATEGORY_LLM, "大模型配置", STATUS_OK,
            f"DeepSeek 配置就绪（{model}）",
            detail=(
                f"Provider：deepseek · 模型：{model} · Key：{_non_secret_fingerprint(key)}\n"
                f"接口地址：{getattr(settings, 'deepseek_base_url', '')}"
            ),
        )
    if provider == "ollama":
        url = _ollama_tags_url()
        return _item(
            "llm_config", CATEGORY_LLM, "大模型配置", STATUS_OK,
            f"Ollama 本地配置就绪（{model}）",
            detail=(
                f"Provider：ollama · 模型：{model}\n"
                f"推理地址：{getattr(settings, 'ollama_url', '')}\n"
                f"探测地址：{url}（无需 API Key）"
            ),
        )
    return _item(  # pragma: no cover - profile_issues 已拦截未知 provider
        "llm_config", CATEGORY_LLM, "大模型配置", STATUS_ERROR,
        f"未知的 LLM 提供商：{provider or '（空）'}",
        detail=f"Provider：{provider or '（空）'} · 模型：{model}",
        fix_hint="把 Profile 的 llm_provider 改成 deepseek 或 ollama",
        missing_items=[f"合法 llm_provider（当前：{provider or '空'}）"],
    )


#: Ollama 原因码 -> 修复指令（``{model}`` 占位由调用方填充）。
#:
#: 用「码 -> 文案」表而不是 if/elif 猜文案：新增原因码时漏配会退化成通用提示，
#: 而不是让用户去重启一个其实正常的服务。
_LLM_WARN_FIX_HINTS: dict[str, str] = {
    OLLAMA_REASON_MODEL_MISSING: (
        "执行 `ollama pull {model}` 拉取模型后重跑体检（服务已在运行，无需重启）"
    ),
    OLLAMA_REASON_MODEL_UNSPECIFIED: (
        "在 Profile（或 backend/.env 的 MODEL=qwen3:4b）里填写 Ollama 模型名后重跑体检"
    ),
    OLLAMA_REASON_UNREADABLE_TAGS: (
        "执行 `ollama list` 确认本地模型清单是否可读；"
        "必要时升级 Ollama（`brew upgrade ollama`）后重跑体检"
    ),
    OLLAMA_REASON_SERVICE_DOWN: (
        "先启动本地 Ollama（`ollama serve`）并确认 OLLAMA_URL 指向它，然后重跑体检；"
        "无网环境可加 --skip-llm-network 只看配置项"
    ),
    OLLAMA_REASON_HTTP_ERROR: (
        "检查 Ollama 服务日志与 OLLAMA_URL 是否指向正确端口（默认 11434）后重跑体检"
    ),
}


async def _check_llm_runtime(profile: dict, *, probe_llm_network: bool) -> dict:
    """探针 4（续）：LLM 连通性。离线/超时为 **warn**，鉴权失败为 **error**。

    刻意与「配置」分开：配置缺失/占位符一定跑不通 → 红；网络不通只是「现在连不上」，
    可能只是断网或服务未启动 → 黄，并在提示里给出重启命令。
    """
    base_item = _check_llm_config(profile)
    if base_item["status"] == STATUS_ERROR:
        return base_item
    if not probe_llm_network:
        return {
            **base_item,
            "detail": base_item["detail"] + "\n连通性探测：已跳过（--skip-llm-network / check_llm_network=false）",
        }

    provider = str(profile.get("llm_provider") or "").strip() or str(settings.llm_provider or "")
    model = str(profile.get("llm_model") or "").strip() or str(settings.model or "")
    #: `probe_missing` 让「缺哪个模型」这类**运行时**缺失项也能写进 missing_items：
    #: 只把结论塞进 summary，前端列表与 CI 摘要就看不到精确缺口。
    probe_missing: list[str] = []
    #: 机器可读的原因码（仅 Ollama 探针提供）：修复指令按码分派，不解析文案。
    probe_reason = ""
    if provider == "deepseek":
        status, note = await _probe_deepseek(_deepseek_key())
    elif provider == "ollama":
        result = await _probe_ollama(model)
        status, note = result["status"], result["note"]
        probe_missing = list(result["missing"])
        probe_reason = str(result.get("reason") or "")
    else:  # pragma: no cover - 上面已红灯返回
        return base_item

    merged_status = STATUS_ERROR if STATUS_ERROR in (base_item["status"], status) else status
    summary = base_item["summary"] if merged_status == STATUS_OK else note
    fix_hint = ""
    if merged_status == STATUS_WARN:
        # 修复指令必须**只针对真实阻塞项**，且按 **reason 码**分派。
        # 绝不解析自己生成的文案：子串会重叠（「Ollama 模型」同时出现在
        # 「未指定模型」与「缺模型」的说明里），一旦文案微调就会静默走错分支。
        fix_hint = _LLM_WARN_FIX_HINTS.get(probe_reason, "")
        if probe_reason == OLLAMA_REASON_MODEL_MISSING:
            fix_hint = fix_hint.format(model=model)
        if not fix_hint:
            fix_hint = (
                "确认网络/代理可用（云端）后重跑体检；"
                "无网环境可加 --skip-llm-network 只看配置项"
            )
    elif merged_status == STATUS_ERROR:
        fix_hint = "更换 backend/.env 中的 DEEPSEEK_API_KEY 后重跑体检"
    return {
        **base_item,
        "status": merged_status,
        "summary": summary,
        "detail": base_item["detail"] + f"\n连通性：{note}",
        "fix_hint": fix_hint or base_item["fix_hint"],
        "missing_items": (
            base_item["missing_items"] + ["LLM 鉴权失败"] if merged_status == STATUS_ERROR
            else base_item["missing_items"] + probe_missing
        ),
    }


def _weight_options(object_info: dict, loader: str, field: str) -> list[str]:
    """从 ``/object_info`` 里读某个加载器的权重下拉清单。

    复用 ``ComfyUIProvider._models_from_object_info`` 的字段约定，保证体检看到的
    「可用权重」与真正提交工作流时读到的完全同源（两套读法迟早会分叉）。
    """
    try:
        return list(ComfyUIProvider._models_from_object_info(object_info, loader))
    except RuntimeError:
        # 节点存在但字段口径变了：拿不到清单就无法确认权重，按「未知」处理。
        try:
            raw = object_info[loader]["input"]["required"][field][0]
        except (KeyError, IndexError, TypeError):
            return []
        return list(raw) if isinstance(raw, list) else []


async def _check_comfyui_runtime(profile: dict, *, comfy_provider: object | None) -> dict:
    """探针 5：ComfyUI HTTP/WS 可达性 + 当前 Profile 所需节点与权重是否齐备。

    三项按顺序判定（先便宜后昂贵，也便于给出「哪一步就断了」的报告）：
        1. HTTP ``/object_info`` 是否可达（不可达直接红灯，后续无从核对）；
        2. 当前 Profile 工作流用到的**每一个节点**是否存在；
        3. 当前 Profile 需要的**每一个权重文件**是否在 ComfyUI 的下拉清单里。
    缺失项逐条点名（节点名 / 权重文件名），修复指令点名到目录与环境变量。
    """
    from app.services import workflow_service

    video = profile.get("video_model") or {}
    missing: list[str] = []
    lines: list[str] = []

    # ---- 0. 档案自身是否自洽（配置错时不必浪费一次远端往返）
    try:
        issues = workflow_service.video_compatibility_issues(video) if video else []
    except Exception as exc:  # noqa: BLE001 - 结构残缺时给出可读红灯而不是崩栈
        issues = [f"视频档案无法校验：{exc}"]
    if issues:
        return _item(
            "comfyui_runtime", CATEGORY_COMFYUI, "ComfyUI 运行时与依赖", STATUS_ERROR,
            "视频模型档案内部不兼容，提交后必然失败",
            detail="；".join(issues),
            fix_hint=(
                "按提示修正 Video 档案的架构 / 模板 / 编码器 type / 采样器 / 步数组合"
                "（app/services/workflow_service.py 的 VIDEO_MODEL_CATALOG）后重跑体检"
            ),
            missing_items=issues,
        )

    # ---- 1. HTTP 可达性
    #
    # ``http_injected``：「节点/权重核对」用了调用方注入的替身（离线单测常见形态）。
    # 此时 WS 也一并交给替身判定，而**不能**对替身的假地址启动真实握手——那会让
    # 「注入齐全依赖后应当是全绿」这一基本契约永远无法达成，反过来逼人伪造 WS 结果，
    # 属于更坏的静默降级。仅当走真实 HTTP 时才对真实端点做 WS 握手。
    http_injected = comfy_provider is not None
    try:
        object_info, base_url = await _fetch_object_info(comfy_provider)
    except Exception as exc:  # noqa: BLE001 - httpx 各类异常 + 响应格式错误
        return _item(
            "comfyui_runtime", CATEGORY_COMFYUI, "ComfyUI 运行时与依赖", STATUS_ERROR,
            "无法连接 ComfyUI，图像与视频生成必然失败",
            detail=(
                f"探测地址：{_provider_base_url(comfy_provider if comfy_provider is not None else ComfyUIProvider())}"
                "/object_info\n"
                f"错误：{type(exc).__name__}: {exc}"
            ),
            fix_hint=(
                "本机：先手动启动 ComfyUI（`cd ComfyUI && python main.py --listen 127.0.0.1 --port 8188`），"
                "体检不会代为拉起进程；云端：确认 COMFYUI_BASE_URL 可从本机访问且实例已开机"
            ),
            missing_items=["ComfyUI /object_info 可达"],
        )

    lines.append(f"HTTP：{base_url}/object_info 可达（{len(object_info)} 个节点）")
    status = STATUS_OK

    # ---- WS：真握手一次（连上即关）。WS 不通只影响「实时进度推送」，任务本身仍能
    # 跑完并产出成片，因此是**降级 → 黄灯**而非红灯；但必须显式写清代价，
    # 否则作者日后只看到「进度条不动」而无从判断是卡死还是本就如此。
    provider_obj = comfy_provider if comfy_provider is not None else ComfyUIProvider()
    ws_url = str(getattr(provider_obj, "ws_url", "") or "") or _derived_ws_url(base_url)
    ws_ok = False
    ws_note = ""
    #: 是否真的带上了鉴权头：决定 WS 失败时的修复文案往「鉴权」还是「端口」引导。
    #: 配了 Token 还失败时让用户去查端口，正是本次要修的误导方向。
    ws_auth_used = False
    if http_injected:
        # 注入替身：WS 由替身声明（默认视为可用），不发起真实握手。
        ws_ok = bool(getattr(provider_obj, "ws_available", True))
        ws_note = (
            f"握手成功（{ws_url}，注入的 ComfyUI 替身声明可用）"
            if ws_ok else f"替身声明不可用（{ws_url}）"
        )
    elif urlsplit(ws_url).scheme not in ("ws", "wss"):
        ws_note = f"地址形态异常（{ws_url}），应为 ws:// 或 wss://"
    else:
        # 鉴权头必须从**真实 Provider** 取：云端 ``COMFYUI_API_KEY`` 生效时，
        # ``/object_info`` 有 Bearer 头，``/ws`` 也必须带，否则必然 401/403 假黄灯。
        ws_headers = _ws_auth_headers(provider_obj)
        ws_auth_used = bool(ws_headers)
        ws_ok, ws_note = await _probe_websocket(ws_url, auth_headers=ws_headers)
    if ws_ok:
        lines.append(f"WebSocket：{ws_note}")
    else:
        status = STATUS_WARN
        lines.append(
            f"WebSocket：{ws_note}\n"
            "        → 影响：仅「实时生成进度」推送不可用，任务本身仍可跑完并产出成片"
        )

    # ---- 2. 节点
    try:
        video_nodes, video_weights = _video_requirements(profile)
        template_error = ""
    except ValueError as exc:
        video_nodes, video_weights, template_error = [], [], str(exc)
    if template_error:
        missing.append(f"未登记的视频工作流模板（{video.get('workflow_template') or '空'}）")
        lines.append(f"视频模板：{template_error}")

    required_nodes: list[str] = []
    for node in _image_required_nodes(profile) + video_nodes:
        if node not in required_nodes:
            required_nodes.append(node)
    missing_nodes = [node for node in required_nodes if node not in object_info]
    if missing_nodes:
        missing.extend(f"节点：{node}" for node in missing_nodes)
        lines.append("缺失节点：" + "、".join(missing_nodes))
    else:
        lines.append(f"节点：当前 Profile 所需 {len(required_nodes)} 个节点齐备")

    # ---- 3. 权重
    weights = _dedupe_weights(_image_weight_requirements(profile) + video_weights)
    #: 保留缺失权重的完整条目（而非只有一句描述）：修复指令需要按 loader 反查
    #: 应放入的目录与可用环境变量，只留字符串就得再解析一遍自己生成的文案。
    missing_entries: list[dict] = []
    for entry in weights:
        loader, field, name = entry["loader"], entry["field"], entry["name"]
        if loader not in object_info:
            # 加载节点本身缺失已经记入节点缺失，这里不重复报两次（否则作者会以为
            # 既缺节点又缺两份权重，实际只是同一个缺口）。
            continue
        options = _weight_options(object_info, loader, field)
        if name in options:
            lines.append(f"权重：{name} ✓（{loader}.{field}）")
        else:
            missing_entries.append(entry)
            lines.append(
                f"权重：{name} ✗（{loader}.{field}，应放入 "
                f"{_LOADER_DIRS.get(loader, 'models/')}）"
            )
    for entry in missing_entries:
        missing.append(
            f"权重：{entry['name']}（{entry['label']}，"
            f"{entry['loader']}.{entry['field']} → {_LOADER_DIRS.get(entry['loader'], 'models/')}）"
        )

    if missing_nodes or missing_entries or template_error:
        status = STATUS_ERROR
        hint_parts = []
        if missing_nodes:
            hint_parts.append(
                "安装缺失的自定义节点（ComfyUI Manager 搜索同名节点，或按模板说明安装 "
                "LTX-Video / VideoHelperSuite / ComfyUI_IPAdapter_plus / ComfyUI-GGUF）后重启 ComfyUI"
            )
        if missing_entries:
            dirs = sorted({_LOADER_DIRS.get(e["loader"], "models/") for e in missing_entries})
            envs = sorted({
                _LOADER_ENV_HINTS[e["loader"]]
                for e in missing_entries
                if _LOADER_ENV_HINTS.get(e["loader"])
            })
            hint = (
                f"把缺失权重放入 {('、'.join(dirs))} 后重启 ComfyUI"
                f"（缺失文件：{'、'.join(e['name'] for e in missing_entries)}）"
            )
            if envs:
                hint += f"；或已在别处的同名权重可用环境变量指向：{'、'.join(envs)}"
            manuals = sorted({
                _LOADER_MANUAL_HINTS[e["loader"]]
                for e in missing_entries
                if e["loader"] in _LOADER_MANUAL_HINTS
            })
            if manuals:
                hint += "；" + "；".join(manuals)
            hint_parts.append(hint)
        if template_error:
            hint_parts.append("在 VIDEO_MODEL_CATALOG 里把 workflow_template 改成已登记的模板名")
        return _item(
            "comfyui_runtime", CATEGORY_COMFYUI, "ComfyUI 运行时与依赖", STATUS_ERROR,
            (
                f"当前 Profile 依赖不全：缺 {len(missing_nodes)} 个节点、"
                f"缺 {len(missing_entries)} 份权重"
            ),
            detail="\n".join(lines),
            fix_hint="；".join(hint_parts),
            missing_items=missing,
        )

    #: 摘要必须与三色状态自洽：WS 不可用时若仍写「就绪」，终端与前端首行会
    #: 出现「⚠️ warn + 一切就绪」的自相矛盾，作者反而不知道该不该开工。
    if status == STATUS_WARN:
        summary = (
            f"ComfyUI 节点与权重齐备（{len(required_nodes)} 个节点、"
            f"{len(weights)} 份权重），但 WebSocket 不可用（实时进度降级）"
        )
    else:
        summary = f"ComfyUI 就绪：{len(required_nodes)} 个节点、{len(weights)} 份权重齐备"

    return _item(
        "comfyui_runtime", CATEGORY_COMFYUI, "ComfyUI 运行时与依赖", status,
        summary,
        detail="\n".join(lines),
        fix_hint=(
            (
                # 已带 Bearer 头仍失败：优先怀疑 Token 对 /ws 无效或被反代剥掉，
                # 而不是让作者去查端口（/object_info 已经通了，端口基本没问题）。
                f"WebSocket 不可用（{ws_note}）：本次握手已携带 COMFYUI_API_KEY 的 Bearer 头，"
                "HTTP /object_info 也通，因此优先检查「Token 是否对 /ws 同样有效」"
                "（部分反代只放行 HTTP 头、会剥掉 WS 升级请求的头）；"
                "其次确认 COMFYUI_WS_URL 指向的是同一实例。该问题只影响实时进度显示，不阻断出片"
                if ws_auth_used else
                f"WebSocket 不可用（{ws_note}）：云端请放行 WS 端口或在 backend/.env 设置 "
                "COMFYUI_WS_URL=ws(s)://host:port/ws；本机确认 ComfyUI 以 --listen 启动。"
                "该问题只影响实时进度显示，不阻断出片"
            )
            if status == STATUS_WARN else ""
        ),
    )


# ------------------------------------------------------------------ 对外入口


def _profile_summary(profile: dict | None, profile_id: str | None) -> dict:
    """报告头部的档位摘要（**不含任何密钥**，供前端直接展示）。"""
    if not profile:
        return {
            "profile_id": (profile_id or "").strip() or str(getattr(settings, "profile_name", "") or ""),
            "profile_label": "",
            "tier": "",
            "image_model": "",
            "video_model_id": "",
            "video_model_label": "",
            "delivery": "",
            "llm_provider": "",
            "llm_model": "",
        }
    video = profile.get("video_model") or {}
    size = profile.get("video_size") or (0, 0)
    return {
        "profile_id": profile.get("name") or ((profile_id or "").strip() or str(settings.profile_name or "")),
        "profile_label": profile.get("label") or "",
        "tier": profile.get("tier") or "",
        "image_model": profile.get("image_model") or "",
        "video_model_id": video.get("model_id") or "",
        "video_model_label": video.get("label") or "",
        "video_size": [size[0], size[1]],
        "video_fps": profile.get("video_fps") or 0,
        "delivery": f"{profile.get('width')}×{profile.get('height')}@{profile.get('fps')}fps",
        "llm_provider": profile.get("llm_provider") or "",
        "llm_model": profile.get("llm_model") or "",
    }


async def run_preflight(
    profile_id: str | None = None,
    *,
    probe_llm_network: bool = True,
    comfy_provider: object | None = None,
) -> dict:
    """执行完整体检，返回结构化绿/黄/红报告。

    参数：
        ``profile_id``       目标档位名；``None`` 表示按当前配置（``PROFILE_NAME``）。
        ``probe_llm_network`` 是否探测 LLM 连通性（无网环境关掉即可，配置项仍会检查）。
        ``comfy_provider``   可注入的 ComfyUI 探测对象（离线单测用）；``None`` 时用
                             真实 :class:`ComfyUIProvider`，且**不会自动拉起本地进程**。

    返回（字段口径与 API / CLI / 前端共用）::

        {
          "profile_id", "profile_label", "overall_status", "ready", "checked_at",
          "profile_summary", "checks": [CheckItem, ...],
          "counts": {"ok": n, "warn": n, "error": n}
        }

    ``overall_status`` 规则（三色，决定 CLI 退出码）：
        * 有任一 ``error`` → ``error``（``ready=False``，CLI 退出 1）；
        * 否则有 ``warn`` → ``warn``（``ready=True``，退出 0，报告里已写明降级代价）；
        * 否则 → ``ok``。
    """
    checks: list[dict] = []

    profile_item, resolved = _check_profile(profile_id)
    checks.append(profile_item)
    checks.append(_check_storage())
    checks.append(_check_ffmpeg_and_font())

    if resolved is None:
        # Profile 都没解析出来：后续两项无从按档位核对，但必须留下红灯记录，
        # 否则报告会「少了两个维度」而 overall 仍可能因为别的黄灯给出 ready=True。
        checks.append(_item(
            "llm_config", CATEGORY_LLM, "大模型配置", STATUS_ERROR,
            "未执行：Profile 无效，无法确定应使用哪个大模型",
            detail="请先修正算力 / 模型 Profile 后重跑体检",
            fix_hint="执行 `python -m app.cli.preflight --profile local_dev` 查看可用档位",
            missing_items=["有效的算力 / 模型 Profile"],
        ))
        checks.append(_item(
            "comfyui_runtime", CATEGORY_COMFYUI, "ComfyUI 运行时与依赖", STATUS_ERROR,
            "未执行：Profile 无效，无法确定需要哪些节点与权重",
            detail="请先修正算力 / 模型 Profile 后重跑体检",
            fix_hint="执行 `python -m app.cli.preflight --profile local_dev` 查看可用档位",
            missing_items=["有效的算力 / 模型 Profile"],
        ))
    else:
        checks.append(await _check_llm_runtime(resolved, probe_llm_network=probe_llm_network))
        checks.append(await _check_comfyui_runtime(resolved, comfy_provider=comfy_provider))

    counts = {
        STATUS_OK: sum(1 for item in checks if item["status"] == STATUS_OK),
        STATUS_WARN: sum(1 for item in checks if item["status"] == STATUS_WARN),
        STATUS_ERROR: sum(1 for item in checks if item["status"] == STATUS_ERROR),
    }
    if counts[STATUS_ERROR]:
        overall = STATUS_ERROR
    elif counts[STATUS_WARN]:
        overall = STATUS_WARN
    else:
        overall = STATUS_OK

    summary = _profile_summary(resolved, profile_id)
    return {
        "profile_id": summary["profile_id"],
        "profile_label": summary["profile_label"],
        "overall_status": overall,
        "ready": overall != STATUS_ERROR,
        "checked_at": _now(),
        "profile_summary": summary,
        "checks": checks,
        "counts": counts,
    }


def format_report_text(report: dict) -> str:
    """把报告渲染成终端可读文本（CLI 用；不含任何密钥，可直接贴给他人求助）。"""
    icons = {STATUS_OK: "✅ ok  ", STATUS_WARN: "⚠️  warn", STATUS_ERROR: "❌ error"}
    lines = [
        "AI Manhua Studio · 启动前环境体检（Preflight Doctor）",
        "=" * 64,
        f"档位：{report.get('profile_label') or '（未解析）'}"
        f"（{report.get('profile_id') or 'unknown'}）",
        f"结论：{icons.get(report.get('overall_status'), report.get('overall_status'))}"
        f" · 可开工：{'是' if report.get('ready') else '否'}",
        f"检查时间：{report.get('checked_at')}",
        "-" * 64,
    ]
    for item in report.get("checks") or []:
        lines.append(
            f"{icons.get(item.get('status'), item.get('status'))} [{item.get('label')}] "
            f"{item.get('summary')}"
        )
        detail = str(item.get("detail") or "").strip()
        for row in detail.splitlines():
            lines.append(f"        {row}")
        for missing in item.get("missing_items") or []:
            lines.append(f"        · 缺失：{missing}")
        hint = str(item.get("fix_hint") or "").strip()
        if hint:
            lines.append(f"        → 修复：{hint}")
    counts = report.get("counts") or {}
    lines.append("-" * 64)
    lines.append(
        f"汇总：ok {counts.get('ok', 0)} · warn {counts.get('warn', 0)} · "
        f"error {counts.get('error', 0)}"
    )
    return "\n".join(lines)


__all__ = [
    "CATEGORY_COMFYUI",
    "CheckItem",
    "CATEGORY_LLM",
    "CATEGORY_MEDIA",
    "CATEGORY_PROFILE",
    "CATEGORY_STORAGE",
    "STATUS_ERROR",
    "STATUS_OK",
    "STATUS_WARN",
    "STATUSES",
    "PREFLIGHT_PROBE_ROOT",
    "OLLAMA_REASON_HTTP_ERROR",
    "OLLAMA_REASON_MODEL_MISSING",
    "OLLAMA_REASON_MODEL_UNSPECIFIED",
    "OLLAMA_REASON_OK",
    "OLLAMA_REASON_SERVICE_DOWN",
    "OLLAMA_REASON_UNREADABLE_TAGS",
    "OllamaProbe",
    "format_report_text",
    "run_preflight",
]
