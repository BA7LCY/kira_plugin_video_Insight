"""上游同步的快手实况、QQ空间评论、Steam 评论头像与 yt-dlp 配置测试。"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from _parser_support import FakeResponse, FakeSession, make_engine_config
from video_insight_plugin.core.parser_engine.downloaders.ytdlp import YtDlpDownloader
from video_insight_plugin.core.parser_engine.models import (
    GalleryContent,
    ImageContent,
    LivePhotoContent,
    MediaSource,
    TextContent,
)
from video_insight_plugin.core.parser_engine.parsers.kuaishou import KuaiShouParser
from video_insight_plugin.core.parser_engine.parsers.qzone import QZoneParser
from video_insight_plugin.core.parser_engine.parsers.steam import SteamParser

KUAISHOU_URL = "https://v.kuaishou.com/2yAnzeZ"
QZONE_SHARE_URL = (
    "https://mobile.qzone.qq.com/l?a=311&banner_type=0&feed_action_domain_type=1"
    "&i=4277bd189b6b6b6a5b3e0100&sharetag=e10061dc-fa8c-11f1-a5eb-5254004610ce"
    "&u=415070018&sg=84&jumptoqzone=1&loginfrom=4&g=1502"
)
KUAISHOU_REDIRECT = (
    "video_insight_plugin.core.parser_engine.parsers.kuaishou.parser.resolve_redirect"
)


def test_kuaishou_single_live_photo_uses_original_cover(tmp_path, monkeypatch):
    monkeypatch.setattr(
        KUAISHOU_REDIRECT,
        AsyncMock(return_value="https://m.gifshow.com/fw/photo/id"),
    )

    async def scenario():
        parser = KuaiShouParser(make_engine_config(tmp_path))
        cover = "https://p5.a.yximgs.com/cover.jpg"
        clip = "https://v1-plat-fdl.wsukwai.com/clip.mp4"
        state = {
            "entry": {
                "result": 1,
                "photo": {
                    "caption": "Single photo",
                    "timestamp": 1700000000123,
                    "photoType": "SINGLE_PICTURE",
                    "width": 1080,
                    "height": 1440,
                    "coverUrls": [{"cdn": "p5.a.yximgs.com", "url": cover}],
                    "mainMvUrls": [],
                    "ext_params": {"single": {"type": 3}},
                },
            }
        }
        payload = {
            "code": 200,
            "data": {"type": "live", "live_photo": [{"video": clip}]},
        }
        fake = FakeSession(
            [
                FakeResponse(
                    text=f"<script>window.INIT_STATE = {json.dumps(state)}</script>"
                ),
                FakeResponse(text=json.dumps(payload)),
            ]
        )
        parser._session = fake
        try:
            result = await parser.parse(*parser.search_url(KUAISHOU_URL))
        finally:
            await parser.close_session()

        assert [type(item) for item in result.contents] == [LivePhotoContent]
        item = result.contents[0]
        assert item.source.url == clip
        assert isinstance(item.preview, ImageContent)
        assert item.preview.source.url == cover
        assert item.preview.dimensions == (1080, 1440)
        assert len(fake.calls) == 2
        assert fake.calls[0][1] == "https://m.gifshow.com/fw/photo/id"
        assert fake.calls[1][1] == "https://api.bugpk.com/api/ksjx"
        assert fake.calls[1][2]["params"] == {"url": KUAISHOU_URL}

    asyncio.run(scenario())


def test_kuaishou_live_photo_gallery_matches_clips_in_order(tmp_path, monkeypatch):
    monkeypatch.setattr(
        KUAISHOU_REDIRECT,
        AsyncMock(return_value="https://m.gifshow.com/fw/photo/id"),
    )

    async def scenario():
        parser = KuaiShouParser(make_engine_config(tmp_path))
        first = "https://v1-plat-fdl.wsukwai.com/first.mp4"
        third = "https://v1-plat-fdl.wsukwai.com/third.mp4"
        state = {
            "entry": {
                "result": 1,
                "photo": {
                    "caption": "Mixed album",
                    "timestamp": 1700000000123,
                    "ext_params": {
                        "atlas": {
                            "cdnList": [{"cdn": "p5.a.yximgs.com"}],
                            "list": [f"/atlas/{index}.webp" for index in range(1, 5)],
                        }
                    },
                },
            }
        }
        payload = {
            "code": 200,
            "data": {
                "type": "live",
                "live_photo": [
                    {
                        "image": "http://ws2.a.kwimgs.com/atlas/3.webp",
                        "video": third,
                    },
                    {
                        "image": "http://ws2.a.kwimgs.com/atlas/1.webp",
                        "video": first,
                    },
                    {"image": "https://ws2.a.kwimgs.com/atlas/2.webp"},
                    {
                        "image": "https://ws2.a.kwimgs.com/atlas/4.webp",
                        "video": "https://elsewhere.example/clip.mp4",
                    },
                ],
            },
        }
        fake = FakeSession(
            [
                FakeResponse(
                    text=f"<script>window.INIT_STATE = {json.dumps(state)}</script>"
                ),
                FakeResponse(text=json.dumps(payload)),
            ]
        )
        parser._session = fake
        try:
            result = await parser.parse(*parser.search_url(KUAISHOU_URL))
        finally:
            await parser.close_session()

        (gallery,) = result.contents
        assert isinstance(gallery, GalleryContent)
        assert [type(item) for item in gallery.items] == [
            LivePhotoContent,
            ImageContent,
            LivePhotoContent,
            ImageContent,
        ]
        assert [
            item.source.url
            for item in gallery.items
            if isinstance(item, LivePhotoContent)
        ] == [first, third]

    asyncio.run(scenario())


def test_qzone_share_page_comments_without_onebot(tmp_path):
    async def scenario():
        parser = QZoneParser(make_engine_config(tmp_path, max_comments=1))
        payload = {
            "data": {
                "cell_comment": {
                    "iRealCount": 2,
                    "comments": [
                        {
                            "user": {"nickname": "Alice", "uin": 12345},
                            "content": "First &amp; best",
                            "date": 1700000001,
                            "likeNum": 2,
                            "replynum": 1,
                            "replys": [
                                {
                                    "user": {"nickname": "Bob", "uin": "67890"},
                                    "content": "Agreed",
                                }
                            ],
                        },
                        {"user": {"nickname": "Charlie"}, "content": "Second"},
                    ],
                }
            }
        }
        html = f"""
        <script>var FrontPage = {{data: {json.dumps(payload)}}};</script>
        <div class="feed" data-hook="info-detail">
            <div class="feed-bd"><div class="txt">Public update</div></div>
        </div>
        """
        fake = FakeSession([FakeResponse(text=html)])
        parser._session = fake
        try:
            result = await parser.parse(*parser.search_url(QZONE_SHARE_URL))
        finally:
            await parser.close_session()

        assert len(fake.calls) == 1
        assert fake.calls[0][1] == QZONE_SHARE_URL
        assert [type(item) for item in result.contents] == [TextContent]
        assert result.contents[0].text == "Public update"
        assert result.comment_count == 2
        comment, second = result.comments
        assert (second.author, second.text) == ("Charlie", "Second")
        assert (comment.author, comment.text, comment.timestamp) == (
            "Alice",
            "First & best",
            1700000001,
        )
        assert comment.like_count == 2
        assert comment.reply_count == 1
        (reply,) = comment.replies
        assert (reply.author, reply.text) == ("Bob", "Agreed")
        assert comment.avatar is not None and reply.avatar is not None

    asyncio.run(scenario())


@pytest.mark.parametrize("available", [True, False], ids=["reviews", "rate-limited"])
def test_steam_reviews_keep_store_preview(tmp_path, available):
    async def scenario():
        parser = SteamParser(make_engine_config(tmp_path, max_comments=1))
        app_id = "12345"
        app = {
            "steam_appid": int(app_id),
            "name": "Game",
            "short_description": "Store description",
        }
        reviews = {
            "response": {
                "query_summary": {"total_reviews": 42},
                "reviews": [
                    {
                        "review": "Great game",
                        "voted_up": True,
                        "votes_up": 3,
                        "timestamp_created": 1700000000,
                        "developer_response": "Thank you",
                        "timestamp_dev_responded": 1700000001,
                    },
                    {"review": "Second review"},
                ],
            }
        }
        fake = FakeSession(
            [
                FakeResponse(
                    json={app_id: {"success": True, "data": app}},
                ),
                FakeResponse(json=reviews) if available else FakeResponse(status=429),
            ]
        )
        parser._session = fake
        try:
            result = await parser.parse(
                *parser.search_url("https://store.steampowered.com/app/12345/Game/")
            )
        finally:
            await parser.close_session()

        assert result.title == "Game"
        assert [type(item) for item in result.contents] == [TextContent]
        assert result.contents[0].text == "Store description"
        assert len(fake.calls) == 2
        method, url, kwargs = fake.calls[1]
        assert method == "GET"
        assert url == (
            "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/"
        )
        assert kwargs["params"] == {
            "appid": app_id,
            "filter": 1,
            "languages[0]": "schinese",
            "purchase_type": 0,
            "num_per_page": 1,
        }
        if available:
            assert result.comment_count == 42
            review, second = result.comments
            assert second.text == "Second review"
            assert (review.author, review.text) == ("Steam 用户", "推荐\nGreat game")
            assert (review.like_count, review.timestamp) == (3, 1700000000)
            (reply,) = review.replies
            assert (reply.author, reply.text, reply.timestamp) == (
                "开发者",
                "Thank you",
                1700000001,
            )
        else:
            assert result.comments == []
            assert result.comment_count is None

    asyncio.run(scenario())


def test_steam_developer_avatar_loads_lazily_from_profile(tmp_path):
    async def scenario():
        parser = SteamParser(make_engine_config(tmp_path))
        avatar = "https://avatars.akamai.steamstatic.com/studio.jpg"
        icon = (
            "https://shared.akamai.steamstatic.com/community_assets/images/apps/12345/icon.jpg"
        )
        app = {
            "steam_appid": 12345,
            "name": "Game",
            "developers": ["Studio"],
        }
        store_html = f"""
        <div id="developers_list"><a href="/developer/studio">Studio</a></div>
        <div class="apphub_AppIcon"><img src="{icon}"></div>
        """
        profile_html = f'<img class="curator_avatar" src="{avatar}">'
        fake = FakeSession(
            [
                FakeResponse(json={"12345": {"success": True, "data": app}}),
                FakeResponse(text=store_html),
                FakeResponse(text=profile_html),
            ]
        )
        parser._session = fake
        avatar_file = tmp_path / "avatar.jpg"
        avatar_file.write_bytes(b"avatar")
        downloads = []

        def download(url, **kwargs):
            downloads.append((url, kwargs))
            return MediaSource.from_url(url, AsyncMock(return_value=avatar_file))

        parser.downloader.download = download
        try:
            result = await parser.parse(
                *parser.search_url("https://store.steampowered.com/app/12345/Game/")
            )
            assert result.author is not None and result.author.name == "Studio"
            assert result.author.avatar is not None
            assert downloads == []
            assert len(fake.calls) == 1
            path = await result.author.avatar.get_path()
        finally:
            await parser.close_session()

        assert path == avatar_file
        assert downloads == [(avatar, {"default_suffix": ".jpg"})]
        assert len(fake.calls) == 3

    asyncio.run(scenario())


def test_ytdlp_relaxed_video_uses_network_timeout_and_retries(tmp_path, monkeypatch):
    async def scenario():
        config = make_engine_config(tmp_path)
        config.network.download_timeout = 77.0
        config.network.download_retry_times = 4
        downloader = YtDlpDownloader(config)
        captured = {}

        async def fake_write(url, video_path, options):
            captured.update(options)
            video_path.write_bytes(b"video")

        monkeypatch.setattr(downloader, "_write_video", fake_write)
        source = downloader.download_video_relaxed(
            "https://example.invalid/video.m3u8"
        )
        assert captured == {}
        await source.get_path()

        assert captured["socket_timeout"] == 77.0
        assert captured["retries"] == 4
        assert captured["fragment_retries"] == 4

    asyncio.run(scenario())
