"""解析结果缓存的离线测试：快照隔离、分页缓存、单飞加载与平台失效。"""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from types import SimpleNamespace

from video_insight_plugin.core.parser_engine import cache as cache_module
from video_insight_plugin.core.parser_engine.cache import (
    CommentPageKey,
    Page,
    ParserCache,
    PostKey,
    SearchPageKey,
)
from video_insight_plugin.core.parser_engine.config import (
    PluginConfig,
    build_parser_config,
)
from video_insight_plugin.core.parser_engine.models import (
    Comment,
    CommentThread,
    ImageContent,
    MediaSource,
    Platform,
    Post,
    PostReferenceContent,
    TextContent,
)
from video_insight_plugin.core.parser_engine.service import ParserService

PLATFORM = Platform("example", "Example")
POST_KEY = PostKey(
    platform=PLATFORM.name,
    access_scope="public",
    content_type="video",
    source_id="42",
)
SEARCH_KEY = SearchPageKey(
    platform=PLATFORM.name,
    access_scope="public",
    keyword="example",
)
COMMENT_KEY = CommentPageKey(
    platform=PLATFORM.name,
    access_scope="public",
    resource_type="video",
    resource_id="42",
)


def test_cache_snapshots_isolate_post_and_comment_data(tmp_path):
    async def scenario():
        cache = ParserCache()
        source = MediaSource.from_path(tmp_path / "image.jpg")
        original = Post(
            PLATFORM,
            contents=[
                PostReferenceContent(
                    Post(PLATFORM, contents=[TextContent("Original")]),
                    relation="quote",
                )
            ],
            cover=ImageContent(source),
            comments=[Comment("Author")],
        )

        async def load_post():
            return original

        async def load_comments():
            return Page((Comment("Author", contents=(TextContent("More"),)),))

        first = await cache.get_post(POST_KEY, load=load_post)
        original.comments.clear()
        first.contents[0].post.contents[0].text = "Changed"
        first.cover.alt = "Changed"
        first.comments.clear()
        page = await cache.get_comment_page(COMMENT_KEY, load=load_comments)
        page.items[0].contents[0].text = "Changed"

        again = await cache.get_post(POST_KEY, load=load_post)
        assert again.contents[0].post.contents[0].text == "Original"
        assert again.cover.alt == ""
        assert again.cover.source is source
        assert [comment.author for comment in again.comments] == ["Author"]
        again_page = await cache.get_comment_page(COMMENT_KEY, load=load_comments)
        assert again_page.items[0].contents[0].text == "More"

    asyncio.run(scenario())


def test_search_cache_keeps_full_pages_and_separates_access_scopes():
    async def scenario():
        cache = ParserCache()
        key = replace(SEARCH_KEY, access_scope="account-a")
        second_key = replace(key, position="next")
        other_scope = replace(key, access_scope="account-b")
        loaded = []

        async def load(page_key):
            loaded.append(page_key)
            if page_key == key:
                return Page(
                    tuple(Post(PLATFORM, source_id=str(i)) for i in range(30)),
                    next_position="next",
                    total=31,
                )
            return Page((Post(PLATFORM, source_id="last"),))

        for page_key in (key, second_key, other_scope, key):
            page = await cache.get_search_page(page_key, load=lambda: load(page_key))

        assert [item.source_id for item in page.items] == [str(i) for i in range(30)]
        assert page.next_position == "next"
        assert page.total == 31
        assert loaded == [key, second_key, other_scope]

    asyncio.run(scenario())


def test_cache_evicts_least_recently_used_and_hits_do_not_extend_ttl(monkeypatch):
    async def scenario():
        cache = ParserCache()
        now = 0
        monkeypatch.setattr(cache_module, "monotonic", lambda: now)
        loaded = 0

        async def load():
            nonlocal loaded
            loaded += 1
            return Page(())

        keys = [replace(SEARCH_KEY, position=i) for i in range(65)]
        for key in keys[:-1]:
            await cache.get_search_page(key, load=load)
        now = 119
        await cache.get_search_page(keys[0], load=load)
        await cache.get_search_page(keys[-1], load=load)
        await cache.get_search_page(keys[0], load=load)
        assert loaded == 65
        await cache.get_search_page(keys[1], load=load)
        assert loaded == 66
        now = 120
        await cache.get_search_page(keys[0], load=load)
        assert loaded == 67

    asyncio.run(scenario())


def test_same_key_shares_loader_after_one_waiter_is_cancelled():
    async def scenario():
        cache = ParserCache()
        started, release = asyncio.Event(), asyncio.Event()
        loaded = 0

        async def load():
            nonlocal loaded
            loaded += 1
            started.set()
            await release.wait()
            return Page((Comment("Author"),), next_position=0)

        first = asyncio.create_task(cache.get_comment_page(COMMENT_KEY, load=load))
        await started.wait()
        second = asyncio.create_task(cache.get_comment_page(COMMENT_KEY, load=load))
        first.cancel()
        try:
            await first
            raise AssertionError("cancelled waiter should raise CancelledError")
        except asyncio.CancelledError:
            pass
        release.set()

        assert (await second).next_position == 0
        assert (await cache.get_comment_page(COMMENT_KEY, load=load)).next_position == 0
        assert loaded == 1

    asyncio.run(scenario())


def test_failed_load_can_retry_and_successful_empty_page_is_cached():
    async def scenario():
        cache = ParserCache()
        attempts = 0

        async def load():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TimeoutError
            return Page((), total=0)

        try:
            await cache.get_comment_page(COMMENT_KEY, load=load)
            raise AssertionError("first load should fail")
        except TimeoutError:
            pass
        assert await cache.get_comment_page(COMMENT_KEY, load=load) == Page((), total=0)
        assert await cache.get_comment_page(COMMENT_KEY, load=load) == Page((), total=0)
        assert attempts == 2

    asyncio.run(scenario())


def test_platform_invalidation_clears_entries_and_blocks_stale_writes():
    async def scenario():
        cache = ParserCache()
        started, release = asyncio.Event(), asyncio.Event()
        other_key = replace(SEARCH_KEY, platform="other")
        searches = 0
        comments = 0

        async def search():
            nonlocal searches
            searches += 1
            return Page(())

        async def load_comments():
            nonlocal comments
            comments += 1
            return Page((Comment(str(comments)),), first_page_only=True)

        async def stale():
            started.set()
            await release.wait()
            return Post(PLATFORM, title="Old")

        async def fresh():
            return Post(PLATFORM, title="New")

        await cache.get_search_page(SEARCH_KEY, load=search)
        await cache.get_search_page(other_key, load=search)
        await cache.get_comment_page(COMMENT_KEY, load=load_comments)
        pending = asyncio.create_task(cache.get_post(POST_KEY, load=stale))
        await started.wait()
        cache.invalidate_platform(PLATFORM.name)

        assert (await cache.get_post(POST_KEY, load=fresh)).title == "New"
        release.set()
        assert (await pending).title == "Old"
        assert (await cache.get_post(POST_KEY, load=stale)).title == "New"
        await cache.get_search_page(SEARCH_KEY, load=search)
        await cache.get_search_page(other_key, load=search)
        page = await cache.get_comment_page(COMMENT_KEY, load=load_comments)
        assert page.first_page_only and page.next_position is None
        assert (searches, comments) == (3, 2)

    asyncio.run(scenario())


def test_cache_close_cancels_outstanding_loads():
    async def scenario():
        cache = ParserCache()
        started = asyncio.Event()

        async def load():
            started.set()
            await asyncio.Future()

        pending = asyncio.create_task(cache.get_post(POST_KEY, load=load))
        await started.wait()
        cache.invalidate_platform(PLATFORM.name)
        await cache.aclose()

        try:
            await pending
            raise AssertionError("closing cache should cancel pending load")
        except asyncio.CancelledError:
            pass
        try:
            await cache.get_post(POST_KEY, load=load)
            raise AssertionError("closed cache should reject loads")
        except RuntimeError as exc:
            assert "closed" in str(exc)

    asyncio.run(scenario())


def test_service_comment_page_cache_respects_request_size(tmp_path):
    async def scenario():
        config = PluginConfig(
            data_dir=tmp_path / "parser", parser=build_parser_config({})
        )
        config.collection.max_comments = 1
        thread = CommentThread("article", "123", state="more", next_position=2)
        service = ParserService(config)

        async def fetch(_thread, position):
            return Page(
                (
                    Comment(
                        "Reader",
                        source_id=str(
                            position * config.collection.max_comments
                        ),
                    ),
                )
            )

        service._parsers["csdn"] = SimpleNamespace(get_comment_page=fetch)
        try:
            first = await service.get_comment_page("csdn", thread, 2)
            config.collection.max_comments = 3
            later = await service.get_comment_page("csdn", thread, 2)
        finally:
            await service.terminate()

        assert [first.items[0].source_id, later.items[0].source_id] == ["2", "6"]

    asyncio.run(scenario())


def test_service_post_cache_separates_link_variants_and_comment_settings(tmp_path):
    async def scenario():
        config = PluginConfig(
            data_dir=tmp_path / "parser", parser=build_parser_config({})
        )
        config.collection.max_comments = 3
        service = ParserService(config)
        platform = Platform("example", "Example")
        calls = 0

        async def parse(keyword, match):
            nonlocal calls
            calls += 1
            return Post(
                platform,
                title=match.string,
                comments=[Comment("Author")]
                if config.collection.max_comments
                else [],
            )

        parser = SimpleNamespace(platform=platform, parse=parse)
        pattern = re.compile(r"https://example\.com/post")
        matches = [
            pattern.search("https://example.com/post?page=1"),
            pattern.search("https://example.com/post?page=2"),
        ]
        try:
            assert (
                await service._parse_match(parser, "example", matches[0])
            ).title == "https://example.com/post?page=1"
            assert (
                await service._parse_match(parser, "example", matches[1])
            ).title == "https://example.com/post?page=2"
            assert (await service._parse_match(parser, "example", matches[0])).comments
            assert calls == 2

            config.collection.max_comments = 0
            post = await service._parse_match(parser, "example", matches[0])
            assert post.comments == []
            assert calls == 3
        finally:
            await service.terminate()

    asyncio.run(scenario())
