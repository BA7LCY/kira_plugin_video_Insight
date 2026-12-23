"""Helpers that generate small real MP4 fixtures with FFmpeg."""

from __future__ import annotations

import subprocess
from pathlib import Path


def generate_video(
    destination: Path | str,
    ffmpeg: str,
    *,
    duration: float = 2.0,
    size: str = "320x240",
    rate: int = 15,
    preset: str = "ultrafast",
    crf: int | None = None,
    audio: bool = True,
) -> tuple[bool, str]:
    """Render a synthetic MPEG-4 test clip. Returns (ok, error_detail)."""
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    args = [
        str(ffmpeg),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=duration={duration}:size={size}:rate={rate}",
    ]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
    args += ["-c:v", "libx264", "-preset", preset, "-pix_fmt", "yuv420p"]
    if crf is not None:
        args += ["-crf", str(crf)]
    if audio:
        args += ["-c:a", "aac", "-b:a", "64k", "-shortest"]
    args.append(str(path))
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace")[-800:]
        return False, f"ffmpeg exit {completed.returncode}: {stderr}"
    try:
        if path.is_file() and path.stat().st_size > 0:
            return True, ""
    except OSError as exc:
        return False, str(exc)
    return False, "ffmpeg produced no output file"


def generate_audio(
    destination: Path | str,
    ffmpeg: str,
    *,
    duration: float = 2.0,
    frequency: int = 440,
    bitrate: str = "64k",
) -> tuple[bool, str]:
    """Render a small synthetic MP3 fixture. Returns (ok, error_detail)."""
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    args = [
        str(ffmpeg),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={frequency}:duration={duration}",
        "-vn",
        "-c:a",
        "libmp3lame",
        "-b:a",
        bitrate,
        str(path),
    ]
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace")[-800:]
        return False, f"ffmpeg exit {completed.returncode}: {stderr}"
    try:
        if path.is_file() and path.stat().st_size > 0:
            return True, ""
    except OSError as exc:
        return False, str(exc)
    return False, "ffmpeg produced no output file"
