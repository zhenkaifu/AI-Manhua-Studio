"""FFmpeg / ffprobe 子进程封装（Provider 层）。

分层约束（AGENTS.md §2.2）：``app/providers/`` 只封装外部模型与远程协议，
**不直接操作数据库模型**。本模块因此只做三件事：

1. 调用本地 ``ffmpeg`` / ``ffprobe``，把 stderr 里的真实进度解析成百分比；
2. 把「可执行文件缺失 / 字幕字体缺失 / 编码失败 / 超时 / 用户取消」翻译成
   带中文说明的 :class:`FFmpegError` / :class:`FFmpegUnavailable`；
3. 提供纯函数的滤镜串与探测结果解析，方便单测直接断言而不跑子进程。

为什么字幕用 Pillow 叠加而不是 ``subtitles=`` / ``drawtext=``：
    本机 ffmpeg 构建未包含 ``libass`` / ``freetype``（实测 ``drawtext`` 过滤器
    不存在）。硬依赖这些过滤器会让整集导出在大多数 Homebrew 安装上直接失败。
    因此字幕分两条路径：
        * **烧录**：Pillow 渲染透明 PNG 字幕层 → ``overlay`` 合成（只需 ffmpeg 核心）；
        * **软字幕**：``.srt`` + ``mov_text`` 封装进 MP4，播放器可开关。
    两条路径都在本模块实现，调用方（services）不关心实现细节。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

from app.core.config import settings

#: ``ffmpeg -progress`` 输出的标准键值对中的一段
_PROGRESS_CHUNK_RE = re.compile(r"^(frame|fps|out_time_ms|out_time_us|out_time|progress)=(.*)$")
_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2}(?:\.\d+)?)$")

#: 常见中文字体候选（按平台优先顺序）。用户可用 FFMPEG_SUBTITLE_FONT 覆盖。
_FONT_CANDIDATES: tuple[str, ...] = (
    # macOS
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    # Linux
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    # Windows
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
)


class FFmpegError(RuntimeError):
    """ffmpeg 执行失败（编码错误、滤镜错误、超时等），消息已是中文可读文本。"""


class FFmpegUnavailable(FFmpegError):
    """本机没有可用的 ffmpeg / ffprobe，或缺少必需能力。"""


class FFmpegCancelled(FFmpegError):
    """用户在合成过程中主动停止。worker 会把它转成 cancelled 而不是 failed。"""


@dataclass(slots=True)
class MediaInfo:
    """一次 ffprobe 的客观结果。探测不到的字段一律 ``None``，绝不猜测。"""

    duration: float | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    has_video: bool = False
    has_audio: bool = False
    video_codec: str | None = None
    audio_codec: str | None = None

    def to_dict(self) -> dict:
        return {
            "duration": self.duration,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "has_video": self.has_video,
            "has_audio": self.has_audio,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
        }


# --------------------------------------------------------------- 可执行文件


def ffmpeg_bin() -> str:
    """当前生效的 ffmpeg 可执行文件路径（配置优先，其次 PATH）。"""
    configured = (settings.ffmpeg_bin or "").strip() or "ffmpeg"
    if os.path.sep in configured or (os.path.altsep and os.path.altsep in configured):
        return configured
    return shutil.which(configured) or configured


def ffprobe_bin() -> str:
    """当前生效的 ffprobe 可执行文件路径。"""
    configured = (settings.ffprobe_bin or "").strip() or "ffprobe"
    if os.path.sep in configured or (os.path.altsep and os.path.altsep in configured):
        return configured
    return shutil.which(configured) or configured


def ensure_available() -> dict:
    """检查 ffmpeg / ffprobe 是否可用，返回版本信息。

    缺任一工具都抛 :class:`FFmpegUnavailable`，消息直接告诉用户怎么修，
    而不是让任务在 worker 里以 ``FileNotFoundError`` 堆栈失败。
    """
    resolved_ffmpeg = ffmpeg_bin()
    resolved_probe = ffprobe_bin()
    if not (Path(resolved_ffmpeg).is_file() or shutil.which(resolved_ffmpeg)):
        raise FFmpegUnavailable(
            "未找到 ffmpeg，无法合成整集视频。"
            "请先安装 FFmpeg（macOS: `brew install ffmpeg`；Ubuntu: `apt install ffmpeg`），"
            "或在 backend/.env 中设置 FFMPEG_BIN 指向可执行文件。"
        )
    if not (Path(resolved_probe).is_file() or shutil.which(resolved_probe)):
        raise FFmpegUnavailable(
            "未找到 ffprobe，无法校验成片时长与画幅。"
            "ffprobe 通常随 FFmpeg 一起安装，请检查安装或设置 FFMPEG_PROBE_BIN。"
        )
    version = ""
    try:
        result = subprocess.run(
            [resolved_ffmpeg, "-hide_banner", "-version"],
            capture_output=True, text=True, timeout=15, check=False,
        )
        version = (result.stdout or "").splitlines()[0] if result.stdout else ""
    except (OSError, subprocess.SubprocessError):
        version = ""
    return {"ffmpeg": resolved_ffmpeg, "ffprobe": resolved_probe, "version": version}


# ------------------------------------------------------------------- 探测


def probe(path: Path | str) -> MediaInfo:
    """用 ffprobe 读取时长 / 画幅 / 帧率 / 音视频轨；失败抛中文错误。"""
    target = Path(path)
    if not target.is_file():
        raise FFmpegError(f"待探测的媒体文件不存在：{target.name}")
    command = [
        ffprobe_bin(), "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate",
        "-of", "json", str(target),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    except FileNotFoundError as exc:
        raise FFmpegUnavailable(
            "未找到 ffprobe，无法读取媒体信息。请安装 FFmpeg 或设置 FFMPEG_PROBE_BIN。"
        ) from exc
    except subprocess.SubprocessError as exc:
        raise FFmpegError(f"ffprobe 执行失败：{exc}") from exc
    if result.returncode != 0:
        raise FFmpegError(
            f"ffprobe 无法解析 {target.name}：{(result.stderr or '').strip()[:300]}"
        )
    return parse_probe_json(result.stdout or "{}")


def parse_probe_json(payload: str) -> MediaInfo:
    """把 ``ffprobe -of json`` 的输出解析成 :class:`MediaInfo`（纯函数，便于单测）。"""
    try:
        data = json.loads(payload or "{}")
    except json.JSONDecodeError:
        return MediaInfo()
    info = MediaInfo()
    raw_duration = (data.get("format") or {}).get("duration")
    try:
        value = float(raw_duration)
        info.duration = round(value, 3) if value > 0 else None
    except (TypeError, ValueError):
        info.duration = None
    for stream in data.get("streams") or []:
        kind = stream.get("codec_type")
        if kind == "video" and not info.has_video:
            info.has_video = True
            info.video_codec = stream.get("codec_name")
            info.width = int(stream["width"]) if stream.get("width") else None
            info.height = int(stream["height"]) if stream.get("height") else None
            info.fps = parse_frame_rate(stream.get("avg_frame_rate"))
        elif kind == "audio" and not info.has_audio:
            info.has_audio = True
            info.audio_codec = stream.get("codec_name")
    return info


def probe_media(path: Path | str) -> tuple[MediaInfo | None, str | None]:
    """探测媒体文件，**永不抛异常**：返回 ``(信息, 失败原因)``。

    为什么需要这一层：
        配音等「旁路」信息不该让主流程失败。合成音频已经落盘，ffprobe 缺失
        或文件损坏只应导致「时长未知」，而不是把整个配音任务标记为失败。
        因此把 :func:`probe` 的中文异常收敛成第二个返回值，调用方可以原样
        展示给用户（或写进任务阶段文案），绝不猜测时长。
    """
    try:
        return probe(path), None
    except (FFmpegError, OSError, ValueError) as exc:
        return None, str(exc) or "ffprobe 无法读取该媒体文件的时长"


def probe_duration(path: Path | str) -> float | None:
    """返回媒体文件的真实时长（秒）；探测失败返回 ``None``（**绝不猜测**）。

    这是配音时长写回、镜头时长同步、整集导出共用的唯一探测入口，
    统一走 :func:`ffprobe_bin`（可用 ``FFMPEG_PROBE_BIN`` 覆盖）。
    """
    info, _ = probe_media(path)
    return info.duration if info else None


def parse_frame_rate(value: str | None) -> float | None:
    """把 ``"30000/1001"`` 解析成 ``29.97``；无法解析返回 ``None``。"""
    if not value or "/" not in str(value):
        try:
            parsed = float(value) if value else 0.0
        except (TypeError, ValueError):
            return None
        return round(parsed, 3) if parsed > 0 else None
    numerator, _, denominator = str(value).partition("/")
    try:
        num, den = float(numerator), float(denominator)
    except ValueError:
        return None
    if den <= 0 or num <= 0:
        return None
    return round(num / den, 3)


def parse_duration(value: float | None) -> float | None:
    """规范化外部传入的时长：必须是正数，否则视为未知。"""
    try:
        parsed = float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        return None
    return round(parsed, 3) if parsed > 0 else None


# ------------------------------------------------------------------- 字体


def resolve_subtitle_font() -> str | None:
    """返回可用的中文字体路径；配置的字体不可用时回退常见候选，全失败返回 ``None``。

    ``None`` 意味着「不可能烧录字幕」——调用方必须显式降级为外挂 SRT，
    并把原因写进导出备注，而不是悄悄丢掉字幕。
    """
    configured = (settings.ffmpeg_subtitle_font or "").strip()
    if configured and Path(configured).is_file():
        return configured
    for candidate in _FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


def wrap_subtitle_text(
    text: str, max_width: int, measure: Callable[[str], float], max_lines: int = 3
) -> list[str]:
    """按像素宽度把字幕折行，最多 ``max_lines`` 行（超出的用省略号，不丢原文语义）。

    ``measure`` 是「给定字符串返回像素宽度」的回调，由调用方用真实字体提供，
    这样纯函数逻辑可以在没有 Pillow/字体的环境里被单测覆盖。
    """
    content = (text or "").strip().replace("\r\n", "\n").replace("\r", "\n")
    if not content:
        return []
    lines: list[str] = []
    for paragraph in content.split("\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        buffer = ""
        for char in paragraph:
            if buffer and measure(buffer + char) > max_width:
                lines.append(buffer)
                buffer = char
            else:
                buffer += char
        if buffer:
            lines.append(buffer)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        tail = lines[-1]
        while tail and measure(tail + "…") > max_width:
            tail = tail[:-1]
        lines[-1] = tail + "…"
    return lines


def render_subtitle_png(
    text: str,
    width: int,
    height: int,
    output: Path,
    font_path: str,
    font_size: int | None = None,
    margin_bottom: int | None = None,
) -> Path:
    """用 Pillow 把一行台词渲染成与画面同尺寸的透明 PNG（供 overlay 使用）。

    字幕放在画面下方安全区，带黑色描边以保证任何背景上都可读。
    ``font_size`` 随画面高度自适应（720p 约 30px），避免 4K 成片字幕过小。
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as exc:  # pragma: no cover - Pillow 已是硬依赖
        raise FFmpegUnavailable(
            "缺少 Pillow，无法烧录中文字幕。请执行 `pip install pillow` 后重试。"
        ) from exc

    size = font_size or max(18, round(height * 0.042))
    bottom = margin_bottom if margin_bottom is not None else max(16, round(height * 0.055))
    try:
        font = ImageFont.truetype(font_path, size)
    except OSError as exc:
        raise FFmpegError(f"字幕字体无法加载：{Path(font_path).name}") from exc

    max_text_width = max(64, width - 2 * round(width * 0.06))
    lines = wrap_subtitle_text(text, max_text_width, lambda s: font.getlength(s))
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    if not lines:
        canvas.save(output)
        return output

    draw = ImageDraw.Draw(canvas)
    line_height = round(size * 1.34)
    stroke = max(2, round(size * 0.12))
    total_height = line_height * len(lines)
    y = height - bottom - total_height
    for index, line in enumerate(lines):
        text_width = draw.textlength(line, font=font)
        x = max(8, round((width - text_width) / 2))
        draw.text(
            (x, y + index * line_height),
            line,
            font=font,
            fill=(255, 255, 255, 255),
            stroke_width=stroke,
            stroke_fill=(0, 0, 0, 235),
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output)
    return output


# ----------------------------------------------------------------- 执行


def run(
    args: Sequence[str],
    *,
    duration: float | None = None,
    timeout: float | None = None,
    on_progress: Callable[[int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    cwd: Path | None = None,
) -> str:
    """同步执行 ffmpeg，按真实输出时长回报进度，支持协作式取消。

    * ``args`` 不含可执行文件本身，函数内部会补 ``-nostdin -y -hide_banner``；
    * 进度来自 ``-progress pipe:1`` 的 ``out_time_us``，除以目标时长得到百分比——
      这是 ffmpeg 的真实进度，而不是按时间猜的数字；
    * ``is_cancelled()`` 返回 ``True`` 时立刻终止子进程并抛
      :class:`FFmpegCancelled`，不留僵尸进程。
    """
    command = [ffmpeg_bin(), "-nostdin", "-hide_banner", "-y"]
    if duration and on_progress:
        command += ["-progress", "pipe:1", "-nostats"]
    command += [str(part) for part in args]

    limit = timeout or settings.ffmpeg_export_timeout_seconds
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(cwd) if cwd else None,
        )
    except FileNotFoundError as exc:
        raise FFmpegUnavailable(
            "未找到 ffmpeg，无法合成视频。请安装 FFmpeg 或设置 FFMPEG_BIN。"
        ) from exc

    started = time.monotonic()
    last_report = -1
    stdout_chunks: list[str] = []
    try:
        assert process.stdout is not None
        for raw in process.stdout:
            stdout_chunks.append(raw)
            parsed = _parse_progress_line(raw)
            if parsed is None or not duration or on_progress is None:
                continue
            seconds = parsed
            percent = int(max(0.0, min(1.0, seconds / duration)) * 100)
            if percent != last_report:
                last_report = percent
                on_progress(percent)
            if is_cancelled and is_cancelled():
                _terminate(process)
                raise FFmpegCancelled("用户已停止整集合成")
            if time.monotonic() - started > limit:
                _terminate(process)
                raise FFmpegError(f"ffmpeg 合成超时（超过 {int(limit)} 秒），已终止")
        stderr = process.stderr.read() if process.stderr else ""
        process.wait(timeout=30)
    except BaseException:
        _terminate(process)
        raise
    finally:
        for stream in (process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:  # pragma: no cover - 关闭已关闭的管道
                pass

    if process.returncode != 0:
        detail = (stderr or "").strip().splitlines()
        tail = " / ".join(detail[-4:]) if detail else "无错误输出"
        raise FFmpegError(f"ffmpeg 合成失败（返回码 {process.returncode}）：{tail[:500]}")
    if duration and on_progress and last_report < 100:
        on_progress(100)
    return "".join(stdout_chunks)


def _parse_progress_line(line: str) -> float | None:
    """解析一行 ``-progress`` 输出，返回已处理秒数；非进度行返回 ``None``。"""
    match = _PROGRESS_CHUNK_RE.match(line.strip())
    if not match:
        return None
    key, value = match.group(1), match.group(2).strip()
    if key in ("out_time_us", "out_time_ms"):
        try:
            # 两个键历史上都按微秒输出；ffmpeg 自己也保留了这段兼容行为。
            return float(value) / 1_000_000
        except ValueError:
            return None
    if key == "out_time":
        parsed = _TIME_RE.match(value)
        if not parsed:
            return None
        hours, minutes, seconds = parsed.groups()
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return None


def _terminate(process: subprocess.Popen) -> None:
    """先请求退出，再兜底强杀，确保不会留下占用 CPU 的孤儿 ffmpeg。"""
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        try:
            process.kill()
            process.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):  # pragma: no cover
            pass


# --------------------------------------------------------------- 滤镜构造


def normalize_video_filter(width: int, height: int, fps: int) -> str:
    """等比缩放 + 居中黑边填充 + 统一 SAR/帧率。

    所有镜头先被规范到同一画幅，拼接时才可能用 ``-c copy`` 而无需二次编码。
    """
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
        f"setsar=1,fps={fps}"
    )


def loop_image_filter(
    width: int, height: int, fps: int, duration: float, fade: float = 0.0
) -> str:
    """把一张定稿图转成指定时长的视频流（该镜头还没有分镜视频时用这个）。

    刻意**不做** ``zoompan`` 推拉：输入是 ``-loop 1`` 的图片，每个输入帧都会
    再展开 ``d`` 帧，既浪费 CPU 又容易让时长失控（历史试验里一段 3 秒镜头
    实际渲染了 2000 多帧）。定格 + 精确 ``trim`` 才是可预期、可校验的行为；
    真正的动态由用户在视频阶段生成的 ``ShotVideo`` 提供。
    """
    chain = f"{normalize_video_filter(width, height, fps)},trim=duration={duration:.3f},setpts=PTS-STARTPTS"
    if fade > 0:
        chain += f",fade=t=in:st=0:d={fade}"
    return chain


def fit_video_filter(
    width: int, height: int, fps: int, duration: float, fade: float = 0.0
) -> str:
    """把已有分镜视频规范到目标画幅/帧率，并按需要的时长补帧或裁切。

    分镜视频通常比剧本要求的时长短（本地 LTX 只出几秒）。这里用
    ``tpad`` 克隆末帧补齐，再用 ``trim`` 精确截到目标时长——绝不改动
    用户已选定的 ``ShotVideo`` 文件本身。
    """
    base = normalize_video_filter(width, height, fps)
    chain = (
        f"{base},"
        f"tpad=stop_mode=clone:stop_duration={max(duration, 0.1) + 1:.3f},"
        f"trim=duration={duration:.3f},setpts=PTS-STARTPTS"
    )
    if fade > 0:
        chain += f",fade=t=in:st=0:d={fade}"
    return chain


def audio_pad_filter() -> str:
    """把配音规范到 44.1kHz 立体声并补静音，便于与静音底轨混音。"""
    return "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,apad"


def bgm_mix_filter(volume: float) -> str:
    """背景音乐：循环源已在输入端 ``-stream_loop -1``，这里只调音量并与人声混音。"""
    return (
        f"[1:a]volume={max(0.0, min(1.0, volume)):.3f},aresample=44100,"
        f"aformat=sample_fmts=fltp:channel_layouts=stereo[bg];"
        f"[0:a][bg]amix=inputs=2:duration=first:dropout_transition=0,"
        f"alimiter=limit=0.95[aout]"
    )


# ------------------------------------------------------------------ 临时目录


def make_workdir(parent: Path, prefix: str = "export_") -> Path:
    """在受控目录下创建本次合成的私有工作目录（不落到系统 /tmp 之外）。"""
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=str(parent)))


def cleanup_workdir(path: Path | None) -> None:
    """合成结束（无论成功失败）清理中间片段目录；失败只记录不抛错。"""
    if not path:
        return
    try:
        shutil.rmtree(path, ignore_errors=True)
    except OSError:  # pragma: no cover - 清理失败不应影响导出结果
        pass


def format_srt_timestamp(seconds: float) -> str:
    """把秒数格式化为 SRT 时间戳 ``HH:MM:SS,mmm``。"""
    total_ms = max(0, int(round(seconds * 1000)))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def build_srt(cues: Iterable[dict]) -> str:
    """把 ``[{"start": 0.0, "end": 2.5, "text": "..."}]`` 渲染成 SRT 文本。"""
    blocks: list[str] = []
    index = 1
    for cue in cues:
        text = (cue.get("text") or "").strip()
        if not text:
            continue
        start = max(0.0, float(cue.get("start") or 0.0))
        end = max(start + 0.2, float(cue.get("end") or start + 0.2))
        blocks.append(
            f"{index}\n{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}\n{text}\n"
        )
        index += 1
    return "\n".join(blocks)


# --------------------------------------------------------- concat / 滤镜图


def escape_concat_path(path: Path | str) -> str:
    """把路径写进 concat 解复用器清单，按 ffmpeg 约定转义单引号。

    concat 清单格式是 ``file '<路径>'``；路径里出现单引号时必须写成
    ``'\''``，否则解复用器会把路径截断，导致「文件不存在」的诡异失败。
    """
    text = str(path).replace("'", "'\\''")
    return f"file '{text}'"


def concat_list_content(paths: Iterable[Path | str]) -> str:
    """生成 concat 解复用器清单文本（纯函数，便于单测）。

    只做「每行一个 file 指令」这一件事：片段统一转码成相同编码参数后，
    拼接阶段就可以 ``-c copy``，不必二次编码，整集导出速度主要取决于此。
    """
    lines = [escape_concat_path(path) for path in paths]
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


#: 镜头音效默认独立音量（0–1）：清晰呈现环境/动作音效，但不抢台词人声。
DEFAULT_SFX_VOLUME = 0.5

#: BGM 闪避（sidechaincompress）默认参数：配音出现时压低 BGM，台词结束后平滑恢复。
BGM_DUCK_THRESHOLD = 0.02
BGM_DUCK_RATIO = 8
BGM_DUCK_ATTACK_MS = 20
BGM_DUCK_RELEASE_MS = 300

#: 闪避**生效**的机器可读标记（写进 manifest 的 ``bgm_duck`` 字段）。
BGM_DUCK_SIDECHAIN = "sidechaincompress"
#: 闪避滤镜不可用时的显式回退标记：BGM 仍以固定音量出声，绝不静默变无声。
BGM_DUCK_FALLBACK = "fallback_volume"
#: 没有启用闪避（无配音 / 无 BGM / 用户关闭闪避）。
BGM_DUCK_OFF = "off"


#: 闪避滤镜不可用时写进交付 notes 的固定说明（显式降级，绝不静默）。
BGM_DUCK_FALLBACK_NOTE = (
    "本机 ffmpeg 缺少 sidechaincompress 闪避滤镜，BGM 未做自动闪避，"
    "已按固定音量作为底层输出（配音仍完整混入）"
)


def duck_filter(voice_label: str, bgm_label: str) -> str:
    """生成「配音出现时压低 BGM」的 sidechaincompress 闪避链（纯函数）。

    ``voice_label`` 是配音总线的 ``asplit`` 侧链副本标签，``bgm_label`` 是
    BGM 原始标签；输出标签为 ``<bgm_label>_duck``，调用方据此继续下游混音。
    参数（threshold/ratio/attack/release）取自「人声一开口就让位、台词结束
    0.3 秒内平滑恢复」的听感值，全部来自模块常量，便于统一调参。
    """
    return (
        f"[{voice_label}][{bgm_label}]sidechaincompress="
        f"threshold={BGM_DUCK_THRESHOLD}:ratio={BGM_DUCK_RATIO}:"
        f"attack={BGM_DUCK_ATTACK_MS}:release={BGM_DUCK_RELEASE_MS}:"
        f"makeup=1[{bgm_label}_duck]"
    )


def _sfx_level_pairs(
    sfx_inputs: Sequence[int | tuple[int, float]] | None,
    default_level: float,
) -> list[tuple[int, float]]:
    """把 ``sfx_inputs`` 规整成 ``[(输入序号, 音量)]``（纯函数，去重保序）。

    每个元素可以是输入序号 ``int``（音量取 ``default_level``），也可以是
    ``(输入序号, 音量)`` 二元组。同一输入序号只保留第一次出现——同一音效文件
    被多个标签命中时不应重复叠加，否则音量会翻倍。
    """
    pairs: list[tuple[int, float]] = []
    seen: set[int] = set()
    for item in sfx_inputs or ():
        if item is None:
            continue
        if isinstance(item, (tuple, list)):
            index = int(item[0])
            raw_level = item[1] if len(item) > 1 and item[1] is not None else default_level
        else:
            index = int(item)
            raw_level = default_level
        if index in seen:
            continue
        seen.add(index)
        pairs.append((index, max(0.0, min(1.0, float(raw_level)))))
    return pairs


def bgm_duck_mode(*, duck_bgm: bool, duck_available: bool,
                  has_voice: bool, has_bgm: bool) -> str:
    """判断本次片段 BGM 闪避的实际模式（纯函数，写入 manifest 供事后核对）。

    * 无 BGM 或无配音 → :data:`BGM_DUCK_OFF`（没有可闪避的组合）；
    * 启用闪避且本机 ffmpeg 支持 ``sidechaincompress`` → :data:`BGM_DUCK_SIDECHAIN`；
    * 启用闪避但滤镜缺失 / 用户关闭 → :data:`BGM_DUCK_FALLBACK`：
      BGM 照常以固定音量出声，但**必须**在 manifest 里显式标注这是降级。
    """
    if not has_bgm or not has_voice:
        return BGM_DUCK_OFF
    if duck_bgm and duck_available:
        return BGM_DUCK_SIDECHAIN
    return BGM_DUCK_FALLBACK


def segment_audio_plan(
    *,
    has_voice: bool,
    has_bgm: bool,
    duck_bgm: bool,
    duck_available: bool,
    sfx_count: int = 0,
) -> dict:
    """单个片段的多轨音源规划（**纯函数**，manifest / 缓存键 / notes 共用口径）。

    返回::

        {"bgm_duck": "sidechaincompress"|"fallback_volume"|"off",
         "sfx_count": n,          # 实际混入的音效条数（missing 的不算）
         "duck_note": str|None}   # 只有回退时才给出中文说明

    为什么单独抽出来：滤镜串只是「怎么做」，而 ``bgm_duck`` 是**产物事实**，
    必须能被逐镜记录、被缓存键感知、被交付 notes 解释；三者共用同一个判定，
    才不会出现「滤镜走了别路、manifest 却写着闪避生效」的自相矛盾。
    """
    mode = bgm_duck_mode(
        duck_bgm=duck_bgm,
        duck_available=duck_available,
        has_voice=has_voice,
        has_bgm=has_bgm,
    )
    return {
        "bgm_duck": mode,
        "sfx_count": max(0, int(sfx_count or 0)),
        "duck_note": BGM_DUCK_FALLBACK_NOTE if mode == BGM_DUCK_FALLBACK else None,
    }


def segment_filtergraph(
    video_chain: str,
    duration: float,
    *,
    video_input: int = 0,
    silent_input: int | None = None,
    voice_input: int | None = None,
    sfx_inputs: Sequence[int | tuple[int, float]] | None = None,
    bgm_input: int | None = None,
    subtitle_input: int | None = None,
    bgm_volume: float = 0.18,
    sfx_volume: float = DEFAULT_SFX_VOLUME,
    duck_bgm: bool = True,
    duck_available: bool = True,
) -> tuple[str, str, str]:
    """构造单个镜头片段的 ``-filter_complex``，返回 ``(graph, 视频标签, 音频标签)``。

    多轨混音架构（T17）：
        * 配音总线（``voice_input``，已包含本镜全部对白 + 旁白行）保持原始人声音量；
        * 0..N 条镜头音效（``sfx_inputs``）各自按独立音量调整后叠加：每个元素可以是
          输入序号 ``int``（音量取 ``sfx_volume``）或 ``(输入序号, 音量)`` 二元组；
        * 整集 BGM（``bgm_input``）按 ``bgm_volume`` 压低作为底层；当同时存在配音与
          BGM 且启用 ``duck_bgm``（且 ``duck_available`` 为真）时，用 ``asplit=2``
          复制配音总线作为 ``sidechaincompress`` 侧链控制信号，使配音出现时 BGM
          自动闪避、台词结束后平滑恢复；
        * 所有音轨先 ``apad`` 补齐并统一 ``atrim`` 到镜头时长，再经
          ``amix(normalize=0) + alimiter`` 混音，防止路数变化导致人声忽大忽小或削波。

    * 输入编号由调用方决定（本函数只拼滤镜串），覆盖
      「有/无配音」「0..N 条音效」「有/无 BGM」「烧录/不烧录字幕」全部组合。
    * ``duck_available=False`` 表示本机 ffmpeg 不支持 ``sidechaincompress``：
      此时显式回退为固定音量（BGM 照常出声），并由调用方在 manifest 记
      ``bgm_duck=fallback_volume`` 降级，**绝不静默丢掉 BGM 声音**。
    """
    seconds = max(0.1, float(duration))
    trim_tail = f"atrim=duration={seconds:.3f},asetpts=PTS-STARTPTS"
    chains: list[str] = [f"[{video_input}:v]{video_chain}[v0]"]
    video_label = "v0"
    if subtitle_input is not None:
        chains.append(f"[v0][{subtitle_input}:v]overlay=0:0:format=auto[vout]")
        video_label = "vout"

    should_duck = bool(
        duck_bgm and duck_available
        and voice_input is not None and bgm_input is not None
    )
    sources: list[str] = []
    if silent_input is not None:
        chains.append(f"[{silent_input}:a]{audio_pad_filter()},{trim_tail}[bed]")
        sources.append("[bed]")
    if voice_input is not None:
        if should_duck:
            chains.append(
                f"[{voice_input}:a]{audio_pad_filter()},{trim_tail},"
                "asplit=2[vox][vox_sc]"
            )
        else:
            chains.append(f"[{voice_input}:a]{audio_pad_filter()},{trim_tail}[vox]")
        sources.append("[vox]")

    default_level = max(0.0, min(1.0, float(sfx_volume)))
    for idx, (sfx_in, level) in enumerate(_sfx_level_pairs(sfx_inputs, default_level)):
        label = f"sfx{idx}"
        # adelay=0|0：音效显式对齐到片段起点（每个声道 0ms）。看似恒等，但它锁定了
        # 「音效永远从这一镜的 0 秒开始」的口径——未来若改为按台词时间码插入，
        # 只改这里的毫秒值即可，不必重排整条 amix 链。
        chains.append(
            f"[{sfx_in}:a]adelay=0|0,volume={level:.3f},{audio_pad_filter()},"
            f"{trim_tail}[{label}]"
        )
        sources.append(f"[{label}]")

    if bgm_input is not None:
        level = max(0.0, min(1.0, float(bgm_volume)))
        if should_duck:
            chains.append(
                f"[{bgm_input}:a]volume={level:.3f},{audio_pad_filter()},"
                f"{trim_tail}[bgm_raw]"
            )
            chains.append(duck_filter("vox_sc", "bgm_raw"))
            chains.append("[bgm_raw_duck]anull[bgm]")
        else:
            chains.append(
                f"[{bgm_input}:a]volume={level:.3f},{audio_pad_filter()},"
                f"{trim_tail}[bgm]"
            )
        sources.append("[bgm]")

    if not sources:
        raise ValueError("片段至少需要一条音源（静音底轨 / 配音 / 音效 / 背景音乐）")
    if len(sources) == 1:
        chains.append(f"{sources[0]}{trim_tail}[aout]")
    else:
        chains.append(
            "".join(sources)
            + f"amix=inputs={len(sources)}:duration=first:dropout_transition=0:"
            f"normalize=0,alimiter=limit=0.95,{trim_tail}[aout]"
        )
    return ";".join(chains) + ";", video_label, "aout"


# ------------------------------------------------- 单镜头「视频 + 配音」合音预览


def preview_mix_args(
    video: Path,
    voice: Path,
    output: Path,
    *,
    pad_to: float | None = None,
    audio_bitrate: str = "160k",
) -> list[str]:
    """构造「单镜头视频 + 配音」合音预览的 ffmpeg 参数（纯函数，便于单测）。

    为什么这是**纯 CPU** 操作：
        合音只做一次音视频封装/复用，不触发任何扩散或变形模型推理，因此可以
        与图片/视频生成任务并行执行而不争用显存——这也是验收标准里
        「合音预览不占显存」的实现基础。

    两条路径，必须显式区分（绝不静默改变画面时长）：

    * ``pad_to`` 为 ``None`` 或不大于视频时长 → 画面原样，视频流 ``-c:v copy``
      （零重编码、秒级返回）；
    * ``pad_to`` 大于视频时长 → ``tpad=stop_mode=clone`` 克隆末帧补到目标时长。
      此时**必须重编码**，否则容器里视频轨与配音轨长度不一致，播放器会在
      结尾黑屏或提前静音。

    配音一律 ``apad`` + ``atrim`` 到画面时长：台词比画面短就补静音，
    台词比画面长则由 ``pad_to`` 先把画面拉长，绝不截断人声。
    """
    video_seconds = probe_duration(video) or 0.0
    target = float(pad_to) if pad_to else video_seconds
    needs_pad = target > video_seconds + 0.05
    duration = max(0.1, target if needs_pad else video_seconds)
    audio_chain = (
        f"[1:a]{audio_pad_filter()},"
        f"atrim=duration={duration:.3f},asetpts=PTS-STARTPTS[aout]"
    )
    if needs_pad:
        chains = (
            f"[0:v]tpad=stop_mode=clone:stop_duration={duration + 1:.3f},"
            f"trim=duration={duration:.3f},setpts=PTS-STARTPTS[vout];"
            f"{audio_chain}"
        )
        map_video = ["-map", "[vout]"]
        video_codec = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                       "-pix_fmt", "yuv420p"]
    else:
        chains = audio_chain
        map_video = ["-map", "0:v"]
        video_codec = ["-c:v", "copy"]
    return [
        "-i", str(video),
        "-i", str(voice),
        "-filter_complex", chains,
        *map_video,
        "-map", "[aout]",
        *video_codec,
        "-c:a", "aac", "-b:a", str(audio_bitrate), "-ar", "44100", "-ac", "2",
        "-movflags", "+faststart",
        str(output),
    ]


def mix_voice_into_video(
    video: Path,
    voice: Path,
    output: Path,
    *,
    pad_to: float | None = None,
    audio_bitrate: str = "160k",
    timeout: float | None = None,
) -> MediaInfo:
    """把配音与单镜头视频合成一条预览 MP4，返回 ffprobe 的实测结果。

    Provider 层只负责「调 ffmpeg + 翻译中文错误」；素材解析、路径安全与时长
    决策都在 ``services`` 层完成，本函数不接触任何数据库模型。
    """
    for path, label in ((video, "分镜视频"), (voice, "配音音频")):
        if not Path(path).is_file():
            raise FFmpegError(f"{label}文件已丢失，无法生成合音预览，请重新生成")
    args = preview_mix_args(
        Path(video), Path(voice), Path(output),
        pad_to=pad_to, audio_bitrate=audio_bitrate,
    )
    run(args, timeout=timeout)
    if not Path(output).is_file():
        raise FFmpegError("合音预览未生成文件，请重试或检查素材是否损坏")
    info = probe(output)
    if not info.has_video or not info.has_audio:
        raise FFmpegError("合音预览缺少视频或音频轨，请重试")
    return info


__all__ = [
    "BGM_DUCK_ATTACK_MS",
    "BGM_DUCK_FALLBACK_NOTE",
    "BGM_DUCK_RATIO",
    "BGM_DUCK_RELEASE_MS",
    "BGM_DUCK_THRESHOLD",
    "DEFAULT_SFX_VOLUME",
    "FFmpegCancelled",
    "FFmpegError",
    "FFmpegUnavailable",
    "MediaInfo",
    "audio_pad_filter",
    "bgm_mix_filter",
    "build_srt",
    "cleanup_workdir",
    "concat_list_content",
    "ensure_available",
    "escape_concat_path",
    "ffmpeg_bin",
    "ffprobe_bin",
    "fit_video_filter",
    "format_srt_timestamp",
    "loop_image_filter",
    "make_workdir",
    "normalize_video_filter",
    "parse_duration",
    "parse_frame_rate",
    "parse_probe_json",
    "probe_duration",
    "probe_media",
    "probe",
    "render_subtitle_png",
    "mix_voice_into_video",
    "preview_mix_args",
    "resolve_subtitle_font",
    "run",
    "segment_audio_plan",
    "segment_filtergraph",
    "wrap_subtitle_text",
]
