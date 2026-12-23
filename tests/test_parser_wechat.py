"""微信公众号文章内嵌视频与视频号图文动态的离线测试。"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from _parser_support import make_engine_config
from video_insight_plugin.core.parser_engine.exception import (
    ContentUnavailableError,
    ParseException,
)
from video_insight_plugin.core.parser_engine.models import (
    ImageContent,
    TextContent,
    VideoContent,
)
from video_insight_plugin.core.parser_engine.parsers.shipinhao import ShipinhaoParser
from video_insight_plugin.core.parser_engine.parsers.wechat_article import (
    WeChatArticleParser,
)

WECHAT_ARTICLE_URL = "https://mp.weixin.qq.com/s/fixture_article"
SHIPINHAO_URL = (
    "https://channels.weixin.qq.com/finder-preview/pages/feed"
    "?token=fixture&eid=123"
)
WECHAT_VIDEO_PAGE_INFOS = r"""
window.cgiDataNew = {
    video_page_infos: [{
        video_id: 'wxv_example',
        mp_video_trans_info: [
            { width: 854, height: 480, filesize: 2300, duration: 10,
              url: 'http://mpvideo.qpic.cn/480.mp4?a=1\x26amp;b=2' },
            { width: 1920, height: 1080, filesize: 7500, duration: 10,
              url: 'http://mpvideo.qpic.cn/1080.mp4?a=1\x26amp;b=2' },
            { width: 1080, height: 606, filesize: 5000, duration: 10,
              url: 'http://mpvideo.qpic.cn/606.mp4?a=1\x26amp;b=2' },
            { width: 480, height: 270, filesize: 800, duration: 10,
              url: 'https://mpvideo.qpic.cn.example.invalid/270.mp4' },
        ],
    }],
};
"""


def _article_html(body: str, script: str = "") -> str:
    """组装带标题、作者和正文容器的公众号文章 HTML。"""

    return f"""
<h1 id="activity-name">Article</h1>
<span id="js_name">Publisher</span>
<div id="js_content">{body}</div>
<script>{script}</script>
"""


def test_wechat_article_keeps_media_order_and_default_video_limit(tmp_path):
    async def scenario():
        parser = WeChatArticleParser(make_engine_config(tmp_path))
        parser._fetch_article_html = AsyncMock(
            return_value=_article_html(
                """
<p>Before</p><img data-src="https://mmbiz.qpic.cn/cover">
<iframe data-mpvid="wxv_example"></iframe><p>After</p>
""",
                WECHAT_VIDEO_PAGE_INFOS,
            )
        )
        try:
            result = await parser.parse(*parser.search_url(WECHAT_ARTICLE_URL))
        finally:
            await parser.close_session()

        assert result.title == "Article"
        assert result.author is not None and result.author.name == "Publisher"
        assert [type(item) for item in result.contents] == [
            TextContent,
            ImageContent,
            VideoContent,
            TextContent,
        ]
        assert "Before" in result.text and "After" in result.text
        (image,) = result.img_contents
        assert image.url == "https://mmbiz.qpic.cn/cover"
        (video,) = result.video_contents
        assert video.url == "https://mpvideo.qpic.cn/606.mp4?a=1&b=2"
        assert video.dimensions == (1080, 606)
        assert video.duration == 10
        assert video.format == "mp4"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("quality", "max_size", "max_duration", "expected_dimensions"),
    [
        ("270", 10_000, 900.0, None),
        ("480", 10_000, 900.0, (854, 480)),
        ("1080", 10_000, 900.0, (1920, 1080)),
        ("1080", 5_000, 900.0, (1080, 606)),
        ("720", 10_000, 5.0, None),
    ],
)
def test_wechat_article_video_quality_size_and_duration_limits(
    tmp_path, quality, max_size, max_duration, expected_dimensions
):
    async def scenario():
        parser = WeChatArticleParser(
            make_engine_config(
                tmp_path,
                {"wechat_article": {"video_quality": quality}},
                max_size=max_size,
                max_duration=max_duration,
            )
        )
        parser._fetch_article_html = AsyncMock(
            return_value=_article_html(
                '<p>Before</p><iframe data-mpvid="wxv_example"></iframe><p>After</p>',
                WECHAT_VIDEO_PAGE_INFOS,
            )
        )
        try:
            result = await parser.parse(*parser.search_url(WECHAT_ARTICLE_URL))
        finally:
            await parser.close_session()

        if expected_dimensions is None:
            assert not result.video_contents
            assert "Before" in result.text and "After" in result.text
            return

        (video,) = result.video_contents
        assert video.dimensions == expected_dimensions
        assert video.url == (
            f"https://mpvideo.qpic.cn/{expected_dimensions[1]}.mp4?a=1&b=2"
        )
        assert [type(item) for item in result.contents] == [
            TextContent,
            VideoContent,
            TextContent,
        ]

    asyncio.run(scenario())


def test_wechat_picture_post_keeps_caption_and_gallery_order(tmp_path):
    async def scenario():
        parser = WeChatArticleParser(make_engine_config(tmp_path))
        parser._fetch_article_html = AsyncMock(
            return_value=r"""
<meta property="og:title" content="Gallery">
<meta property="og:image" content="https://mmbiz.qpic.cn/preview">
<body class="page_share_common page_share_img">
<div id="img_list"></div><div id="js_base_container"></div>
<div id="js_content"></div>
<script>
window.cgiDataNew = {
    nick_name: 'Publisher',
    content_noencode: 'Gallery caption',
    create_timestamp: '1700000000',
    picture_page_info_list: [
        {cdn_url: 'https://mmbiz.qpic.cn/first?x=1&amp;y=2', width: 1320},
        {cdn_url: 'https://example.invalid/external'},
        {cdn_url: '//mmbiz.qpic.cn/second'},
    ],
};
window.picture_page_info_list = window.cgiDataNew.picture_page_info_list;
</script>
</body>
"""
        )
        try:
            result = await parser.parse(*parser.search_url(WECHAT_ARTICLE_URL))
        finally:
            await parser.close_session()

        assert result.title == "Gallery"
        assert result.author is not None and result.author.name == "Publisher"
        assert result.timestamp == 1700000000
        assert result.text == "Gallery caption"
        assert [image.url for image in result.img_contents] == [
            "https://mmbiz.qpic.cn/first?x=1&y=2",
            "https://mmbiz.qpic.cn/second",
        ]
        assert [type(item) for item in result.contents] == [
            ImageContent,
            ImageContent,
            TextContent,
        ]

    asyncio.run(scenario())


def test_wechat_picture_post_without_accessible_images_reports_reason(tmp_path):
    async def scenario():
        parser = WeChatArticleParser(make_engine_config(tmp_path))
        parser._fetch_article_html = AsyncMock(
            return_value=r"""
<meta property="og:title" content="Gallery">
<body class="page_share_common page_share_img">
<div id="js_content"></div>
<script>
window.cgiDataNew = {
    picture_page_info_list: [
        {cdn_url: 'https://example.invalid/external'},
        {cdn_url: 'ftp://mmbiz.qpic.cn/not-http'},
    ],
};
</script>
</body>
"""
        )
        try:
            with pytest.raises(
                ContentUnavailableError, match="微信公众号图片帖没有可访问的图片"
            ):
                await parser.parse(*parser.search_url(WECHAT_ARTICLE_URL))
        finally:
            await parser.close_session()

    asyncio.run(scenario())


def test_shipinhao_picture_post_returns_description_and_images(tmp_path):
    async def scenario():
        parser = ShipinhaoParser(make_engine_config(tmp_path))
        pictures = [
            "https://cdn.example/first.jpg?a=1",
            "https://cdn.example/second.jpg",
        ]
        parser._get_feed_info = AsyncMock(
            return_value={
                "data": {
                    "feedInfo": {
                        "mediaType": 2,
                        "description": "Picture post\nSecond line",
                        "picInfo": [{"url": picture} for picture in pictures],
                    },
                    "authorInfo": {"nickname": "Alice"},
                }
            }
        )
        try:
            result = await parser.parse(*parser.search_url(SHIPINHAO_URL))
        finally:
            await parser.close_session()

        assert result.url == SHIPINHAO_URL
        assert result.title == ""
        assert result.text == "Picture post\nSecond line"
        assert result.author is not None and result.author.name == "Alice"
        assert [image.url for image in result.img_contents] == pictures
        assert not result.video_contents

    asyncio.run(scenario())


def test_shipinhao_picture_post_without_usable_media_reports_reason(tmp_path):
    async def scenario():
        parser = ShipinhaoParser(make_engine_config(tmp_path))
        parser._get_feed_info = AsyncMock(
            return_value={
                "data": {
                    "feedInfo": {
                        "mediaType": 2,
                        "description": "Buggy picture post",
                        "picInfo": [{"url": "ftp://cdn.example/not-http.jpg"}],
                    },
                    "authorInfo": {"nickname": "Alice"},
                }
            }
        )
        try:
            with pytest.raises(ParseException, match="未获取到视频号媒体"):
                await parser.parse(*parser.search_url(SHIPINHAO_URL))
        finally:
            await parser.close_session()

    asyncio.run(scenario())
