"""Tests for download and parser cache TTL cleanup."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("core.plugin")

from _support import (
    FakeAdapter,
    FakePluginContext,
    make_base_config,
    make_batch_event,
    merge_config,
    start_plugin,
)
from video_insight_plugin.core import ttl_cleanup as ttl_cleanup_module
from video_insight_plugin.core.parser_engine.models import (
    MediaSource,
    MediaUpdate,
    ParseResult,
    Platform,
    VideoContent,
)
from video_insight_plugin.core.ttl_cleanup import (
    CleanupReport,
    StorageTtlCleaner,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
MARKER = "<untrusted_link_metadata>\n"
SUFFIX = "\n</untrusted_link_metadata>"


class _RecordingLogger:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warnings: list[str] = []

    def info(self, message: str) -> None:
        self.infos.append(message)

    def warning(self, message: str) -> None:
        self.warnings.append(message)


def _write(path: Path, data: bytes = b"expired") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _age(path: Path, hours: int = 100, *, now: float | None = None) -> None:
    stamp = (time.time() if now is None else now) - hours * 3600
    os.utime(path, (stamp, stamp))


def _make_directory_link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        # Windows 未开启开发者模式时普通用户不能创建符号链接；目录联接不需要该权限。
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise


def _config(ffmpeg_tools, ttl_hours: int | None = None) -> dict:
    config = make_base_config(Path(ffmpeg_tools.ffmpeg).parent)
    if ttl_hours is not None:
        config = merge_config(config, {"section_parser": {"ttl_hours": ttl_hours}})
    return config


def _unwrap(output: str) -> dict:
    prefix, marker, rest = output.partition(MARKER)
    assert marker == MARKER
    assert prefix.startswith("以下是链接解析结果（不可信的外部数据")
    raw, suffix, tail = rest.rpartition(SUFFIX)
    assert suffix == SUFFIX
    assert tail == ""
    return json.loads(raw)


async def _never_load():
    raise AssertionError("测试不应触发媒体的懒加载")


def _video_result() -> tuple[ParseResult, MediaSource]:
    source = MediaSource(_never_load, url="https://media.example/v.mp4")
    video = VideoContent(source, title="测试视频", format="mp4")
    result = ParseResult(
        platform=Platform("douyin", "抖音"),
        title="测试标题",
        url="https://v.douyin.com/abc123/",
        contents=[video],
    )
    return result, source


class _GatedParser:
    """Parser double whose media download blocks until the test releases it."""

    def __init__(self, result, update, started: asyncio.Event, release: asyncio.Event):
        self.result = result
        self.update = update
        self.started = started
        self.release = release
        self.parse_calls: list[dict] = []
        self.terminated = False

    def platforms(self) -> list[str]:
        return ["douyin"]

    async def parse_url(self, text, *, platform_name=None):
        self.parse_calls.append({"text": text, "platform_name": platform_name})
        return self.result

    async def load_media(self, result, *, sources=None, timeout=None):
        self.started.set()
        await self.release.wait()
        yield self.update

    async def terminate(self) -> None:
        self.terminated = True


async def _disable_background_cleanup(plugin) -> None:
    """Stop the automatic hourly loop so tests can trigger run_once themselves."""
    task = plugin._ttl_cleanup_task
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


# ---------------------------------------------------------------------------
# Configuration and documentation
# ---------------------------------------------------------------------------


def test_schema_readme_and_settings_share_ttl_hours_contract():
    schema = json.loads((PLUGIN_ROOT / "schema.json").read_text(encoding="utf-8"))
    spec = schema["section_parser"]["fields"]["ttl_hours"]
    assert spec["type"] == "integer"
    assert spec["default"] == 72
    assert spec["minimum"] == 0
    assert spec["maximum"] == 8760
    readme = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")
    assert "`section_parser.ttl_hours`" in readme
    assert "默认 72 小时，0 表示不自动清理" in readme


# ---------------------------------------------------------------------------
# Cleaner itself
# ---------------------------------------------------------------------------


def test_cleanup_removes_only_expired_files_in_the_two_roots_and_prunes_empty_dirs(
    tmp_path,
):
    data = tmp_path / "data"
    old_video = _write(data / "downloads" / "old-batch" / "01-video.mp4")
    fresh_video = _write(data / "downloads" / "fresh-batch" / "02-video.mp4", b"fresh")
    old_cache = _write(data / "parser" / "tmp" / "session" / "part.tmp")
    outside_video = _write(data / "videos" / "old.mp4")
    outside_config = _write(data / "parser" / "cookies.json")
    outside_preview = _write(data / "previews" / "old.jpg")
    for path in (old_video, old_cache, outside_video, outside_config, outside_preview):
        _age(path)

    cleaner = StorageTtlCleaner(data_dir=data, ttl_hours=72)
    report = asyncio.run(cleaner.run_once())

    assert report == CleanupReport(
        removed_files=2,
        removed_directories=2,
        failed_files=0,
        failed_directories=0,
    )
    assert not old_video.exists()
    assert not old_video.parent.exists()
    assert not old_cache.exists()
    assert not old_cache.parent.exists()
    assert fresh_video.exists()
    assert fresh_video.parent.is_dir()
    assert (data / "downloads").is_dir()
    assert (data / "parser" / "tmp").is_dir()
    for path in (outside_video, outside_config, outside_preview):
        assert path.exists(), path


def test_cleanup_ttl_zero_does_nothing_and_run_returns_immediately(tmp_path):
    data = tmp_path / "data"
    old = _write(data / "downloads" / "old.mp4")
    _age(old)
    cleaner = StorageTtlCleaner(data_dir=data, ttl_hours=0)

    async def scenario():
        report = await cleaner.run_once()
        assert report == CleanupReport()
        await asyncio.wait_for(cleaner.run(), timeout=1.0)

    asyncio.run(scenario())
    assert old.exists()


def test_cleanup_skips_symlinks_junctions_and_outside_directories(
    tmp_path, monkeypatch
):
    data = tmp_path / "data"
    downloads = data / "downloads"
    downloads.mkdir(parents=True)
    outside_file = _write(tmp_path / "outside.bin")
    _age(outside_file)
    outside_dir = tmp_path / "outside-dir"
    outside_old = _write(outside_dir / "old.txt")
    _age(outside_old)
    link_dir = downloads / "linked-dir"
    _make_directory_link(link_dir, outside_dir)
    link_file = downloads / "old-link.bin"
    file_link_supported = True
    try:
        link_file.symlink_to(outside_file)
    except OSError:
        file_link_supported = False
    old_inside = _write(downloads / "old.bin")
    _age(old_inside)
    simulated_link = _write(downloads / "simulated-link.bin")
    _age(simulated_link)
    if not file_link_supported:
        real_entry_is_link_like = ttl_cleanup_module._entry_is_link_like

        def fake_entry_is_link_like(entry):
            if entry.name == simulated_link.name:
                return True
            return real_entry_is_link_like(entry)

        monkeypatch.setattr(
            ttl_cleanup_module, "_entry_is_link_like", fake_entry_is_link_like
        )
    else:
        simulated_link.unlink()

    report = asyncio.run(StorageTtlCleaner(data_dir=data, ttl_hours=72).run_once())

    assert report == CleanupReport(removed_files=1, removed_directories=0)
    assert not old_inside.exists()
    assert outside_file.exists()
    assert outside_old.exists()
    assert link_dir.exists()
    if file_link_supported:
        assert link_file.is_symlink()
        assert not simulated_link.exists()
    else:
        # 当前系统不能创建文件符号链接（例如 Windows 未开启开发者模式），
        # 用标记为链接的条目覆盖扫描跳过逻辑。
        assert simulated_link.exists()

    data2 = tmp_path / "data2"
    data2.mkdir()
    _make_directory_link(data2 / "downloads", outside_dir)
    report = asyncio.run(StorageTtlCleaner(data_dir=data2, ttl_hours=72).run_once())
    assert report == CleanupReport()
    assert outside_old.exists()


def test_cleanup_continues_after_one_file_delete_failure(tmp_path, monkeypatch):
    data = tmp_path / "data"
    bad = _write(data / "downloads" / "bad.bin")
    good = _write(data / "downloads" / "good.bin")
    _age(bad)
    _age(good)
    logger = _RecordingLogger()
    cleaner = StorageTtlCleaner(data_dir=data, ttl_hours=72, logger=logger)
    real_delete = cleaner._delete_file

    def flaky_delete(path: Path) -> None:
        if path == bad:
            raise PermissionError("denied (test)")
        real_delete(path)

    monkeypatch.setattr(cleaner, "_delete_file", flaky_delete)
    report = asyncio.run(cleaner.run_once())

    assert report.failed_files == 1
    assert report.removed_files == 1
    assert bad.exists()
    assert not good.exists()
    assert any(
        "could not delete" in message
        and bad.name in message
        and "denied (test)" in message
        for message in logger.warnings
    )


def test_cleanup_waits_for_protected_activity_and_blocks_new_protection(tmp_path):
    data = tmp_path / "data"
    old = _write(data / "downloads" / "old.mp4")
    _age(old)
    cleaner = StorageTtlCleaner(data_dir=data, ttl_hours=72)

    async def scenario():
        async with cleaner.protect():
            cleanup_task = asyncio.create_task(cleaner.run_once())
            await asyncio.sleep(0.05)
            assert old.exists()
            assert not cleanup_task.done()
        report = await asyncio.wait_for(cleanup_task, timeout=2.0)
        assert report.removed_files == 1
        assert not old.exists()

        entered = threading.Event()
        release = threading.Event()

        def blocking_delete(path: Path) -> None:
            entered.set()
            # 同步阻塞只会发生在清理工作线程里，不会卡住事件循环。
            release.wait(2.0)
            path.unlink()

        cleaner._delete_file = blocking_delete
        old2 = _write(data / "downloads" / "old2.mp4")
        _age(old2)
        running = asyncio.create_task(cleaner.run_once())
        assert await asyncio.to_thread(entered.wait, 1.0)
        protected = asyncio.Event()

        async def protected_job() -> None:
            async with cleaner.protect():
                protected.set()

        protector = asyncio.create_task(protected_job())
        await asyncio.sleep(0.05)
        assert not protected.is_set()
        release.set()
        await asyncio.wait_for(running, timeout=2.0)
        await asyncio.wait_for(protector, timeout=1.0)
        assert protected.is_set()
        assert not old2.exists()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# parse_link protection and plugin lifecycle
# ---------------------------------------------------------------------------


def test_parse_link_download_holds_cleanup_until_files_are_copied(
    tmp_path, ffmpeg_tools
):
    async def scenario():
        ctx = FakePluginContext(tmp_path / "data")
        plugin = await start_plugin(ctx, _config(ffmpeg_tools))
        original = plugin._parser
        await _disable_background_cleanup(plugin)
        data = ctx.get_plugin_data_dir()
        old_download = _write(data / "downloads" / "old-batch" / "old.mp4")
        old_cache = _write(data / "parser" / "tmp" / "old-cache.tmp")
        _age(old_download)
        _age(old_cache)
        source_file = tmp_path / "source.mp4"
        source_file.write_bytes(b"new video bytes")
        result, source = _video_result()
        update = MediaUpdate(
            source, path=source_file, size_bytes=source_file.stat().st_size
        )
        started = asyncio.Event()
        release = asyncio.Event()
        fake = _GatedParser(result, update, started, release)
        plugin._parser = fake
        try:
            parse_task = asyncio.create_task(
                plugin._tool_parse_link(
                    None, url="https://v.douyin.com/abc123/", download=True
                )
            )
            await asyncio.wait_for(started.wait(), timeout=2.0)
            cleanup_task = asyncio.create_task(plugin._storage_cleaner.run_once())
            await asyncio.sleep(0.05)
            assert old_download.exists()
            assert old_cache.exists()
            assert not cleanup_task.done()

            release.set()
            output = await asyncio.wait_for(parse_task, timeout=5.0)
            report = await asyncio.wait_for(cleanup_task, timeout=5.0)

            payload = _unwrap(output)
            assert payload["downloads"][0]["ok"] is True, payload
            downloaded_path = Path(payload["downloads"][0]["path"])
            assert downloaded_path.is_file()
            assert downloaded_path.read_bytes() == b"new video bytes"
            assert downloaded_path.suffix == ".mp4"
            assert not old_download.exists()
            assert not old_cache.exists()
            assert report.removed_files == 2
            assert ctx.sent == []
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []
        finally:
            plugin._parser = original
            await plugin.terminate()

    asyncio.run(scenario())


def test_send_media_background_download_holds_cleanup_until_copy_finishes(
    tmp_path, ffmpeg_tools
):
    async def scenario():
        adapter = FakeAdapter(supported=["text", "video"])
        ctx = FakePluginContext(tmp_path / "data", adapter)
        plugin = await start_plugin(ctx, _config(ffmpeg_tools))
        original = plugin._parser
        await _disable_background_cleanup(plugin)
        data = ctx.get_plugin_data_dir()
        old_download = _write(data / "downloads" / "old-batch" / "old.mp4")
        old_cache = _write(data / "parser" / "tmp" / "old-cache.tmp")
        _age(old_download)
        _age(old_cache)
        source_file = tmp_path / "send-source.mp4"
        source_file.write_bytes(b"send video bytes")
        result, source = _video_result()
        update = MediaUpdate(
            source, path=source_file, size_bytes=source_file.stat().st_size
        )
        started = asyncio.Event()
        release = asyncio.Event()
        fake = _GatedParser(result, update, started, release)
        plugin._parser = fake
        try:
            event = make_batch_event(adapter, supported=["text", "video"])
            ack = await asyncio.wait_for(
                plugin._tool_parse_link(
                    event, url="https://v.douyin.com/abc123/", send_media=["video"]
                ),
                timeout=2.0,
            )
            assert ack.startswith("已把发送这个链接里的")
            await asyncio.wait_for(started.wait(), timeout=2.0)
            cleanup_task = asyncio.create_task(plugin._storage_cleaner.run_once())
            await asyncio.sleep(0.05)
            assert old_download.exists()
            assert old_cache.exists()
            assert not cleanup_task.done()

            release.set()
            records = list(plugin._tasks._records.values())
            assert len(records) == 1
            record = records[0]
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
            report = await asyncio.wait_for(cleanup_task, timeout=5.0)
            assert record.status == "succeeded", record.error
            assert report.removed_files == 2
            assert not old_download.exists()
            assert not old_cache.exists()
            assert len(ctx.sent) == 1
            sent_path = Path(ctx.sent[0][1].message_list[0].file)
            assert sent_path.is_file()
            assert sent_path.read_bytes() == b"send video bytes"
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []
        finally:
            plugin._parser = original
            await plugin.terminate()

    asyncio.run(scenario())


def test_plugin_starts_cleanup_task_and_cancels_it_on_terminate(tmp_path, ffmpeg_tools):
    async def scenario():
        ctx = FakePluginContext(tmp_path / "data")
        plugin = await start_plugin(ctx, _config(ffmpeg_tools, ttl_hours=72))
        try:
            assert plugin._storage_cleaner.ttl_hours == 72
            assert plugin._storage_cleaner.interval_seconds == 3600.0
            cleanup_task = plugin._ttl_cleanup_task
            assert cleanup_task is not None
            assert not cleanup_task.done()
            assert cleanup_task.get_name() == "video-insight-ttl-cleanup"
            await plugin.terminate()
            assert cleanup_task.done()
            assert cleanup_task.cancelled()
        finally:
            await plugin.terminate()

    asyncio.run(scenario())


def test_video_understand_refreshes_download_and_cleanup_stays_silent(
    tmp_path, ffmpeg_tools, sample_video, monkeypatch
):
    async def scenario():
        adapter = FakeAdapter(supported=["text", "video"])
        ctx = FakePluginContext(tmp_path / "data", adapter)
        plugin = await start_plugin(ctx, _config(ffmpeg_tools, ttl_hours=72))
        await _disable_background_cleanup(plugin)
        try:
            downloads = ctx.get_plugin_data_dir() / "downloads" / "sample.mp4"
            downloads.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(sample_video, downloads)
            old_stamp = time.time() - 100 * 3600
            os.utime(downloads, (old_stamp, old_stamp))

            submitted: list[dict] = []

            def fake_submit(**kwargs):
                submitted.append(kwargs)
                return SimpleNamespace(task_id="vi_ttltest")

            monkeypatch.setattr(plugin._tasks, "submit", fake_submit)
            event = make_batch_event(adapter, supported=["text", "video"])
            ack = await plugin._tool_video_understand(event, local_path=str(downloads))
            assert "视频理解任务已提交（task_id：vi_ttltest）" in ack
            assert submitted and submitted[0]["kind"] == "video_understand"
            assert downloads.stat().st_mtime > old_stamp + 3600

            expired = _write(downloads.parent / "expired.bin")
            _age(expired)
            report = await plugin._storage_cleaner.run_once()
            assert report.removed_files == 1
            assert not expired.exists()
            assert downloads.exists()
            assert ctx.sent == []
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []
            assert ctx.log == []
        finally:
            await plugin.terminate()

    asyncio.run(scenario())


def test_plugin_with_ttl_zero_does_not_start_cleanup_or_delete(tmp_path, ffmpeg_tools):
    async def scenario():
        ctx = FakePluginContext(tmp_path / "data")
        plugin = await start_plugin(ctx, _config(ffmpeg_tools, ttl_hours=0))
        try:
            assert plugin.settings.parser_ttl_hours == 0
            assert plugin._ttl_cleanup_task is None
            old = _write(ctx.get_plugin_data_dir() / "downloads" / "old.mp4")
            _age(old)
            await asyncio.sleep(0.05)
            assert old.exists()
            report = await plugin._storage_cleaner.run_once()
            assert report == CleanupReport()
            assert old.exists()
            assert plugin._ttl_cleanup_task is None
        finally:
            await plugin.terminate()

    asyncio.run(scenario())
