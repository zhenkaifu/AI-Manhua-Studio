from pathlib import Path

from dotenv import load_dotenv
from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings

from app.core.paths import PROJECT_ROOT


load_dotenv(Path(__file__).resolve().parents[2] / ".env")

#: 本地开发默认值：保持与改造前完全一致，未配置任何环境变量时行为不变
DEFAULT_COMFYUI_BASE_URL = "http://127.0.0.1:8188"


def _alias(name: str) -> AliasChoices:
    """同时接受 ``COMFYUI_*`` 与历史 ``MANHUA_COMFYUI_*`` 两种写法。

    裸名优先，便于直接照抄 ComfyUI / 云端 GPU 厂商文档中的变量名；
    带前缀的写法保留，避免与本项目原有的 ``MANHUA_`` 约定冲突。
    """
    return AliasChoices(name, f"MANHUA_{name}")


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

    class Config:
        env_prefix = "MANHUA_"


settings = Settings()
