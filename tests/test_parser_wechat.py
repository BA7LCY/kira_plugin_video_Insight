"""微信公众号文章内嵌视频与视频号图文动态的离线测试。"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from _parser_support import make_engine_config
from video_insight_plugin.core.parser_engine.exception import (
    ContentUnavailableError,
    DurationLimitException,
    ParseException,
    SizeLimitException,
)
from video_insight_plugin.core.parser_engine.models import (
    GalleryContent,
    ImageContent,
    MarkdownContent,
    TextContent,
    VideoContent,
)
from video_insight_plugin.core.parser_engine.parsers.shipinhao import ShipinhaoParser
from video_insight_plugin.core.parser_engine.parsers.wechat_article import (
    WeChatArticleParser,
)

_MP4_PREFIX = b"\x00\x00\x00\x18ftypmp42"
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
        video_path = tmp_path / "video.mp4"
        video_path.write_bytes(_MP4_PREFIX)
        parser.video_downloader.download = AsyncMock(return_value=video_path)
        try:
            result = await parser.parse(*parser.search_url(WECHAT_ARTICLE_URL))

            assert result.title == "Article"
            assert result.author is not None and result.author.name == "Publisher"
            assert [type(item) for item in result.contents] == [
                MarkdownContent,
                ImageContent,
                VideoContent,
                MarkdownContent,
            ]
            assert [
                item.text
                for item in result.contents
                if isinstance(item, MarkdownContent)
            ] == ["Before", "After"]
            (image,) = [
                item for item in result.contents if isinstance(item, ImageContent)
            ]
            assert image.source.url == "https://mmbiz.qpic.cn/cover"
            (video,) = [
                item for item in result.contents if isinstance(item, VideoContent)
            ]
            assert video.source.url == "https://mpvideo.qpic.cn/606.mp4?a=1&b=2"
            assert video.dimensions == (1080, 606)
            assert video.duration == 10
            assert await video.source.get_path() == video_path
            assert video.source.format == "mp4"
            assert video.source.size_bytes == len(_MP4_PREFIX)
            parser.video_downloader.download.assert_awaited_once()
            assert parser.video_downloader.download.await_args.args == (
                "https://mpvideo.qpic.cn/606.mp4?a=1&b=2",
            )
        finally:
            await parser.close_session()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    (
        "quality",
        "max_size",
        "max_duration",
        "preview_dimensions",
        "download_height",
        "error",
    ),
    [
        ("270", 10_000, 900.0, (1920, 1080), None, ContentUnavailableError),
        ("480", 10_000, 900.0, (854, 480), 480, None),
        ("1080", 10_000, 900.0, (1920, 1080), 1080, None),
        ("1080", 5_000, 900.0, (1920, 1080), 606, None),
        ("1080", 1_000, 900.0, (1920, 1080), None, SizeLimitException),
        ("720", 10_000, 5.0, (1080, 606), None, DurationLimitException),
    ],
)
def test_wechat_article_video_quality_size_and_duration_limits(
    tmp_path,
    quality,
    max_size,
    max_duration,
    preview_dimensions,
    download_height,
    error,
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
        video_path = tmp_path / "video.mp4"
        video_path.write_bytes(_MP4_PREFIX)
        parser.video_downloader.download = AsyncMock(return_value=video_path)
        try:
            result = await parser.parse(*parser.search_url(WECHAT_ARTICLE_URL))

            assert [type(item) for item in result.contents] == [
                MarkdownContent,
                VideoContent,
                MarkdownContent,
            ]
            assert [
                item.text
                for item in result.contents
                if isinstance(item, MarkdownContent)
            ] == ["Before", "After"]
            (video,) = [
                item for item in result.contents if isinstance(item, VideoContent)
            ]
            assert video.dimensions == preview_dimensions
            assert video.source.url == (
                f"https://mpvideo.qpic.cn/{preview_dimensions[1]}.mp4?a=1&b=2"
            )
            assert video.duration == 10
            parser.video_downloader.download.assert_not_awaited()
            if error is not None:
                with pytest.raises(error):
                    await video.source.get_path()
                parser.video_downloader.download.assert_not_awaited()
                return

            assert await video.source.get_path() == video_path
            assert video.source.format == "mp4"
            download = parser.video_downloader.download
            download.assert_awaited_once()
            assert download.await_args.args == (
                f"https://mpvideo.qpic.cn/{download_height}.mp4?a=1&b=2",
            )
            assert download.await_args.kwargs["default_suffix"] == ".mp4"
            assert download.await_args.kwargs["backup_urls"] == tuple(
                f"https://mpvideo.qpic.cn/{height}.mp4?a=1&b=2"
                for height in (606, 480)
                if height < download_height
            )
        finally:
            await parser.close_session()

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
    content_noencode: '\x3ca class=\x22wx_topic_link\x22 data-topic=\x221\x22\x3e#Topic\x3c/a\x3e<br>First line\nIt\'s sunny &amp; warm. };',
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
        assert [
            item.text for item in result.contents if isinstance(item, TextContent)
        ] == ["#Topic\nFirst line\nIt's sunny & warm. };"]
        assert [
            image.source.url
            for image in result.contents
            if isinstance(image, ImageContent)
        ] == []
        assert [type(item) for item in result.contents] == [
            TextContent,
            GalleryContent,
        ]
        gallery = result.contents[1]
        assert [
            image.source.url
            for image in gallery.items
            if isinstance(image, ImageContent)
        ] == [
            "https://mmbiz.qpic.cn/first?x=1&y=2",
            "https://mmbiz.qpic.cn/second",
        ]

    asyncio.run(scenario())


def test_wechat_picture_post_without_caption_returns_gallery_only(tmp_path):
    async def scenario():
        parser = WeChatArticleParser(make_engine_config(tmp_path))
        parser._fetch_article_html = AsyncMock(
            return_value=r"""
<meta property="og:title" content="Gallery">
<body class="page_share_common page_share_img">
<div id="js_content"></div>
<script>
window.cgiDataNew = {
    content_noencode: '<p><br></p>',
    picture_page_info_list: [
        {cdn_url: 'https://mmbiz.qpic.cn/first?x=1&amp;y=2'},
    ],
};
</script>
</body>
"""
        )
        try:
            result = await parser.parse(*parser.search_url(WECHAT_ARTICLE_URL))
        finally:
            await parser.close_session()

        (gallery,) = result.contents
        assert isinstance(gallery, GalleryContent)
        (image,) = gallery.items
        assert isinstance(image, ImageContent)
        assert image.source.url == "https://mmbiz.qpic.cn/first?x=1&y=2"
        assert not any(isinstance(item, TextContent) for item in result.contents)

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
                ContentUnavailableError, match="公众号图片帖没有可访问的图片"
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
        assert [type(item) for item in result.contents] == [
            TextContent,
            GalleryContent,
        ]
        assert result.contents[0].text == "Picture post\nSecond line"
        assert result.author is not None and result.author.name == "Alice"
        (gallery,) = [
            item for item in result.contents if isinstance(item, GalleryContent)
        ]
        assert [image.source.url for image in gallery.items] == pictures
        assert not any(
            isinstance(item, VideoContent) for item in result.contents
        )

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
