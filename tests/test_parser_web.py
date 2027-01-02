"""解析页面的控制器测试：平台管理、搜索、解析、媒体预览和登录事件。"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from video_insight_plugin.core.errors import ParserWebError
from video_insight_plugin.core.parser_engine.cache import Page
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
    CommentThread,
    FileContent,
    GalleryContent,
    ImageContent,
    MarkdownContent,
    MarkdownContent,
    LivePhotoContent,
    LoginEvent,
    LoginStatus,
    MediaSource,
    MediaUpdate,
    Platform,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from video_insight_plugin.core.parser_engine.platform_defaults import PLATFORM_DEFAULTS
from video_insight_plugin.core.parser_web import (
    ParseJob,
    ParserWebController,
    PreviewFile,
    SearchEntry,
    WebAsset,
    WebItem,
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
        self.cookie_calls: list[tuple[str, str]] = []
        self.config: PluginConfig | None = None
        self.search_calls: list[tuple[str, str, int, int]] = []
        self.search_results: list[Post] = []
        self.search_error: Exception | None = None
        self.thumbnail_update: MediaUpdate | None = None
        self.thumbnail_error: Exception | None = None
        self.thumbnail_calls: list[tuple[tuple[object, ...], float | None]] = []
        self.parse_calls: list[tuple[str, str | None]] = []
        self.parse_search_calls: list[Post] = []
        self.parse_result: Post | None = None
        self.parse_error: Exception | None = None
        self.comment_results: list[object] = []
        self.comment_calls: list[tuple[str, CommentThread, object]] = []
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

    def searchable_platforms(self) -> list[Platform]:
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

    def set_platform_cookies(
        self, platform: str, cookies: str, *, expected: str | None = None
    ) -> bool:
        self.cookie_calls.append((platform, cookies))
        if self.config is not None:
            saved = self.config.set_cookies(platform, cookies, expected=expected)
            if not saved:
                return False
        self.credentials[platform] = "valid" if cookies else "missing"
        return True

    async def search(
        self, platform: str, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        self.search_calls.append((platform, keyword, page, count))
        if self.search_error is not None:
            raise self.search_error
        return list(self.search_results)

    async def parse_url(
        self, text: str, *, platform_name: str | None = None
    ) -> Post:
        self.parse_calls.append((text, platform_name))
        return await self._parse_result()

    async def parse_search_result(self, candidate: Post) -> Post:
        self.parse_search_calls.append(candidate)
        return await self._parse_result()

    async def get_comment_page(
        self, platform: str, thread: CommentThread, position: object
    ) -> Page[Comment]:
        self.comment_calls.append((platform, thread, position))
        result = self.comment_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def _parse_result(self) -> Post:
        if self.parse_gate is not None:
            await self.parse_gate.wait()
        if self.parse_error is not None:
            raise self.parse_error
        assert self.parse_result is not None
        return self.parse_result

    async def load_media(self, *, sources, timeout: float | None = None):
        selected = list(sources)
        if timeout is not None:
            self.thumbnail_calls.append((tuple(selected), timeout))
            if self.thumbnail_error is not None:
                raise self.thumbnail_error
            if self.thumbnail_update is not None:
                yield self.thumbnail_update
            return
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
    _ensure_parser_classes()
    service = FakeService()
    config = _make_config(tmp_path, **config_kwargs)
    service.config = config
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


async def _unloaded_media() -> Path:
    raise AssertionError("测试不应触发远程媒体加载")


def _remote(url: str, filename: str = "") -> MediaSource:
    return MediaSource.from_url(url, _unloaded_media, filename=filename)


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
    assert len(everything) == 41
    by_name = {item["name"]: item for item in everything}
    assert {"shipinhao", "wechat_article", "cnb"} <= set(by_name)
    assert by_name["cnb"]["enabled"] is False
    assert by_name["bilibili"]["enabled"] is True
    assert by_name["bilibili"]["can_configure"] is True
    assert by_name["bilibili"]["can_configure_cookies"] is True
    assert by_name["qzone"]["enabled"] is False
    assert by_name["qzone"]["can_configure_cookies"] is True
    assert by_name["qqchannel"]["can_configure_cookies"] is False
    assert by_name["qqchannel"]["enabled"] is True


def test_platform_login_type_validates_and_rolls_back(tmp_path):
    save = Mock()
    controller, _, config, _ = _controller(tmp_path, on_login_type_changed=save)
    catalog = {item["name"]: item for item in controller.platforms(include_disabled=True)}
    assert catalog["csdn"]["login_types"] == ["wechat", "app"]
    assert catalog["csdn"]["login_type"] == "wechat"
    assert catalog["bilibili"]["login_types"] == []
    assert catalog["bilibili"]["login_type"] is None
    assert all("login_types" not in item for item in controller.platforms())
    for payload, code in [
        ({"platform": "bilibili", "login_type": "app"}, "unsupported"),
        ({"platform": "csdn", "login_type": 1}, "invalidInput"),
        ({"platform": "csdn", "login_type": "unknown"}, "invalidInput"),
        ({"platform": "csdn", "login_type": "app", "enabled": True}, "invalidInput"),
    ]:
        with pytest.raises(ParserWebError) as caught:
            controller.save_platform_config(payload)
        assert (caught.value.status_code, caught.value.code) == (400, code)
    save.assert_not_called()
    response = controller.save_platform_config({"platform": "csdn", "login_type": "app"})
    assert response["login_type"] == config.parser.csdn.login_type == "app"
    save.assert_called_once_with("csdn", "app")
    save.side_effect = OSError("disk full")
    with pytest.raises(ParserWebError) as caught:
        controller.save_platform_config({"platform": "csdn", "login_type": "wechat"})
    assert (caught.value.status_code, caught.value.code) == (500, "platformSaveFailed")
    assert config.parser.csdn.login_type == "app"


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


def test_search_paginates_and_assigns_candidate_ids(tmp_path):
    async def scenario():
        controller, service, _config, logger = _controller(tmp_path)
        server_cover = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BV1",
            title="带封面",
            summary="候选简介",
            url="https://www.bilibili.com/video/BV1",
            author=Author(
                name="UP主",
                description="作者简介",
                avatar=_remote("https://i0.hdslb.com/avatar.jpg"),
                source_id="uid-1",
                profile_url="https://space.example.com/uid-1",
            ),
            cover=ImageContent(source=_remote("https://i0.hdslb.com/cover.jpg")),
            tags=("猫", "测试"),
            duration=83,
            view_count=1234,
            comment_count=12,
            like_count=34,
            approximate_counts={"like_count": "1.2万", "view_count": "999"},
            timestamp=1_700_000_000,
            updated_at=1_700_000_100,
        )
        direct_cover = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BV2",
            title="直链封面",
            url="https://www.bilibili.com/video/BV2",
            cover=ImageContent(source=_remote("https://example.com/cover.jpg")),
        )
        service.search_results = [server_cover, direct_cover]

        response = await controller.search(
            {"platform": "bilibili", "keyword": "  猫  ", "page": 2}
        )
        items = response["items"]
        assert response["next_page"] == 3
        assert service.search_calls == [("bilibili", "猫", 2, 18)]
        assert len(items) == 2
        first = items[0]
        assert first["candidate_id"]
        assert first["platform"] == {"name": "bilibili", "display_name": "B站"}
        assert first["source_id"] == "BV1"
        assert first["title"] == "带封面"
        assert first["summary"] == "候选简介"
        assert first["url"] == "https://www.bilibili.com/video/BV1"
        hidden_asset = {
            "url": None,
            "path": None,
            "filename": None,
            "format": None,
            "size_bytes": None,
            "error": None,
        }
        assert first["cover"] == hidden_asset
        assert first["author"] == {
            "name": "UP主",
            "description": "作者简介",
            "avatar": hidden_asset,
            "source_id": "uid-1",
            "profile_url": "https://space.example.com/uid-1",
        }
        assert first["tags"] == ["猫", "测试"]
        assert first["duration"] == 83
        assert first["timestamp"] == 1_700_000_000
        assert first["updated_at"] == 1_700_000_100
        assert first["view_count"] == 1234
        assert first["comment_count"] == 12
        assert first["comments"] == []
        assert first["like_count"] == 34
        assert "favorite_count" not in first
        assert "share_count" not in first
        assert first["contents"] == []
        assert first["text"] == ""
        assert first["approximate_counts"] == {"like_count": "1.2万"}
        assert set(first) == {
            "platform",
            "source_id",
            "url",
            "title",
            "summary",
            "author",
            "timestamp",
            "updated_at",
            "tags",
            "cover",
            "contents",
            "text",
            "duration",
            "view_count",
            "comments",
            "comment_count",
            "like_count",
            "approximate_counts",
            "candidate_id",
        }
        cached = controller._search_candidates[first["candidate_id"]]
        assert cached.post is server_cover
        assert cached.expires > monotonic()
        second = items[1]
        assert second["candidate_id"] != first["candidate_id"]
        assert second["cover"] == hidden_asset
        assert second["author"] is None
        assert second["contents"] == []
        assert second["text"] == ""
        assert set(second) == {
            "platform",
            "source_id",
            "url",
            "title",
            "summary",
            "author",
            "timestamp",
            "updated_at",
            "tags",
            "cover",
            "contents",
            "text",
            "duration",
            "view_count",
            "candidate_id",
        }
        assert controller._search_candidates[second["candidate_id"]].post is direct_cover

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
        assert logger.warning.call_count == 1

    asyncio.run(scenario())


def test_search_returns_upstream_post_fields_without_media_urls(tmp_path):
    async def scenario():
        controller, service, _, _ = _controller(tmp_path)
        quote = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BVquote",
            url="https://www.bilibili.com/video/BVquote",
            contents=[TextContent("引用正文")],
            comments=[
                Comment(
                    author="引用评论者",
                    avatar=_remote("https://i0.hdslb.com/q-avatar.jpg"),
                    contents=(TextContent("引用评论"),),
                )
            ],
        )
        rich = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BVrich",
            url="https://www.bilibili.com/video/BVrich",
            title="富内容",
            summary="简介",
            author=Author(
                name="作者",
                avatar=_remote("https://i0.hdslb.com/avatar.jpg"),
            ),
            cover=ImageContent(source=_remote("https://i0.hdslb.com/cover.jpg")),
            contents=[
                MarkdownContent("正文"),
                ImageContent(_remote("https://i0.hdslb.com/image.jpg"), alt="配图"),
                GalleryContent((ImageContent(_remote("https://i0.hdslb.com/gallery.jpg")),)),
                PostReferenceContent(quote, relation="quote"),
            ],
            comments=[
                Comment(
                    author="评论者",
                    avatar=_remote("https://i0.hdslb.com/comment.jpg"),
                    contents=(TextContent("一级评论"),),
                    replies=(
                        Comment(
                            author="回复者",
                            avatar=_remote("https://i0.hdslb.com/reply.jpg"),
                            contents=(TextContent("楼中楼"),),
                        ),
                    ),
                )
            ],
            comment_count=8,
            like_count=5,
            favorite_count=6,
            share_count=7,
        )
        service.search_results = [rich]

        item = (await controller.search({"platform": "bilibili", "keyword": "富"}))[
            "items"
        ][0]

        assert item["candidate_id"]
        assert item["platform"] == {"name": "bilibili", "display_name": "B站"}
        assert item["like_count"] == 5
        assert item["favorite_count"] == 6
        assert item["share_count"] == 7
        assert item["comment_count"] == 8
        assert item["text"] == "正文"
        assert item["cover"]["url"] is None
        assert item["author"]["avatar"]["url"] is None
        assert item["contents"][0] == {"kind": "markdown", "text": "正文"}
        assert item["contents"][1]["kind"] == "image"
        assert item["contents"][1]["alt"] == "配图"
        assert item["contents"][1]["media"]["url"] is None
        assert item["contents"][2]["kind"] == "image"
        assert item["contents"][2]["media"]["url"] is None
        assert item["galleries"] == [
            {
                "start_index": 2,
                "item_count": 1,
                "background_audio": None,
                "background_start": 0.0,
            }
        ]
        reference = item["contents"][3]
        assert reference["kind"] == "post_reference"
        assert reference["relation"] == "quote"
        nested = reference["post"]
        assert nested["contents"] == [{"kind": "text", "text": "引用正文"}]
        assert nested["comments"][0]["avatar"]["url"] is None
        comment = item["comments"][0]
        assert comment["author"] == "评论者"
        assert comment["contents"] == [{"kind": "text", "text": "一级评论"}]
        assert comment["avatar"]["url"] is None
        reply = comment["replies"][0]
        assert reply["author"] == "回复者"
        assert reply["avatar"]["url"] is None

    asyncio.run(scenario())


def test_search_thumbnail_publishes_image_and_reports_failures(tmp_path):
    async def scenario():
        controller, service, config, logger = _controller(tmp_path)
        result = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BV1",
            title="带封面",
            url="https://www.bilibili.com/video/BV1",
            cover=ImageContent(source=_remote("https://i0.hdslb.com/cover.jpg")),
            author=Author(
                name="作者",
                avatar=_remote("https://i0.hdslb.com/avatar.jpg"),
            ),
        )
        service.search_results = [result]
        items = (await controller.search({"platform": "bilibili", "keyword": "猫"}))[
            "items"
        ]
        candidate_id = items[0]["candidate_id"]

        source = result.cover.source
        avatar_source = result.author.avatar
        update = _update(config, source, "thumb.imgx", PNG_BYTES)
        service.thumbnail_update = update
        published = await controller.search_thumbnail(candidate_id)
        assert published["status"] == "ready"
        assert published["preview_status"] == "ready"
        assert published["url"].startswith(ParserWebController.PREVIEW_ROUTE_PREFIX)
        assert service.thumbnail_calls == [((source,), 5)]
        token = published["url"].rsplit("/", 1)[-1]
        resolved = controller.resolve_preview(token)
        assert resolved is not None
        assert resolved[0] == update.path.resolve()
        assert resolved[1] == "image/png"

        avatar_update = _update(config, avatar_source, "avatar.imgx", PNG_BYTES)
        service.thumbnail_update = avatar_update
        published_avatar = await controller.search_thumbnail(candidate_id, "avatar")
        assert published_avatar["preview_status"] == "ready"
        assert service.thumbnail_calls[-1] == ((avatar_source,), 5)
        avatar_token = published_avatar["url"].rsplit("/", 1)[-1]
        resolved_avatar = controller.resolve_preview(avatar_token)
        assert resolved_avatar is not None
        assert resolved_avatar[0] == avatar_update.path.resolve()
        assert resolved_avatar[1] == "image/png"

        with pytest.raises(ParserWebError) as excinfo:
            await controller.search_thumbnail(candidate_id, "banner")
        assert excinfo.value.code == "invalidInput"
        assert excinfo.value.status_code == 400

        service.thumbnail_update = None
        with pytest.raises(ParserWebError) as excinfo:
            await controller.search_thumbnail(candidate_id)
        assert excinfo.value.code == "mediaUnavailable"
        assert excinfo.value.status_code == 404

        service.thumbnail_error = RuntimeError("download failed")
        with pytest.raises(ParserWebError) as excinfo:
            await controller.search_thumbnail(candidate_id)
        assert excinfo.value.code == "mediaUnavailable"
        assert logger.debug.call_count == 1

        with pytest.raises(ParserWebError) as excinfo:
            await controller.search_thumbnail("missing")
        assert excinfo.value.code == "expiredResult"
        assert excinfo.value.status_code == 404

        controller._search_candidates[candidate_id] = SearchEntry(
            result, monotonic() - 1
        )
        with pytest.raises(ParserWebError) as excinfo:
            await controller.search_thumbnail(candidate_id)
        assert excinfo.value.code == "expiredResult"

        no_cover = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BV3",
            title="无封面",
            url="https://www.bilibili.com/video/BV3",
        )
        service.search_results = [no_cover]
        result = await controller.search({"platform": "bilibili", "keyword": "空"})
        items = result["items"]
        with pytest.raises(ParserWebError) as excinfo:
            await controller.search_thumbnail(items[0]["candidate_id"])
        assert excinfo.value.code == "expiredResult"
        assert excinfo.value.status_code == 404

    asyncio.run(scenario())


def test_parse_job_serializes_contents_comments_reposts_and_media(tmp_path):
    async def scenario():
        controller, service, config, logger = _controller(tmp_path)
        origins = tmp_path / "origins"
        avatar = _source(origins, "avatar.jpg")
        image = _source(origins, "photo.imgx")
        video = _source(origins, "clip.mp4")
        cover = _source(origins, "cover.jpg")
        audio = _source(origins, "voice.mp3")
        comment_avatar = _source(origins, "comment-avatar.jpg")
        comment_picture = _source(origins, "comment-picture.png")
        sticker = _source(origins, "sticker.png")

        service.media_updates = {
            avatar.origin: _update(config, avatar, "avatar.png", PNG_BYTES),
            image.origin: _update(config, image, "photo.imgx", PNG_BYTES),
            video.origin: _update(config, video, "clip.mp4", VIDEO_BYTES),
            cover.origin: _update(config, cover, "cover.jpg", PNG_BYTES),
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
            avatar=comment_avatar,
            contents=(
                TextContent("评论正文"),
                StickerContent(source=sticker, alt="[笑]", block=True),
                ImageContent(source=comment_picture),
            ),
            timestamp=1_700_000_000,
            like_count=5,
            source_id="c1",
            reply_id="r0",
            reply_name="楼主",
            replies=(Comment(author="回复者", contents=(TextContent("回复"),)),),
            reply_count=1,
            location="北京",
            pinned=True,
            author_liked=True,
            author_replied=True,
        )
        repost = Post(
            platform=Platform("bilibili", "B站"),
            source_id="RP1",
            title="转发",
            url="https://example.com/repost",
            contents=[TextContent("转发正文")],
        )
        result = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BV1",
            url="https://example.com/video",
            title="标题",
            summary="摘要",
            author=Author(
                name="作者",
                avatar=avatar,
                source_id="uid-1",
                profile_url="https://space.example.com/uid-1",
            ),
            timestamp=1_700_000_100,
            updated_at=1_700_000_200,
            tags=("测试", "视频"),
            cover=ImageContent(source=image, alt="帖封面"),
            contents=[
                TextContent("正文"),
                ImageContent(
                    source=image,
                    dimensions=(640, 480),
                    alt="图片说明",
                    description="图片描述",
                ),
                VideoContent(
                    source=video,
                    cover=cover,
                    duration=12.5,
                    title="视频标题",
                    dimensions=(1280, 720),
                    description="视频简介",
                ),
                AudioContent(
                    source=audio,
                    duration=3.0,
                    title="音频标题",
                    description="音频简介",
                    transcript="转录文本",
                ),
                MarkdownContent("[链接](https://example.com)"),
                PostReferenceContent(post=repost, relation="repost"),
            ],
            comments=[comment],
            comment_count=1,
            view_count=1234,
            like_count=56,
            favorite_count=7,
            share_count=8,
            approximate_counts={"like_count": "1.2万", "view_count": "999"},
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
            comment_avatar.origin,
            comment_picture.origin,
            sticker.origin,
        }
        assert service.media_timeouts == [None]
        assert len(media) == 12
        assert [item["kind"] for item in media] == [
            "image",
            "text",
            "image",
            "image",
            "video",
            "audio",
            "markdown",
            "text",
            "post_reference",
            "image",
            "image",
            "image",
        ]
        assert serialized["items"] == [1, 2, 4, 5, 6, 8]

        assert set(serialized) == {
            "platform",
            "source_id",
            "author",
            "title",
            "timestamp",
            "updated_at",
            "tags",
            "url",
            "cover",
            "items",
            "comments",
            "comment_count",
            "comment_cursor",
            "comment_state",
            "comment_preview_limit",
            "view_count",
            "like_count",
            "favorite_count",
            "share_count",
            "approximate_counts",
        }
        assert serialized["platform"] == {
            "name": "bilibili",
            "display_name": "B站",
        }
        assert serialized["source_id"] == "BV1"
        assert serialized["author"] == {
            "name": "作者",
            "avatar": 0,
            "source_id": "uid-1",
            "profile_url": "https://space.example.com/uid-1",
        }
        assert serialized["title"] == "标题"
        assert serialized["timestamp"] == 1_700_000_100
        assert serialized["updated_at"] == 1_700_000_200
        assert serialized["tags"] == ["测试", "视频"]
        assert serialized["url"] == "https://example.com/video"
        assert serialized["cover"] == 2
        assert serialized["comment_count"] == 1
        assert serialized["comment_cursor"] is None
        assert serialized["comment_state"] is None
        assert serialized["comment_preview_limit"] == 5
        assert serialized["view_count"] == 1234
        assert serialized["like_count"] == 56
        assert serialized["favorite_count"] == 7
        assert serialized["share_count"] == 8
        assert serialized["approximate_counts"] == {"like_count": "1.2万"}

        item_indexes = serialized["items"]
        assert [media[index]["kind"] for index in item_indexes] == [
            "text",
            "image",
            "video",
            "audio",
            "markdown",
            "post_reference",
        ]
        text_item = media[item_indexes[0]]
        assert text_item["text"] == "正文"
        assert text_item["status"] == "ready"
        assert text_item["preview_status"] == "unavailable"

        image_item = media[item_indexes[1]]
        assert image_item["alt"] == "图片说明"
        assert image_item["description"] == "图片描述"
        assert image_item["width"] == 640
        assert image_item["height"] == 480
        assert image_item["name"] == "photo.imgx"
        assert image_item["size_bytes"] == len(PNG_BYTES)
        assert image_item["preview_status"] == "ready"
        assert image_item["url"].startswith(ParserWebController.PREVIEW_ROUTE_PREFIX)

        video_item = media[item_indexes[2]]
        assert video_item["title"] == "视频标题"
        assert video_item["description"] == "视频简介"
        assert video_item["duration"] == 12.5
        assert video_item["width"] == 1280
        assert video_item["height"] == 720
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
        assert audio_item["description"] == "音频简介"
        assert audio_item["transcript"] == "转录文本"
        assert audio_item["duration"] == 3.0
        assert audio_item["name"] == "voice.mp3"
        assert audio_item["preview_status"] == "ready"

        markdown_item = media[item_indexes[4]]
        assert markdown_item["kind"] == "markdown"
        assert markdown_item["text"] == "[链接](https://example.com)"
        assert markdown_item["status"] == "ready"
        assert markdown_item["preview_status"] == "unavailable"

        author_avatar = media[serialized["author"]["avatar"]]
        assert author_avatar["kind"] == "image"
        assert author_avatar["status"] == "ready"

        comment_payload = serialized["comments"][0]
        assert comment_payload["author"] == "评论者"
        assert comment_payload["timestamp"] == 1_700_000_000
        assert "timestamp_display" in comment_payload
        assert comment_payload["like_count"] == 5
        assert comment_payload["reply_count"] == 1
        assert comment_payload["source_id"] == "c1"
        assert comment_payload["reply_id"] == "r0"
        assert comment_payload["reply_name"] == "楼主"
        assert comment_payload["location"] == "北京"
        assert comment_payload["device"] == ""
        assert comment_payload["pinned"] is True
        assert comment_payload["author_liked"] is True
        assert comment_payload["author_replied"] is True
        assert comment_payload["replies"][0]["author_liked"] is False
        assert comment_payload["replies"][0]["author_replied"] is False
        assert media[comment_payload["avatar"]]["status"] == "ready"
        assert comment_payload["contents"][0] == {"text": "评论正文"}
        sticker_content = comment_payload["contents"][1]
        assert sticker_content["text"] == "[笑]"
        assert sticker_content["layout"] == "block"
        assert media[sticker_content["media"]]["kind"] == "image"
        assert media[sticker_content["media"]]["status"] == "ready"
        picture_content = comment_payload["contents"][2]
        assert picture_content["media"] == 10
        assert media[picture_content["media"]]["kind"] == "image"
        assert media[picture_content["media"]]["status"] == "ready"
        assert comment_payload["replies"][0]["author"] == "回复者"
        assert comment_payload["replies"][0]["contents"] == [{"text": "回复"}]
        assert comment_payload["replies"][0]["avatar"] is None

        repost_item = media[item_indexes[5]]
        assert repost_item["relation"] == "repost"
        repost_payload = repost_item["post"]
        assert repost_payload["title"] == "转发"
        assert repost_payload["source_id"] == "RP1"
        assert repost_payload["author"] is None
        assert repost_payload["cover"] is None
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
        service.parse_result = Post(
            platform=Platform("bilibili", "B站"),
            contents=[
                ImageContent(source=limit),
                ImageContent(source=missing),
                ImageContent(source=outside),
                ImageContent(source=vector),
                FileContent(source=document),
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


def test_parse_job_serializes_live_photo_preview_and_video(tmp_path):
    async def scenario():
        controller, service, config, _log = _controller(tmp_path)
        origins = tmp_path / "origins"
        preview = _source(origins, "preview.png")
        clip = _source(origins, "clip.mp4")
        live_photo = LivePhotoContent(
            source=clip,
            preview=ImageContent(source=preview, alt="实况照片"),
            duration=6.0,
        )
        service.parse_result = Post(
            platform=Platform("bilibili", "B站"),
            contents=[live_photo],
        )
        service.media_updates = {
            preview.origin: _update(config, preview, "preview.png", PNG_BYTES),
            clip.origin: _update(config, clip, "clip.mp4", VIDEO_BYTES),
        }
        job_id = (await controller.parse({"text": "https://example.com"}))["id"]
        await controller.jobs[job_id].task
        payload = controller.result(job_id)
        assert payload["status"] == "done"
        assert service.media_calls == [[preview.origin, clip.origin]]
        assert service.media_timeouts == [None]
        serialized = payload["result"]
        assert serialized["items"] == [1]
        assert serialized["cover"] is None
        preview_item = payload["media"][0]
        assert preview_item["kind"] == "image"
        assert preview_item["alt"] == "实况照片"
        assert preview_item["status"] == "ready"
        assert preview_item["preview_status"] == "ready"
        video_item = payload["media"][1]
        assert video_item["kind"] == "video"
        assert video_item["duration"] == 6.0
        assert video_item["status"] == "ready"
        assert video_item["preview_status"] == "ready"
        assert video_item["url"].startswith(ParserWebController.PREVIEW_ROUTE_PREFIX)
        assert video_item["cover"] == 0
        assert video_item["alt"] is None

    asyncio.run(scenario())


def test_parse_job_keeps_live_photo_video_when_preview_fails(tmp_path):
    async def scenario():
        controller, service, config, _log = _controller(tmp_path)
        origins = tmp_path / "origins"
        preview = _source(origins, "preview.png")
        clip = _source(origins, "clip.mp4")
        live_photo = LivePhotoContent(
            source=clip,
            preview=ImageContent(source=preview, alt="实况照片"),
        )
        service.parse_result = Post(
            platform=Platform("bilibili", "B站"),
            contents=[live_photo],
        )
        service.media_updates = {
            preview.origin: MediaUpdate(
                source=preview.origin, error=DownloadException("missing preview")
            ),
            clip.origin: _update(config, clip, "clip.mp4", VIDEO_BYTES),
        }
        job_id = (await controller.parse({"text": "https://example.com"}))["id"]
        await controller.jobs[job_id].task
        payload = controller.result(job_id)
        assert payload["status"] == "done"
        assert service.media_calls == [[preview.origin, clip.origin]]
        assert service.media_timeouts == [None]
        serialized = payload["result"]
        assert serialized["items"] == [1]
        assert serialized["cover"] is None
        cover = payload["media"][0]
        assert cover["kind"] == "image"
        assert cover["alt"] == "实况照片"
        assert cover["status"] == "failed"
        assert cover["error"] == "mediaUnavailable"
        video_item = payload["media"][1]
        assert video_item["kind"] == "video"
        assert video_item["status"] == "ready"
        assert video_item["preview_status"] == "ready"
        assert video_item["cover"] == 0

    asyncio.run(scenario())


def test_parse_job_marks_pending_media_when_download_limit_aborts(tmp_path):
    async def scenario():
        controller, service, _config, _log = _controller(tmp_path)
        origins = tmp_path / "origins"
        first = _source(origins, "first.png")
        second = _source(origins, "second.png")
        service.media_raise = SizeLimitException()
        service.parse_result = Post(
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
        controller, service, config, _log = _controller(tmp_path)
        service.parse_result = Post(platform=Platform("bilibili", "B站"))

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
        cached_post = Post(platform=Platform("bilibili", "B站"))
        preview_file = config.temp_dir / "cached.png"
        preview_file.write_bytes(PNG_BYTES)
        controller._search_candidates["cached"] = SearchEntry(
            post=cached_post, expires=monotonic() + 30
        )
        controller._preview_files["cached"] = PreviewFile(
            path=preview_file, mime="image/png", expires=monotonic() + 30
        )
        await controller.close()
        assert controller.jobs == {}
        assert controller._search_candidates == {}
        assert controller._preview_files == {}
        assert task.cancelled()

    asyncio.run(scenario())


def test_parse_uses_candidate_id_and_falls_back_when_missing(tmp_path):
    async def scenario():
        controller, service, _config, _log = _controller(tmp_path)
        candidate = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BV1candidate",
            url="https://www.bilibili.com/video/BV1candidate",
            title="搜索候选视频",
            cover=ImageContent(source=_remote("https://i0.hdslb.com/candidate.jpg")),
        )
        service.search_results = [candidate]
        items = (await controller.search({"platform": "bilibili", "keyword": "猫"}))[
            "items"
        ]
        candidate_id = items[0]["candidate_id"]
        parsed = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BV1candidate",
            title="解析后的视频",
            contents=[TextContent(text="解析正文")],
        )
        service.parse_result = parsed
        job_id = (await controller.parse(
            {"text": "候选 1", "candidate_id": candidate_id}
        ))["id"]
        await controller.jobs[job_id].task
        payload = controller.result(job_id)
        assert payload["status"] == "done"
        assert payload["result"]["title"] == "解析后的视频"
        assert service.parse_search_calls == [candidate]
        assert service.parse_calls == []

        for invalid in (123, True, []):
            with pytest.raises(ParserWebError) as excinfo:
                await controller.parse({"text": "候选 1", "candidate_id": invalid})
            assert excinfo.value.code == "invalidInput"

        service.parse_result = Post(
            platform=Platform("bilibili", "B站"), title="回退解析"
        )
        controller._search_candidates[candidate_id] = SearchEntry(
            post=candidate, expires=monotonic() - 1
        )
        fallback_id = (await controller.parse(
            {"text": "候选 1", "candidate_id": candidate_id}
        ))["id"]
        await controller.jobs[fallback_id].task
        assert controller.result(fallback_id)["status"] == "done"
        assert service.parse_calls == [("候选 1", None)]
        assert service.parse_search_calls == [candidate]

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


@pytest.mark.parametrize(
    ("error", "code"),
    [(LoginRequiredError, "loginRequired"), (VerificationRequiredError, "verificationRequired")],
)
def test_search_login_errors_are_not_network_failures(tmp_path, error, code):
    async def scenario():
        controller, service, _, logger = _controller(tmp_path)
        service.searchable = [Platform("douyin", "抖音")]
        service.search_error = error("Cookie: test-only")
        with pytest.raises(ParserWebError) as caught:
            await controller.search({"platform": "douyin", "keyword": "猫"})
        assert (caught.value.code, caught.value.status_code) == (code, 403)
        logger.exception.assert_not_called()
        logger.warning.assert_not_called()
        assert not controller._search_candidates

    asyncio.run(scenario())


@pytest.mark.parametrize("finish", ["success", "close", "disconnect", "cancel", "expired"])
def test_login_verification_lifetime(tmp_path, finish):
    async def scenario():
        controller, service, _, logger = _controller(tmp_path)
        public = {"id": "challenge", "type": "sms"}
        verification = SimpleNamespace(
            public_payload=lambda: public,
            submit=AsyncMock(return_value={"success": True}),
            cancel=Mock(),
            secret="must-not-leak",
        )
        started = asyncio.Event()

        async def login(platform):
            yield LoginEvent(
                LoginStatus.VERIFICATION_REQUIRED,
                message="请完成验证",
                verification=verification,
            )
            if finish == "cancel":
                started.set()
                await asyncio.Event().wait()
            yield LoginEvent(LoginStatus.EXPIRED if finish == "expired" else LoginStatus.SUCCESS)

        service.login = login
        stream = controller.login_events("bilibili")
        first = json.loads((await anext(stream)).removeprefix("data: "))
        assert first == {
            "status": "verification_required", "verification": public, "message": "请完成验证"
        }
        valid = {"id": "challenge", "result": "test-result"}
        for bad, status, code in [
            ([], 400, "invalidVerification"),
            ({"id": "challenge", "result": 1234}, 400, "invalidVerification"),
            ({"id": []}, 404, "verificationExpired"),
            ({"id": "unknown"}, 404, "verificationExpired"),
        ]:
            with pytest.raises(ParserWebError) as caught:
                await controller.verify_login(bad)
            assert (caught.value.status_code, caught.value.code) == (status, code)
        verification.submit.assert_not_awaited()
        if finish == "success":
            verification.submit.side_effect = RuntimeError("must-not-leak")
            with pytest.raises(ParserWebError) as caught:
                await controller.verify_login(valid)
            assert (caught.value.status_code, caught.value.code) == (502, "requestFailed")
            assert "must-not-leak" not in str(logger.warning.call_args)
            verification.submit.side_effect = None
            assert await controller.verify_login(valid) == {"success": True}
            verification.submit.assert_awaited_with("test-result")
        if finish == "close":
            await controller.close()
            await controller.close()
            verification.cancel.assert_called_once_with()
        elif finish == "cancel":
            pending = asyncio.create_task(anext(stream))
            await asyncio.wait_for(started.wait(), timeout=2)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        elif finish in {"success", "expired"}:
            assert [json.loads(line.removeprefix("data: ")) async for line in stream] == [
                {"status": finish}
            ]
        await stream.aclose()
        verification.cancel.assert_called_once_with()
        with pytest.raises(ParserWebError) as caught:
            await controller.verify_login(valid)
        assert (caught.value.status_code, caught.value.code) == (404, "verificationExpired")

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


def test_publish_asset_only_previews_safe_temp_files(tmp_path):
    async def scenario():
        controller, _service, config, logger = _controller(tmp_path)
        origins = tmp_path / "origins"

        png_path = config.temp_dir / "photo.imgx"
        png_path.write_bytes(PNG_BYTES)
        image_asset = WebAsset(_source(origins, "photo.imgx"))
        image = WebItem("image", asset=image_asset)
        await controller._publish_asset(image_asset, [image], png_path, len(PNG_BYTES))
        assert image_asset.status == "ready"
        assert image.preview_status == "ready"
        assert image.preview_url is not None
        assert image.preview_url.startswith(ParserWebController.PREVIEW_ROUTE_PREFIX)
        assert image_asset.size_bytes == len(PNG_BYTES)
        token = image.preview_url.rsplit("/", 1)[-1]
        resolved = controller.resolve_preview(token)
        assert resolved is not None
        assert resolved == (png_path.resolve(), "image/png")

        outside = tmp_path / "outside.png"
        outside.write_bytes(PNG_BYTES)
        rejected_asset = WebAsset(_source(origins, "outside.png"))
        rejected = WebItem("image", asset=rejected_asset)
        await controller._publish_asset(rejected_asset, [rejected], outside, len(PNG_BYTES))
        assert rejected_asset.status == "failed"
        assert rejected_asset.error == "mediaUnavailable"
        assert rejected.preview_url is None
        assert rejected.preview_status == "failed"
        assert logger.warning.call_count == 1

        svg_path = config.temp_dir / "vector.svg"
        svg_path.write_text(
            "<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8"
        )
        svg_asset = WebAsset(_source(origins, "vector.svg"))
        svg = WebItem("image", asset=svg_asset)
        await controller._publish_asset(svg_asset, [svg], svg_path, svg_path.stat().st_size)
        assert svg_asset.status == "ready"
        assert svg.preview_url is None
        assert svg.preview_status == "unavailable"

        video_path = config.temp_dir / "clip.mp4"
        video_path.write_bytes(VIDEO_BYTES)
        video_asset = WebAsset(_source(origins, "clip.mp4"))
        video = WebItem("video", asset=video_asset)
        await controller._publish_asset(video_asset, [video], video_path, len(VIDEO_BYTES))
        assert video.preview_status == "ready"
        assert video.preview_url is not None
        video_token = video.preview_url.rsplit("/", 1)[-1]
        assert controller.resolve_preview(video_token) == (
            video_path.resolve(),
            "video/mp4",
        )

        audio_path = config.temp_dir / "sound.mp3"
        audio_path.write_bytes(AUDIO_BYTES)
        audio_asset = WebAsset(_source(origins, "sound.mp3"))
        audio = WebItem("audio", asset=audio_asset)
        await controller._publish_asset(audio_asset, [audio], audio_path, len(AUDIO_BYTES))
        assert audio.preview_status == "ready"
        assert audio.preview_url is not None

        file_path = config.temp_dir / "manual.pdf"
        file_path.write_bytes(b"%PDF-1.4 fake")
        document_asset = WebAsset(_source(origins, "manual.pdf"))
        document = WebItem("file", asset=document_asset)
        await controller._publish_asset(document_asset, [document], file_path, 13)
        assert document_asset.status == "ready"
        assert document.preview_status == "unavailable"
        assert document.preview_url is None
        assert document_asset.name == "manual.pdf"
        assert document.to_payload()["name"] == "manual.pdf"
        assert document.to_payload()["format"] is None
        assert document.to_payload()["url"] is None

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


def test_comment_pages_use_preview_cursor_and_cache_repeated_requests(tmp_path):
    async def scenario():
        controller, service, _config, _log = _controller(tmp_path)
        thread = CommentThread(
            kind="video", source_id="BV1", state="more", next_position="p2"
        )
        preview = Comment("预览", source_id="c1", author_liked=True)
        service.parse_result = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BV1",
            comments=[preview],
            comment_count=12,
            comment_thread=thread,
        )
        job_id = (await controller.parse({"text": "https://example.com/video"}))["id"]
        await controller.jobs[job_id].task
        payload = controller.result(job_id)
        assert payload["status"] == "done"
        serialized = payload["result"]
        cursor = serialized["comment_cursor"]
        assert cursor
        assert serialized["comment_state"] is None
        assert serialized["comment_count"] == 12
        assert serialized["comment_preview_limit"] == 5
        assert serialized["comments"][0]["author_liked"] is True
        assert serialized["comments"][0]["author_replied"] is False

        service.comment_results = [LoginRequiredError("login")]
        with pytest.raises(ParserWebError) as excinfo:
            await controller.comments(job_id, cursor)
        assert excinfo.value.code == "loginRequired"
        assert excinfo.value.status_code == 403
        assert service.comment_calls == [("bilibili", thread, "p2")]

        service.comment_results = [
            Page(
                (
                    Comment("新评论", source_id="c2", author_replied=True),
                    Comment("重复评论", source_id="c1"),
                ),
                next_position="p3",
                total=12,
            )
        ]
        first = await controller.comments(job_id, cursor)
        assert [item["author"] for item in first["comments"]] == ["新评论"]
        assert first["comments"][0]["author_replied"] is True
        assert first["comments"][0]["author_liked"] is False
        assert first["next_cursor"] and first["next_cursor"] != cursor
        assert first["comment_count"] == 12
        assert first["first_page_only"] is False
        assert isinstance(first["media"], list)

        repeated = await controller.comments(job_id, cursor)
        assert repeated == first
        assert len(service.comment_calls) == 2

        service.comment_results = [ParseException("temporary")]
        with pytest.raises(ParserWebError) as excinfo:
            await controller.comments(job_id, first["next_cursor"])
        assert excinfo.value.code == "commentsFailed"
        assert excinfo.value.status_code == 502

        service.comment_results = [
            Page((Comment("尾页", source_id="c3"),), total=12)
        ]
        last = await controller.comments(job_id, first["next_cursor"])
        assert [item["author"] for item in last["comments"]] == ["尾页"]
        assert last["next_cursor"] is None
        assert service.comment_calls[-1] == ("bilibili", thread, "p3")

        with pytest.raises(ParserWebError) as excinfo:
            await controller.comments(job_id, "missing")
        assert excinfo.value.code == "invalidInput"
        with pytest.raises(ParserWebError) as excinfo:
            await controller.comments("missing", cursor)
        assert excinfo.value.code == "expiredResult"

    asyncio.run(scenario())


def test_comment_pages_report_preview_only_and_repeated_batches(tmp_path):
    async def scenario():
        controller, service, _config, _log = _controller(tmp_path)
        service.parse_result = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BV1",
            comments=[Comment("只看预览", source_id="c1")],
            comment_count=3,
            comment_thread=CommentThread(
                kind="video",
                source_id="BV1",
                state="preview_only",
            ),
        )
        job_id = (await controller.parse({"text": "https://example.com/video"}))["id"]
        await controller.jobs[job_id].task
        serialized = controller.result(job_id)["result"]
        assert serialized["comment_state"] == "commentPreviewOnly"
        assert serialized["comment_cursor"] is None
        with pytest.raises(ParserWebError) as excinfo:
            await controller.comments(job_id, "")
        assert excinfo.value.code == "invalidInput"
        assert service.comment_calls == []

        service.parse_result = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BV1",
            comments=[Comment("起始", source_id="c1")],
            comment_count=3,
            comment_thread=CommentThread(
                kind="video", source_id="BV1", state="more", next_position="start"
            ),
        )
        repeated_job = (await controller.parse({"text": "https://example.com/video"}))[
            "id"
        ]
        await controller.jobs[repeated_job].task
        repeated_cursor = controller.result(repeated_job)["result"]["comment_cursor"]
        service.comment_results = [
            Page((Comment("下一页", source_id="c2"),), next_position="start")
        ]
        with pytest.raises(ParserWebError) as excinfo:
            await controller.comments(repeated_job, repeated_cursor)
        assert excinfo.value.code == "commentsFailed"

        service.parse_result = Post(
            platform=Platform("bilibili", "B站"),
            source_id="BV1",
            comments=[Comment("起始", source_id="c1")],
            comment_count=3,
            comment_thread=CommentThread(
                kind="video", source_id="BV1", state="more", next_position="start"
            ),
        )
        batch_job = (await controller.parse({"text": "https://example.com/video"}))["id"]
        await controller.jobs[batch_job].task
        batch_cursor = controller.result(batch_job)["result"]["comment_cursor"]
        service.comment_results = [
            Page((Comment("第一页", source_id="c2"),), next_position="next"),
            Page((Comment("重复批次", source_id="c2"),), next_position="next-2"),
        ]
        first = await controller.comments(batch_job, batch_cursor)
        with pytest.raises(ParserWebError) as excinfo:
            await controller.comments(batch_job, first["next_cursor"])
        assert excinfo.value.code == "commentsFailed"

    asyncio.run(scenario())
