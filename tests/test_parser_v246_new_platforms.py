"""Offline regressions for parsers added by the v2.4.6 upstream sync."""

from __future__ import annotations

import asyncio

from video_insight_plugin.core.parser_engine.models import ImageContent, TextContent
from video_insight_plugin.core.parser_engine.parsers.base import BaseParser
from video_insight_plugin.core.parser_engine.parsers.telegram import TelegramParser
from video_insight_plugin.core.parser_engine.parsers.wallpaper import WallpaperParser
from _parser_support import FakeResponse, FakeSession, make_engine_config

TELEGRAM_HTML = """<html><body>
<div class="tgme_widget_message">
  <a class="tgme_widget_message_owner_name">Demo Channel</a>
  <div class="tgme_widget_message_text">第一行<br/>第二行</div>
  <a class="tgme_widget_message_photo_wrap"
     href="https://t.me/demo_channel/42263"
     style="background-image:url('https://cdn1.telesco.pe/file/photo1.jpg')"></a>
  <span class="tgme_widget_message_views">4.34K</span>
  <time datetime="2026-12-25T13:00:10+00:00"></time>
</div>
</body></html>"""


def _wallpaper_html() -> str:
    import json

    results = [{
        "publishedfileid": "1001", "creator": "76561198000000001",
        "title": "Cyberpunk Rain",
        "preview_url": "https://images.steamusercontent.com/ugc/1/A/",
        "file_size": "5242880", "time_created": 1700000000,
        "views": 1200, "favorited": 88, "tags": [],
        "content_descriptorids": [],
    }, {
        "publishedfileid": "1002", "title": "Mature",
        "preview_url": "https://images.steamusercontent.com/ugc/2/B/",
        "tags": [{"tag": "Mature"}], "content_descriptorids": [3],
    }]
    query_data = {"queries": [{
        "queryHash": '["workshop_browse",{"appid":431960}]',
        "state": {"data": {"eresult": 1, "current_page": 1, "total_pages": 1,
                          "total_count": len(results), "results": results}},
    }]}
    outer = {"renderContext": {"queryData": json.dumps(query_data)}}
    return '<script id="valve-ssr-data">' + json.dumps(outer) + "</script>"


def test_telegram_public_preview_parses_without_telethon(tmp_path):
    async def scenario():
        parser = TelegramParser(make_engine_config(tmp_path, {"telegram": {"enable": True}}))
        parser._session = FakeSession([FakeResponse(text=TELEGRAM_HTML)])
        try:
            keyword, match = parser.search_url("https://t.me/demo_channel/42263")
            post = await parser.parse(keyword, match)
            assert post.author.name == "Demo Channel"
            assert post.view_count == 4340
            assert isinstance(post.contents[0], TextContent)
            assert "第一行\n第二行" in post.contents[0].text
            assert isinstance(post.contents[1], ImageContent)
            assert post.contents[1].source.url == "https://cdn1.telesco.pe/file/photo1.jpg"
            assert parser._session.calls[0][1].endswith(
                "/demo_channel/42263?embed=1&mode=tme"
            )
        finally:
            await parser.close_session()

    asyncio.run(scenario())


def test_wallpaper_search_ssr_filters_adult_and_builds_candidate(tmp_path):
    async def scenario():
        parser = WallpaperParser(make_engine_config(tmp_path))
        parser._session = FakeSession([FakeResponse(text=_wallpaper_html())])
        try:
            result = await parser.search("cyberpunk", page=1, count=10)
            assert len(result) == 1
            assert result[0].source_id == "1001"
            assert result[0].url == (
                "https://steamcommunity.com/sharedfiles/filedetails/?id=1001"
            )
            assert result[0].cover is not None
        finally:
            await parser.close_session()

    asyncio.run(scenario())


def test_v246_platforms_are_registered_but_optional_ones_disabled(tmp_path):
    registered = {cls.platform.name for cls in BaseParser.get_all_subclass()}
    assert {"hongguo", "telegram", "wallpaper"} <= registered
    from video_insight_plugin.core.parser_engine.config import build_parser_config

    parser_config = build_parser_config({})
    assert parser_config.hongguo.enable is True
    assert parser_config.telegram.enable is False
    assert parser_config.wallpaper.enable is False
