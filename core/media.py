"""FFmpeg-based video/audio preprocessing and data-URI builders.

This is the video_vision kernel (probe / limits / compress / cache / preview)
adapted for Video Insight, extended with MP3 audio preparation for the
Gemini-only audio understanding path.  Videos are trimmed/re-encoded into
H.264 MP4; audio is normalized to MP3 with the same duration and size policy.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import InsightError
from .security import clean_text, human_size
from .settings import Settings
from .time_segments import TimeSelection

MB = 1024 * 1024
MAX_DATA_URI_CHARS = 18 * 1024 * 1024
DATA_URI_PREFIX = "data:video/mp4;base64,"
AUDIO_DATA_URI_PREFIX = "data:audio/mpeg;base64,"
_PROBE_TIMEOUT_SEC = 20.0
_PREVIEW_TIMEOUT_SEC = 20.0


@dataclass(frozen=True)
class FFmpegTools:
    ffmpeg: str
    ffprobe: str


@dataclass(frozen=True)
class MediaProbe:
    duration_sec: float
    has_video: bool
    has_audio: bool = False


@dataclass(frozen=True)
class PreparedMedia:
    path: Path
    duration_sec: float
    source_size_bytes: int
    final_size_bytes: int
    source_duration_sec: float
    processing: str
    cache_hit: bool = False
    trimmed: bool = False


def max_data_uri_payload_bytes() -> int:
    """Conservative raw-size cap for the 18 MB data URI length limit."""
    return ((MAX_DATA_URI_CHARS - 64) // 4) * 3


def _first_existing(directory: Path, name: str) -> str | None:
    for candidate in (directory / name, directory / f"{name}.exe"):
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return None


def resolve_ffmpeg_tools(configured: str = "") -> FFmpegTools:
    """Resolve ffmpeg and ffprobe from a configured path/directory or PATH."""
    raw = (configured or "").strip().strip('"').strip("'")
    if raw:
        candidate = Path(raw).expanduser()
        if candidate.is_dir():
            directory = candidate.resolve()
            ffmpeg = _first_existing(directory, "ffmpeg")
            ffprobe = _first_existing(directory, "ffprobe")
            if not ffmpeg or not ffprobe:
                raise InsightError("配置的 FFmpeg 目录中找不到 ffmpeg 或 ffprobe，请检查 ffmpeg_path")
            return FFmpegTools(ffmpeg=ffmpeg, ffprobe=ffprobe)
        resolved: Path | None = None
        if candidate.is_file():
            resolved = candidate.resolve()
        else:
            which = shutil.which(raw)
            if which:
                resolved = Path(which).resolve()
        if resolved is None:
            raise InsightError("找不到配置的 FFmpeg，请检查 ffmpeg_path")
        if resolved.name.lower().startswith("ffprobe"):
            ffprobe = str(resolved)
            ffmpeg = _first_existing(resolved.parent, "ffmpeg") or shutil.which("ffmpeg")
            if not ffmpeg:
                raise InsightError("找到了 ffprobe 但找不到 ffmpeg，请将 ffmpeg 放在同目录或加入 PATH")
            return FFmpegTools(ffmpeg=ffmpeg, ffprobe=ffprobe)
        ffmpeg = str(resolved)
        ffprobe = _first_existing(resolved.parent, "ffprobe") or shutil.which("ffprobe")
        if not ffprobe:
            raise InsightError("找到了 ffmpeg 但找不到 ffprobe，请将 ffprobe 放在同目录或加入 PATH")
        return FFmpegTools(ffmpeg=ffmpeg, ffprobe=ffprobe)
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise InsightError("找不到 ffmpeg 或 ffprobe：请安装 FFmpeg 并加入 PATH，或在插件配置中填写 ffmpeg_path")
    return FFmpegTools(ffmpeg=ffmpeg, ffprobe=ffprobe)


def _safe_unlink(path: Path) -> None:
    try:
        Path(path).unlink()
    except OSError:
        pass


async def _kill_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        process.kill()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=5.0)
    except (asyncio.TimeoutError, ProcessLookupError):
        pass


async def _run_process(
    args: list[str],
    timeout_sec: float,
    *,
    label: str,
) -> tuple[int, bytes, bytes]:
    kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        process = await asyncio.create_subprocess_exec(*args, **kwargs)
    except (OSError, ValueError, NotImplementedError) as exc:
        raise InsightError(f"无法启动 {label}：{type(exc).__name__}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        await _kill_process(process)
        raise InsightError(f"{label}超时（超过 {timeout_sec:g} 秒）")
    except asyncio.CancelledError:
        await _kill_process(process)
        raise
    return int(process.returncode or 0), stdout or b"", stderr or b""


async def probe_media(
    tools: FFmpegTools, source: Path, *, media_kind: str = "video"
) -> MediaProbe:
    """Return duration and stream presence for a video, audio or unknown file.

    media_kind=video keeps the original strict behavior (a video stream is
    required).  media_kind=audio accepts audio-only files, and media_kind=auto
    accepts either so the caller can discover the actual kind.  Embedded album
    art (attached_pic) is not treated as a video stream.
    """
    mode = media_kind if media_kind in {"video", "audio", "auto"} else "video"
    noun = {"video": "视频", "audio": "音频", "auto": "媒体"}[mode]
    args = [
        tools.ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type,duration:stream_disposition=attached_pic",
        "-of",
        "json",
        str(source),
    ]
    code, stdout, _stderr = await _run_process(args, _PROBE_TIMEOUT_SEC, label="ffprobe")
    if code != 0:
        raise InsightError(f"无法读取{noun}信息（可能不是有效的{noun}文件）")
    try:
        payload = json.loads(stdout.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeError) as exc:
        raise InsightError(f"无法解析{noun}信息") from exc
    if not isinstance(payload, dict):
        raise InsightError(f"无法解析{noun}信息")
    durations: list[float] = []
    format_info = payload.get("format")
    if isinstance(format_info, dict):
        try:
            value = float(format_info.get("duration"))
            if math.isfinite(value) and value > 0:
                durations.append(value)
        except (TypeError, ValueError):
            pass
    streams = payload.get("streams")
    has_video = False
    has_audio = False
    if isinstance(streams, list):
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            codec_type = stream.get("codec_type")
            disposition = stream.get("disposition")
            attached_pic = False
            if isinstance(disposition, dict):
                try:
                    attached_pic = int(disposition.get("attached_pic") or 0) == 1
                except (TypeError, ValueError):
                    attached_pic = False
            if codec_type == "video" and not attached_pic:
                has_video = True
            elif codec_type == "audio":
                has_audio = True
            try:
                value = float(stream.get("duration"))
                if math.isfinite(value) and value > 0:
                    durations.append(value)
            except (TypeError, ValueError):
                pass
    if mode == "video":
        if not has_video:
            raise InsightError("文件中没有可用的视频画面")
    elif mode == "audio":
        if not has_audio:
            raise InsightError("文件中没有可用的音频")
    elif not has_video and not has_audio:
        raise InsightError("文件中没有可用的视频或音频")
    if not durations:
        raise InsightError(f"无法读取{noun}时长")
    return MediaProbe(duration_sec=max(durations), has_video=has_video, has_audio=has_audio)


async def probe_duration(
    tools: FFmpegTools, source: Path, *, media_kind: str = "video"
) -> float:
    return (await probe_media(tools, source, media_kind=media_kind)).duration_sec


def content_hash(path: Path, chunk_size: int = MB, *, media_label: str = "视频") -> str:
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError as exc:
        raise InsightError(f"无法读取源{media_label}文件") from exc
    return digest.hexdigest()[:32]


async def compress_video(
    source: Path,
    output: Path,
    *,
    tools: FFmpegTools,
    max_mb: float,
    crf: int = 30,
    preset: str = "veryfast",
    max_duration_sec: float = 0.0,
    timeout: float = 45.0,
    duration: float | None = None,
) -> str:
    """Compress source into output, optionally trimming, with a hard size cap.

    The bitrate math follows the video_vision kernel; -fs is the hard file-size
    stop and CRF remains content-adaptive.  The caller must still verify the
    actual final size because FFmpeg's -fs can overshoot slightly.
    """
    target_mb = float(max_mb)
    if not math.isfinite(target_mb) or target_mb <= 0:
        raise InsightError("压缩目标体积配置无效")
    src = Path(source)
    out = Path(output)
    total_duration = float(duration or 0.0)
    if not math.isfinite(total_duration) or total_duration <= 0:
        total_duration = (await probe_media(tools, src)).duration_sec
    trim_to = 0.0
    if max_duration_sec and max_duration_sec > 0 and total_duration > max_duration_sec + 0.05:
        trim_to = float(max_duration_sec)
    effective_duration = max(0.5, trim_to if trim_to > 0 else total_duration)
    budget_kbits = max(1.0, target_mb) * 8192.0 * 0.92
    total_kbps = budget_kbits / effective_duration
    video_kbps = max(120.0, total_kbps - 96.0)
    hard_limit_bytes = max(1024, int(target_mb * MB))
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InsightError("无法创建压缩输出目录") from exc
    _safe_unlink(out)
    args = [tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(src)]
    if trim_to > 0:
        args.extend(["-t", f"{trim_to:.3f}"])
    args.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            str(preset),
            "-crf",
            str(int(crf)),
            "-maxrate",
            f"{int(video_kbps)}k",
            "-bufsize",
            f"{int(video_kbps)}k",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            "-fs",
            str(hard_limit_bytes),
            str(out),
        ]
    )
    try:
        code, _stdout, stderr = await _run_process(args, float(timeout), label="视频压缩")
    except InsightError:
        _safe_unlink(out)
        raise
    if code != 0:
        _safe_unlink(out)
        detail, _ = clean_text(stderr.decode("utf-8", errors="replace"), 240)
        detail = (
            detail.replace(str(src), "[source]")
            .replace(str(out), "[output]")
            .replace("\n", " | ")
        )
        suffix = f"：{detail}" if detail else ""
        raise InsightError(f"视频压缩失败（FFmpeg 退出码 {code}）{suffix}")
    try:
        size = out.stat().st_size
    except OSError:
        raise InsightError("视频压缩失败：未生成输出文件")
    if size <= 0:
        _safe_unlink(out)
        raise InsightError("视频压缩失败：输出文件为空")
    return str(out)


async def compress_audio(
    source: Path,
    output: Path,
    *,
    tools: FFmpegTools,
    max_mb: float,
    max_duration_sec: float = 0.0,
    timeout: float = 600.0,
    duration: float | None = None,
) -> str:
    """转码音频为 MP3（可选裁剪开头末尾），按目标体积选择码率并加硬上限。

    输入不论是否有内嵌封面都只映射第一条音频流；低码率时降低采样率和声道，
    保证 45 分钟级别也能在合理体积内完成。调用方仍需检查最终文件大小。
    """
    target_mb = float(max_mb)
    if not math.isfinite(target_mb) or target_mb <= 0:
        raise InsightError("压缩目标体积配置无效")
    src = Path(source)
    out = Path(output)
    total_duration = float(duration or 0.0)
    if not math.isfinite(total_duration) or total_duration <= 0:
        total_duration = (await probe_media(tools, src, media_kind="audio")).duration_sec
    trim_to = 0.0
    if (
        max_duration_sec
        and max_duration_sec > 0
        and total_duration > max_duration_sec + 0.05
    ):
        trim_to = float(max_duration_sec)
    effective_duration = max(0.5, trim_to if trim_to > 0 else total_duration)
    budget_kbits = max(1.0, target_mb) * 8192.0 * 0.92
    desired_kbps = int(budget_kbits / effective_duration)
    # MPEG-1 Layer III 在 44.1/48 kHz 支持 32–320 kbps；更低码率由 MPEG-2
    # (22.05 kHz) 提供 8–24 kbps，避免长音频达不到 8 MB 目标。
    standard = (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
    bitrate = 8
    for candidate in standard:
        if candidate <= max(8, desired_kbps):
            bitrate = candidate
    sample_rate = 22050 if bitrate <= 32 else 44100
    hard_limit_bytes = max(1024, int(target_mb * MB))
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InsightError("无法创建压缩输出目录") from exc
    _safe_unlink(out)
    args = [
        tools.ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        str(src),
    ]
    if trim_to > 0:
        args.extend(["-t", f"{trim_to:.3f}"])
    args.extend(
        [
            "-vn",
            "-map",
            "0:a:0",
            "-c:a",
            "libmp3lame",
            "-b:a",
            f"{bitrate}k",
            "-ar",
            str(sample_rate),
        ]
    )
    if bitrate <= 64:
        args.extend(["-ac", "1"])
    args.extend(["-fs", str(hard_limit_bytes), str(out)])
    try:
        code, _stdout, stderr = await _run_process(args, float(timeout), label="音频压缩")
    except InsightError:
        _safe_unlink(out)
        raise
    if code != 0:
        _safe_unlink(out)
        detail, _ = clean_text(stderr.decode("utf-8", errors="replace"), 240)
        detail = (
            detail.replace(str(src), "[source]")
            .replace(str(out), "[output]")
            .replace("\n", " | ")
        )
        suffix = f"：{detail}" if detail else ""
        raise InsightError(f"音频压缩失败（FFmpeg 退出码 {code}）{suffix}")
    try:
        size = out.stat().st_size
    except OSError:
        raise InsightError("音频压缩失败：未生成输出文件")
    if size <= 0:
        _safe_unlink(out)
        raise InsightError("音频压缩失败：输出文件为空")
    return str(out)


async def cut_video_segments(
    source: Path,
    output: Path,
    selection: TimeSelection,
    *,
    tools: FFmpegTools,
    has_audio: bool | None = None,
    timeout: float = 60.0,
) -> Path:
    """按已解析时间段裁剪视频并拼接为一个 MP4，保留音轨。"""
    src = Path(source)
    out = Path(output)
    if not selection.segments:
        raise InsightError("没有可用于裁剪的时间段")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InsightError("无法创建裁剪输出目录") from exc
    _safe_unlink(out)
    if has_audio is None:
        has_audio = (await probe_media(tools, src)).has_audio
    parts_dir = Path(tempfile.mkdtemp(prefix="vi_segments_", dir=str(out.parent)))
    try:
        parts: list[Path] = []
        for index, segment in enumerate(selection.segments):
            part = parts_dir / f"part_{index:02d}.mp4"
            args = [
                tools.ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-i",
                str(src),
                "-ss",
                f"{segment.start_sec:.3f}",
                "-t",
                f"{segment.duration_sec:.3f}",
                "-map",
                "0:v:0",
            ]
            if has_audio:
                args.extend(["-map", "0:a:0?"])
            args.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "18",
                    "-pix_fmt",
                    "yuv420p",
                ]
            )
            if has_audio:
                args.extend(["-c:a", "aac", "-b:a", "128k"])
            args.extend(["-avoid_negative_ts", "make_zero", str(part)])
            code, _stdout, stderr = await _run_process(
                args, float(timeout), label="视频裁剪"
            )
            if code != 0:
                detail, _ = clean_text(stderr.decode("utf-8", errors="replace"), 240)
                detail = (
                    detail.replace(str(src), "[source]")
                    .replace(str(part), "[output]")
                    .replace("\n", " | ")
                )
                suffix = f"：{detail}" if detail else ""
                raise InsightError(f"视频裁剪失败（FFmpeg 退出码 {code}）{suffix}")
            try:
                if part.stat().st_size <= 0:
                    raise InsightError("视频裁剪失败：输出文件为空")
            except OSError as exc:
                raise InsightError("视频裁剪失败：未生成输出文件") from exc
            parts.append(part)

        if len(parts) == 1:
            os.replace(parts[0], out)
        else:
            concat_file = parts_dir / "concat.txt"
            lines: list[str] = []
            for part in parts:
                quoted = part.resolve().as_posix().replace("'", "'\\''")
                lines.append(f"file '{quoted}'")
            concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            args = [
                tools.ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_file),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(out),
            ]
            code, _stdout, stderr = await _run_process(
                args, float(timeout), label="视频拼接"
            )
            if code != 0:
                detail, _ = clean_text(stderr.decode("utf-8", errors="replace"), 240)
                detail = (
                    detail.replace(str(parts_dir), "[parts]")
                    .replace(str(out), "[output]")
                    .replace("\n", " | ")
                )
                suffix = f"：{detail}" if detail else ""
                raise InsightError(f"视频拼接失败（FFmpeg 退出码 {code}）{suffix}")
            try:
                if out.stat().st_size <= 0:
                    raise InsightError("视频拼接失败：输出文件为空")
            except OSError as exc:
                raise InsightError("视频拼接失败：未生成输出文件") from exc

        try:
            await probe_media(tools, out)
        except InsightError:
            _safe_unlink(out)
            raise
        return out
    finally:
        shutil.rmtree(parts_dir, ignore_errors=True)


async def cut_audio_segments(
    source: Path,
    output: Path,
    selection: TimeSelection,
    *,
    tools: FFmpegTools,
    timeout: float = 60.0,
) -> Path:
    """按已解析时间段裁剪音频并拼接为一个 MP3。"""
    src = Path(source)
    out = Path(output)
    if not selection.segments:
        raise InsightError("没有可用于裁剪的时间段")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InsightError("无法创建音频裁剪输出目录") from exc
    _safe_unlink(out)
    parts_dir = Path(tempfile.mkdtemp(prefix="vi_audio_segments_", dir=str(out.parent)))
    try:
        parts: list[Path] = []
        for index, segment in enumerate(selection.segments):
            part = parts_dir / f"part_{index:02d}.mp3"
            args = [
                tools.ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-i",
                str(src),
                "-ss",
                f"{segment.start_sec:.3f}",
                "-t",
                f"{segment.duration_sec:.3f}",
                "-vn",
                "-map",
                "0:a:0",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "128k",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-avoid_negative_ts",
                "make_zero",
                str(part),
            ]
            code, _stdout, stderr = await _run_process(
                args, float(timeout), label="音频裁剪"
            )
            if code != 0:
                detail, _ = clean_text(stderr.decode("utf-8", errors="replace"), 240)
                detail = (
                    detail.replace(str(src), "[source]")
                    .replace(str(part), "[output]")
                    .replace("\n", " | ")
                )
                suffix = f"：{detail}" if detail else ""
                raise InsightError(f"音频裁剪失败（FFmpeg 退出码 {code}）{suffix}")
            try:
                if part.stat().st_size <= 0:
                    raise InsightError("音频裁剪失败：输出文件为空")
            except OSError as exc:
                raise InsightError("音频裁剪失败：未生成输出文件") from exc
            parts.append(part)

        if len(parts) == 1:
            os.replace(parts[0], out)
        else:
            concat_file = parts_dir / "concat.txt"
            lines: list[str] = []
            for part in parts:
                quoted = part.resolve().as_posix().replace("'", "'\\''")
                lines.append(f"file '{quoted}'")
            concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            args = [
                tools.ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_file),
                "-c",
                "copy",
                str(out),
            ]
            code, _stdout, stderr = await _run_process(
                args, float(timeout), label="音频拼接"
            )
            if code != 0:
                detail, _ = clean_text(stderr.decode("utf-8", errors="replace"), 240)
                detail = (
                    detail.replace(str(parts_dir), "[parts]")
                    .replace(str(out), "[output]")
                    .replace("\n", " | ")
                )
                suffix = f"：{detail}" if detail else ""
                raise InsightError(f"音频拼接失败（FFmpeg 退出码 {code}）{suffix}")
            try:
                if out.stat().st_size <= 0:
                    raise InsightError("音频拼接失败：输出文件为空")
            except OSError as exc:
                raise InsightError("音频拼接失败：未生成输出文件") from exc

        try:
            await probe_media(tools, out, media_kind="audio")
        except InsightError:
            _safe_unlink(out)
            raise
        return out
    finally:
        shutil.rmtree(parts_dir, ignore_errors=True)


class VideoCache:
    """Small file cache for processed videos/audio, bounded by total MB and LRU."""

    def __init__(self, directory: Path, max_mb: float, logger: Any = None):
        self.directory = Path(directory)
        self.max_bytes = max(0, int(float(max_mb) * MB))
        self.logger = logger
        self._lock = threading.Lock()
        if self.max_bytes > 0:
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self._warn("video-insight cache directory is unavailable", exc)

    def _warn(self, message: str, exc: BaseException) -> None:
        if self.logger is None:
            return
        try:
            self.logger.warning("%s (%s)", message, type(exc).__name__)
        except Exception:
            pass

    def _cache_path(self, key: str, suffix: str = ".mp4") -> Path:
        safe = "".join(ch for ch in str(key) if ch.isalnum() or ch in "._-")[:80]
        if not safe:
            safe = "cache"
        extension = suffix if suffix in {".mp4", ".mp3"} else ".mp4"
        return self.directory / f"{safe}{extension}"

    def lookup(self, key: str, dest: Path, *, suffix: str = ".mp4") -> Path | None:
        if self.max_bytes <= 0:
            return None
        with self._lock:
            cached = self._cache_path(key, suffix)
            try:
                if cached.stat().st_size <= 0:
                    return None
                target = Path(dest)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(cached, target)
                try:
                    os.utime(cached, None)
                except OSError:
                    pass
                return target
            except OSError:
                return None

    def store(self, key: str, source: Path, *, suffix: str = ".mp4") -> bool:
        if self.max_bytes <= 0:
            return False
        with self._lock:
            target = self._cache_path(key, suffix)
            temp = target.with_name(target.name + ".tmp")
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, temp)
                os.replace(temp, target)
                try:
                    os.utime(target, None)
                except OSError:
                    pass
                self._enforce_locked()
                return True
            except OSError as exc:
                _safe_unlink(temp)
                self._warn("video-insight cache store failed", exc)
                return False

    def remove(self, key: str, *, suffix: str = ".mp4") -> None:
        with self._lock:
            _safe_unlink(self._cache_path(key, suffix))

    def _enforce_locked(self) -> None:
        entries: list[tuple[float, int, Path]] = []
        total = 0
        try:
            candidates = list(self.directory.iterdir())
        except OSError:
            return
        for entry in candidates:
            if entry.suffix not in {".mp4", ".mp3"}:
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            entries.append((stat.st_mtime, stat.st_size, entry))
            total += stat.st_size
        if total <= self.max_bytes:
            return
        entries.sort(key=lambda item: item[0])
        for _mtime, size, entry in entries:
            if total <= self.max_bytes:
                break
            try:
                entry.unlink()
                total -= size
            except OSError:
                pass


class MediaProcessor:
    """Apply size/duration policy and produce a sendable MP4/MP3 (or as-is file)."""

    def __init__(
        self,
        settings: Settings,
        tools: FFmpegTools,
        cache: VideoCache | None = None,
        logger: Any = None,
    ):
        self.settings = settings
        self.tools = tools
        self.cache = cache
        self.logger = logger
        configured_cap = int(settings.max_size_mb * MB)
        # 配置上限不再套用 13.5 MiB 的内联 data URI 阈值：OpenAI 兼容的大文件走流式发送，
        # Gemini 原生超过内联阈值时走 Files API；内联构建函数仍会单独检查 data URI 上限。
        self.effective_max_bytes = max(1, configured_cap)
        self._effective_mb = self.effective_max_bytes / MB

    def _debug(self, message: str, *args: Any) -> None:
        if self.logger is None:
            return
        try:
            self.logger.debug(message, *args)
        except Exception:
            pass

    def _reject_message(
        self,
        duration_sec: float,
        source_size: int,
        max_bytes: int | None = None,
        *,
        media_kind: str = "video",
    ) -> str:
        limit_bytes = self.effective_max_bytes if max_bytes is None else max_bytes
        is_audio = media_kind == "audio"
        limit_sec = (
            self.settings.audio_max_duration_sec
            if is_audio
            else self.settings.max_duration_sec
        )
        label = "音频" if is_audio else "视频"
        reasons: list[str] = []
        if duration_sec > limit_sec + 0.05:
            reasons.append(f"时长 {duration_sec:.1f} 秒超过上限 {limit_sec:g} 秒")
        if source_size > limit_bytes:
            reasons.append(
                f"文件 {human_size(source_size)} 超过上限 {human_size(limit_bytes)}"
            )
        return (
            f"{label}超出处理限制（"
            + "；".join(reasons)
            + f"），当前设置为拒绝处理超限{label}"
        )

    async def _make_cache_key(
        self,
        source: Path,
        target_mb: float,
        trim_cap: float,
        effective_mb: float | None = None,
        *,
        media_kind: str = "video",
    ) -> str:
        is_audio = media_kind == "audio"
        source_hash = await asyncio.to_thread(
            content_hash,
            source,
            media_label="音频" if is_audio else "视频",
        )
        cap_mb = self._effective_mb if effective_mb is None else effective_mb
        if is_audio:
            policy = (
                f"audio|v1|action={self.settings.oversize_action}"
                f"|target={target_mb:.4f}|cap={cap_mb:.4f}|trim={trim_cap:.3f}"
            )
        else:
            policy = (
                f"v2|action={self.settings.oversize_action}|target={target_mb:.4f}"
                f"|cap={cap_mb:.4f}|trim={trim_cap:.3f}"
                f"|crf={self.settings.compress_crf}|preset={self.settings.compress_preset}"
            )
        return hashlib.sha256(f"{source_hash}|{policy}".encode("utf-8")).hexdigest()[:40]

    async def prepare(
        self,
        source: Path,
        temp_dir: Path,
        *,
        max_bytes: int | None = None,
        media_kind: str = "video",
        compress_to_limit: bool = False,
    ) -> PreparedMedia:
        """Return an MP4/MP3 that fits the active size cap or raise a readable error.

        max_bytes overrides the default OpenAI-compatible data URI limit for
        callers such as the Gemini native path.  compress_to_limit makes the
        Gemini native path compress up to max_bytes instead of compress_max_mb.
        """
        src = Path(source)
        work = Path(temp_dir)
        try:
            work.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise InsightError("无法创建临时目录") from exc
        if media_kind == "audio":
            return await self._prepare_audio(
                src,
                work,
                max_bytes=max_bytes,
                compress_to_limit=compress_to_limit,
            )
        try:
            source_size = src.stat().st_size
        except OSError as exc:
            raise InsightError("无法读取源视频文件") from exc
        if source_size <= 0:
            raise InsightError("源视频文件为空")
        probe = await probe_media(self.tools, src)
        duration = probe.duration_sec
        limit_bytes = (
            self.effective_max_bytes if max_bytes is None else max(1, int(max_bytes))
        )
        limit_mb = limit_bytes / MB
        over_duration = duration > self.settings.max_duration_sec + 0.05
        over_size = source_size > limit_bytes
        if not over_duration and not over_size and src.suffix.lower() == ".mp4":
            return PreparedMedia(
                path=src,
                duration_sec=duration,
                source_size_bytes=source_size,
                final_size_bytes=source_size,
                source_duration_sec=duration,
                processing="as_is",
                cache_hit=False,
                trimmed=False,
            )
        action = self.settings.oversize_action
        if (over_duration or over_size) and action == "reject":
            raise InsightError(self._reject_message(duration, source_size, limit_bytes))
        trim_cap = float(self.settings.max_duration_sec) if over_duration else 0.0
        if over_duration or over_size:
            if action == "compress" and not compress_to_limit:
                target_mb = min(float(self.settings.compress_max_mb), limit_mb)
            else:
                target_mb = limit_mb
        else:
            target_mb = limit_mb
        target_mb = max(0.05, target_mb)
        cache_key: str | None = None
        if self.cache is not None:
            cache_key = await self._make_cache_key(
                src, target_mb, trim_cap, effective_mb=limit_mb
            )
            cached = await asyncio.to_thread(self.cache.lookup, cache_key, work / "prepared.mp4")
            if cached is not None:
                try:
                    cached_size = cached.stat().st_size
                    cached_probe = await probe_media(self.tools, cached)
                    if 0 < cached_size <= limit_bytes:
                        self._debug(
                            "video-insight cache hit (%s, %s)",
                            cached_probe.duration_sec,
                            human_size(cached_size),
                        )
                        return PreparedMedia(
                            path=cached,
                            duration_sec=cached_probe.duration_sec,
                            source_size_bytes=source_size,
                            final_size_bytes=cached_size,
                            source_duration_sec=duration,
                            processing="truncated" if over_duration else "compressed",
                            cache_hit=True,
                            trimmed=over_duration,
                        )
                except (InsightError, OSError):
                    pass
                await asyncio.to_thread(self.cache.remove, cache_key)
        output = work / "processed.mp4"
        attempt_target = target_mb
        final_size = 0
        for _attempt in range(3):
            await compress_video(
                src,
                output,
                tools=self.tools,
                max_mb=attempt_target,
                crf=self.settings.compress_crf,
                preset=self.settings.compress_preset,
                max_duration_sec=trim_cap,
                timeout=self.settings.compress_timeout_sec,
                duration=duration,
            )
            try:
                final_size = output.stat().st_size
            except OSError as exc:
                raise InsightError("视频处理失败：未生成输出文件") from exc
            if 0 < final_size <= limit_bytes:
                break
            attempt_target *= 0.85
        else:
            _safe_unlink(output)
            raise InsightError(
                f"视频压缩结果仍超过可发送上限（{human_size(limit_bytes)}），请缩短视频或降低分辨率后重试"
            )
        if final_size <= 0:
            _safe_unlink(output)
            raise InsightError("视频处理失败：输出文件为空")
        processed_probe = await probe_media(self.tools, output)
        if self.cache is not None and cache_key:
            await asyncio.to_thread(self.cache.store, cache_key, output)
        self._debug(
            "video-insight prepared video (%s -> %s, %s, cache_hit=False)",
            human_size(source_size),
            human_size(final_size),
            "truncated" if over_duration else "compressed",
        )
        return PreparedMedia(
            path=output,
            duration_sec=processed_probe.duration_sec,
            source_size_bytes=source_size,
            final_size_bytes=final_size,
            source_duration_sec=duration,
            processing="truncated" if over_duration else "compressed",
            cache_hit=False,
            trimmed=over_duration,
        )

    async def _prepare_audio(
        self,
        src: Path,
        work: Path,
        *,
        max_bytes: int | None,
        compress_to_limit: bool,
    ) -> PreparedMedia:
        """把音频准备成可发送的 MP3，并在超时长/超体积时按配置处理。"""
        try:
            source_size = src.stat().st_size
        except OSError as exc:
            raise InsightError("无法读取源音频文件") from exc
        if source_size <= 0:
            raise InsightError("源音频文件为空")
        probe = await probe_media(self.tools, src, media_kind="audio")
        duration = probe.duration_sec
        limit_bytes = (
            self.effective_max_bytes if max_bytes is None else max(1, int(max_bytes))
        )
        limit_mb = limit_bytes / MB
        over_duration = duration > self.settings.audio_max_duration_sec + 0.05
        over_size = source_size > limit_bytes
        if not over_duration and not over_size and src.suffix.lower() == ".mp3":
            return PreparedMedia(
                path=src,
                duration_sec=duration,
                source_size_bytes=source_size,
                final_size_bytes=source_size,
                source_duration_sec=duration,
                processing="as_is",
                cache_hit=False,
                trimmed=False,
            )
        action = self.settings.oversize_action
        if (over_duration or over_size) and action == "reject":
            raise InsightError(
                self._reject_message(
                    duration, source_size, limit_bytes, media_kind="audio"
                )
            )
        trim_cap = (
            float(self.settings.audio_max_duration_sec) if over_duration else 0.0
        )
        if over_duration or over_size:
            if action == "compress" and not compress_to_limit:
                target_mb = min(float(self.settings.compress_max_mb), limit_mb)
            else:
                target_mb = limit_mb
        else:
            target_mb = limit_mb
        target_mb = max(0.05, target_mb)
        if over_duration:
            processing = "truncated"
        elif over_size:
            processing = "compressed"
        else:
            processing = "converted"
        cache_key: str | None = None
        if self.cache is not None:
            cache_key = await self._make_cache_key(
                src,
                target_mb,
                trim_cap,
                effective_mb=limit_mb,
                media_kind="audio",
            )
            cached = await asyncio.to_thread(
                self.cache.lookup, cache_key, work / "prepared.mp3", suffix=".mp3"
            )
            if cached is not None:
                try:
                    cached_size = cached.stat().st_size
                    cached_probe = await probe_media(
                        self.tools, cached, media_kind="audio"
                    )
                    if 0 < cached_size <= limit_bytes:
                        self._debug(
                            "video-insight cache hit audio (%s, %s)",
                            cached_probe.duration_sec,
                            human_size(cached_size),
                        )
                        return PreparedMedia(
                            path=cached,
                            duration_sec=cached_probe.duration_sec,
                            source_size_bytes=source_size,
                            final_size_bytes=cached_size,
                            source_duration_sec=duration,
                            processing=processing,
                            cache_hit=True,
                            trimmed=over_duration,
                        )
                except (InsightError, OSError):
                    pass
                await asyncio.to_thread(
                    self.cache.remove, cache_key, suffix=".mp3"
                )
        output = work / "processed.mp3"
        attempt_target = target_mb
        final_size = 0
        for _attempt in range(3):
            await compress_audio(
                src,
                output,
                tools=self.tools,
                max_mb=attempt_target,
                max_duration_sec=trim_cap,
                timeout=self.settings.compress_timeout_sec,
                duration=duration,
            )
            try:
                final_size = output.stat().st_size
            except OSError as exc:
                raise InsightError("音频处理失败：未生成输出文件") from exc
            if 0 < final_size <= limit_bytes:
                break
            attempt_target *= 0.85
        else:
            _safe_unlink(output)
            raise InsightError(
                f"音频压缩结果仍超过可发送上限（{human_size(limit_bytes)}），请缩短音频或降低音质后重试"
            )
        if final_size <= 0:
            _safe_unlink(output)
            raise InsightError("音频处理失败：输出文件为空")
        processed_probe = await probe_media(self.tools, output, media_kind="audio")
        if self.cache is not None and cache_key:
            await asyncio.to_thread(
                self.cache.store, cache_key, output, suffix=".mp3"
            )
        self._debug(
            "video-insight prepared audio (%s -> %s, %s, cache_hit=False)",
            human_size(source_size),
            human_size(final_size),
            processing,
        )
        return PreparedMedia(
            path=output,
            duration_sec=processed_probe.duration_sec,
            source_size_bytes=source_size,
            final_size_bytes=final_size,
            source_duration_sec=duration,
            processing=processing,
            cache_hit=False,
            trimmed=over_duration,
        )


def build_video_data_uri(path: Path) -> str:
    """Read a prepared MP4 and return a base64 data URI within the size cap."""
    source = Path(path)
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise InsightError("无法读取处理后的视频文件") from exc
    if not data:
        raise InsightError("处理后的视频文件为空")
    if len(data) > max_data_uri_payload_bytes():
        raise InsightError("视频超过可发送的体积上限")
    encoded = base64.b64encode(data).decode("ascii")
    uri = DATA_URI_PREFIX + encoded
    if len(uri) > MAX_DATA_URI_CHARS:
        raise InsightError("视频 data URI 超过发送上限")
    return uri


def build_audio_data_uri(path: Path) -> str:
    """Read a prepared MP3 and return a base64 data URI within the size cap."""
    source = Path(path)
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise InsightError("无法读取处理后的音频文件") from exc
    if not data:
        raise InsightError("处理后的音频文件为空")
    if len(data) > max_data_uri_payload_bytes():
        raise InsightError("音频超过可发送的体积上限")
    encoded = base64.b64encode(data).decode("ascii")
    uri = AUDIO_DATA_URI_PREFIX + encoded
    if len(uri) > MAX_DATA_URI_CHARS:
        raise InsightError("音频 data URI 超过发送上限")
    return uri


async def extract_preview(
    prepared: PreparedMedia,
    output: Path,
    *,
    tools: FFmpegTools,
    max_width: int = 960,
) -> Path:
    """Extract one JPEG frame; raise InsightError so the caller can ignore it."""
    out = Path(output)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InsightError("无法创建预览图目录") from exc
    width = max(16, int(max_width))
    seek = min(1.0, max(0.0, prepared.duration_sec * 0.1))
    attempts = [seek] if seek <= 0.001 else [seek, 0.0]
    filter_arg = f"scale='min({width},iw)':-2"
    for position in attempts:
        _safe_unlink(out)
        args = [
            tools.ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-ss",
            f"{position:.3f}",
            "-i",
            str(prepared.path),
            "-frames:v",
            "1",
            "-vf",
            filter_arg,
            "-q:v",
            "3",
            str(out),
        ]
        try:
            code, _stdout, _stderr = await _run_process(args, _PREVIEW_TIMEOUT_SEC, label="预览帧抽取")
        except InsightError:
            _safe_unlink(out)
            raise
        if code == 0:
            try:
                if out.stat().st_size > 0:
                    return out
            except OSError:
                pass
    _safe_unlink(out)
    raise InsightError("无法从视频中抽取预览帧")
