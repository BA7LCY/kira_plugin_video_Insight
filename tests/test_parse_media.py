"""测试把解析结果的主要媒体下载到插件数据目录。"""

from __future__ import annotations

import asyncio
import errno

import pytest

from video_insight_plugin.core.parse_media import (
    download_primary_media,
    iter_video_contents,
)
from video_insight_plugin.core.parse_output import serialize_parse_result
from video_insight_plugin.core.parser_engine.models import (
    Author,
    ImageContent,
    LinkContent,
    MediaSource,
    MediaUpdate,
    Platform,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)


async def _never_load():
    raise AssertionError("测试不应触发媒体加载")


def _source(url: str = "") -> MediaSource:
    return MediaSource(_never_load, url=url)


class FakeMediaService:
    """记录 load_media 调用的异步生成器服务替身。"""

    def __init__(self, updates=(), *, block_after_updates: bool = False) -> None:
        self._updates = list(updates)
        self._block_after_updates = block_after_updates
        self.load_calls: list[dict] = []
        self.blocked = asyncio.Event()

    async def load_media(self, *, sources=None, timeout=None):
        self.load_calls.append(
            {
                "sources": list(sources or []),
                "timeout": timeout,
            }
        )
        for update in self._updates:
            yield update
        if self._block_after_updates:
            self.blocked.set()
            await asyncio.Event().wait()


def test_iter_video_contents_walks_contents_and_reposts():
    first = VideoContent(_source(url="https://example.test/1.mp4"))
    second = VideoContent(_source(url="https://example.test/2.mp4"))
    result = Post(
        platform=Platform("douyin", "抖音"),
        contents=[
            TextContent("文字"),
            first,
            # 旧模型的 repost 字段改为内容列表中的转发引用。
            PostReferenceContent(
                Post(
                    platform=Platform("weibo", "微博"),
                    contents=[second],
                ),
                relation="repost",
            ),
        ],
    )

    found = list(iter_video_contents(result))

    assert len(found) == 2
    assert found[0] is first
    assert found[1] is second


def test_download_primary_media_saves_only_unique_primary_media(tmp_path):
    async def scenario():
        video_source = _source(url="https://example.test/v.mp4")
        video_source.format = "mp4"
        cover = _source(url="https://example.test/cover.jpg")
        image_source = _source(url="https://example.test/a.jpg")
        image_source.format = "jpg"
        sticker_source = _source(url="https://example.test/sticker.png")
        avatar = _source(url="https://example.test/avatar.jpg")
        preview = _source(url="https://example.test/link.jpg")
        result = Post(
            platform=Platform("douyin", "抖音"),
            author=Author("作者", avatar=avatar),
            title="帖子",
            contents=[
                VideoContent(video_source, cover=cover, title="视频标题"),
                ImageContent(image_source, alt="配图"),
                ImageContent(image_source, alt="重复配图"),
                StickerContent(sticker_source, "贴图"),
                LinkContent("https://example.test/link", preview=preview),
            ],
        )
        video_path = tmp_path / "src-video.mp4"
        video_path.write_bytes(b"video-bytes")
        # 图片下载结果没有后缀时，文件名后缀取 MediaSource.format。
        image_path = tmp_path / "src-image"
        image_path.write_bytes(b"image-bytes")
        service = FakeMediaService(
            [
                MediaUpdate(
                    video_source,
                    path=video_path,
                    size_bytes=video_path.stat().st_size,
                ),
                MediaUpdate(
                    image_source,
                    path=image_path,
                    size_bytes=image_path.stat().st_size,
                ),
            ]
        )
        download_root = tmp_path / "downloads"

        report = await download_primary_media(
            service, result, download_root=download_root, timeout=12.5
        )

        assert report.total == 2
        assert report.attempted == 2
        assert report.skipped == 0
        assert [record["kind"] for record in report.records] == ["video", "image"]
        assert all(record["ok"] for record in report.records)
        assert len(service.load_calls) == 1
        call = service.load_calls[0]
        assert call["sources"] == [video_source, image_source]
        assert call["timeout"] == 12.5

        batches = list(download_root.iterdir())
        assert len(batches) == 1
        batch_dir = batches[0]
        first_file = batch_dir / "01-视频标题.mp4"
        second_file = batch_dir / "02-配图.jpg"
        assert first_file.is_file()
        assert second_file.is_file()
        assert first_file.read_bytes() == b"video-bytes"
        assert second_file.read_bytes() == b"image-bytes"
        assert report.records[0]["name"] == "视频标题"
        assert report.records[0]["url"] == "https://example.test/v.mp4"
        assert report.records[0]["path"] == str(first_file)
        assert report.records[0]["size_bytes"] == len(b"video-bytes")
        assert report.records[1]["path"] == str(second_file)
        assert len([path for path in batch_dir.iterdir() if path.is_file()]) == 2

    asyncio.run(scenario())


def test_download_primary_media_limits_attempts_and_records_failures(tmp_path):
    async def scenario():
        sources = [
            _source(url=f"https://example.test/v{index}.mp4")
            for index in range(3)
        ]
        result = Post(
            platform=Platform("douyin", "抖音"),
            contents=[
                VideoContent(source, title=f"视频{index}")
                for index, source in enumerate(sources)
            ],
        )
        good_path = tmp_path / "good.mp4"
        good_path.write_bytes(b"good")
        service = FakeMediaService(
            [
                MediaUpdate(sources[0], path=good_path, size_bytes=4),
                MediaUpdate(sources[1], error=RuntimeError("下载失败")),
            ]
        )

        report = await download_primary_media(
            service,
            result,
            download_root=tmp_path / "downloads",
            timeout=5.0,
            limit=2,
        )

        assert report.total == 3
        assert report.attempted == 2
        assert report.skipped == 1
        assert len(report.records) == 2
        assert report.records[0]["ok"] is True
        assert report.records[0]["name"] == "视频0"
        assert report.records[0]["path"].endswith("01-视频0.mp4")
        assert report.records[1]["ok"] is False
        assert report.records[1]["error"] == "下载失败"
        assert "path" not in report.records[1]
        assert service.load_calls[0]["sources"] == sources[:2]
        assert service.load_calls[0]["timeout"] == 5.0

        files = [
            path for path in (tmp_path / "downloads").rglob("*") if path.is_file()
        ]
        assert [path.name for path in files] == ["01-视频0.mp4"]

        payload = serialize_parse_result(result, download_report=report)
        assert payload["downloads_total"] == 3
        assert payload["downloads_attempted"] == 2
        assert payload["downloads_skipped_count"] == 1
        assert len(payload["downloads"]) == 2

    asyncio.run(scenario())


def test_download_primary_media_removes_empty_batch_after_all_failures(tmp_path):
    async def scenario():
        source = _source(url="https://example.test/fail.mp4")
        result = Post(
            platform=Platform("douyin", "抖音"),
            contents=[VideoContent(source, title="失败")],
        )
        service = FakeMediaService(
            [MediaUpdate(source, error=RuntimeError("下载失败"))]
        )
        download_root = tmp_path / "downloads"

        report = await download_primary_media(
            service, result, download_root=download_root
        )

        assert len(report.records) == 1
        assert report.records[0]["ok"] is False
        assert report.records[0]["error"] == "下载失败"
        assert download_root.exists()
        assert list(download_root.iterdir()) == []

    asyncio.run(scenario())


def test_download_primary_media_skips_directory_when_no_primary_media(tmp_path):
    async def scenario():
        result = Post(
            platform=Platform("douyin", "抖音"),
            contents=[
                TextContent("仅有文字"),
                StickerContent(
                    _source(url="https://example.test/sticker.png"), "贴图"
                ),
            ],
        )
        service = FakeMediaService()
        download_root = tmp_path / "downloads"

        report = await download_primary_media(
            service, result, download_root=download_root
        )

        assert report.total == 0
        assert report.attempted == 0
        assert report.records == []
        assert not download_root.exists()
        assert service.load_calls == []

    asyncio.run(scenario())


def test_download_primary_media_cleans_files_when_cancelled(tmp_path):
    async def scenario():
        first_source = _source(url="https://example.test/1.mp4")
        second_source = _source(url="https://example.test/2.mp4")
        result = Post(
            platform=Platform("douyin", "抖音"),
            contents=[
                VideoContent(first_source, title="一"),
                VideoContent(second_source, title="二"),
            ],
        )
        source_path = tmp_path / "first.mp4"
        source_path.write_bytes(b"first")
        service = FakeMediaService(
            [MediaUpdate(first_source, path=source_path, size_bytes=5)],
            block_after_updates=True,
        )
        download_root = tmp_path / "downloads"

        task = asyncio.create_task(
            download_primary_media(service, result, download_root=download_root)
        )
        await asyncio.wait_for(service.blocked.wait(), timeout=2.0)
        batches = list(download_root.iterdir())
        assert len(batches) == 1
        assert [path.name for path in batches[0].iterdir()] == ["01-一.mp4"]

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert list(download_root.iterdir()) == []

    asyncio.run(scenario())


def test_download_primary_media_maps_blank_and_os_errors_to_readable_reasons(tmp_path):
    """空的超时异常和磁盘错误要给出可读原因，不能只剩通用文案。"""

    async def scenario():
        reasons = [
            TimeoutError(),
            OSError(errno.ENOSPC, "No space left on device"),
            OSError(errno.EACCES, "Permission denied"),
            RuntimeError(),
        ]
        sources = [
            _source(url=f"https://example.test/media-{index}.mp4")
            for index in range(len(reasons))
        ]
        result = Post(
            platform=Platform("douyin", "抖音"),
            contents=[
                VideoContent(source, title=f"视频{index}")
                for index, source in enumerate(sources)
            ],
        )
        service = FakeMediaService(
            [
                MediaUpdate(source, error=error)
                for source, error in zip(sources, reasons, strict=True)
            ]
        )
        download_root = tmp_path / "downloads"

        report = await download_primary_media(
            service, result, download_root=download_root
        )

        assert [record["error"] for record in report.records] == [
            "下载超时，请稍后重试",
            "下载文件保存失败：磁盘空间不足",
            "下载文件保存失败：没有写入权限",
            "媒体下载失败（RuntimeError）",
        ]
        assert all(record["ok"] is False for record in report.records)
        assert list(download_root.iterdir()) == []

    asyncio.run(scenario())
