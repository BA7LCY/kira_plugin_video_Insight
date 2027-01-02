"""B 站 Toy、创意工坊 VZip 和博客园搜索的离线回归。"""

import asyncio
import lzma
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from _parser_support import FakeResponse, FakeSession, make_engine_config
from aiohttp import ClientResponseError
from video_insight_plugin.core.parser_engine.exception import (
    ContentUnavailableError,
    VerificationRequiredError,
)
from video_insight_plugin.core.parser_engine.parsers import (
    BilibiliParser,
    CNBlogsParser,
    cnblogs,
)
from video_insight_plugin.core.parser_engine.parsers.wallpaper.steam_cdn import (
    VZIP_FOOTER,
    VZIP_HEADER,
    SteamDownloadError,
    decompress_vzip,
)

TOY = "https://www.bilibili.com/toy/demo_1"
SHELL = '<title>互动 &amp; 作品</title><script>__TOY_META__ = {"toy_id": 42}</script>'


def test_toy_metadata_and_transient_retries(tmp_path, monkeypatch):
    async def scenario():
        parser = BilibiliParser(make_engine_config(tmp_path))
        parser.cfg.network.download_retry_times = 1
        pause = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", pause)
        parser._session = session = FakeSession(
            [
                TimeoutError(),
                FakeResponse(text=SHELL),
                FakeResponse(json={"code": -503}),
                FakeResponse(
                    json={
                        "code": 0,
                        "data": {
                            "poster_url": "//i0.hdslb.com/demo.png",
                            "poster_width": 64,
                            "poster_height": 96,
                            "user_info": {
                                "name": "作者",
                                "face": "https://i1.hdslb.com/a.jpg",
                                "mid": 9,
                            },
                            "stat": {"pv": 67},
                            "dyn_stat": {
                                "like": 8,
                                "favorite": 5,
                                "comment": 3,
                                "share": 1,
                            },
                        },
                    }
                ),
            ]
        )
        try:
            post = await parser.parse(*parser.search_url(TOY + "?utm=demo"))
            assert (
                post.url == TOY
                and post.title == "互动 & 作品"
                and post.source_id == "42"
            )
            assert post.author.name == "作者" and post.author.avatar is not None
            assert post.cover is post.contents[0] and post.cover.dimensions == (64, 96)
            assert post.cover.source.url == "https://i0.hdslb.com/demo.png"
            assert set(parser.toy_image_downloader._trusted_hosts) == {
                "i0.hdslb.com",
                "i1.hdslb.com",
                "i2.hdslb.com",
            }
            assert TOY in post.contents[-1].text
            assert (
                post.view_count,
                post.like_count,
                post.favorite_count,
                post.comment_count,
                post.share_count,
            ) == (67, 8, 5, 3, 1)
            assert pause.await_count == 2
            assert session.calls[-1][2]["params"] == {"id": "42"}
            assert session.calls[-1][2]["allow_redirects"] is False
        finally:
            await parser.close_session()

    asyncio.run(scenario())


def test_toy_rejects_untrusted_images_and_permanent_errors(tmp_path):
    async def scenario():
        parser = BilibiliParser(make_engine_config(tmp_path))
        parser._session = session = FakeSession(
            [
                FakeResponse(text=SHELL),
                FakeResponse(
                    json={
                        "code": 0,
                        "data": {
                            "title": "作品",
                            "poster_url": "https://i0.hdslb.com.example.org/a.png",
                            "icon_url": "https://i1.hdslb.com:8443/a.png",
                            "user_info": {
                                "name": "作者",
                                "face": "http://i0.hdslb.com/a.jpg",
                            },
                        },
                    }
                ),
                FakeResponse(text="没有作品编号"),
                FakeResponse(status=404),
            ]
        )
        try:
            post = await parser.parse_toy("example")
            assert (
                post.cover is None
                and post.author.avatar is None
                and len(post.contents) == 1
            )
            with pytest.raises(ContentUnavailableError, match="作品 ID"):
                await parser.parse_toy("example")
            with pytest.raises(ClientResponseError) as exc:
                await parser.parse_toy("example")
            assert exc.value.status == 404 and len(session.calls) == 4
        finally:
            await parser.close_session()

    asyncio.run(scenario())


def test_wallpaper_vzip_raw_lzma_with_and_without_eos():
    body = b"fixture" * 512
    compressed = lzma.compress(body, format=lzma.FORMAT_ALONE)
    header = struct.pack("<HBI", VZIP_HEADER, ord("a"), 0)
    footer = struct.pack("<IIH", 0, len(body), VZIP_FOOTER)
    chunk = header + compressed[:5] + compressed[13:]
    assert decompress_vzip(chunk + footer) == body
    assert decompress_vzip(chunk[:-1] + footer) == body
    with pytest.raises(SteamDownloadError, match="properties"):
        decompress_vzip(header + b"\xff" + chunk[8:] + footer)
    with pytest.raises(SteamDownloadError, match="length mismatch"):
        decompress_vzip(chunk + struct.pack("<IIH", 0, len(body) - 1, VZIP_FOOTER))


def _fake_search(monkeypatch, *pages):
    calls = []
    responses = iter(pages)

    class SearchSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **kwargs):
            calls.append((urlsplit(url), kwargs["headers"]))
            return SimpleNamespace(text=next(responses), status_code=200)

    monkeypatch.setattr(cnblogs, "AsyncSession", SearchSession)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    return calls


def test_cnblogs_official_page_cookie_filter_and_article(tmp_path, monkeypatch):
    item = """<div class="searchItem">
        <div class="searchItemTitle"><a href="/demo/articles/post-name.html?q=1">A &amp; B</a></div>
        <div class="searchCon">摘要</div><div class="searchItemInfo-good">推荐(18)</div>
        <div class="searchItemInfo-views">阅读(2,459)</div>
        <div class="searchItemInfo-publishDate">2026-01-02</div></div>"""
    calls = _fake_search(monkeypatch, '<div id="searchResult">' + item * 2 + "</div>")

    async def scenario():
        parser = CNBlogsParser(
            make_engine_config(
                tmp_path,
                {
                    "cnblogs": {
                        "cookies": "zzk-captcha=fixture; account=omit",
                        "user_agent": "fixture-agent",
                    }
                },
            )
        )
        parser._session = FakeSession(
            [
                FakeResponse(
                    text=(
                        '<h1 id="cb_post_title_url">文章</h1><div id="cnblogs_post_body">正文</div>'
                    )
                )
            ]
        )
        try:
            assert parser.supports_search and await parser.search(" ") == []
            (result,) = await parser.search("搜索 & 关键词", page=4)
            url, headers = calls[0]
            assert parse_qs(url.query) == {
                "Keywords": ["搜索 & 关键词"],
                "pageindex": ["4"],
            }
            assert (
                headers["Cookie"] == "zzk-captcha=fixture"
                and headers["User-Agent"] == "fixture-agent"
            )
            assert (
                result.contents is None
                and result.title == "A & B"
                and result.summary == "摘要"
            )
            assert (result.view_count, result.like_count, result.timestamp) == (
                2459,
                18,
                1767283200,
            )
            assert result.url == "https://www.cnblogs.com/demo/articles/post-name.html"
            article = await parser.parse(*parser.search_url(result.url))
            assert article.source_id == "post-name" and article.title == "文章"
        finally:
            await parser.close_session()

    asyncio.run(scenario())


def test_cnblogs_fallback_page_and_verification(tmp_path, monkeypatch):
    blocked = '<button id="captcha-button"></button>'
    page = """<li class="res-list"><h3><a data-mdurl="https://www.cnblogs.com/demo/archive/2020/01/02/42.html">标题 - 作者 - 博客园</a></h3>发贴时间：2020年1月2日</li>
    <li class="res-list"><h3><a data-mdurl="https://example.org/demo/p/123">过滤</a></h3></li>"""
    calls = _fake_search(
        monkeypatch,
        blocked,
        blocked,
        page,
        blocked,
        blocked,
        *(["<title>安全验证</title>"] * CNBlogsParser.MAX_FETCH_ATTEMPTS),
    )

    async def scenario():
        parser = CNBlogsParser(make_engine_config(tmp_path))
        try:
            (result,) = await parser.search("分页", page=3)
            url, headers = calls[-1]
            assert url.hostname == "www.so.com" and "Cookie" not in headers
            assert parse_qs(url.query) == {"q": ["site:cnblogs.com 分页"], "pn": ["3"]}
            assert result.author.name == "作者" and result.source_id == "42"
            assert parser.search_url(result.url)[1]["route"] == "archive/2020/01/02/42"
            with pytest.raises(VerificationRequiredError):
                await parser.search("验证")
        finally:
            await parser.close_session()

    asyncio.run(scenario())
