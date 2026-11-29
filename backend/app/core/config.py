from pathlib import Path

from dotenv import load_dotenv
from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings

from app.core.paths import PROJECT_ROOT


load_dotenv(Path(__file__).resolve().parents[2] / ".env")

#: 本地开发默认值：保持与改造前完全一致，未配置任何环境变量时行为不变
DEFAULT_COMFYUI_BASE_URL = "http://127.0.0.1:8188"

#: 配音默认声音：中文普通话清朗少年音，适合国漫男主与旁白。
DEFAULT_TTS_VOICE = "zh-CN-YunxiNeural"


def _alias(name: str) -> AliasChoices:
    """同时接受 ``COMFYUI_*`` 与历史 ``MANHUA_COMFYUI_*`` 两种写法。

    裸名优先，便于直接照抄 ComfyUI / 云端 GPU 厂商文档中的变量名；
    带前缀的写法保留，避免与本项目原有的 ``MANHUA_`` 约定冲突。
    """
    return AliasChoices(name, f"MANHUA_{name}")


def _tts_alias(name: str) -> AliasChoices:
    """配音配置同时接受 ``TTS_*``、``EDGE_TTS_*`` 与带 ``MANHUA_`` 前缀的写法。"""
    return AliasChoices(name, f"MANHUA_{name}", name.replace("TTS_", "EDGE_TTS_", 1))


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

    class Config:
        env_prefix = "MANHUA_"


settings = Settings()
