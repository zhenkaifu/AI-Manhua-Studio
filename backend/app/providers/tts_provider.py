"""Edge-TTS 配音 Provider。

职责边界（AGENTS.md §2.2 分层约束）：本模块**只封装外部协议**——
把文本、声音、语速/音调/音量交给 ``edge-tts``，返回音频字节与客观元数据。
它不读写数据库、不分配版本号、不决定文件路径，也不感知项目/分镜。

凭据说明：Edge-TTS 是微软 Edge「朗读」所用的公开端点，不需要 API Key。
因此这里不存在任何硬编码凭据；若将来换成需要 Key 的云端 TTS，只允许从
``app.core.config``（``backend/.env`` 或运行期环境变量）读取，并保持本层的
日志不输出任何密钥。

并发说明：``edge-tts`` 全程是 ``aiohttp`` 异步 I/O，本模块所有方法都是
``async``，因此不会阻塞 FastAPI 的工作线程——真正的串行执行由
``app/workers/generation_worker`` 的队列负责。
"""

from __future__ import annotations

import asyncio
import time

from app.core.config import (
    DEFAULT_TTS_VOICE,
    Settings,
    settings as global_settings,
)
from app.providers.base import (
    ProviderUnavailable,
    TTSResult,
    VoiceProvider,
    normalize_voice_options,
)

#: 常见中文声音的稳定兜底清单（普通话 / 粤语 / 台湾国语）。
#:
#: 只有在无法访问 Edge-TTS 声音列表接口时才使用（离线 / 内网 / 服务抖动），
#: 用途是让「声音选择」界面不至于整块不可用；调用方必须同时提示这是内置清单，
#: 不得把它伪装成实时查询结果。
BUILTIN_ZH_VOICES: tuple[dict, ...] = (
    {"name": "zh-CN-XiaoxiaoNeural", "locale": "zh-CN", "gender": "Female", "display_name": "晓晓 · 女声 · 温暖旁白"},
    {"name": "zh-CN-XiaoyiNeural", "locale": "zh-CN", "gender": "Female", "display_name": "晓伊 · 女声 · 活泼少女"},
    {"name": "zh-CN-YunjianNeural", "locale": "zh-CN", "gender": "Male", "display_name": "云健 · 男声 · 沉稳解说"},
    {"name": "zh-CN-YunxiNeural", "locale": "zh-CN", "gender": "Male", "display_name": "云希 · 男声 · 清朗少年"},
    {"name": "zh-CN-YunxiaNeural", "locale": "zh-CN", "gender": "Male", "display_name": "云夏 · 男声 · 少年感"},
    {"name": "zh-CN-YunyangNeural", "locale": "zh-CN", "gender": "Male", "display_name": "云扬 · 男声 · 新闻播报"},
    {"name": "zh-CN-XiaochenNeural", "locale": "zh-CN", "gender": "Female", "display_name": "晓辰 · 女声 · 知性"},
    {"name": "zh-CN-XiaohanNeural", "locale": "zh-CN", "gender": "Female", "display_name": "晓涵 · 女声 · 温柔"},
    {"name": "zh-CN-XiaomengNeural", "locale": "zh-CN", "gender": "Female", "display_name": "晓梦 · 女声 · 甜美女声"},
    {"name": "zh-CN-XiaomoNeural", "locale": "zh-CN", "gender": "Female", "display_name": "晓墨 · 女声 · 清冷"},
    {"name": "zh-CN-XiaoruiNeural", "locale": "zh-CN", "gender": "Female", "display_name": "晓睿 · 女声 · 沉稳"},
    {"name": "zh-CN-XiaoshuangNeural", "locale": "zh-CN", "gender": "Female", "display_name": "晓双 · 女声 · 童声"},
    {"name": "zh-CN-XiaoxuanNeural", "locale": "zh-CN", "gender": "Female", "display_name": "晓萱 · 女声 · 干练"},
    {"name": "zh-CN-XiaoyanNeural", "locale": "zh-CN", "gender": "Female", "display_name": "晓颜 · 女声 · 亲和"},
    {"name": "zh-CN-XiaoyouNeural", "locale": "zh-CN", "gender": "Female", "display_name": "晓悠 · 女声 · 童声"},
    {"name": "zh-CN-YunfengNeural", "locale": "zh-CN", "gender": "Male", "display_name": "云枫 · 男声 · 磁性"},
    {"name": "zh-CN-YunhaoNeural", "locale": "zh-CN", "gender": "Male", "display_name": "云皓 · 男声 · 广告旁白"},
    {"name": "zh-CN-YunyeNeural", "locale": "zh-CN", "gender": "Male", "display_name": "云野 · 男声 · 稳重中年"},
    {"name": "zh-CN-YunzeNeural", "locale": "zh-CN", "gender": "Male", "display_name": "云泽 · 男声 · 沧桑老年"},
    {"name": "zh-CN-liaoning-XiaobeiNeural", "locale": "zh-CN-liaoning", "gender": "Female", "display_name": "晓北 · 女声 · 东北方言"},
    {"name": "zh-CN-shaanxi-XiaoniNeural", "locale": "zh-CN-shaanxi", "gender": "Female", "display_name": "晓妮 · 女声 · 陕西方言"},
    {"name": "zh-HK-HiuGaaiNeural", "locale": "zh-HK", "gender": "Female", "display_name": "曉佳 · 女声 · 粤语"},
    {"name": "zh-HK-HiuMaanNeural", "locale": "zh-HK", "gender": "Female", "display_name": "曉曼 · 女声 · 粤语"},
    {"name": "zh-HK-WanLungNeural", "locale": "zh-HK", "gender": "Male", "display_name": "雲龍 · 男声 · 粤语"},
    {"name": "zh-TW-HsiaoChenNeural", "locale": "zh-TW", "gender": "Female", "display_name": "曉臻 · 女声 · 台湾国语"},
    {"name": "zh-TW-HsiaoYuNeural", "locale": "zh-TW", "gender": "Female", "display_name": "曉雨 · 女声 · 台湾国语"},
    {"name": "zh-TW-YunJheNeural", "locale": "zh-TW", "gender": "Male", "display_name": "雲哲 · 男声 · 台湾国语"},
)

#: 声音列表缓存存活时间（秒）。名单很少变化，避免每次开界面都打远端接口。
_VOICE_CACHE_TTL = 30 * 60


def builtin_voices(locale_prefix: str = "zh-") -> list[dict]:
    """返回内置中文声音清单（按语言前缀过滤），供服务层降级使用。"""
    prefix = (locale_prefix or "").strip().lower()
    voices = [
        dict(voice)
        for voice in BUILTIN_ZH_VOICES
        if not prefix or voice["locale"].lower().startswith(prefix)
    ]
    return voices


class EdgeTTSProvider(VoiceProvider):
    """微软 Edge 朗读（``edge-tts``）适配层。

    只做三件事：列出声音、把文本合成为 MP3 字节、把第三方异常翻译成
    :class:`ProviderUnavailable`，让服务层能给出可操作的中文错误。

    地址、超时、代理由 ``app.core.config.Settings`` 提供（``backend/.env``）：
    ``TTS_PROXY`` / ``TTS_REQUEST_TIMEOUT`` / ``TTS_VOICE_LIST_TIMEOUT``。
    测试可直接注入 ``settings=`` 覆盖，不必改环境变量。
    """

    name = "edge-tts"

    def __init__(self, settings: Settings | None = None) -> None:
        #: 保留 Settings 实例而非每个字段值：测试替换 settings 后立即生效。
        self._settings = settings
        self._voice_cache: dict[str, tuple[float, list[dict]]] = {}

    # ------------------------------------------------------------------ 配置
    @property
    def settings(self) -> Settings:
        return self._settings if self._settings is not None else global_settings

    @property
    def proxy(self) -> str | None:
        """可选代理地址。用 SecretStr 存放，取用时显式解密，不进日志。"""
        secret = getattr(self.settings, "tts_proxy", None)
        if secret is None:
            return None
        value = secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret)
        return (value or "").strip() or None

    @property
    def request_timeout(self) -> float:
        return float(getattr(self.settings, "tts_request_timeout", 120.0) or 120.0)

    @property
    def voice_list_timeout(self) -> float:
        return float(getattr(self.settings, "tts_voice_list_timeout", 20.0) or 20.0)

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _module():
        """延迟导入 ``edge_tts``：未安装依赖时给出可操作的中文错误。"""
        try:
            import edge_tts  # noqa: PLC0415 - 延迟导入，避免拖慢应用启动
        except ImportError as exc:  # pragma: no cover - 依赖缺失路径
            raise ProviderUnavailable(
                "未安装 edge-tts 依赖，请在后端执行：.venv/bin/pip install edge-tts"
            ) from exc
        return edge_tts

    def _connect_kwargs(self) -> dict:
        """统一的连接参数：只透出代理，绝不把凭据写进日志或返回体。"""
        kwargs: dict = {}
        proxy = self.proxy
        if proxy:
            kwargs["proxy"] = proxy
        return kwargs

    @staticmethod
    def validate_options(rate: str, pitch: str, volume: str) -> tuple[str, str, str]:
        """校验并规范化音色参数，非法写法直接拒绝而不是静默忽略。"""
        return normalize_voice_options(
            rate,
            pitch,
            volume,
            default_rate="+0%",
            default_pitch="+0Hz",
            default_volume="+0%",
        )

    @staticmethod
    def _label(voice: dict) -> str:
        """给声音一个中文可读标签，前端不必自己拼英文枚举。"""
        short_name = str(voice.get("ShortName") or voice.get("name") or "")
        gender = str(voice.get("Gender") or voice.get("gender") or "")
        gender_label = {"Female": "女声", "Male": "男声"}.get(gender, "未知音色")
        friendly = str(voice.get("FriendlyName") or "").split(" - ")[0].strip()
        alias = friendly or short_name.replace("Neural", "")
        return f"{alias} · {gender_label}" if alias else gender_label

    @classmethod
    def _normalize(cls, voice: dict) -> dict:
        return {
            "name": str(voice.get("ShortName") or voice.get("name") or ""),
            "locale": str(voice.get("Locale") or voice.get("locale") or ""),
            "gender": str(voice.get("Gender") or voice.get("gender") or ""),
            "display_name": cls._label(voice),
        }

    # ------------------------------------------------------------- 声音清单
    async def list_voices(self, locale_prefix: str = "zh-") -> list[dict]:
        """实时读取声音清单，按 ``locale_prefix`` 过滤；结果带缓存。

        失败时抛 :class:`ProviderUnavailable`，由服务层决定是否回退到
        :data:`BUILTIN_ZH_VOICES` 并明确提示降级。
        """
        prefix = (locale_prefix or "").strip().lower()
        cached = self._voice_cache.get(prefix)
        if cached and time.monotonic() - cached[0] < _VOICE_CACHE_TTL:
            return cached[1]

        edge_tts = self._module()
        try:
            raw = await asyncio.wait_for(
                edge_tts.list_voices(**self._connect_kwargs()),
                timeout=self.voice_list_timeout,
            )
        except asyncio.TimeoutError as exc:
            raise ProviderUnavailable("读取 Edge-TTS 声音列表超时，请检查网络后重试") from exc
        except ProviderUnavailable:
            raise
        except Exception as exc:  # aiohttp / websocket 等第三方异常统一翻译
            raise ProviderUnavailable(f"无法读取 Edge-TTS 声音列表：{exc}") from exc

        voices = [
            self._normalize(item)
            for item in raw
            if not prefix or str(item.get("Locale", "")).lower().startswith(prefix)
        ]
        voices.sort(key=lambda v: (v["locale"], v["name"]))
        if not voices:
            raise ProviderUnavailable(
                f"Edge-TTS 未返回匹配 {locale_prefix!r} 的声音，请更换语言前缀后重试"
            )
        self._voice_cache[prefix] = (time.monotonic(), voices)
        return voices

    # ----------------------------------------------------------------- 合成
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
        """把台词合成为 MP3 字节（流式累积，可取消，带整体超时）。

        ``edge-tts`` 会自行按句子切分长文本并逐块返回音频，本方法把音频块
        拼成完整 MP3，同时记录边界元数据（用于后续字幕/音画对齐）。
        """
        content = (text or "").strip()
        if not content:
            raise ValueError("配音文本不能为空")
        if not (voice or "").strip():
            raise ValueError("必须选择配音声音")
        rate, pitch, volume = self.validate_options(rate, pitch, volume)

        edge_tts = self._module()
        try:
            communicate = edge_tts.Communicate(
                content,
                voice.strip(),
                rate=rate,
                pitch=pitch,
                volume=volume,
                receive_timeout=max(1, int(self.request_timeout)),
                **self._connect_kwargs(),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"配音参数不被 Edge-TTS 接受：{exc}") from exc

        async def _collect() -> tuple[bytes, list[dict], int]:
            buffers: list[bytes] = []
            boundaries: list[dict] = []
            count = 0
            async for chunk in communicate.stream():
                if cancel_callback and cancel_callback():
                    raise RuntimeError("GENERATION_CANCELLED_BY_USER")
                kind = chunk.get("type")
                if kind == "audio" and chunk.get("data"):
                    buffers.append(chunk["data"])
                    continue
                if kind in ("WordBoundary", "SentenceBoundary"):
                    count += 1
                    boundaries.append(
                        {
                            "type": kind,
                            "offset": chunk.get("offset"),
                            "duration": chunk.get("duration"),
                            "text": chunk.get("text"),
                        }
                    )
                    if progress_callback:
                        await progress_callback(f"已合成 {count} 段字幕边界")
            return b"".join(buffers), boundaries, count

        try:
            audio, boundaries, chunk_count = await asyncio.wait_for(
                _collect(), timeout=self.request_timeout
            )
        except RuntimeError:
            # 用户取消：保持原始标记，worker 会转成 cancelled 而不是 failed。
            raise
        except asyncio.TimeoutError as exc:
            raise ProviderUnavailable(
                "Edge-TTS 合成超时，请检查网络后重新生成配音"
            ) from exc
        except ProviderUnavailable:
            raise
        except Exception as exc:
            raise ProviderUnavailable(f"Edge-TTS 合成失败：{exc}") from exc

        if not audio:
            raise ProviderUnavailable(
                "Edge-TTS 没有返回音频数据，请检查声音名称与网络后重新生成"
            )
        return TTSResult(
            audio=audio,
            voice=voice.strip(),
            audio_format="mp3",
            chunk_count=chunk_count,
            boundaries=boundaries,
        )


def default_voice(settings: Settings | None = None) -> str:
    """默认声音（来自 ``TTS_DEFAULT_VOICE``，缺省为清朗少年音）。"""
    active = settings if settings is not None else global_settings
    return (active.tts_default_voice or DEFAULT_TTS_VOICE).strip() or DEFAULT_TTS_VOICE


def get_voice_provider(settings: Settings | None = None) -> VoiceProvider:
    """按 ``TTS_PROVIDER`` 返回配音 Provider。

    目前只实现 ``edge-tts``；配置了未知值时不静默回退，而是给出可操作的中文
    错误，避免用户以为切到了别的云厂商却仍在跑 Edge-TTS。
    """
    active = (settings or global_settings).tts_provider or "edge-tts"
    active = active.strip().lower()
    if active in ("edge-tts", "edge_tts", "edgetts"):
        return EdgeTTSProvider(settings)
    raise ProviderUnavailable(
        f"暂不支持的配音 Provider：{active!r}。当前仅支持 edge-tts，"
        "如需接入云端 TTS 请先在 app/providers 中实现对应适配层。"
    )
