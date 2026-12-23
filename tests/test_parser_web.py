"""解析页面的控制器测试：平台管理、搜索、解析、媒体预览和登录事件。"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from video_insight_plugin.core.errors import ParserWebError
from video_insight_plugin.core.parser_engine.config import (
    PluginConfig,
    build_parser_config,
)
from video_insight_plugin.core.parser_engine.exception import (
    ContentUnavailableError,
    DownloadException,
    LoginRequiredError,
    ParseException,
    SizeLimitException,
    UnsupportedLinkError,
    VerificationRequiredError,
)
from video_insight_plugin.core.parser_engine.models import (
    AudioContent,
    Author,
    Comment,
    FileContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    LoginEvent,
    LoginStatus,
    MediaSource,
    MediaUpdate,
    ParseResult,
    Platform,
    SearchResult,
    SendGroup,
    StickerContent,
    TextContent,
    VideoContent,
)
from video_insight_plugin.core.parser_engine.platform_defaults import PLATFORM_DEFAULTS
from video_insight_plugin.core.parser_web import (
    ParseJob,
    ParserWebController,
    SearchThumbnail,
    WebMedia,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_FILE = PLUGIN_ROOT / "views" / "parser" / "samples.toml"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32
AUDIO_BYTES = b"ID3\x04\x00\x00" + b"\x00" * 24


class FakeService:
    """用内存数据模拟 ParserService 的异步接口。"""

    def __init__(self) -> None:
        self.enabled = [
            Platform("bilibili", "B站"),
            Platform("qqchannel", "腾讯频道"),
        ]
        self.searchable = [Platform("bilibili", "B站")]
        self.login_flows = [Platform("bilibili", "B站")]
        self.checkable = {"bilibili"}
        self.credentials = {"bilibili": "valid"}
        self.enabled_calls: list[tuple[str, bool]] = []
        self.enabled_error: Exception | None = None
        self.search_calls: list[tuple[str, str, int, int]] = []
        self.search_results: list[SearchResult] = []
        self.search_error: Exception | None = None
        self.thumbnail_update: MediaUpdate | None = None
        self.thumbnail_error: Exception | None = None
        self.thumbnail_calls: list[tuple[SearchResult, float | None]] = []
        self.parse_calls: list[tuple[str, str | None]] = []
        self.parse_result: ParseResult | None = None
        self.parse_error: Exception | None = None
        self.parse_gate: asyncio.Event | None = None
        self.media_updates: dict[object, MediaUpdate] = {}
        self.media_raise: Exception | None = None
        self.media_calls: list[list[object]] = []
        self.media_timeouts: list[float | None] = []
        self.login_events: list[object] = []
        self.login_calls: list[str] = []
        self.check_calls: list[str] = []

    def enabled_platforms(self) -> list[Platform]:
        return list(self.enabled)

    def searchable_platform_objects(self) -> list[Platform]:
        return list(self.searchable)

    def find_login_platforms(self) -> list[Platform]:
        return list(self.login_flows)

    def credential_status(self, platform: str) -> str | None:
        return self.credentials.get(platform)

    def can_check_login(self, platform: str) -> bool:
        return platform in self.checkable

    async def check_login(self, platform: str) -> str:
        self.check_calls.append(platform)
        return self.credentials.get(platform) or "missing"

    def set_platform_enabled(self, parser_type, enabled: bool) -> None:
        name = parser_type.platform.name
        self.enabled_calls.append((name, enabled))
        if self.enabled_error is not None:
            raise self.enabled_error
        self.enabled = [item for item in self.enabled if item.name != name]
        if enabled:
            self.enabled.append(Platform(name, f"{name}-display"))

    async def search(
        self, platform: str, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[SearchResult]:
        self.search_calls.append((platform, keyword, page, count))
        if self.search_error is not None:
            raise self.search_error
        return list(self.search_results)

    async def load_search_thumbnail(
        self, result: SearchResult, *, timeout: float | None = None
    ) -> MediaUpdate | None:
        self.thumbnail_calls.append((result, timeout))
        if self.thumbnail_error is not None:
            raise self.thumbnail_error
        return self.thumbnail_update

    async def parse_url(
        self, text: str, *, platform_name: str | None = None
    ) -> ParseResult:
        self.parse_calls.append((text, platform_name))
        if self.parse_gate is not None:
            await self.parse_gate.wait()
        if self.parse_error is not None:
            raise self.parse_error
        assert self.parse_result is not None
        return self.parse_result

    async def load_media(
        self,
        result: ParseResult,
        *,
        sources=None,
        timeout: float | None = None,
    ):
        if isinstance(sources, dict) or sources is not None:
            selected = list(sources)
        else:
            selected = list(result.iter_media_sources())
        self.media_calls.append(selected)
        self.media_timeouts.append(timeout)
        if self.media_raise is not None:
            raise self.media_raise
        for source in selected:
            lookup = getattr(source, "origin", source)
            update = self.media_updates.get(lookup)
            if update is None:
                update = MediaUpdate(source=lookup)
            yield update

    async def login(self, platform: str):
        self.login_calls.append(platform)
        for event in self.login_events:
            if isinstance(event, Exception):
                raise event
            yield event


def _logger():
    return SimpleNamespace(
        warning=Mock(),
        exception=Mock(),
        debug=Mock(),
        info=Mock(),
    )


def _make_config(tmp_path: Path, **kwargs) -> PluginConfig:
    kwargs.setdefault("sample_file", SAMPLE_FILE)
    return PluginConfig(
        data_dir=tmp_path / "parser",
        parser=build_parser_config({}),
        **kwargs,
    )


def _controller(tmp_path: Path, **config_kwargs):
    service = FakeService()
    config = _make_config(tmp_path, **config_kwargs)
    logger = _logger()
    return ParserWebController(config, service, logger=logger), service, config, logger


def _ensure_parser_classes() -> None:
    # 平台目录来自 BaseParser 子类，需要先导入注册全部平台。
    importlib.import_module("video_insight_plugin.core.parser_engine.parsers")


def _source(base: Path, name: str) -> MediaSource:
    path = base / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"origin")
    return MediaSource.from_path(path)


def _update(
    config: PluginConfig, source: object, filename: str, data: bytes
) -> MediaUpdate:
    path = config.temp_dir / filename
    path.write_bytes(data)
    return MediaUpdate(source=source, path=path, size_bytes=len(data))


def test_platforms_list_enabled_and_management_catalog(tmp_path):
    _ensure_parser_classes()
    controller, _service, _config, _log = _controller(tmp_path)

    enabled = controller.platforms()
    assert [item["name"] for item in enabled] == ["bilibili", "qqchannel"]
    bilibili = enabled[0]
    assert bilibili["display_name"] == "B站"
    assert bilibili["can_login"] is True
    assert bilibili["can_check_login"] is True
    assert bilibili["supports_search"] is True
    assert bilibili["credential_status"] == "valid"
    assert "enabled" not in bilibili
    assert enabled[1]["supports_search"] is False
    assert enabled[1]["credential_status"] is None

    everything = controller.platforms(include_disabled=True)
    assert [item["name"] for item in everything] == list(PLATFORM_DEFAULTS)
    assert len(everything) == 36
    by_name = {item["name"]: item for item in everything}
    assert by_name["bilibili"]["enabled"] is True
    assert by_name["bilibili"]["can_configure"] is True
    assert by_name["bilibili"]["can_configure_cookies"] is True
    assert by_name["qzone"]["enabled"] is False
    assert by_name["qzone"]["can_configure_cookies"] is True
    assert by_name["qqchannel"]["can_configure_cookies"] is False
    assert by_name["qqchannel"]["enabled"] is True


def test_save_platform_config_persists_cookies_and_toggles(tmp_path):
    saved: list[tuple[str, str]] = []
    controller, service, config, _log = _controller(
        tmp_path, on_cookies_changed=lambda name, cookies: saved.append((name, cookies))
    )

    payload = controller.save_platform_config(
        {"platform": "bilibili", "cookies": " a=b\nc=d "}
    )
    assert payload["name"] == "bilibili"
    assert payload["enabled"] is True
    assert payload["can_configure_cookies"] is True
    assert config.get_cookies("bilibili") == "a=b\nc=d"
    assert saved == [("bilibili", "a=b\nc=d")]

    disabled = controller.save_platform_config(
        {"platform": "qqchannel", "enabled": False}
    )
    assert disabled["enabled"] is False
    assert service.enabled_calls == [("qqchannel", False)]
    assert [item.name for item in service.enabled_platforms()] == ["bilibili"]

    enabled = controller.save_platform_config({"platform": "qzone", "enabled": True})
    assert enabled["enabled"] is True
    assert service.enabled_calls[-1] == ("qzone", True)

    invalid_inputs = [
        None,
        "bilibili",
        {"platform": "bilibili", "enabled": "yes"},
        {"platform": "bilibili", "enabled": True, "cookies": "x"},
        {"platform": "bilibili", "cookies": "x", "enabled": False},
    ]
    for invalid in invalid_inputs:
        with pytest.raises(ParserWebError) as excinfo:
            controller.save_platform_config(invalid)
        assert excinfo.value.code == "invalidInput"
        assert excinfo.value.status_code == 400

    for payload in (
        {"platform": "unknown", "enabled": True},
        {"platform": "qqchannel", "cookies": "a=b"},
    ):
        with pytest.raises(ParserWebError) as excinfo:
            controller.save_platform_config(payload)
        assert excinfo.value.code == "unsupported"
        assert excinfo.value.status_code == 400

    invalid_cookies = [
        "   ",
        "a" * 65537,
        "a=b\x00",
        "a=b\x7f",
        "a=b\ud800",
    ]
    for cookies in invalid_cookies:
        with pytest.raises(ParserWebError) as excinfo:
            controller.save_platform_config(
                {"platform": "bilibili", "cookies": cookies}
            )
        assert excinfo.value.code == "invalidCookie"
        assert excinfo.value.status_code == 400
    assert config.get_cookies("bilibili") == "a=b\nc=d"


def test_save_platform_config_reports_persistence_failures(tmp_path):
    def broken(_name: str, _cookies: str) -> None:
        raise OSError("disk full")

    controller, service, config, logger = _controller(
        tmp_path, on_cookies_changed=broken
    )
    with pytest.raises(ParserWebError) as excinfo:
        controller.save_platform_config({"platform": "bilibili", "cookies": "a=b"})
    assert excinfo.value.code == "platformSaveFailed"
    assert excinfo.value.status_code == 500
    assert config.get_cookies("bilibili") == ""
    assert logger.warning.call_count == 1

    service.enabled_error = OSError("disk full")
    with pytest.raises(ParserWebError) as excinfo:
        controller.save_platform_config({"platform": "qqchannel", "enabled": False})
    assert excinfo.value.code == "platformSaveFailed"
    assert logger.warning.call_count == 2


def test_search_paginates_and_assigns_server_thumbnail_ids(tmp_path):
    async def scenario():
        controller, service, _config, logger = _controller(tmp_path)
        server_cover = SearchResult(
            platform="bilibili",
            item_id="BV1",
            title="带封面",
            url="https://www.bilibili.com/video/BV1",
            thumbnail="https://i0.hdslb.com/cover.jpg",
            thumbnail_via_server=True,
        )
        direct_cover = SearchResult(
            platform="bilibili",
            item_id="BV2",
            title="直链封面",
            url="https://www.bilibili.com/video/BV2",
            thumbnail="https://example.com/cover.jpg",
        )
        service.search_results = [server_cover, direct_cover]

        items = await controller.search(
            {"platform": "bilibili", "keyword": "  猫  ", "page": 2}
        )
        assert service.search_calls == [("bilibili", "猫", 2, 12)]
        assert len(items) == 2
        assert items[0]["thumbnail"] == ""
        assert items[0]["thumbnail_id"]
        assert "thumbnail_via_server" not in items[0]
        assert items[1]["thumbnail"] == "https://example.com/cover.jpg"
        assert "thumbnail_id" not in items[1]
        cached = controller._search_thumbnails[items[0]["thumbnail_id"]]
        assert cached.result == server_cover

        invalid_payloads = [
            None,
            [],
            {},
            {"platform": "bilibili", "keyword": " "},
            {"platform": "bilibili", "keyword": "x" * 201},
            {"platform": "bilibili", "keyword": "ok", "page": 0},
            {"platform": "bilibili", "keyword": "ok", "page": True},
            {"platform": "bilibili", "keyword": "ok", "page": "2"},
        ]
        for payload in invalid_payloads:
            with pytest.raises(ParserWebError) as excinfo:
                await controller.search(payload)
            assert excinfo.value.code == "invalidInput"

        with pytest.raises(ParserWebError) as excinfo:
            await controller.search({"platform": "qqchannel", "keyword": "ok"})
        assert excinfo.value.code == "unsupported"

        service.search_error = RuntimeError("network down")
        with pytest.raises(ParserWebError) as excinfo:
            await controller.search({"platform": "bilibili", "keyword": "ok"})
        assert excinfo.value.code == "requestFailed"
        assert excinfo.value.status_code == 502
        assert logger.exception.call_count == 1

    asyncio.run(scenario())


def test_search_thumbnail_publishes_image_and_reports_failures(tmp_path):
    async def scenario():
        controller, service, config, logger = _controller(tmp_path)
        result = SearchResult(
            platform="bilibili",
            item_id="BV1",
            title="带封面",
            url="https://www.bilibili.com/video/BV1",
            thumbnail="https://i0.hdslb.com/cover.jpg",
            thumbnail_via_server=True,
        )
        service.search_results = [result]
        items = await controller.search({"platform": "bilibili", "keyword": "猫"})
        thumbnail_id = items[0]["thumbnail_id"]

        source = _source(tmp_path / "origins", "thumb.jpg")
        service.thumbnail_update = _update(config, source, "thumb.imgx", PNG_BYTES)
        published = await controller.search_thumbnail(thumbnail_id)
        assert published["status"] == "ready"
        assert published["preview_status"] == "ready"
        assert published["url"].startswith(ParserWebController.PREVIEW_ROUTE_PREFIX)
        assert service.thumbnail_calls == [(result, 5)]
        token = published["url"].rsplit("/", 1)[-1]
        resolved = controller.resolve_preview(token)
        assert resolved is not None
        assert resolved[0] == service.thumbnail_update.path.resolve()
        assert resolved[1] == "image/png"

        service.thumbnail_update = None
        with pytest.raises(ParserWebError) as excinfo:
            await controller.search_thumbnail(thumbnail_id)
        assert excinfo.value.code == "mediaUnavailable"
        assert excinfo.value.status_code == 404

        service.thumbnail_error = RuntimeError("download failed")
        with pytest.raises(ParserWebError) as excinfo:
            await controller.search_thumbnail(thumbnail_id)
        assert excinfo.value.code == "mediaUnavailable"
        assert logger.debug.call_count == 1

        with pytest.raises(ParserWebError) as excinfo:
            await controller.search_thumbnail("missing")
        assert excinfo.value.code == "expiredResult"
        assert excinfo.value.status_code == 404

        controller._search_thumbnails[thumbnail_id] = SearchThumbnail(
            result, monotonic() - 1
        )
        with pytest.raises(ParserWebError) as excinfo:
            await controller.search_thumbnail(thumbnail_id)
        assert excinfo.value.code == "expiredResult"

    asyncio.run(scenario())


def test_parse_job_serializes_contents_comments_reposts_and_media(tmp_path):
    async def scenario():
        controller, service, config, logger = _controller(tmp_path)
        origins = tmp_path / "origins"
        avatar = _source(origins, "avatar.jpg")
        image = _source(origins, "photo.imgx")
        video = _source(origins, "clip.mp4")
        cover = _source(origins, "cover.jpg")
        preview = _source(origins, "preview.webp")
        audio = _source(origins, "voice.mp3")
        comment_avatar = _source(origins, "comment-avatar.jpg")
        comment_picture = _source(origins, "comment-picture.png")
        sticker = _source(origins, "sticker.png")

        service.media_updates = {
            avatar.origin: _update(config, avatar, "avatar.png", PNG_BYTES),
            image.origin: _update(config, image, "photo.imgx", PNG_BYTES),
            video.origin: _update(config, video, "clip.mp4", VIDEO_BYTES),
            cover.origin: _update(config, cover, "cover.jpg", PNG_BYTES),
            preview.origin: _update(config, preview, "preview.webp", PNG_BYTES),
            audio.origin: _update(config, audio, "voice.mp3", AUDIO_BYTES),
            comment_avatar.origin: _update(
                config, comment_avatar, "comment-avatar.png", PNG_BYTES
            ),
            comment_picture.origin: _update(
                config, comment_picture, "comment-picture.png", PNG_BYTES
            ),
            sticker.origin: _update(config, sticker, "sticker.png", PNG_BYTES),
        }

        comment = Comment(
            author="评论者",
            text="评论",
            timestamp=1_700_000_000,
            like_count=5,
            avatar=comment_avatar,
            pictures=(comment_picture,),
            body=(
                TextContent("回复正文"),
                StickerContent(source=sticker, fallback_text="[笑]"),
            ),
            replies=(Comment(author="回复者", text="回复"),),
            reply_count=1,
            location="北京",
            reply_to="楼主",
            pinned=True,
            author_liked=True,
        )
        repost = ParseResult(
            platform=Platform("bilibili", "B站"),
            title="转发",
            contents=[TextContent("转发正文")],
        )
        result = ParseResult(
            platform=Platform("bilibili", "B站"),
            author=Author(name="作者", avatar=avatar),
            title="标题",
            text="摘要",
            timestamp=1_700_000_100,
            url="https://example.com/video",
            contents=[
                TextContent("正文"),
                ImageContent(source=image, dimensions=(640, 480), alt="图片说明"),
                VideoContent(
                    source=video,
                    cover=cover,
                    duration=12.5,
                    title="视频标题",
                    dimensions=(1280, 720),
                ),
                AudioContent(
                    source=audio,
                    duration=3.0,
                    title="音频标题",
                    artists="歌手",
                    album="专辑",
                ),
                LinkContent(
                    url="https://example.com",
                    title="链接",
                    preview=preview,
                ),
            ],
            repost=repost,
            comments=[comment],
            comment_count=1,
        )
        service.parse_result = result

        job_id = (
            await controller.parse(
                {"text": " https://example.com/video ", "platform": "bilibili"}
            )
        )["id"]
        await controller.jobs[job_id].task
        payload = controller.result(job_id)
        assert payload["status"] == "done"
        assert payload["error"] is None
        serialized = payload["result"]
        media = payload["media"]

        assert service.parse_calls == [("https://example.com/video", "bilibili")]
        assert len(service.media_calls) == 1
        assert set(service.media_calls[0]) == {
            avatar.origin,
            image.origin,
            video.origin,
            cover.origin,
            audio.origin,
            preview.origin,
            comment_avatar.origin,
            comment_picture.origin,
            sticker.origin,
        }
        assert service.media_timeouts == [None]
        assert len(media) == 11
        assert [item["kind"] for item in media] == [
            "image",
            "text",
            "image",
            "image",
            "video",
            "audio",
            "image",
            "text",
            "image",
            "image",
            "image",
        ]
        assert serialized["items"] == [1, 2, 4, 5, 6]

        assert serialized["platform"] == {
            "name": "bilibili",
            "display_name": "B站",
        }
        assert serialized["author"]["name"] == "作者"
        assert serialized["title"] == "标题"
        assert serialized["text"] == "摘要"
        assert serialized["timestamp"] == 1_700_000_100
        assert serialized["url"] == "https://example.com/video"
        assert serialized["comment_count"] == 1

        item_indexes = serialized["items"]
        assert [media[index]["kind"] for index in item_indexes] == [
            "text",
            "image",
            "video",
            "audio",
            "image",
        ]
        text_item = media[item_indexes[0]]
        assert text_item["text"] == "正文"
        assert text_item["status"] == "ready"
        assert text_item["preview_status"] == "unavailable"

        image_item = media[item_indexes[1]]
        assert image_item["alt"] == "图片说明"
        assert image_item["width"] == 640
        assert image_item["height"] == 480
        assert image_item["name"] == "photo.imgx"
        assert image_item["size_bytes"] == len(PNG_BYTES)
        assert image_item["preview_status"] == "ready"
        assert image_item["url"].startswith(ParserWebController.PREVIEW_ROUTE_PREFIX)

        video_item = media[item_indexes[2]]
        assert video_item["title"] == "视频标题"
        assert video_item["duration"] == 12.5
        assert video_item["width"] == 1280
        assert video_item["name"] == "clip.mp4"
        assert video_item["size_bytes"] == len(VIDEO_BYTES)
        assert video_item["preview_status"] == "ready"
        assert video_item["cover"] is not None
        assert media[video_item["cover"]]["status"] == "ready"
        assert media[video_item["cover"]]["url"].startswith(
            ParserWebController.PREVIEW_ROUTE_PREFIX
        )

        audio_item = media[item_indexes[3]]
        assert audio_item["title"] == "音频标题"
        assert audio_item["duration"] == 3.0
        assert audio_item["artists"] == "歌手"
        assert audio_item["album"] == "专辑"
        assert audio_item["name"] == "voice.mp3"
        assert audio_item["preview_status"] == "ready"

        link_image = media[item_indexes[4]]
        assert link_image["text"] == "链接\nhttps://example.com"
        assert link_image["name"] == "preview.webp"
        assert link_image["status"] == "ready"
        assert link_image["preview_status"] == "ready"

        author_avatar = media[serialized["author"]["avatar"]]
        assert author_avatar["kind"] == "image"
        assert author_avatar["status"] == "ready"

        comment_payload = serialized["comments"][0]
        assert comment_payload["author"] == "评论者"
        assert comment_payload["text"] == "评论"
        assert comment_payload["timestamp"] == 1_700_000_000
        assert "timestamp_display" in comment_payload
        assert comment_payload["like_count"] == 5
        assert comment_payload["reply_count"] == 1
        assert comment_payload["location"] == "北京"
        assert comment_payload["device"] == ""
        assert comment_payload["reply_to"] == "楼主"
        assert comment_payload["pinned"] is True
        assert comment_payload["author_liked"] is True
        assert media[comment_payload["avatar"]]["status"] == "ready"
        assert len(comment_payload["pictures"]) == 1
        assert media[comment_payload["pictures"][0]]["status"] == "ready"
        assert comment_payload["body"][0] == {"text": "回复正文"}
        sticker_body = comment_payload["body"][1]
        assert sticker_body["text"] == "[笑]"
        assert sticker_body["layout"] is None
        assert media[sticker_body["image"]]["kind"] == "image"
        assert media[sticker_body["image"]]["status"] == "ready"
        assert comment_payload["replies"][0]["author"] == "回复者"
        assert comment_payload["replies"][0]["body"] == []

        repost_payload = serialized["repost"]
        assert repost_payload["title"] == "转发"
        assert [media[index]["text"] for index in repost_payload["items"]] == [
            "转发正文"
        ]

        assert all(
            item["status"] == "ready" for item in media if item["kind"] != "text"
        )
        assert logger.warning.call_count == 0
        assert logger.exception.call_count == 0

    asyncio.run(scenario())


def test_parse_job_reports_individual_media_failures(tmp_path):
    async def scenario():
        controller, service, config, logger = _controller(tmp_path)
        origins = tmp_path / "origins"
        limit = _source(origins, "limit.bin")
        missing = _source(origins, "missing.png")
        outside = _source(origins, "outside.png")
        vector = _source(origins, "vector.svg")
        document = _source(origins, "manual.pdf")

        outside_file = tmp_path / "outside.png"
        outside_file.write_bytes(PNG_BYTES)
        vector_file = config.temp_dir / "vector.svg"
        vector_file.write_text(
            "<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8"
        )
        document_file = config.temp_dir / "manual.pdf"
        document_file.write_bytes(b"%PDF-1.4 fake")

        service.media_updates = {
            limit.origin: MediaUpdate(source=limit.origin, error=SizeLimitException()),
            missing.origin: MediaUpdate(
                source=missing.origin, error=DownloadException("gone")
            ),
            outside.origin: MediaUpdate(
                source=outside.origin, path=outside_file, size_bytes=len(PNG_BYTES)
            ),
            vector.origin: MediaUpdate(
                source=vector.origin,
                path=vector_file,
                size_bytes=vector_file.stat().st_size,
            ),
            document.origin: MediaUpdate(
                source=document.origin,
                path=document_file,
                size_bytes=document_file.stat().st_size,
            ),
        }
        service.parse_result = ParseResult(
            platform=Platform("bilibili", "B站"),
            contents=[
                ImageContent(source=limit),
                ImageContent(source=missing),
                ImageContent(source=outside),
                ImageContent(source=vector),
                FileContent(source=document, name="manual.pdf"),
            ],
        )
        job_id = (await controller.parse({"text": "https://example.com"}))["id"]
        await controller.jobs[job_id].task
        payload = controller.result(job_id)
        assert payload["status"] == "done"
        assert payload["error"] is None
        serialized = payload["result"]
        items = [payload["media"][index] for index in serialized["items"]]

        assert items[0]["status"] == "failed"
        assert items[0]["error"] == "limit"
        assert items[0]["preview_status"] == "failed"
        assert items[1]["status"] == "failed"
        assert items[1]["error"] == "mediaUnavailable"
        assert items[2]["status"] == "failed"
        assert items[2]["error"] == "mediaUnavailable"
        assert items[3]["status"] == "ready"
        assert items[3]["preview_status"] == "unavailable"
        assert items[3]["url"] is None
        assert items[3]["size_bytes"] == vector_file.stat().st_size
        assert items[4]["kind"] == "file"
        assert items[4]["name"] == "manual.pdf"
        assert items[4]["status"] == "ready"
        assert items[4]["preview_status"] == "unavailable"
        assert items[4]["url"] is None
        assert logger.warning.call_count == 2
        assert controller._preview_files == {}

        assert controller.download(job_id, 3)[0] == vector_file.resolve()
        assert controller.download(job_id, 3)[1] == "vector.svg"
        assert controller.download(job_id, 4)[0] == document_file.resolve()
        with pytest.raises(ParserWebError) as excinfo:
            controller.download(job_id, 0)
        assert excinfo.value.code == "mediaUnavailable"
        with pytest.raises(ParserWebError) as excinfo:
            controller.download(job_id, 5)
        assert excinfo.value.code == "expiredResult"

    asyncio.run(scenario())


def test_parse_job_uses_combined_video_for_live_photos(tmp_path):
    async def scenario():
        controller, service, config, _log = _controller(tmp_path)
        origins = tmp_path / "origins"
        preview = _source(origins, "preview.png")
        clip = _source(origins, "clip.mp4")
        combined_source = _source(origins, "combined.mp4")
        live_photo = LivePhotoContent(
            source=clip,
            preview=ImageContent(source=preview, alt="实况照片"),
        )
        combined_video = VideoContent(
            source=combined_source,
            duration=6.0,
            title="实况合成",
        )
        result = ParseResult(
            platform=Platform("bilibili", "B站"),
            contents=[live_photo],
            send_groups=[
                SendGroup(contents=[live_photo], combined_video=combined_video)
            ],
        )
        service.parse_result = result
        service.media_updates = {
            combined_source: _update(
                config, combined_source, "combined.mp4", VIDEO_BYTES
            )
        }
        job_id = (await controller.parse({"text": "https://example.com"}))["id"]
        await controller.jobs[job_id].task
        payload = controller.result(job_id)
        assert payload["status"] == "done"
        assert service.media_calls == [[combined_video]]
        assert service.media_timeouts == [90.0]
        serialized = payload["result"]
        assert serialized["items"] == [0]
        video_item = payload["media"][0]
        assert video_item["kind"] == "video"
        assert video_item["title"] == "实况合成"
        assert video_item["duration"] == 6.0
        assert video_item["status"] == "ready"
        assert video_item["preview_status"] == "ready"
        assert video_item["url"].startswith(ParserWebController.PREVIEW_ROUTE_PREFIX)
        assert video_item["cover"] is None
        assert not any(item["kind"] == "image" for item in payload["media"])

    asyncio.run(scenario())


def test_parse_job_keeps_live_photo_when_combined_video_fails(tmp_path):
    async def scenario():
        controller, service, config, _log = _controller(tmp_path)
        origins = tmp_path / "origins"
        preview = _source(origins, "preview.png")
        clip = _source(origins, "clip.mp4")
        combined_source = _source(origins, "combined.mp4")
        live_photo = LivePhotoContent(
            source=clip,
            preview=ImageContent(source=preview, alt="实况照片"),
        )
        combined_video = VideoContent(source=combined_source)
        result = ParseResult(
            platform=Platform("bilibili", "B站"),
            contents=[live_photo],
            send_groups=[
                SendGroup(contents=[live_photo], combined_video=combined_video)
            ],
        )
        service.parse_result = result
        service.media_updates = {
            combined_source: MediaUpdate(source=combined_source),
            clip.origin: _update(config, clip, "clip.mp4", VIDEO_BYTES),
            preview.origin: _update(config, preview, "preview.png", PNG_BYTES),
        }
        job_id = (await controller.parse({"text": "https://example.com"}))["id"]
        await controller.jobs[job_id].task
        payload = controller.result(job_id)
        assert payload["status"] == "done"
        assert len(service.media_calls) == 2
        assert service.media_calls[0] == [combined_video]
        assert set(service.media_calls[1]) == {clip.origin, preview.origin}
        serialized = payload["result"]
        video_item = payload["media"][serialized["items"][0]]
        assert video_item["kind"] == "video"
        assert video_item["status"] == "ready"
        assert video_item["preview_status"] == "ready"
        cover = payload["media"][video_item["cover"]]
        assert cover["kind"] == "image"
        assert cover["alt"] == "实况照片"
        assert cover["status"] == "ready"

    asyncio.run(scenario())


def test_parse_job_marks_pending_media_when_download_limit_aborts(tmp_path):
    async def scenario():
        controller, service, _config, _log = _controller(tmp_path)
        origins = tmp_path / "origins"
        first = _source(origins, "first.png")
        second = _source(origins, "second.png")
        service.media_raise = SizeLimitException()
        service.parse_result = ParseResult(
            platform=Platform("bilibili", "B站"),
            contents=[ImageContent(source=first), ImageContent(source=second)],
        )
        job_id = (await controller.parse({"text": "https://example.com"}))["id"]
        await controller.jobs[job_id].task
        payload = controller.result(job_id)
        assert payload["status"] == "done"
        assert payload["error"] == "limit"
        assert payload["result"] is not None
        serialized = payload["result"]
        assert [payload["media"][index]["status"] for index in serialized["items"]] == [
            "failed",
            "failed",
        ]
        assert [payload["media"][index]["error"] for index in serialized["items"]] == [
            "limit",
            "limit",
        ]

    asyncio.run(scenario())


def test_parse_job_maps_errors_to_codes(tmp_path):
    cases = [
        (UnsupportedLinkError("no parser"), "unsupported", False),
        (SizeLimitException(), "limit", False),
        (TimeoutError("slow"), "timeout", False),
        (LoginRequiredError("login"), "loginRequired", False),
        (VerificationRequiredError("verify"), "verificationRequired", False),
        (ContentUnavailableError("gone"), "contentUnavailable", False),
        (ParseException("failed"), "parseFailed", False),
        (ValueError("unexpected"), "parseFailed", True),
    ]
    for error, expected_code, warns in cases:

        async def scenario(error=error, expected_code=expected_code, warns=warns):
            controller, service, _config, logger = _controller(tmp_path)
            service.parse_error = error
            job_id = (await controller.parse({"text": "https://example.com"}))["id"]
            job = controller.jobs[job_id]
            await job.task
            payload = controller.result(job_id)
            assert payload["status"] == "failed"
            assert payload["result"] is None
            assert payload["error"] == expected_code
            assert job.expires > 0
            assert logger.warning.call_count == (1 if warns else 0)

        asyncio.run(scenario())


def test_parse_validates_input_limits_running_jobs_and_closes_jobs(tmp_path):
    async def scenario():
        controller, service, _config, _log = _controller(tmp_path)
        service.parse_result = ParseResult(platform=Platform("bilibili", "B站"))

        for payload in (
            None,
            [],
            {},
            {"text": "   "},
            {"text": 123},
            {"text": "x" * 8001},
        ):
            with pytest.raises(ParserWebError) as excinfo:
                await controller.parse(payload)
            assert excinfo.value.code == "invalidInput"

        for platform in ("qzone", 123):
            with pytest.raises(ParserWebError) as excinfo:
                await controller.parse(
                    {"text": "https://example.com", "platform": platform}
                )
            assert excinfo.value.code == "unsupported"

        service.parse_gate = asyncio.Event()
        job_ids = [
            (await controller.parse({"text": f"https://example.com/{index}"}))["id"]
            for index in range(4)
        ]
        await asyncio.sleep(0)
        with pytest.raises(ParserWebError) as excinfo:
            await controller.parse({"text": "https://example.com/fifth"})
        assert excinfo.value.code == "busy"
        assert excinfo.value.status_code == 429

        service.parse_gate.set()
        await asyncio.gather(*(controller.jobs[job_id].task for job_id in job_ids))
        for job_id in job_ids:
            assert controller.result(job_id)["status"] == "done"

        with pytest.raises(ParserWebError) as excinfo:
            controller.result("missing")
        assert excinfo.value.code == "expiredResult"
        with pytest.raises(ParserWebError) as excinfo:
            controller.download("missing", 0)
        assert excinfo.value.code == "expiredResult"

        controller.jobs["expired"] = ParseJob(expires=monotonic() - 1)
        with pytest.raises(ParserWebError) as excinfo:
            controller.result("expired")
        assert excinfo.value.code == "expiredResult"

        service.parse_gate = asyncio.Event()
        pending = (await controller.parse({"text": "https://example.com/late"}))["id"]
        await asyncio.sleep(0)
        task = controller.jobs[pending].task
        assert task is not None
        await controller.close()
        assert controller.jobs == {}
        assert controller._search_thumbnails == {}
        assert controller._preview_files == {}
        assert task.cancelled()

    asyncio.run(scenario())


def test_samples_only_include_enabled_platforms_with_cases(tmp_path):
    async def scenario():
        controller, _service, config, logger = _controller(tmp_path)
        groups = await controller.samples()
        names = [group["name"] for group in groups]
        assert "bilibili" in names
        assert "qzone" not in names
        assert "metube" not in names
        assert set(names) <= {"bilibili", "qqchannel"}
        for group in groups:
            assert set(group) == {"name", "display_name", "samples"}
            for sample in group["samples"]:
                assert set(sample) == {"name", "desc", "text"}
                assert sample["desc"]
                assert sample["text"]
        bilibili = next(group for group in groups if group["name"] == "bilibili")
        assert bilibili["display_name"] == "B站"
        assert bilibili["samples"][0]["name"] == "regular_video"
        assert (
            bilibili["samples"][0]["text"]
            == "https://www.bilibili.com/video/BV1uukYzeEHo"
        )

        config.sample_file = tmp_path / "missing.toml"
        with pytest.raises(ParserWebError) as excinfo:
            await controller.samples()
        assert excinfo.value.code == "requestFailed"
        assert excinfo.value.status_code == 500
        assert logger.warning.call_count == 1

        malformed = tmp_path / "malformed.toml"
        malformed.write_text("[broken", encoding="utf-8")
        config.sample_file = malformed
        with pytest.raises(ParserWebError) as excinfo:
            await controller.samples()
        assert excinfo.value.code == "requestFailed"

    asyncio.run(scenario())


def test_check_login_and_stream_events(tmp_path):
    async def scenario():
        controller, service, _config, logger = _controller(tmp_path)
        assert await controller.check_login({"platform": "bilibili"}) == {
            "status": "valid"
        }
        assert service.check_calls == ["bilibili"]
        for payload in (None, {}, {"platform": "qqchannel"}, {"platform": 1}):
            with pytest.raises(ParserWebError) as excinfo:
                await controller.check_login(payload)
            assert excinfo.value.code == "loginUnavailable"
            assert excinfo.value.status_code == 404

        service.login_events = [
            LoginEvent(LoginStatus.QR_READY, qr_code=b"\x89PNG\r\n\x1a\nqr"),
            LoginEvent(LoginStatus.SCANNED),
            LoginEvent(LoginStatus.SUCCESS),
        ]
        stream = controller.login_events("bilibili")
        chunks = [chunk async for chunk in stream]
        assert service.login_calls == ["bilibili"]
        assert all(
            chunk.startswith("data: ") and chunk.endswith("\n\n") for chunk in chunks
        )
        payloads = [
            json.loads(chunk.removeprefix("data: ").strip()) for chunk in chunks
        ]
        assert [item["status"] for item in payloads] == [
            "qr_ready",
            "scanned",
            "success",
        ]
        assert payloads[0]["qr"] == base64.b64encode(b"\x89PNG\r\n\x1a\nqr").decode(
            "ascii"
        )
        assert "qr" not in payloads[1]

        service.login_events = [
            LoginEvent(LoginStatus.QR_READY, qr_code=b"png"),
            RuntimeError("connection dropped"),
        ]
        chunks = [chunk async for chunk in controller.login_events("bilibili")]
        assert json.loads(chunks[0].removeprefix("data: ").strip()) == {
            "status": "qr_ready",
            "qr": base64.b64encode(b"png").decode("ascii"),
        }
        assert json.loads(chunks[-1].removeprefix("data: ").strip()) == {
            "status": "failed"
        }
        assert logger.warning.call_count == 1

        with pytest.raises(ParserWebError) as excinfo:
            controller.login_events("qqchannel")
        assert excinfo.value.code == "loginUnavailable"

        service.login_flows = []
        with pytest.raises(ParserWebError) as excinfo:
            controller.login_events("bilibili")
        assert excinfo.value.code == "loginUnavailable"

    asyncio.run(scenario())


def test_publish_media_only_previews_safe_temp_files(tmp_path):
    async def scenario():
        controller, _service, config, logger = _controller(tmp_path)
        origins = tmp_path / "origins"

        png_path = config.temp_dir / "photo.imgx"
        png_path.write_bytes(PNG_BYTES)
        image = WebMedia("image", _source(origins, "photo.imgx"))
        await controller._publish_media(image, png_path, len(PNG_BYTES))
        assert image.status == "ready"
        assert image.preview_status == "ready"
        assert image.preview_url is not None
        assert image.preview_url.startswith(ParserWebController.PREVIEW_ROUTE_PREFIX)
        assert image.size_bytes == len(PNG_BYTES)
        token = image.preview_url.rsplit("/", 1)[-1]
        resolved = controller.resolve_preview(token)
        assert resolved is not None
        assert resolved == (png_path.resolve(), "image/png")

        outside = tmp_path / "outside.png"
        outside.write_bytes(PNG_BYTES)
        rejected = WebMedia("image", _source(origins, "outside.png"))
        await controller._publish_media(rejected, outside, len(PNG_BYTES))
        assert rejected.status == "failed"
        assert rejected.error == "mediaUnavailable"
        assert rejected.preview_url is None
        assert logger.warning.call_count == 1

        svg_path = config.temp_dir / "vector.svg"
        svg_path.write_text(
            "<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8"
        )
        svg = WebMedia("image", _source(origins, "vector.svg"))
        await controller._publish_media(svg, svg_path, svg_path.stat().st_size)
        assert svg.status == "ready"
        assert svg.preview_url is None
        assert svg.preview_status == "unavailable"

        video_path = config.temp_dir / "clip.mp4"
        video_path.write_bytes(VIDEO_BYTES)
        video = WebMedia("video", _source(origins, "clip.mp4"))
        await controller._publish_media(video, video_path, len(VIDEO_BYTES))
        assert video.preview_status == "ready"
        assert video.preview_url is not None
        video_token = video.preview_url.rsplit("/", 1)[-1]
        assert controller.resolve_preview(video_token) == (
            video_path.resolve(),
            "video/mp4",
        )

        audio_path = config.temp_dir / "sound.mp3"
        audio_path.write_bytes(AUDIO_BYTES)
        audio = WebMedia("audio", _source(origins, "sound.mp3"))
        await controller._publish_media(audio, audio_path, len(AUDIO_BYTES))
        assert audio.preview_status == "ready"
        assert audio.preview_url is not None

        file_path = config.temp_dir / "manual.pdf"
        file_path.write_bytes(b"%PDF-1.4 fake")
        document = WebMedia(
            "file",
            FileContent(source=_source(origins, "manual.pdf"), name="manual.pdf"),
        )
        await controller._publish_media(document, file_path, 13)
        assert document.status == "ready"
        assert document.preview_status == "unavailable"
        assert document.preview_url is None
        assert document.name == "manual.pdf"

        assert controller.resolve_preview("missing") is None
        assert controller.resolve_preview(token) is not None
        png_path.unlink()
        assert controller.resolve_preview(token) is None

    asyncio.run(scenario())


def test_parser_web_error_carries_code_and_status():
    error = ParserWebError("invalidInput")
    assert error.code == "invalidInput"
    assert error.status_code == 400
    error = ParserWebError("requestFailed", 502)
    assert error.code == "requestFailed"
    assert error.status_code == 502
