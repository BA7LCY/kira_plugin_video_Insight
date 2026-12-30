"""X 帖子正文 Markdown 行内链接与引用帖的离线测试。"""

from __future__ import annotations

import asyncio

import pytest

from _parser_support import FakeResponse, FakeSession, make_engine_config
from video_insight_plugin.core.parser_engine.exception import ParseException
from video_insight_plugin.core.parser_engine.models import (
    GalleryContent,
    ImageContent,
    MarkdownContent,
    PollContent,
    PollOption,
    PostReferenceContent,
)
from video_insight_plugin.core.parser_engine.parsers.x import XParser
from video_insight_plugin.core.parser_engine.utils.markdown import render_markdown

X_URL = "https://x.com/example/status/1234567890"
POST_ID = "1234567890"


def test_x_status_body_formats_facets_as_inline_markdown_links(tmp_path):
    async def scenario():
        parser = XParser(make_engine_config(tmp_path))
        link = "https://example.com/details(latest)?a=1&b=2"
        text = (
            f"📅 **Choose a date**  \n({link}), then vote.\n\n"
            f"- [Read the details]({link})\n- Run `open {link} now`.\n\n"
            f"~~~text\n{link}\n~~~"
        )
        status = {
            "type": "status",
            "id": POST_ID,
            "text": text,
            "raw_text": {
                "text": "📅 Choose a date\n(https://t.co/1234567890), then vote.",
                "facets": [
                    {
                        "type": "url",
                        "original": "https://t.co/1234567890",
                        "replacement": link,
                        "display": "Details [latest]",
                    },
                    {"type": "url", "replacement": link},
                ],
            },
            "poll": {
                "choices": [
                    {"label": "Friday", "count": 9},
                    {"label": "Saturday", "count": 3},
                ],
                "total_votes": 12,
                "ends_at": "2025-10-01T10:30:00Z",
            },
        }
        http = FakeSession(
            [FakeResponse(json={"code": 200, "status": status, "thread": []})]
        )
        parser._session = http
        try:
            result = await parser.parse(*parser.search_url(X_URL))
        finally:
            await parser.close_session()

        assert len(http.calls) == 1
        assert http.calls[0][1] == f"https://api.fxtwitter.com/2/thread/{POST_ID}"
        post_body, poll = result.contents
        assert isinstance(post_body, MarkdownContent)
        target = "https://example.com/details(latest)?a=1&amp;b=2"
        label = r"Details \[latest\]"
        assert post_body.text == (
            f"📅 **Choose a date**  \n([{label}](<{target}>)), then vote.\n\n"
            f"- [Read the details]({link})\n- Run `open {link} now`.\n\n"
            f"~~~text\n{link}\n~~~"
        )
        assert render_markdown(post_body.text) == [
            f'<p>📅 <strong>Choose a date</strong><br />\n'
            f'(<a href="{target}">Details [latest]</a>), then vote.</p>\n',
            f'<ul>\n<li><a href="{target}">Read the details</a></li>\n'
            f"<li>Run <code>open {target} now</code>.</li>\n</ul>\n",
            f'<pre><code class="language-text">{target}\n</code></pre>\n',
        ]
        assert isinstance(poll, PollContent) and poll.closed
        assert poll.options == (
            PollOption("Friday", votes=9),
            PollOption("Saturday", votes=3),
        )
        assert poll.total_votes == 12 and poll.total_voters is None

    asyncio.run(scenario())


def test_x_parse_body_facets_boundaries():
    parse_body = XParser._parse_body
    assert parse_body("plain", None).text == "plain"
    assert parse_body("plain", {"text": "plain"}).text == "plain"
    assert parse_body("plain", {"facets": []}).text == "plain"
    assert parse_body(
        "", {"facets": [{"type": "url", "replacement": "https://example.com/x"}]}
    ).text == ""

    text = (
        "ftp://example.com/bad https://example.com/ok https://example.com/tag "
        "https://example.com/z"
    )
    facets = [
        {
            "type": "url",
            "replacement": "https://example.com/ok",
            "display": " First  label ",
        },
        {
            "type": "url",
            "replacement": "https://example.com/ok",
            "display": "Second",
        },
        {"type": "url", "replacement": "ftp://example.com/bad"},
        {"type": "url", "replacement": "https://user:pass@example.com/z"},
        {"type": "url", "replacement": "https://example.com/has space"},
        {"type": "hashtag", "replacement": "https://example.com/tag"},
        {"type": "url", "replacement": "https://example.com/z"},
    ]
    body = parse_body(text, {"facets": facets})
    assert body.text == (
        "ftp://example.com/bad [First label](<https://example.com/ok>) "
        "https://example.com/tag [https://example.com/z](<https://example.com/z>)"
    )

    text = (
        "See [details](https://example.com/z) and `https://example.com/z` "
        "or https://example.com/z"
    )
    body = parse_body(text, {"facets": [{"type": "url", "replacement": "https://example.com/z"}]})
    assert body.text == (
        "See [details](https://example.com/z) and `https://example.com/z` "
        "or [https://example.com/z](<https://example.com/z>)"
    )

    fenced = "~~~\nhttps://example.com/z\n~~~"
    assert parse_body(
        fenced, {"facets": [{"type": "url", "replacement": "https://example.com/z"}]}
    ).text == fenced


def test_x_status_with_photo_omits_urls_absent_from_visible_text(tmp_path):
    async def scenario():
        parser = XParser(make_engine_config(tmp_path))
        http = FakeSession(
            [
                FakeResponse(
                    json={
                        "code": 200,
                        "status": {
                            "type": "status",
                            "id": POST_ID,
                            "text": "Original photo",
                            "raw_text": {
                                "text": "Original photo https://t.co/1234567890",
                                "facets": [
                                    {
                                        "type": "url",
                                        "original": "https://t.co/1234567890",
                                        "replacement": "http://DONALDJTRUMP.COM",
                                    },
                                ],
                            },
                            "media": {
                                "all": [
                                    {
                                        "type": "photo",
                                        "url": "https://pbs.twimg.com/media/photo.jpg",
                                    }
                                ],
                            },
                        },
                    }
                )
            ]
        )
        parser._session = http
        try:
            result = await parser.parse(*parser.search_url(X_URL))
        finally:
            await parser.close_session()

        text, photo = result.contents
        assert isinstance(text, MarkdownContent) and text.text == "Original photo"
        assert isinstance(photo, ImageContent)
        assert photo.source.url == "https://pbs.twimg.com/media/photo.jpg"

    asyncio.run(scenario())


def test_x_status_quote_uses_markdown_body_and_gallery(tmp_path):
    async def scenario():
        parser = XParser(make_engine_config(tmp_path))
        url = "https://x.com/example/status/42"
        post = {
            "type": "status",
            "id": "42",
            "text": "Main & text",
            "likes": 0,
            "bookmarks": 3,
            "retweets": 21,
            "created_timestamp": 1142974214,
            "author": {
                "name": "Author",
                "screen_name": "author",
                "avatar_url": "https://pbs.twimg.com/profile_images/author.jpg",
            },
            "media": {},
            "quote": {
                "type": "status",
                "id": "43",
                "url": "https://x.com/original/status/43",
                "text": "Original text",
                "likes": 32,
                "author": {"screen_name": "original"},
                "created_at": "Thu Dec 07 18:09:33 +0000 2023",
                "media": {
                    "all": [
                        {
                            "type": "photo",
                            "url": "https://pbs.twimg.com/media/quoted.jpg",
                            "altText": "Quoted image",
                        },
                        {
                            "type": "photo",
                            "url": "https://pbs.twimg.com/media/second.jpg",
                            "altText": "Second image",
                        },
                    ]
                },
            },
        }
        http = FakeSession([FakeResponse(json={"code": 200, "status": post})])
        parser._session = http
        try:
            result = await parser.parse(*parser.search_url(url))
        finally:
            await parser.close_session()

        assert len(http.calls) == 1
        body = result.contents[0]
        assert isinstance(body, MarkdownContent) and body.text == "Main & text"
        reference = result.contents[-1]
        assert isinstance(reference, PostReferenceContent)
        original = reference.post
        assert original.url == "https://x.com/original/status/43"
        assert original.like_count == 32
        assert original.share_count is None
        assert original.timestamp == 1701972573
        assert original.author is not None and original.author.name == "original"
        quote_body, album = original.contents
        assert isinstance(quote_body, MarkdownContent)
        assert quote_body.text == "Original text"
        assert isinstance(album, GalleryContent)
        assert [
            image.alt for image in album.items if isinstance(image, ImageContent)
        ] == ["Quoted image", "Second image"]

    asyncio.run(scenario())


def test_x_status_without_visible_text_or_media_reports_empty_post(tmp_path):
    async def scenario():
        parser = XParser(make_engine_config(tmp_path))
        http = FakeSession(
            [
                FakeResponse(
                    json={
                        "code": 200,
                        "status": {
                            "type": "status",
                            "id": POST_ID,
                            "text": "   ",
                            "media": {},
                        },
                    }
                )
            ]
        )
        parser._session = http
        try:
            with pytest.raises(ParseException, match="帖子没有可解析的内容"):
                await parser.parse(*parser.search_url(X_URL))
        finally:
            await parser.close_session()

    asyncio.run(scenario())
