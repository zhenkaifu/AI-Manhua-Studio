from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
import re


class ProviderUnavailable(RuntimeError):
    """Provider 依赖缺失或外部服务不可用。

    统一成一个异常类型，便于 ``app/services`` 把它翻译成可操作的中文错误，
    而不是把第三方库的英文堆栈直接抛给用户。
    """


class ImageProvider(ABC):
    """图片生成 Provider 接口。未来换成云端模型时前端和后端都不用改。"""

    name: str

    @abstractmethod
    async def generate(
        self,
        prompt: str,
        negative_prompt: str,
        seed: int,
        width: int,
        height: int,
        steps: int,
        upscale: int = 1,
        reference_path: Path | None = None,
        reference_paths: list | None = None,
        progress_callback=None,
        cancel_callback=None,
        model_name: str | None = None,
    ) -> bytes:
        """生成一张图片，返回 PNG 字节。reference_paths 为参考图列表（可选，最多 3 张）。"""


# --------------------------------------------------------------- 配音参数校验
#: 语速与音量：百分比写法，例如 ``+10%`` / ``-5%``。
VOICE_PERCENT_RE = re.compile(r"^[+-]\d{1,3}%$")
#: 音调：赫兹写法，例如 ``+50Hz`` / ``-20Hz``（Edge-TTS 只认 ``Hz`` 大小写）。
VOICE_HZ_RE = re.compile(r"^[+-]\d{1,3}Hz$", re.IGNORECASE)


def normalize_voice_options(
    rate: str | None = None,
    pitch: str | None = None,
    volume: str | None = None,
    *,
    default_rate: str = "+0%",
    default_pitch: str = "+0Hz",
    default_volume: str = "+0%",
) -> tuple[str, str, str]:
    """校验并规范化配音的音色参数。

    空值回落到调用方给的默认值，非法写法直接抛 :class:`ValueError`——绝不静默
    忽略，否则用户会以为改了语速而实际没生效。Provider 与 services 共用这一份
    实现，避免两层校验规则漂移。
    """
    def _checked(
        label: str,
        value: str | None,
        pattern: re.Pattern[str],
        sample: str,
        *,
        canonical_unit: str = "",
    ) -> str:
        text = (value or "").strip() or sample
        # 用户常写成 ``+10hz``：统一成 Edge-TTS 认得的 ``Hz`` 大小写后再校验。
        if canonical_unit and text.lower().endswith(canonical_unit.lower()):
            text = text[: -len(canonical_unit)] + canonical_unit
        if not pattern.match(text):
            raise ValueError(f"{label}格式无效，应形如 {sample}（收到：{value!r}）")
        return text

    return (
        _checked("语速", rate, VOICE_PERCENT_RE, default_rate),
        _checked("音调", pitch, VOICE_HZ_RE, default_pitch, canonical_unit="Hz"),
        _checked("音量", volume, VOICE_PERCENT_RE, default_volume),
    )


@dataclass(slots=True)
class TTSResult:
    """一次配音合成的结果。

    Provider 只负责把文本变成音频字节与少量客观元数据，不读写数据库、
    不决定文件名和版本号——这些属于 ``app/services`` 的职责。
    """

    audio: bytes
    voice: str
    audio_format: str = "mp3"
    chunk_count: int = 0
    boundaries: list[dict] = field(default_factory=list)


class VoiceProvider(ABC):
    """配音（TTS）Provider 接口。

    与 :class:`ImageProvider` 相同：只封装外部协议，不了解项目、分镜与数据库。
    长文本合成必须是 ``async`` 实现，禁止在 HTTP 请求线程里同步阻塞。
    """

    name: str

    @abstractmethod
    async def list_voices(self, locale_prefix: str = "zh-") -> list[dict]:
        """返回可用声音清单（至少含 name / locale / gender / display_name）。"""

    @abstractmethod
    async def synthesize(
        self,
        text: str,
        voice: str,
        rate: str = "+0%",
        pitch: str = "+0Hz",
        volume: str = "+0%",
        progress_callback=None,
        cancel_callback=None,
    ) -> TTSResult:
        """把一段台词合成为音频。

        ``progress_callback(message: str)`` 只上报客观阶段文本，不上报伪造百分比；
        ``cancel_callback() -> bool`` 返回 True 时必须尽快释放连接并抛错。
        """
