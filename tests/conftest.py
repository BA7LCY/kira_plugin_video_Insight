"""Shared pytest setup: locate KiraAI, plugin root and FFmpeg fixtures."""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent


def _find_kira_root() -> Path | None:
    configured = os.environ.get("KIRA_AI_ROOT") or os.environ.get("KIRA_ROOT")
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured))
    cwd = Path.cwd()
    for base in (cwd, *cwd.parents, PLUGIN_ROOT, *PLUGIN_ROOT.parents):
        candidates.append(base / "KiraAI")
        candidates.append(base)
    seen: set[str] = set()
    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            continue
        key = str(resolved).lower()
        if key in seen:
            continue
        seen.add(key)
        if (resolved / "core" / "plugin" / "__init__.py").is_file():
            return resolved
    return None


KIRA_ROOT = _find_kira_root()


def _is_plugin_root(entry: str) -> bool:
    """Return whether a sys.path entry points at this plugin's root directory."""
    try:
        candidate = Path(entry or os.getcwd()).expanduser().resolve()
    except OSError:
        return False
    return candidate == PLUGIN_ROOT


# 插件根目录不能留在 sys.path：本地 core 包会挡住 KiraAI 的 core。
# 测试需要的辅助模块在 tests/ 下，插件本身通过合成包导入。
sys.path[:] = [entry for entry in sys.path if not _is_plugin_root(entry)]
for entry in (str(TESTS_DIR),):
    while entry in sys.path:
        sys.path.remove(entry)
    sys.path.insert(0, entry)
if KIRA_ROOT is not None:
    kira_text = str(KIRA_ROOT)
    while kira_text in sys.path:
        sys.path.remove(kira_text)
    sys.path.append(kira_text)

    # KiraAI 一导入 core.logging_manager 就会在数据目录写入轮转日志；
    # 测试时指向临时目录，避免写进插件目录或 KiraAI 的 data。
    from core.utils.path_utils import init_paths

    _TEST_DATA_DIR = Path(tempfile.mkdtemp(prefix="video-insight-tests-"))
    init_paths(data_dir=str(_TEST_DATA_DIR))
    atexit.register(shutil.rmtree, _TEST_DATA_DIR, ignore_errors=True)

# 用合成包暴露插件，让测试以 video_insight_plugin.core.* 和
# video_insight_plugin.main 导入；包内模块使用相对导入。
_PACKAGE_NAME = "video_insight_plugin"
if _PACKAGE_NAME not in sys.modules:
    _plugin_package = types.ModuleType(_PACKAGE_NAME)
    _plugin_package.__path__ = [str(PLUGIN_ROOT)]
    _plugin_package.__package__ = _PACKAGE_NAME
    sys.modules[_PACKAGE_NAME] = _plugin_package


@pytest.fixture(scope="session")
def ffmpeg_tools():
    """Return FFmpegTools or skip when FFmpeg is not installed."""
    try:
        from video_insight_plugin.core.media import resolve_ffmpeg_tools

        return resolve_ffmpeg_tools()
    except Exception as exc:  # pragma: no cover - environment skip
        pytest.skip(f"ffmpeg/ffprobe not available: {exc}")


@pytest.fixture(scope="session")
def sample_video(tmp_path_factory, ffmpeg_tools):
    """A two-second, low-resolution MP4 used for local and URL tests."""
    from _videos import generate_video

    path = tmp_path_factory.mktemp("sample_video") / "sample.mp4"
    ok, detail = generate_video(
        path,
        ffmpeg_tools.ffmpeg,
        duration=2.0,
        rate=15,
        preset="ultrafast",
    )
    if not ok:
        pytest.skip(f"cannot generate sample video: {detail}")
    return path


@pytest.fixture(scope="session")
def sample_audio(tmp_path_factory, ffmpeg_tools):
    """A two-second, low-bitrate MP3 used for local, URL and parser audio tests."""
    from _videos import generate_audio

    path = tmp_path_factory.mktemp("sample_audio") / "sample.mp3"
    ok, detail = generate_audio(
        path,
        ffmpeg_tools.ffmpeg,
        duration=2.0,
    )
    if not ok:
        pytest.skip(f"cannot generate sample audio: {detail}")
    return path


@pytest.fixture(scope="session")
def large_video(tmp_path_factory, ffmpeg_tools):
    """A six-second MP4 above one megabyte for oversize compression tests."""
    from _videos import generate_video

    path = tmp_path_factory.mktemp("large_video") / "large.mp4"
    ok, detail = generate_video(
        path,
        ffmpeg_tools.ffmpeg,
        duration=6.0,
        size="640x360",
        rate=24,
        crf=10,
        preset="ultrafast",
    )
    if not ok:
        pytest.skip(f"cannot generate large sample video: {detail}")
    if path.stat().st_size <= 1024 * 1024:
        pytest.skip("generated large sample is unexpectedly small")
    return path
