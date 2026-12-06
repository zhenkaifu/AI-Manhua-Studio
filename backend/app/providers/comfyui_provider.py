import asyncio
import contextlib
import json
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
import websockets

from app.core.config import DEFAULT_COMFYUI_BASE_URL, settings
from app.core.paths import PROJECT_ROOT
from app.providers.base import ImageProvider

UNET_MODEL = "z_image_turbo_bf16.safetensors"
CLIP_MODEL = "qwen_3_4b_fp8_mixed.safetensors"
CLIP_MODEL_LIGHT = "qwen_3_4b_fp4_mixed.safetensors"
VAE_MODEL = "z_image_ae.safetensors"
UPSCALE_MODEL = "RealESRGAN_x4plus_anime_6B.pth"
DEFAULT_MODEL_ID = "fast:sd15:AOM3A1_orangemixs.safetensors"

#: 「快速分镜 SD1.5 + LCM LoRA + IPAdapter」在本机磁盘上依赖的模型与节点文件。
_FAST_PROFILE_FILES = (
    "models/loras/lcm-lora-sdv1-5.safetensors",
    "models/ipadapter/ip-adapter-plus_sd15.safetensors",
    "models/clip_vision/CLIP-ViT-H-14-laion2B-s32B-b79K.safetensors",
    "custom_nodes/ComfyUI_IPAdapter_plus/__init__.py",
)
_FAST_PROFILE_LORA = "lcm-lora-sdv1-5.safetensors"
_FAST_PROFILE_NODES = ("IPAdapterUnifiedLoader", "IPAdapterAdvanced")

#: 指向这些主机时视为「本机 ComfyUI」，才允许后端自动拉起子进程。
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "0.0.0.0", ""})


def _video_catalog():
    """惰性取得视频模型档案目录。刻意不在模块顶层 import：``workflow_service``
    会连带加载 ORM 模型，而 ``providers/`` 不得在导入期引入数据库依赖。"""
    from app.services import workflow_service

    return workflow_service


class ComfyUIProvider(ImageProvider):
    """ComfyUI 图片/视频 Provider，地址与凭据全部来自 ``app.core.config``。

    未配置任何环境变量时默认连本机 ``http://127.0.0.1:8188``（行为与改造前一致）；
    在 ``backend/.env`` 设置 ``COMFYUI_BASE_URL`` 即可无缝切到云端 GPU 上的 ComfyUI。
    本类只封装外部协议：不读写数据库，也不感知业务流程。
    """

    name = "comfyui"

    def __init__(self):
        self._process: subprocess.Popen | None = None
        self._process_lock = asyncio.Lock()
        self._activity_lock = asyncio.Lock()
        self._active_requests = 0

    # ------------------------------------------------------------ 连接配置
    # 做成属性而非模块级常量：运行期可切换目标，测试也能直接替换，不会在
    # import 瞬间把环境变量「冻死」。
    @property
    def base_url(self) -> str:
        """ComfyUI HTTP 根地址（去掉结尾斜杠，避免拼出 ``//prompt``）。"""
        return (settings.comfyui_base_url or DEFAULT_COMFYUI_BASE_URL).strip().rstrip("/")

    @property
    def ws_url(self) -> str:
        """WebSocket 地址：优先显式配置，否则由 base_url 推导（https→wss）。

        会保留 base_url 的路径前缀，反代部署（如 ``https://host/comfy/``）下也能连对。
        """
        explicit = (settings.comfyui_ws_url or "").strip()
        if explicit:
            return explicit
        parts = urlsplit(self.base_url)
        scheme = "wss" if parts.scheme == "https" else "ws"
        path = (parts.path.rstrip("/") or "") + "/ws"
        return urlunsplit((scheme, parts.netloc, path, "", ""))

    @property
    def api_key(self) -> str:
        """可选 Bearer Token（仅内部使用：不写日志、不回传前端）。"""
        secret = settings.comfyui_api_key
        raw = secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret or "")
        return (raw or "").strip()

    @property
    def auth_headers(self) -> dict[str, str]:
        key = self.api_key
        return {"Authorization": f"Bearer {key}"} if key else {}

    @property
    def request_timeout(self) -> float:
        return max(1.0, float(settings.comfyui_request_timeout or 30.0))

    @property
    def job_timeout_seconds(self) -> int:
        """单个任务最长等待秒数；下限 60 秒，防止误配成 0 导致「提交即超时」。"""
        return max(60, int(settings.comfyui_job_timeout_seconds or 30 * 60))

    @property
    def comfyui_dir(self) -> Path:
        """本地 ComfyUI 安装目录（仅本机模式用于拉起进程、暂存图片）。"""
        configured = settings.comfyui_dir
        return Path(configured) if configured else PROJECT_ROOT / "ComfyUI"

    @property
    def is_local(self) -> bool:
        """目标是否为本机 ComfyUI：决定能否自动拉起进程、是否需要上传图片。

        必须同时满足「http(s) 协议」与「回环主机」。畸形地址（如漏写协议的
        ``pod:8188``）不会被误判成本机，从而绝不会悄悄拉起本地模型。
        """
        parts = urlsplit(self.base_url)
        if parts.scheme not in ("http", "https"):
            return False
        return (parts.hostname or "").lower() in _LOOPBACK_HOSTS

    def _client(self) -> httpx.AsyncClient:
        """统一构造 httpx 客户端：带上配置的超时与可选 Bearer 鉴权头。"""
        return httpx.AsyncClient(timeout=self.request_timeout, headers=self.auth_headers)

    def ws_endpoint(self, client_id: str) -> str:
        """拼出带 clientId 的 WebSocket 地址，兼容显式配置里已带 query 的情况。"""
        parts = urlsplit(self.ws_url)
        query = f"{parts.query}&clientId={client_id}" if parts.query else f"clientId={client_id}"
        return urlunsplit((parts.scheme, parts.netloc, parts.path or "/ws", query, ""))

    def _ws_kwargs(self) -> dict:
        """WebSocket 连接参数；仅在配置了 Token 时才附加鉴权头。"""
        return {"additional_headers": self.auth_headers} if self.auth_headers else {}

    # ------------------------------------------------------------ 输入文件交接
    def _input_dir(self) -> Path:
        """暂存待交给 ComfyUI 的图片：本机用 ``input/``，远程用固定的临时目录。"""
        if self.is_local:
            directory = self.comfyui_dir / "input"
        else:
            # 固定子目录：便于排查，也避免每次生成都堆出一个新临时目录。
            directory = Path(tempfile.gettempdir()) / "manhua-comfy-input"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    async def _publish_input(self, client: httpx.AsyncClient, local_path: Path, name: str) -> str:
        """把图片交给 ComfyUI 的 ``LoadImage`` 节点，返回其可用的文件名。

        本机：文件已落在 ``ComfyUI/input/``，直接用文件名（沿用原有行为）。
        云端：ComfyUI 看不到本机磁盘，改为调用标准 ``/upload/image`` 接口上传。
        """
        if self.is_local:
            return name
        with local_path.open("rb") as fp:
            response = await client.post(
                self.base_url + "/upload/image",
                files={"image": (name, fp, "application/octet-stream")},
                data={"overwrite": "true", "type": "input"},
            )
        if response.is_error:
            raise RuntimeError(
                f"上传图片到远程 ComfyUI 失败（HTTP {response.status_code}）：{response.text[:300]}"
            )
        payload = response.json()
        server_name = payload.get("name") or name
        subfolder = payload.get("subfolder") or ""
        return f"{subfolder}/{server_name}" if subfolder else server_name

    @contextlib.asynccontextmanager
    async def _keep_alive(self):
        async with self._activity_lock:
            self._active_requests += 1
        try:
            yield
        finally:
            async with self._activity_lock:
                self._active_requests -= 1

    async def _reachable(self, client: httpx.AsyncClient) -> bool:
        try:
            r = await client.get(self.base_url + "/", timeout=min(3.0, self.request_timeout))
            return r.status_code == 200
        except (httpx.HTTPError, httpx.InvalidURL):
            # 网络不可达 / DNS 失败 / 地址畸形都视为「不可用」，交给上层给出中文提示
            return False

    async def ensure_running(self, client: httpx.AsyncClient):
        """确保 ComfyUI 可用；只有本机地址才尝试拉起本地进程。

        远程地址绝不启动本地子进程：连不上就直接抛出可操作的中文错误，
        避免「配了云端地址却偷偷跑起本地模型」这种隐性行为。
        """
        scheme = urlsplit(self.base_url).scheme
        if scheme not in ("http", "https"):
            raise RuntimeError(
                f"COMFYUI_BASE_URL 必须以 http:// 或 https:// 开头，当前为：{self.base_url}。"
                "例如 http://127.0.0.1:8188 或 https://your-pod.example.com:8188。"
            )
        async with self._process_lock:
            if await self._reachable(client):
                return
            if not self.is_local:
                raise RuntimeError(
                    f"无法连接远程 ComfyUI：{self.base_url}。"
                    "请检查 COMFYUI_BASE_URL、网络连通性与 COMFYUI_API_KEY 是否正确。"
                )
            if not settings.comfyui_auto_start:
                raise RuntimeError(
                    f"本机 ComfyUI 未运行（{self.base_url}），且 COMFYUI_AUTO_START=false。"
                    "请手动启动 ComfyUI，或将 COMFYUI_AUTO_START 设为 true。"
                )
            if self._process is not None and self._process.poll() is not None:
                self._process = None
            if self._process is None:
                comfyui_dir = self.comfyui_dir
                log_dir = PROJECT_ROOT / "data" / "logs"
                log_dir.mkdir(parents=True, exist_ok=True)
                with (log_dir / "comfyui.log").open("a", encoding="utf-8") as log_stream:
                    self._process = subprocess.Popen(
                        [str(comfyui_dir / ".venv/bin/python"), "main.py"],
                        cwd=comfyui_dir,
                        stdout=log_stream,
                        stderr=subprocess.STDOUT,
                    )
            process = self._process
        for _ in range(60):
            if await self._reachable(client):
                return
            if process.poll() is not None:
                raise RuntimeError(
                    f"ComfyUI 启动失败，进程已退出（退出码 {process.returncode}）"
                )
            await asyncio.sleep(2)
        raise RuntimeError("ComfyUI 启动超时（120 秒）")

    async def stop_if_owned(self, force: bool = False) -> bool:
        """只关闭此 provider 自己启动且仍由其持有的 ComfyUI 进程。"""
        async with self._activity_lock:
            if self._active_requests and not force:
                return False
            async with self._process_lock:
                process = self._process
                if process is None:
                    return False
                if process.poll() is not None:
                    self._process = None
                    return False

                process.terminate()
                try:
                    await asyncio.wait_for(asyncio.to_thread(process.wait), timeout=10)
                except asyncio.TimeoutError:
                    process.kill()
                    await asyncio.to_thread(process.wait)
                finally:
                    if self._process is process:
                        self._process = None
                return True

    @staticmethod
    def _models_from_object_info(object_info: dict, loader: str) -> list[str]:
        try:
            model_input = {
                "UNETLoader": "unet_name",
                "UnetLoaderGGUF": "unet_name",
                "CLIPLoader": "clip_name",
                "CheckpointLoaderSimple": "ckpt_name",
                "LoraLoader": "lora_name",
                # Wan2.1 的独立 VAE 与 CLIP Vision：同样从 /object_info 的下拉取值，
                # 只有这样预检才查得到「云端装没装这两份权重」。
                "VAELoader": "vae_name",
                "CLIPVisionLoader": "clip_vision_name",
            }[loader]
            models = object_info[loader]["input"]["required"][model_input][0]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"ComfyUI 未提供 {loader} 可用模型列表") from exc
        if not isinstance(models, list):
            raise RuntimeError(f"ComfyUI 返回了无效的 {loader} 模型列表")
        return models

    @staticmethod
    def _model_spec(model_id: str) -> tuple[str, str]:
        if model_id.startswith("fast:sd15:"):
            return "sd15_lcm", model_id.rsplit(":", 1)[1]
        if model_id.startswith("checkpoint:"):
            parts = model_id.split(":", 2)
            if len(parts) == 3:
                _, family, filename = parts
            else:
                filename = model_id.removeprefix("checkpoint:")
                family = ComfyUIProvider._checkpoint_family(filename)
            if family not in ("sdxl", "sdxl_turbo", "sd15"):
                raise RuntimeError(f"不支持的 checkpoint 架构: {filename}")
            return family, filename
        if model_id.startswith(("unet:", "gguf:")):
            return "z_image", model_id.split(":", 1)[1]
        # Existing pending/retry jobs created before model profiles were added.
        return "z_image", model_id

    @staticmethod
    def _checkpoint_family(filename: str) -> str | None:
        normalized = filename.lower().replace("_", "-")
        compact = normalized.replace("-", "")
        if "sdxl" in compact and "turbo" in normalized:
            return "sdxl_turbo"
        if "sdxl" in normalized or "-xl" in normalized or "animagine" in normalized:
            return "sdxl"
        if any(token in normalized for token in ("aom", "anything", "sd15", "sd-1.5", "orangemix")):
            return "sd15"
        return None

    async def available_models(self) -> dict:
        async with self._keep_alive():
            async with self._client() as client:
                await self.ensure_running(client)
                responses = await asyncio.gather(
                    client.get(self.base_url + "/object_info/UNETLoader"),
                    client.get(self.base_url + "/object_info/CheckpointLoaderSimple"),
                    client.get(self.base_url + "/object_info/UnetLoaderGGUF"),
                )
                for response in responses:
                    response.raise_for_status()
                unets = self._models_from_object_info(responses[0].json(), "UNETLoader")
                checkpoints = self._models_from_object_info(
                    responses[1].json(), "CheckpointLoaderSimple"
                )
                gguf_info = responses[2].json()
                ggufs = self._models_from_object_info(gguf_info, "UnetLoaderGGUF") if gguf_info else []
                ggufs = [name for name in ggufs if name.lower().startswith(("z-image", "z_image"))]
        models = [
            {
                "id": f"unet:{name}",
                "name": name,
                "family": "z_image",
                "label": f"Z-Image · {name}",
                "reference_mode": "omni",
                "default_steps": 6,
            }
            for name in unets
        ]
        models.extend({
            "id": f"gguf:{name}",
            "name": name,
            "family": "z_image",
            "label": f"Z-Image 轻量 GGUF · {name}",
            "reference_mode": "omni",
            "default_steps": 4,
            "clip_model": CLIP_MODEL_LIGHT,
        } for name in ggufs)
        for name in checkpoints:
            family = self._checkpoint_family(name)
            if family is None:
                continue
            models.append({
                "id": f"checkpoint:{family}:{name}",
                "name": name,
                "family": family,
                "label": f"{'SDXL Turbo 快速' if family == 'sdxl_turbo' else 'SDXL' if family == 'sdxl' else 'SD 1.5'} · {name}",
                "reference_mode": "none",
                "default_steps": 4 if family == "sdxl_turbo" else 24,
            })
        fast_model_name = DEFAULT_MODEL_ID.rsplit(":", 1)[1]
        if fast_model_name in checkpoints and await self._fast_profile_ready(fast_model_name):
            models.insert(0, {
                "id": DEFAULT_MODEL_ID,
                "name": fast_model_name,
                "family": "sd15_lcm",
                "label": "快速分镜 · SD 1.5 LCM＋IPAdapter",
                "reference_mode": "ipadapter",
                "default_steps": 4,
            })
        default_model = next(
            (model["id"] for model in models if model["id"] == DEFAULT_MODEL_ID),
            models[0]["id"] if models else None,
        )
        return {"models": models, "default_model": default_model}

    async def _fast_profile_ready(self, fast_model_name: str) -> bool:
        """判断「快速分镜 SD1.5 LCM＋IPAdapter」的依赖是否齐备。

        本机看磁盘文件；云端看不到本机磁盘，改为询问 ComfyUI 自己有哪些资源。
        任何查询失败都视为不可用，避免给用户推荐一个点了就报错的模型。
        """
        if self.is_local:
            files = (f"models/checkpoints/{fast_model_name}", *_FAST_PROFILE_FILES)
            return all((self.comfyui_dir / relative).is_file() for relative in files)
        try:
            async with self._client() as client:
                lora_response = await client.get(self.base_url + "/object_info/LoraLoader")
                lora_response.raise_for_status()
                loras = self._models_from_object_info(lora_response.json(), "LoraLoader")
                if _FAST_PROFILE_LORA not in loras:
                    return False
                nodes_response = await client.get(self.base_url + "/object_info")
                nodes_response.raise_for_status()
                available_nodes = nodes_response.json()
        except (httpx.HTTPError, RuntimeError):
            return False
        return all(node in available_nodes for node in _FAST_PROFILE_NODES)

    def _build_workflow(
        self, prompt: str, negative: str, seed: int,
        width: int, height: int, steps: int, upscale: int = 1,
        reference_filenames: list[str] | None = None,
        model_name: str = DEFAULT_MODEL_ID,
    ) -> dict:
        family, filename = self._model_spec(model_name)
        is_gguf = model_name.startswith("gguf:")
        if family == "sd15_lcm":
            workflow = {
                "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": filename}},
                "2": {"class_type": "LoraLoaderModelOnly", "inputs": {
                    "model": ["1", 0], "lora_name": "lcm-lora-sdv1-5.safetensors", "strength_model": 1.0,
                }},
                "5": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
                "6": {"class_type": "CLIPTextEncode", "inputs": {"text": negative, "clip": ["1", 1]}},
                "7": {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
            }
            model_output = ["2", 0]
            if reference_filenames:
                workflow["20"] = {"class_type": "IPAdapterUnifiedLoader", "inputs": {
                    "model": ["2", 0], "preset": "PLUS (high strength)",
                }}
                model_output = ["20", 0]
                for i, fname in enumerate(reference_filenames[:3]):
                    load_id = str(30 + i)
                    apply_id = str(40 + i)
                    workflow[load_id] = {"class_type": "LoadImage", "inputs": {"image": fname}}
                    workflow[apply_id] = {"class_type": "IPAdapterAdvanced", "inputs": {
                        "model": model_output, "ipadapter": ["20", 1], "image": [load_id, 0],
                        "weight": (0.8, 0.55, 0.3)[i], "weight_type": "linear",
                        "combine_embeds": "concat", "start_at": 0.0, "end_at": 0.85,
                        "embeds_scaling": "V only",
                    }}
                    model_output = [apply_id, 0]
            workflow["8"] = {"class_type": "KSampler", "inputs": {
                "seed": seed, "steps": max(4, min(steps, 8)), "cfg": 1.5,
                "sampler_name": "euler", "scheduler": "sgm_uniform", "denoise": 1.0,
                "model": model_output, "positive": ["5", 0], "negative": ["6", 0],
                "latent_image": ["7", 0],
            }}
            workflow["9"] = {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["1", 2]}}
            save_from = "9"
        elif family in ("sdxl", "sdxl_turbo", "sd15"):
            workflow = {
                "1": {
                    "class_type": "CheckpointLoaderSimple",
                    "inputs": {"ckpt_name": filename},
                },
                "5": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"text": prompt, "clip": ["1", 1]},
                },
                "6": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"text": "" if family == "sdxl_turbo" else negative, "clip": ["1", 1]},
                },
                "7": {
                    "class_type": "EmptyLatentImage",
                    "inputs": {"width": width, "height": height, "batch_size": 1},
                },
                "8": {
                    "class_type": "KSampler",
                    "inputs": {
                        "seed": seed,
                        "steps": max(1, min(steps, 4)) if family == "sdxl_turbo" else max(20, steps),
                        "cfg": 1.0 if family == "sdxl_turbo" else 6.0 if family == "sdxl" else 7.0,
                        "sampler_name": "euler_ancestral" if family == "sdxl_turbo" else "dpmpp_2m",
                        "scheduler": "sgm_uniform" if family == "sdxl_turbo" else "karras",
                        "denoise": 1.0,
                        "model": ["1", 0],
                        "positive": ["5", 0],
                        "negative": ["6", 0],
                        "latent_image": ["7", 0],
                    },
                },
                "9": {
                    "class_type": "VAEDecode",
                    "inputs": {"samples": ["8", 0], "vae": ["1", 2]},
                },
            }
            save_from = "9"
        else:
            workflow = {
                "1": {"class_type": "UnetLoaderGGUF" if is_gguf else "UNETLoader",
                      "inputs": {"unet_name": filename, **({} if is_gguf else {"weight_dtype": "default"})}},
                "2": {"class_type": "CLIPLoader",
                      "inputs": {"clip_name": CLIP_MODEL_LIGHT if is_gguf else CLIP_MODEL, "type": "lumina2",
                                 "device": "default"}},
                "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_MODEL}},
                "4": {"class_type": "ModelSamplingAuraFlow",
                      "inputs": {"shift": 3.0, "model": ["1", 0]}},
                "6": {"class_type": "CLIPTextEncode",
                      "inputs": {"text": negative, "clip": ["2", 0]}},
                "7": {"class_type": "EmptyLatentImage",
                      "inputs": {"width": width, "height": height, "batch_size": 1}},
            }
        if family == "z_image" and reference_filenames:
            # Sprint 5/6：Z-Image 原生 Omni 参考图节点（最多 3 张），锁定角色/场景一致性
            omni_inputs = {"clip": ["2", 0], "vae": ["3", 0], "prompt": prompt,
                           "auto_resize_images": True}
            for i, fname in enumerate(reference_filenames[:3]):
                load_id = str(14 + i)
                workflow[load_id] = {"class_type": "LoadImage",
                                     "inputs": {"image": fname}}
                omni_inputs[f"image{i + 1}"] = [load_id, 0]
            workflow["5"] = {"class_type": "TextEncodeZImageOmni",
                             "inputs": omni_inputs}
        elif family == "z_image":
            workflow["5"] = {"class_type": "CLIPTextEncode",
                             "inputs": {"text": prompt, "clip": ["2", 0]}}
        if family == "z_image":
            workflow["8"] = {"class_type": "KSampler",
                             "inputs": {"seed": seed, "steps": steps, "cfg": 1.0,
                                        "sampler_name": "euler", "scheduler": "simple",
                                        "denoise": 1.0, "model": ["4", 0],
                                        "positive": ["5", 0], "negative": ["6", 0],
                                        "latent_image": ["7", 0]}}
            workflow["9"] = {"class_type": "VAEDecode",
                             "inputs": {"samples": ["8", 0], "vae": ["3", 0]}}
        if upscale > 1:
            # 先 4x AI 放大再缩到目标尺寸，比直接生成大图快且更省内存
            workflow["11"] = {"class_type": "UpscaleModelLoader",
                              "inputs": {"model_name": UPSCALE_MODEL}}
            workflow["12"] = {"class_type": "ImageUpscaleWithModel",
                              "inputs": {"upscale_model": ["11", 0],
                                         "image": ["9", 0]}}
            workflow["13"] = {"class_type": "ImageScale",
                              "inputs": {"width": width * upscale,
                                         "height": height * upscale,
                                         "upscale_method": "lanczos",
                                         "crop": "disabled",
                                         "image": ["12", 0]}}
            save_from = "13"
        else:
            save_from = "9"
        workflow["10"] = {"class_type": "SaveImage",
                          "inputs": {"filename_prefix": "manhua_job",
                                     "images": [save_from, 0]}}
        return workflow

    @staticmethod
    def _build_wan21_i2v_workflow(
        source_filename: str, prompt: str, negative: str, seed: int,
        width: int, height: int, frames: int, fps: int, steps: int,
        profile: dict,
    ) -> dict:
        """Wan2.1 图生视频：UNET / 文本编码器 / VAE / CLIP Vision 四件套独立加载。

        与 LTX 链路的差别必须显式体现在图里，不能靠「看起来差不多」：
            * 模型走 ``UNETLoader.unet_name``，VAE 与视觉编码器分别走
              ``VAELoader`` / ``CLIPVisionLoader``，各自用档案登记的权重名；
            * 采样用通用 ``KSampler``（Wan2.1 走 sigmas 归一化后的普通采样），
              不再复用 LTX 的 ``LTXVScheduler`` / ``SamplerCustom``；
            * 首帧条件通过 ``WanImageToVideo`` + ``CLIPVisionEncode`` 注入。
        权重字段缺失时直接报中文错误：留空交给 ComfyUI 会静默加载别的权重，
        正是「静默降级」红线禁止的行为。
        """
        missing = [
            key for key in ("vae_name", "clip_vision_name")
            if not str(profile.get(key) or "").strip()
        ]
        if missing:
            raise RuntimeError(
                "Wan2.1 工作流缺少必要权重：" + "、".join(missing)
                + "。请在 VIDEO_MODEL_CATALOG 的该档案中补齐 vae_name / clip_vision_name 后重试"
                "（不会用 ComfyUI 的默认权重顶替）"
            )
        return {
            "1": {
                "class_type": profile["model_loader"],
                "inputs": {profile["model_input"]: profile["model_name"]},
            },
            "2": {
                "class_type": "CLIPLoader",
                "inputs": {
                    "clip_name": profile["clip_name"],
                    "type": profile["clip_type"],
                    "device": "default",
                },
            },
            "3": {"class_type": "VAELoader", "inputs": {"vae_name": profile["vae_name"]}},
            "4": {
                "class_type": "CLIPVisionLoader",
                "inputs": {"clip_vision_name": profile["clip_vision_name"]},
            },
            "5": {"class_type": "LoadImage", "inputs": {"image": source_filename}},
            "6": {
                "class_type": "CLIPVisionEncode",
                "inputs": {"clip_vision": ["4", 0], "image": ["5", 0], "crop": "center"},
            },
            "7": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}},
            "8": {"class_type": "CLIPTextEncode", "inputs": {"text": negative, "clip": ["2", 0]}},
            "9": {
                "class_type": "WanImageToVideo",
                "inputs": {
                    "positive": ["7", 0], "negative": ["8", 0],
                    "vae": ["3", 0], "clip_vision_output": ["6", 0],
                    "start_image": ["5", 0],
                    "width": width, "height": height,
                    "length": frames, "batch_size": 1,
                },
            },
            "10": {
                "class_type": "KSampler",
                "inputs": {
                    "model": ["1", 0], "positive": ["9", 0], "negative": ["9", 1],
                    "latent_image": ["9", 2], "seed": seed, "steps": steps,
                    "cfg": 6.0, "sampler_name": profile["sampler"], "scheduler": "simple",
                    "denoise": 1.0,
                },
            },
            "11": {"class_type": "VAEDecode", "inputs": {"samples": ["10", 0], "vae": ["3", 0]}},
            "12": {
                "class_type": "VHS_VideoCombine",
                "inputs": {
                    "images": ["11", 0], "frame_rate": fps, "loop_count": 0,
                    "filename_prefix": "AI_Manhua/storyboard_motion_wan21",
                    "format": "video/h264-mp4", "pingpong": False, "save_output": True,
                    "pix_fmt": "yuv420p", "crf": 19, "save_metadata": False,
                    "trim_to_audio": False,
                },
            },
        }

    @staticmethod
    def build_video_workflow(
        source_filename: str, prompt: str, negative: str, seed: int,
        width: int, height: int, frames: int, fps: int, steps: int,
        profile: dict | None = None,
    ) -> dict:
        """按**模型档案**构建视频工作流：权重 / 编码器 / 编码器 type / 采样器 /
        步数全部来自 ``profile``（未传则按当前配置解析），骨架里没有写死的模型名。"""
        if profile is None:
            profile = _video_catalog().resolve_video_profile()
        template = profile["workflow_template"]
        if template == "wan21_i2v":
            return ComfyUIProvider._build_wan21_i2v_workflow(
                source_filename, prompt, negative, seed, width, height,
                frames, fps, steps, profile,
            )
        if template != "ltxv_i2v":  # pragma: no cover - 由兼容性校验先行拦截
            raise RuntimeError(
                f"暂不支持的视频工作流模板：{template}；"
                "请在 workflow_service.VIDEO_WORKFLOW_TEMPLATES 中实现后再切换"
            )
        return {
            "1": {"class_type": profile["model_loader"], "inputs": {profile["model_input"]: profile["model_name"]}},
            "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": profile["clip_name"], "type": profile["clip_type"], "device": "default"}},
            "3": {"class_type": "LoadImage", "inputs": {"image": source_filename}},
            "4": {"class_type": "LTXVPreprocess", "inputs": {"image": ["3", 0], "img_compression": 35}},
            "5": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}},
            "6": {"class_type": "CLIPTextEncode", "inputs": {"text": negative, "clip": ["2", 0]}},
            "7": {"class_type": "LTXVImgToVideo", "inputs": {
                "positive": ["5", 0], "negative": ["6", 0], "vae": ["1", 2],
                "image": ["4", 0], "width": width, "height": height,
                "length": frames, "batch_size": 1, "strength": 1.0,
            }},
            "8": {"class_type": "LTXVConditioning", "inputs": {
                "positive": ["7", 0], "negative": ["7", 1], "frame_rate": fps,
            }},
            "9": {"class_type": "LTXVScheduler", "inputs": {
                "steps": steps, "max_shift": 2.05, "base_shift": 0.95,
                "stretch": True, "terminal": 0.1, "latent": ["7", 2],
            }},
            "10": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": profile["sampler"]}},
            "11": {"class_type": "SamplerCustom", "inputs": {
                "model": ["1", 0], "add_noise": True, "noise_seed": seed, "cfg": 1.0,
                "positive": ["8", 0], "negative": ["8", 1], "sampler": ["10", 0],
                "sigmas": ["9", 0], "latent_image": ["7", 2],
            }},
            "12": {"class_type": "VAEDecode", "inputs": {"samples": ["11", 0], "vae": ["1", 2]}},
            "13": {"class_type": "VHS_VideoCombine", "inputs": {
                "images": ["12", 0], "frame_rate": fps, "loop_count": 0,
                "filename_prefix": "AI_Manhua/storyboard_motion", "format": "video/h264-mp4",
                "pingpong": False, "save_output": True, "pix_fmt": "yuv420p",
                "crf": 19, "save_metadata": False, "trim_to_audio": False,
            }},
        }

    async def verify_video_profile(
        self, client: httpx.AsyncClient, profile: dict,
    ) -> dict:
        """构建工作流**之前**做节点与模型兼容检查，顺序刻意如此：
        1. 先查档案自身是否自洽（架构/模板/编码器/采样器/步长），配置写错时
           不必浪费一次远端往返；2. 再查是否缺工作流依赖的节点；
        3. 最后查是否装了档案指定的权重。任何一项不满足都抛可操作中文错误
        （说清「装什么 / 改哪个配置」），绝不带着不兼容的工作流去提交。
        """
        catalog = _video_catalog()
        issues = catalog.video_compatibility_issues(profile)
        if issues:
            raise RuntimeError(
                "视频模型配置不兼容：" + "；".join(issues) + "。"
                "修正配置后重试（本次不会降级到其它模型）"
            )
        template = catalog.VIDEO_WORKFLOW_TEMPLATES[profile["workflow_template"]]

        response = await client.get(self.base_url + "/object_info")
        response.raise_for_status()
        object_info = response.json()
        if not isinstance(object_info, dict):
            raise RuntimeError("ComfyUI 返回了无效的 /object_info 响应，无法校验视频工作流节点")
        missing_nodes = [node for node in template["nodes"] if node not in object_info]
        if missing_nodes:
            raise RuntimeError(
                f"ComfyUI 缺少 {profile['label']} 所需节点：{', '.join(missing_nodes)}。"
                "请在 ComfyUI 管理器中安装对应自定义节点（如安装「LTX-Video」与「VideoHelperSuite」）"
                "后重启 ComfyUI，或改用其它已就绪的视频模型档案"
            )

        loader = profile["model_loader"]
        model_input = profile["model_input"]
        try:
            options = self._models_from_object_info(object_info, loader)
        except RuntimeError as exc:
            raise RuntimeError(
                f"ComfyUI 未提供 {loader} 的模型清单，无法确认 {profile['model_name']} 是否已安装；"
                "请确认 ComfyUI 版本支持该节点后重试"
            ) from exc
        if profile["model_name"] not in options:
            raise RuntimeError(
                f"缺少视频模型 {profile['model_name']}：请在 ComfyUI 的 {loader}.{model_input} "
                f"目录安装该权重文件，或修改 VIDEO_MODEL_NAME 指向已安装的模型"
            )
        clip_options = self._models_from_object_info(object_info, "CLIPLoader")
        if profile["clip_name"] not in clip_options:
            raise RuntimeError(
                f"缺少视频文本编码器 {profile['clip_name']}：请安装到 ComfyUI 的 clip 模型目录，"
                "或修改 VIDEO_MODEL_CLIP_NAME 指向已安装的编码器"
            )
        # 可选资产（独立 VAE / CLIP Vision）：档案登记了就必须真的装在 ComfyUI 上。
        # 未登记时**不**在这里放行「用默认权重」，而是由档案兼容性校验提前拦下。
        for key, loader, env_hint, what in (
            ("vae_name", "VAELoader", "VIDEO_MODEL_VAE_NAME", "VAE 权重"),
            ("clip_vision_name", "CLIPVisionLoader", "VIDEO_MODEL_CLIP_VISION_NAME", "CLIP Vision 权重"),
        ):
            expected = str(profile.get(key) or "").strip()
            if not expected:
                continue
            try:
                options = self._models_from_object_info(object_info, loader)
            except RuntimeError as exc:
                raise RuntimeError(
                    f"ComfyUI 未提供 {loader} 的模型清单，无法确认 {expected} 是否已安装；"
                    f"请确认 ComfyUI 版本支持该节点后重试"
                ) from exc
            if expected not in options:
                raise RuntimeError(
                    f"缺少 {what} {expected}：请安装到 ComfyUI 的对应模型目录，"
                    f"或在 VIDEO_MODEL_CATALOG 的该档案里把 {key} 改成已安装的权重"
                    f"（也可通过 {env_hint} 覆盖）"
                )
        return object_info

    async def generate_video(
        self, source_path: Path, prompt: str, negative_prompt: str, seed: int,
        width: int, height: int, frames: int, fps: int, steps: int,
        progress_callback=None, cancel_callback=None,
        profile: dict | None = None,
    ) -> bytes:
        """生成视频。``profile`` 由任务快照冻结，「排队期间改配置」不影响已提交任务；
        远程模式下 ``ensure_running`` 只探测连通性、绝不拉起本地子进程。"""
        if profile is None:
            profile = _video_catalog().resolve_video_profile()
        catalog = _video_catalog()
        issues = catalog.video_parameter_issues(
            profile, steps=steps, fps=fps, width=width, height=height
        )
        if issues:
            raise RuntimeError("视频参数与模型能力不匹配：" + "；".join(issues))
        async with self._keep_alive():
            if not source_path.is_file():
                raise RuntimeError("定稿分镜图片文件不存在")
            source_filename = f"storyboard_video_{uuid.uuid4().hex[:12]}{source_path.suffix.lower()}"
            input_dir = self._input_dir()
            staged_path = input_dir / source_filename
            if staged_path.resolve() != source_path.resolve():
                shutil.copy2(source_path, staged_path)
            async with self._client() as client:
                # 远程模式绝不拉起本地进程：ensure_running 内部按 is_local 分流
                await self.ensure_running(client)
                await self.verify_video_profile(client, profile)
                source_filename = await self._publish_input(client, staged_path, source_filename)
                workflow = self.build_video_workflow(
                    source_filename, prompt, negative_prompt, seed, width, height,
                    frames, fps, steps, profile=profile,
                )
                output_node = _video_catalog().VIDEO_WORKFLOW_TEMPLATES[
                    profile["workflow_template"]
                ]["output_node"]
                client_id = uuid.uuid4().hex
                listener = None
                socket = None

                async def listen_progress():
                    nonlocal socket
                    socket = await websockets.connect(
                        self.ws_endpoint(client_id), max_size=2**20, **self._ws_kwargs()
                    )
                    async for raw in socket:
                        if not isinstance(raw, str):
                            continue
                        message = json.loads(raw)
                        data = message.get("data", {})
                        if message.get("type") == "executing" and data.get("node") and progress_callback:
                            node_type = workflow.get(str(data["node"]), {}).get("class_type")
                            if node_type == "CLIPTextEncode":
                                await progress_callback(4, "正在编码运动提示词")
                            elif node_type in ("SamplerCustom", "KSampler"):
                                # Wan2.1 用通用 KSampler、LTX 用 SamplerCustom：
                                # 两者的「开始采样」进度语义相同，统一在这里推进度。
                                await progress_callback(
                                    12, f"{profile['label']} 已就绪，开始视频采样（{steps} 步）"
                                )
                            elif node_type == "VAEDecode":
                                await progress_callback(92, "采样完成，正在解码视频帧")
                            continue
                        if message.get("type") != "progress":
                            continue
                        value = int(data.get("value", 0))
                        maximum = max(1, int(data.get("max", steps)))
                        if progress_callback:
                            await progress_callback(round(12 + value / maximum * 80), f"视频采样 {value}/{maximum} 步")

                if progress_callback:
                    listener = asyncio.create_task(listen_progress())
                    await progress_callback(0, f"已提交 {profile['label']} 工作流")
                try:
                    response = await client.post(self.base_url + "/prompt", json={"prompt": workflow, "client_id": client_id})
                    if response.is_error:
                        raise RuntimeError(f"ComfyUI 拒绝视频工作流：{response.text[:1200]}")
                    prompt_id = response.json()["prompt_id"]
                    waited = 0
                    while waited < self.job_timeout_seconds:
                        await asyncio.sleep(3)
                        waited += 3
                        if cancel_callback and cancel_callback():
                            await client.post(self.base_url + "/interrupt")
                            await client.post(self.base_url + "/queue", json={"delete": [prompt_id]})
                            raise RuntimeError("GENERATION_CANCELLED_BY_USER")
                        history = (await client.get(self.base_url + f"/history/{prompt_id}")).json()
                        if prompt_id not in history:
                            continue
                        entry = history[prompt_id]
                        if entry.get("status", {}).get("status_str") == "error":
                            raise RuntimeError("ComfyUI 视频生成失败：" + json.dumps(entry["status"], ensure_ascii=False)[:1200])
                        # 出片节点缺失或未产出视频时必须给可操作中文错误：直接按下标
                        # 取值会在「ComfyUI 只出图片 / VHS 未保存输出 / 模板出片节点写错」
                        # 时抛英文 KeyError('gifs')，作者完全无法定位该改什么。
                        outputs = entry.get("outputs")
                        produced = outputs.get(output_node) if isinstance(outputs, dict) else None
                        if not isinstance(produced, dict):
                            produced_nodes = (
                                "、".join(sorted(outputs))
                                if isinstance(outputs, dict) and outputs else "（无）"
                            )
                            raise RuntimeError(
                                f"ComfyUI 已执行完成，但没有拿到视频输出：期望节点 {output_node} "
                                f"产出视频，实际有输出的节点：{produced_nodes}。"
                                "请确认已安装且启用了 VideoHelperSuite、该工作流模板的出片节点正确，"
                                "并检查 ComfyUI 控制台是否有节点执行告警"
                            )
                        video_files = produced.get("gifs") or produced.get("videos") or []
                        if not video_files:
                            found_keys = "、".join(sorted(produced)) or "（空）"
                            raise RuntimeError(
                                f"ComfyUI 节点 {output_node} 没有产出视频文件（该节点输出：{found_keys}）。"
                                "请确认 VideoHelperSuite 的合成格式可用（video/h264-mp4）"
                                "且工作流以视频合成节点收尾后重试"
                            )
                        video = video_files[0]
                        result = await client.get(self.base_url + "/view", params={"filename": video["filename"], "subfolder": video.get("subfolder", ""), "type": video["type"]})
                        result.raise_for_status()
                        if progress_callback:
                            await progress_callback(100, "MP4 编码完成")
                        return result.content
                finally:
                    if listener:
                        listener.cancel()
                        with contextlib.suppress(asyncio.CancelledError, websockets.WebSocketException, ConnectionError):
                            await listener
                    if socket:
                        with contextlib.suppress(websockets.WebSocketException, ConnectionError):
                            await socket.close()
            raise TimeoutError("ComfyUI 视频生成超时")

    async def generate(
        self, prompt: str, negative_prompt: str, seed: int,
        width: int, height: int, steps: int, upscale: int = 1,
        reference_path=None, reference_paths=None, progress_callback=None,
        cancel_callback=None, model_name: str | None = None,
    ) -> bytes:
        async with self._keep_alive():
            return await self._generate(
                prompt, negative_prompt, seed, width, height, steps, upscale,
                reference_path, reference_paths, progress_callback,
                cancel_callback, model_name or DEFAULT_MODEL_ID,
            )

    async def _generate(
        self, prompt: str, negative_prompt: str, seed: int,
        width: int, height: int, steps: int, upscale: int,
        reference_path, reference_paths, progress_callback, cancel_callback,
        model_name: str,
    ) -> bytes:
        # 兼容旧的单张 reference_path 用法
        paths = list(reference_paths or [])
        if reference_path and not paths:
            paths = [reference_path]
        paths = [Path(p) for p in paths[:3]]  # Omni 最多 3 张
        missing = [str(path) for path in paths if not path.is_file()]
        if missing:
            raise RuntimeError(f"参考图文件不存在，已停止提交: {', '.join(missing)}")
        input_dir = self._input_dir()
        staged: list[tuple[Path, str]] = []
        for i, src in enumerate(paths):
            if len(paths) > 1 and not model_name.startswith("fast:sd15:"):
                # Z-Image 多参考 latent 必须同尺寸；IPAdapter 不需要这项处理。
                from PIL import Image
                name = f"ref_norm_{i}_{src.stem}.png"
                dst = input_dir / name
                with Image.open(src) as im:
                    if im.size != (1024, 1024) or not dst.exists():
                        im.convert("RGB").resize((1024, 1024), Image.LANCZOS).save(dst)
                staged.append((dst, name))
            else:
                dst = input_dir / src.name
                if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                    if src.resolve() != dst.resolve():
                        shutil.copy2(src, dst)
                staged.append((dst, src.name))
        async with self._client() as client:
            await self.ensure_running(client)
            reference_filenames = [
                await self._publish_input(client, local_path, name)
                for local_path, name in staged
            ]
            family, filename = self._model_spec(model_name)
            loader = (
                "CheckpointLoaderSimple" if family in ("sdxl", "sdxl_turbo", "sd15", "sd15_lcm")
                else "UnetLoaderGGUF" if model_name.startswith("gguf:") else "UNETLoader"
            )
            model_response = await client.get(self.base_url + f"/object_info/{loader}")
            model_response.raise_for_status()
            available_models = self._models_from_object_info(
                model_response.json(), loader
            )
            if filename not in available_models:
                raise RuntimeError(
                    f"ComfyUI 中不存在所选模型: {filename}。请重新选择可用模型。"
                )
            if family == "z_image":
                clip_name = CLIP_MODEL_LIGHT if model_name.startswith("gguf:") else CLIP_MODEL
                clip_response = await client.get(self.base_url + "/object_info/CLIPLoader")
                clip_response.raise_for_status()
                clips = self._models_from_object_info(clip_response.json(), "CLIPLoader")
                if clip_name not in clips:
                    raise RuntimeError(f"ComfyUI 中不存在所需文本编码器: {clip_name}")
            if family == "sd15_lcm" and reference_filenames:
                for node in ("IPAdapterUnifiedLoader", "IPAdapterAdvanced"):
                    response = await client.get(self.base_url + f"/object_info/{node}")
                    response.raise_for_status()
                    if node not in response.json():
                        raise RuntimeError(f"ComfyUI 未加载所需节点: {node}，请重启 ComfyUI")
            workflow = self._build_workflow(
                prompt, negative_prompt, seed, width, height, steps, upscale,
                reference_filenames or None, model_name,
            )
            if family == "z_image" and reference_filenames:
                encoder = workflow.get("5", {})
                inputs = encoder.get("inputs", {})
                images_connected = all(
                    inputs.get(f"image{i + 1}") == [str(14 + i), 0]
                    for i in range(len(reference_filenames[:3]))
                )
                if (
                    encoder.get("class_type") != "TextEncodeZImageOmni"
                    or inputs.get("prompt") != prompt
                    or not images_connected
                ):
                    raise RuntimeError("参考图或提示词未进入 Z-Image Omni 工作流，已停止提交")
            client_id = uuid.uuid4().hex
            listener = None
            socket = None

            async def listen_progress():
                nonlocal socket
                socket = await websockets.connect(
                    self.ws_endpoint(client_id), max_size=2**20, **self._ws_kwargs()
                )
                async for raw in socket:
                    if not isinstance(raw, str):
                        continue
                    message = json.loads(raw)
                    message_type = message.get("type")
                    data = message.get("data", {})
                    if message_type == "execution_start" and progress_callback:
                        await progress_callback(2, "ComfyUI 已接收，正在准备模型")
                        continue
                    if message_type == "executing" and data.get("node") and progress_callback:
                        node = str(data["node"])
                        node_type = workflow.get(node, {}).get("class_type")
                        if node_type == "TextEncodeZImageOmni":
                            await progress_callback(
                                6,
                                f"正在编码提示词与 {len(reference_filenames)} 张参考图，首次运行可能较慢",
                            )
                        elif node_type == "KSampler":
                            await progress_callback(
                                12,
                                "模型已就绪，开始采样；Apple Silicon 首个采样步可能需要数分钟",
                            )
                        elif node_type == "VAEDecode":
                            await progress_callback(92, "采样完成，正在解码图片")
                        continue
                    if message_type != "progress":
                        continue
                    value = int(data.get("value", 0))
                    maximum = max(1, int(data.get("max", steps)))
                    if progress_callback:
                        await progress_callback(
                            round(12 + value / maximum * 80),
                            f"采样 {value}/{maximum} 步",
                        )

            if progress_callback:
                listener = asyncio.create_task(listen_progress())
                await progress_callback(2, "正在提交到 ComfyUI")
            try:
                r = await client.post(
                    self.base_url + "/prompt",
                    json={"prompt": workflow, "client_id": client_id},
                )
                if r.is_error:
                    try:
                        details = json.dumps(r.json(), ensure_ascii=False)
                    except ValueError:
                        details = r.text
                    raise RuntimeError(
                        f"ComfyUI 拒绝生成工作流（HTTP {r.status_code}）："
                        f"{details[:1200]}"
                    )
                prompt_id = r.json()["prompt_id"]

                waited = 0
                while waited < self.job_timeout_seconds:
                    await asyncio.sleep(3)
                    waited += 3
                    if cancel_callback and cancel_callback():
                        # 同时处理正在采样和仍在 ComfyUI 内部排队的情况。
                        await client.post(self.base_url + "/interrupt")
                        await client.post(self.base_url + "/queue", json={"delete": [prompt_id]})
                        raise RuntimeError("GENERATION_CANCELLED_BY_USER")
                    h = await client.get(self.base_url + f"/history/{prompt_id}")
                    history = h.json()
                    if prompt_id not in history:
                        continue
                    entry = history[prompt_id]
                    if entry.get("status", {}).get("status_str") == "error":
                        raise RuntimeError(
                            "ComfyUI 生成失败：" + json.dumps(entry["status"], ensure_ascii=False)[:300]
                        )
                    if progress_callback:
                        await progress_callback(100, "解码与放大图片")
                    img = entry["outputs"]["10"]["images"][0]
                    r = await client.get(
                        self.base_url + "/view",
                        params={
                            "filename": img["filename"],
                            "subfolder": img.get("subfolder", ""),
                            "type": img["type"],
                        },
                    )
                    r.raise_for_status()
                    return r.content
            finally:
                if listener:
                    listener.cancel()
                    with contextlib.suppress(
                        asyncio.CancelledError,
                        websockets.WebSocketException,
                        ConnectionError,
                    ):
                        await listener
                if socket:
                    with contextlib.suppress(websockets.WebSocketException, ConnectionError):
                        await socket.close()

        raise TimeoutError("ComfyUI 生成超时")
