from pathlib import Path

from dotenv import load_dotenv
from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.paths import PROJECT_ROOT


load_dotenv(Path(__file__).resolve().parents[2] / ".env")

#: 本地开发默认值：保持与改造前完全一致，未配置任何环境变量时行为不变
DEFAULT_COMFYUI_BASE_URL = "http://127.0.0.1:8188"

#: 默认视频模型档案 id（见 ``app.services.workflow_service.VIDEO_MODEL_CATALOG``）。
#: 保持为 LTX-Video：未配置任何环境变量时行为与改造前完全一致。
DEFAULT_VIDEO_MODEL_ID = "ltxv"

#: 默认「成套算力/模型 Profile」名（见 ``app.core.profiles.PROFILE_CATALOG``）。
#: 默认 local_dev：SD1.5 LCM＋IPAdapter + LTX-Video + 720p/30fps，与改造前一致；
#: 严禁把默认链路改回 Z-Image-Turbo + TextEncodeZImageOmni。
DEFAULT_PROFILE_NAME = "local_dev"

#: 默认图像模型档案 id，与 ``image_generation_service.DEFAULT_IMAGE_MODEL`` 同值。
#: 这里刻意复制常量而**不**反向 import services：``config`` 是最底层依赖，
#: 反向 import 会形成 ``config -> services -> config`` 的循环导入。
DEFAULT_IMAGE_MODEL_ID = "fast:sd15:AOM3A1_orangemixs.safetensors"

#: 配音默认声音：中文普通话清朗少年音，适合国漫男主与旁白。
DEFAULT_TTS_VOICE = "zh-CN-YunxiNeural"

DEFAULT_NARRATOR_VOICE = "zh-CN-XiaoxiaoNeural"


def _alias(name: str) -> AliasChoices:
    """同时接受 ``COMFYUI_*`` 与历史 ``MANHUA_COMFYUI_*`` 两种写法。

    裸名优先，便于直接照抄 ComfyUI / 云端 GPU 厂商文档中的变量名；
    带前缀的写法保留，避免与本项目原有的 ``MANHUA_`` 约定冲突。
    """
    return AliasChoices(name, f"MANHUA_{name}")


def _tts_alias(name: str) -> AliasChoices:
    """配音配置同时接受 ``TTS_*``、``EDGE_TTS_*`` 与带 ``MANHUA_`` 前缀的写法。"""
    return AliasChoices(name, f"MANHUA_{name}", name.replace("TTS_", "EDGE_TTS_", 1))


def _ffmpeg_alias(name: str) -> AliasChoices:
    """整集合成配置同时接受 ``FFMPEG_*`` / ``RENDER_*`` 与 ``MANHUA_`` 前缀写法。"""
    bare = name.replace("FFMPEG_", "RENDER_", 1)
    return AliasChoices(name, f"MANHUA_{name}", bare, f"MANHUA_{bare}")


def _video_alias(name: str) -> AliasChoices:
    """视频模型配置同时接受 ``VIDEO_MODEL_*`` / ``COMFYUI_VIDEO_*`` / ``MANHUA_*``
    三种写法：``VIDEO_MODEL_*`` 照抄云端 GPU 厂商文档即可，``COMFYUI_VIDEO_*``
    便于与其它 ComfyUI 变量聚在一起管理。"""
    prefixed = f"COMFYUI_{name}"
    return AliasChoices(name, f"MANHUA_{name}", prefixed, f"MANHUA_{prefixed}")


class Settings(BaseSettings):
    app_name: str = "AI Manhua Studio"
    api_prefix: str = "/api/v1"
    llm_provider: str = "deepseek"
    ollama_url: str = "http://localhost:11434/api/chat"
    model: str = "qwen3:4b"
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    # 上传限制：10 MB，仅常见图片格式
    max_upload_bytes: int = 10 * 1024 * 1024
    allowed_image_types: tuple = ("image/png", "image/jpeg", "image/webp")
    #: 音频上传限制（整集导出的 BGM）。30 MB 足够 3~5 分钟无损音乐；
    #: 只接受 FFmpeg 能直接解码的常见容器，避免上传成功却合成失败。
    max_audio_upload_bytes: int = 30 * 1024 * 1024
    allowed_audio_types: tuple = (
        "audio/mpeg",
        "audio/mp3",
        "audio/wav",
        "audio/x-wav",
        "audio/wave",
        "audio/ogg",
        "audio/flac",
        "audio/x-flac",
        "audio/aac",
        "audio/mp4",
        "audio/m4a",
        "audio/x-m4a",
    )

    # ------------------------------------------- 成套算力/模型 Profile（整套切换）
    # 本地轻量档与云端高画质档共用同一套流水线：只切换这里的一个名字，图片模型、
    # 视频模型、分辨率、帧率、LLM 全部成套生效。运行期只读，绝不静默回退默认档。
    #: 名称（``app.core.profiles.PROFILE_CATALOG`` 的键）。未知名字报中文 400。
    profile_name: str = Field(
        default=DEFAULT_PROFILE_NAME,
        validation_alias=AliasChoices("PROFILE_NAME", "MANHUA_PROFILE_NAME"),
    )
    #: 图像模型档案 id（``available_models()`` 的 ``id``，如 ``fast:sd15:xxx``）。
    image_model: str = Field(
        default=DEFAULT_IMAGE_MODEL_ID,
        validation_alias=AliasChoices("IMAGE_MODEL", "MANHUA_IMAGE_MODEL"),
    )

    # ------------------------------------------------------------ ComfyUI 地址
    # 本地 ComfyUI 与云端 GPU ComfyUI 走同一套 Provider，只靠这里切换地址。
    comfyui_base_url: str = Field(
        default=DEFAULT_COMFYUI_BASE_URL,
        validation_alias=_alias("COMFYUI_BASE_URL"),
    )
    #: 留空则由 base_url 自动推导（http→ws / https→wss）；云端需独立 WS 端口时再填。
    comfyui_ws_url: str = Field(
        default="",
        validation_alias=_alias("COMFYUI_WS_URL"),
    )
    #: 可选的 Bearer Token。用 SecretStr 包裹，避免 repr/日志意外泄露凭据。
    comfyui_api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=_alias("COMFYUI_API_KEY"),
    )
    #: 仅对回环地址（本机）生效：是否允许后端自动拉起本地 ComfyUI 进程。
    comfyui_auto_start: bool = Field(
        default=True,
        validation_alias=_alias("COMFYUI_AUTO_START"),
    )
    #: 本地 ComfyUI 安装目录（自动拉起进程、暂存参考图时使用）。
    comfyui_dir: Path = Field(
        default=PROJECT_ROOT / "ComfyUI",
        validation_alias=_alias("COMFYUI_DIR"),
    )
    #: 单次 HTTP 请求超时（秒）。
    comfyui_request_timeout: float = Field(
        default=30.0,
        validation_alias=_alias("COMFYUI_REQUEST_TIMEOUT"),
    )
    #: 单个生成任务最长等待时间（秒）。云端排队可能更久，因此可配置。
    comfyui_job_timeout_seconds: int = Field(
        default=30 * 60,
        validation_alias=_alias("COMFYUI_JOB_TIMEOUT_SECONDS"),
    )

    # ------------------------------------------- 视频生成模型（换模型 = 改配置）
    # 架构 / 工作流模板 / 编码器 / 采样器 / 步数必须相互匹配；不匹配时在提交
    # ComfyUI 之前给出可操作中文错误，绝不静默换模型或截断参数。空值 = 用档案默认值。
    #: 档案 id（``workflow_service.VIDEO_MODEL_CATALOG`` 的键）。
    video_model_id: str = Field(default=DEFAULT_VIDEO_MODEL_ID, validation_alias=_video_alias("VIDEO_MODEL_ID"))
    #: 模型权重文件名（ComfyUI 模型目录下的文件名）。
    video_model_name: str = Field(default="", validation_alias=_video_alias("VIDEO_MODEL_NAME"))
    #: 文本编码器权重文件名。
    video_clip_name: str = Field(default="", validation_alias=_video_alias("VIDEO_MODEL_CLIP_NAME"))
    #: 编码器类型（``CLIPLoader.type``，如 ``ltxv``）。
    video_clip_type: str = Field(default="", validation_alias=_video_alias("VIDEO_MODEL_CLIP_TYPE"))
    #: 工作流模板名（``workflow_service.VIDEO_WORKFLOW_TEMPLATES`` 的键）。
    video_workflow_template: str = Field(default="", validation_alias=_video_alias("VIDEO_MODEL_WORKFLOW_TEMPLATE"))
    #: 采样器名（``KSamplerSelect`` 取值，如 ``euler`` / ``uni_pc``）。
    video_sampler: str = Field(default="", validation_alias=_video_alias("VIDEO_MODEL_SAMPLER"))
    #: 采样步数；``0`` = 档案默认步数。
    video_steps: int = Field(default=0, ge=0, le=60, validation_alias=_video_alias("VIDEO_MODEL_STEPS"))
    #: 帧数量化步长（帧数须满足 ``frames == n * frame_step + 1``）；``0`` = 档案默认值。
    video_frame_step: int = Field(default=0, ge=0, le=16, validation_alias=_video_alias("VIDEO_MODEL_FRAME_STEP"))
    #: 独立 VAE 权重名（Wan2.1 等多加载器架构用）。留空 = 用档案登记的权重；
    #: 留空且档案也没登记时，提交前会直接报错，绝不静默套用 ComfyUI 默认权重。
    video_vae_name: str = Field(default="", validation_alias=_video_alias("VIDEO_MODEL_VAE_NAME"))
    #: 独立 CLIP Vision 权重名（同上）。留空 = 用档案登记值。
    video_clip_vision_name: str = Field(
        default="", validation_alias=_video_alias("VIDEO_MODEL_CLIP_VISION_NAME")
    )

    # ------------------------------------------------------------- 配音（TTS）
    # Provider 选择：当前只有 edge-tts。留成配置项，方便以后接云端 TTS
    # 而不改动 services / api 层的调用方式。
    tts_provider: str = Field(
        default="edge-tts",
        validation_alias=_tts_alias("TTS_PROVIDER"),
    )
    #: 未显式指定声音时使用的默认声音。Edge-TTS 无需 API Key，因此这里不含凭据。
    tts_default_voice: str = Field(
        default=DEFAULT_TTS_VOICE,
        validation_alias=_tts_alias("TTS_DEFAULT_VOICE"),
    )
    #: 纯旁白（narration 且无 character）音色；留空视为未配置，回退 tts_default_voice 并记录降级。
    narrator_voice: str = Field(
        default=DEFAULT_NARRATOR_VOICE,
        validation_alias=AliasChoices(
            "NARRATOR_VOICE", "MANHUA_NARRATOR_VOICE", "TTS_NARRATOR_VOICE"
        ),
    )
    #: 默认音色参数，必须是 Edge-TTS 认得的写法（``+10%`` / ``+0Hz``）。
    tts_default_rate: str = Field(default="+0%", validation_alias=_tts_alias("TTS_DEFAULT_RATE"))
    tts_default_pitch: str = Field(default="+0Hz", validation_alias=_tts_alias("TTS_DEFAULT_PITCH"))
    tts_default_volume: str = Field(default="+0%", validation_alias=_tts_alias("TTS_DEFAULT_VOLUME"))
    #: 试听片段最长字符数：只截断“试听”，不影响正式配音的完整台词。
    tts_preview_max_chars: int = Field(
        default=120, ge=20, le=500, validation_alias=_tts_alias("TTS_PREVIEW_MAX_CHARS")
    )
    #: 单条台词的合成超时（秒）。
    tts_request_timeout: float = Field(
        default=120.0, validation_alias=_tts_alias("TTS_REQUEST_TIMEOUT")
    )
    #: 声音列表查询超时（秒）。
    tts_voice_list_timeout: float = Field(
        default=20.0, validation_alias=_tts_alias("TTS_VOICE_LIST_TIMEOUT")
    )
    #: 可选代理（形如 ``http://127.0.0.1:7890``）。留空表示直连。
    tts_proxy: SecretStr = Field(
        default=SecretStr(""), validation_alias=_tts_alias("TTS_PROXY")
    )

    # ------------------------------------------------- 整集合成与导出（FFmpeg）
    #: 可执行文件路径。留空表示从 PATH 查找；云端容器可指向绝对路径。
    ffmpeg_bin: str = Field(default="ffmpeg", validation_alias=_ffmpeg_alias("FFMPEG_BIN"))
    ffprobe_bin: str = Field(default="ffprobe", validation_alias=_ffmpeg_alias("FFMPEG_PROBE_BIN"))
    #: 成片分辨率与帧率。默认 720p / 30fps：本地可实时预览，云端可再上调。
    ffmpeg_width: int = Field(default=1280, ge=256, le=3840, validation_alias=_ffmpeg_alias("FFMPEG_WIDTH"))
    ffmpeg_height: int = Field(default=720, ge=256, le=2160, validation_alias=_ffmpeg_alias("FFMPEG_HEIGHT"))
    ffmpeg_fps: int = Field(default=30, ge=8, le=60, validation_alias=_ffmpeg_alias("FFMPEG_FPS"))
    #: x264 质量：数值越小越清晰、体积越大。18 视觉无损，23 体积更小。
    ffmpeg_crf: int = Field(default=20, ge=0, le=51, validation_alias=_ffmpeg_alias("FFMPEG_CRF"))
    ffmpeg_preset: str = Field(default="veryfast", validation_alias=_ffmpeg_alias("FFMPEG_PRESET"))
    ffmpeg_audio_bitrate: str = Field(default="160k", validation_alias=_ffmpeg_alias("FFMPEG_AUDIO_BITRATE"))
    #: 背景音乐默认音量（0–1）。BGM 永远低于台词，不抢人声。
    ffmpeg_bgm_volume: float = Field(default=0.18, ge=0.0, le=1.0, validation_alias=_ffmpeg_alias("FFMPEG_BGM_VOLUME"))
    #: 字幕烧录用字体。留空则按平台常见中文字体顺序探测；全部失败时不烧录字幕，
    #: 只输出独立的 .srt 文件并显式提示（绝不悄悄丢掉字幕）。
    ffmpeg_subtitle_font: str = Field(default="", validation_alias=_ffmpeg_alias("FFMPEG_SUBTITLE_FONT"))
    #: 单个镜头片段的最长合成时间（秒）。超时按失败处理并给出可操作中文错误。
    ffmpeg_shot_timeout_seconds: int = Field(default=900, ge=30, validation_alias=_ffmpeg_alias("FFMPEG_SHOT_TIMEOUT_SECONDS"))
    #: 整集成片（拼接 + 混音 + 封装）的最长时间（秒）。
    ffmpeg_export_timeout_seconds: int = Field(default=3600, ge=60, validation_alias=_ffmpeg_alias("FFMPEG_EXPORT_TIMEOUT_SECONDS"))
    #: 片头/片尾黑场淡入淡出时长（秒），0 表示不加。
    ffmpeg_fade_seconds: float = Field(default=0.4, ge=0.0, le=3.0, validation_alias=_ffmpeg_alias("FFMPEG_FADE_SECONDS"))

    # ------------------------------------------------------------- 前端联调 / CORS
    # 前端 Vite 开发服务器默认 5173，但 5173 被占用时 Vite 会自动顺延到
    # 5174/5175…。此时后端若仍只白名单 5173，浏览器会因响应缺少
    # ``Access-Control-Allow-Origin`` 整个拦下，fetch 只抛
    # ``TypeError: Failed to fetch``，前端只能显示「无法连接到后端服务」。
    # 因此默认值在保留原有显式 origin 的同时，额外放行「本机回环地址上的任意
    # 端口」，覆盖 Vite 端口顺延与 ``vite preview``；云端部署可用环境变量覆盖。
    cors_allow_origins: tuple = Field(
        default=(
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:7100",
            "http://127.0.0.1:7100",
        ),
        validation_alias=AliasChoices(
            "CORS_ALLOW_ORIGINS", "MANHUA_CORS_ALLOW_ORIGINS"
        ),
    )
    #: 额外放行的 origin 正则。默认只命中本机回环地址，公网域名不会被这条
    #: 正则命中，必须显式写进 ``cors_allow_origins`` 才放行。
    cors_allow_origin_regex: str = Field(
        default=r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$",
        validation_alias=AliasChoices(
            "CORS_ALLOW_ORIGIN_REGEX", "MANHUA_CORS_ALLOW_ORIGIN_REGEX"
        ),
    )

    model_config = SettingsConfigDict(
        # 前缀之外的 ``COMFYUI_*`` / ``VIDEO_MODEL_*`` 等裸名变量同样被接受。
        env_prefix="MANHUA_",
        # 允许按**字段名**构造 Settings（本仓库的测试与调用方都这样传参）。
        # 视频模型等字段的 ``validation_alias`` 只列环境变量名，不列字段名；
        # 不开这个开关时 ``Settings(video_steps=6)`` 会被判定为多余输入。
        populate_by_name=True,
        extra="forbid",
    )

    # 说明：环境变量前缀已并入 ``model_config``（``SettingsConfigDict``），
    # 不再保留同名 ``Config`` 内部类——两者并存会被 pydantic 直接判为配置冲突。


settings = Settings()
