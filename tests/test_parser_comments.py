"""上游 1.2.0 评论分页接口的离线测试。"""

from __future__ import annotations

import asyncio
import importlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

from _parser_support import FakeResponse, FakeSession, make_engine_config
from video_insight_plugin.core.parser_engine.models import CommentThread, MediaSource
from video_insight_plugin.core.parser_engine.parsers.acfun import AcfunParser
from video_insight_plugin.core.parser_engine.parsers.bilibili.parser import BilibiliParser
from video_insight_plugin.core.parser_engine.parsers.csdn import CSDNParser
from video_insight_plugin.core.parser_engine.parsers.douban import DoubanParser
from video_insight_plugin.core.parser_engine.parsers.douyin.parser import DouyinParser
from video_insight_plugin.core.parser_engine.parsers.hupu import HupuParser
from video_insight_plugin.core.parser_engine.parsers.miyoushe import MiyousheParser
from video_insight_plugin.core.parser_engine.parsers.nga import NGAParser
from video_insight_plugin.core.parser_engine.parsers.pixiv import PixivParser
from video_insight_plugin.core.parser_engine.parsers.toutiao import ToutiaoParser
from video_insight_plugin.core.parser_engine.parsers.xiaoheihe.parser import XiaoheiheParser
from video_insight_plugin.core.parser_engine.parsers.zhihu import request as zhihu_request
from video_insight_plugin.core.parser_engine.parsers.zhihu.parser import ZhihuParser

DOWNLOADER_NAMES = (
    "AiohttpDownloader",
    "CurlCffiDownloader",
    "HttpxDownloader",
    "YtDlpDownloader",
)


def _make_parser(parser_type, tmp_path, monkeypatch):
    config = make_engine_config(tmp_path, max_comments=1)
    module = importlib.import_module(parser_type.__module__)
    downloader = Mock()
    downloader.download.return_value = MediaSource.from_path(tmp_path / "media.bin")
    for name in DOWNLOADER_NAMES:
        if hasattr(module, name):
            monkeypatch.setattr(module, name, Mock(return_value=downloader))
    return parser_type(config)


def test_acfun_comment_page_by_number(tmp_path, monkeypatch):
    async def scenario():
        parser = _make_parser(AcfunParser, tmp_path, monkeypatch)
        http = FakeSession(
            [
                FakeResponse(
                    json={
                        "result": 0,
                        "rootComments": [
                            {
                                "commentId": 1,
                                "content": "First",
                                "userName": "Alice",
                            }
                        ],
                        "totalPage": 2,
                        "commentCount": 5,
                    }
                )
            ]
        )
        parser._session = http
        thread = CommentThread("17", "42", state="more", next_position=1)

        page = await parser.get_comment_page(thread, 1)

        assert [item.contents[0].text for item in page.items] == ["First"]
        assert page.items[0].author == "Alice"
        assert page.next_position == 2
        assert page.total == 5
        assert http.calls[0][2]["params"]["sourceType"] == 17
        assert http.calls[0][2]["params"]["page"] == 1

    asyncio.run(scenario())


def test_csdn_comment_page_keeps_the_returned_batch(tmp_path, monkeypatch):
    async def scenario():
        parser = _make_parser(CSDNParser, tmp_path, monkeypatch)
        http = FakeSession(
            [
                FakeResponse(
                    json={
                        "code": 200,
                        "data": {
                            "list": [
                                {
                                    "info": {
                                        "content": "First",
                                        "nickName": "Alice",
                                        "digg": 2,
                                    }
                                }
                            ],
                            "count": 1,
                        },
                    }
                )
            ]
        )
        parser._session = http
        thread = CommentThread(
            "article",
            "https://blog.csdn.net/alice/article/details/123",
            state="preview_only",
        )

        page = await parser.get_comment_page(thread, None)

        assert [item.contents[0].text for item in page.items] == ["First"]
        assert page.items[0].author == "Alice"
        assert page.next_position == 2
        assert page.total == 1
        assert http.calls[0][0] == "POST"
        assert http.calls[0][2]["params"]["size"] == 1

    asyncio.run(scenario())


def test_douban_comment_page_counts_only_the_requested_offset(
    tmp_path, monkeypatch
):
    async def scenario():
        parser = _make_parser(DoubanParser, tmp_path, monkeypatch)
        http = FakeSession(
            [
                FakeResponse(
                    json={
                        "comments": [
                            {
                                "id": "2",
                                "text": "Ordinary",
                                "author": {"name": "Bob"},
                            }
                        ],
                        "total": 3,
                    }
                )
            ]
        )
        parser._session = http
        thread = CommentThread(
            "topic",
            "https://www.douban.com/group/topic/123/",
            state="more",
            next_position=1,
        )

        page = await parser.get_comment_page(thread, 1)

        assert [item.contents[0].text for item in page.items] == ["Ordinary"]
        assert page.items[0].author == "Bob"
        assert page.next_position == 2
        assert page.total == 3
        assert http.calls[0][2]["params"]["start"] == "1"
        assert http.calls[0][2]["params"]["count"] == "1"

    asyncio.run(scenario())


def test_hupu_comment_page_uses_score_order_and_signed_params(tmp_path, monkeypatch):
    async def scenario():
        parser = _make_parser(HupuParser, tmp_path, monkeypatch)
        http = FakeSession(
            [
                FakeResponse(
                    json={
                        "data": {
                            "result": {
                                "list": [
                                    {
                                        "content": "<p>First</p>",
                                        "userName": "Alice",
                                        "pid": "1",
                                    }
                                ]
                            }
                        }
                    }
                )
            ]
        )
        parser._session = http
        thread = CommentThread("thread", "12345", state="more", next_position=1)

        page = await parser.get_comment_page(thread, None)

        assert [item.contents[0].text for item in page.items] == ["First"]
        assert page.items[0].author == "Alice"
        assert page.next_position == 2
        params = http.calls[0][2]["params"]
        assert params["order"] == "score"
        assert params["page"] == "1"
        assert params["sign"]

    asyncio.run(scenario())


def test_miyoushe_comment_page_passes_the_continuation(tmp_path, monkeypatch):
    async def scenario():
        parser = _make_parser(MiyousheParser, tmp_path, monkeypatch)
        http = FakeSession(
            [
                FakeResponse(
                    json={
                        "retcode": 0,
                        "data": {
                            "list": [],
                            "is_last": 1,
                            "total_reply_num": 0,
                        },
                    }
                )
            ]
        )
        parser._session = http
        thread = CommentThread("bh3", "123", state="more", next_position=1)

        page = await parser.get_comment_page(thread, 1)

        assert page.items == ()
        assert page.next_position is None
        assert http.calls[0][2]["params"]["last_id"] == "1"

    asyncio.run(scenario())


def test_nga_comment_page_requests_the_linked_page(tmp_path, monkeypatch):
    async def scenario():
        parser = _make_parser(NGAParser, tmp_path, monkeypatch)
        http = FakeSession(
            [
                FakeResponse(
                    text=json.dumps(
                        {"data": {"__R": [], "__T": {"replies": 7}}},
                        ensure_ascii=False,
                    )
                )
            ]
        )
        parser._session = http
        thread = CommentThread(
            "thread",
            "https://bbs.nga.cn/read.php?tid=12345&page=2",
            state="more",
            next_position=3,
        )

        page = await parser.get_comment_page(thread, 3)

        assert page.items == ()
        assert page.next_position is None
        assert page.total == 7
        assert parse_qs(urlsplit(http.calls[0][1]).query)["page"] == ["3"]

    asyncio.run(scenario())


def test_toutiao_comment_page_uses_the_requested_offset(tmp_path, monkeypatch):
    async def scenario():
        parser = _make_parser(ToutiaoParser, tmp_path, monkeypatch)
        http = FakeSession(
            [
                FakeResponse(
                    json={
                        "err_no": 0,
                        "data": [
                            {
                                "comment": {
                                    "id": "1",
                                    "text": "First",
                                    "user_name": "Alice",
                                }
                            }
                        ],
                        "has_more": 1,
                        "total_number": 3,
                    }
                )
            ]
        )
        parser._session = http
        thread = CommentThread("article", "123", state="more", next_position=1)

        page = await parser.get_comment_page(thread, None)

        assert [item.contents[0].text for item in page.items] == ["First"]
        assert page.items[0].author == "Alice"
        assert page.next_position == 1
        assert page.total == 3
        params = http.calls[0][2]["params"]
        assert params["offset"] == 0
        assert params["count"] == 1

    asyncio.run(scenario())


def test_pixiv_comment_page_reads_roots_and_reports_next_offset(
    tmp_path, monkeypatch
):
    async def scenario():
        parser = _make_parser(PixivParser, tmp_path, monkeypatch)
        row = {"id": "1", "userName": "Alice", "comment": "First"}
        get_comments = AsyncMock(side_effect=[([row], True), ([row], False)])
        parser.api.get_comments = get_comments
        thread = CommentThread("illusts", "123", state="retry_first")

        page = await parser.get_comment_page(thread, None)
        last = await parser.get_comment_page(thread, page.next_position)

        assert [item.contents[0].text for item in page.items] == ["First"]
        assert page.items[0].author == "Alice"
        assert page.next_position == 1
        assert last.next_position is None
        assert get_comments.await_args_list[0].args == (
            "illusts",
            "roots",
            {"illust_id": "123", "offset": 0, "limit": 1},
        )
        assert get_comments.await_args_list[1].args[2]["offset"] == 1

    asyncio.run(scenario())


def test_zhihu_comment_page_follows_same_resource_paging(tmp_path, monkeypatch):
    async def scenario():
        parser = _make_parser(ZhihuParser, tmp_path, monkeypatch)
        endpoint = (
            "https://www.zhihu.com/api/v4/comment_v5/answers/42/root_comment"
        )
        next_url = f"{endpoint}?limit=1&offset=1&order_by=score"
        payloads = [
            {
                "data": [
                    {
                        "id": "1",
                        "content": "First",
                        "author": {"name": "Alice"},
                    }
                ],
                "paging": {"is_end": False, "next": next_url},
                "counts": {"total_counts": 2},
            },
            {"data": [], "paging": {"is_end": True}},
        ]
        urls = []

        class FakeAsyncSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, **kwargs):
                urls.append((url, kwargs))
                return SimpleNamespace(
                    status_code=200,
                    url=url,
                    text=json.dumps(payloads.pop(0)),
                )

        monkeypatch.setattr(zhihu_request, "AsyncSession", FakeAsyncSession)
        thread = CommentThread("answers", "42", state="retry_first")

        page = await parser.get_comment_page(thread, None)
        last = await parser.get_comment_page(thread, page.next_position)

        assert [item.contents[0].text for item in page.items] == ["First"]
        assert page.items[0].author == "Alice"
        assert page.next_position == "limit=1&offset=1&order_by=score"
        assert page.total == 2
        assert last.next_position is None
        assert urls[0][0] == f"{endpoint}?order_by=score&limit=1"
        assert urls[1][0] == next_url

    asyncio.run(scenario())


def test_xiaoheihe_comment_page_keeps_inline_replies(tmp_path, monkeypatch):
    async def scenario():
        parser = _make_parser(XiaoheiheParser, tmp_path, monkeypatch)
        http = FakeSession(
            [
                FakeResponse(
                    json={
                        "status": "ok",
                        "result": {
                            "comment": {
                                "comments": [
                                    {
                                        "comment": [
                                            {
                                                "text": "First",
                                                "user": {"username": "Alice"},
                                                "commentid": "1",
                                            },
                                            {
                                                "text": "Reply",
                                                "user": {"username": "Bob"},
                                                "commentid": "2",
                                            },
                                        ]
                                    }
                                ]
                            },
                            "link": {"stats": {"comment_num": 3}},
                        },
                    }
                )
            ]
        )
        parser._session = http
        thread = CommentThread("link", "abc123", state="retry_first")

        page = await parser.get_comment_page(thread, None)

        assert [item.contents[0].text for item in page.items] == ["First"]
        assert page.items[0].author == "Alice"
        assert page.items[0].replies[0].author == "Bob"
        assert page.next_position == 2
        assert page.total == 3
        params = http.calls[0][2]["params"]
        assert params["page"] == 1
        assert params["limit"] == 1

    asyncio.run(scenario())


def test_bilibili_comment_page_continues_by_page_number(tmp_path, monkeypatch):
    async def scenario():
        parser = _make_parser(BilibiliParser, tmp_path, monkeypatch)
        module = importlib.import_module(BilibiliParser.__module__)
        get_comments = AsyncMock(
            side_effect=[
                {
                    "page": {"num": 1},
                    "replies": [
                        {
                            "rpid": 1,
                            "member": {"uname": "Alice"},
                            "content": {"message": "Pinned"},
                        },
                        {
                            "rpid": 2,
                            "member": {"uname": "Bob"},
                            "content": {"message": "Newer"},
                        },
                    ],
                },
                {"page": {"num": 2}, "replies": []},
            ]
        )
        monkeypatch.setattr(module, "get_comments", get_comments)
        thread = CommentThread("1", "42", state="more", next_position=1)

        page = await parser.get_comment_page(thread, 1)
        last = await parser.get_comment_page(thread, page.next_position)

        assert [item.contents[0].text for item in page.items] == ["Pinned", "Newer"]
        assert [item.author for item in page.items] == ["Alice", "Bob"]
        assert page.next_position == 2
        assert last.items == ()
        assert last.next_position is None
        assert get_comments.await_args_list[0].kwargs["page_index"] == 1
        assert get_comments.await_args_list[1].kwargs["page_index"] == 2

    asyncio.run(scenario())


def test_douyin_comment_page_uses_cursor_and_empty_end(tmp_path, monkeypatch):
    async def scenario():
        parser = _make_parser(DouyinParser, tmp_path, monkeypatch)
        fetch_comments = AsyncMock(
            side_effect=[
                {
                    "status_code": 0,
                    "comments": [
                        {
                            "cid": "7",
                            "text": "Hello",
                            "user": {"nickname": "Reader"},
                        }
                    ],
                    "cursor": 20,
                    "has_more": 1,
                    "total": 2,
                },
                {
                    "status_code": 0,
                    "comments": None,
                    "total": 0,
                    "has_more": 0,
                },
            ]
        )
        parser.search_client.fetch_comments = fetch_comments
        thread = CommentThread("note", "123", state="retry_first")

        page = await parser.get_comment_page(thread, None)
        last = await parser.get_comment_page(thread, 20)

        assert [item.contents[0].text for item in page.items] == ["Hello"]
        assert page.items[0].author == "Reader"
        assert page.items[0].source_id == "7"
        assert page.next_position == 20
        assert page.total == 2
        assert last.items == ()
        assert last.next_position is None
        assert [call.kwargs["cursor"] for call in fetch_comments.await_args_list] == [
            0,
            20,
        ]
        assert [call.kwargs["count"] for call in fetch_comments.await_args_list] == [1, 20]

    asyncio.run(scenario())
