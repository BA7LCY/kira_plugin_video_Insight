"""CNB 公开内容解析、评论翻页、搜索与扫码登录离线回归。"""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from _parser_support import FakeResponse, FakeSession, make_engine_config
from video_insight_plugin.core.parser_engine.exception import (
    ContentUnavailableError,
    ParseException,
)
from video_insight_plugin.core.parser_engine.login.base import (
    LoginPollState,
    PlatformLoginError,
)
from video_insight_plugin.core.parser_engine.models import LoginStatus
from video_insight_plugin.core.parser_engine.models.login import LoginCredential
from video_insight_plugin.core.parser_engine.parsers import CNBParser
from video_insight_plugin.core.parser_engine.parsers.cnb.login import (
    CNBLogin,
    CNBLoginProvider,
)

REPO = "https://cnb.cool/demo/team/project"
ISSUE = REPO + "/-/issues/1"
PULL = REPO + "/-/pulls/2"


def _parser(tmp_path, *responses, cookies="", comments=0):
    config = make_engine_config(
        tmp_path, {"cnb": {"cookies": cookies}}, max_comments=comments
    )
    parser = CNBParser(config)
    parser._session = FakeSession(responses)
    return parser


def _page(visibility):
    return FakeResponse(
        text=(
            '<script id="__NEXT_DATA__">{"props":{"slugVisibility":"'
            + visibility
            + '"}}</script>'
        )
    )


def test_cnb_public_repository_and_issue(tmp_path):
    async def scenario():
        parser = _parser(
            tmp_path,
            FakeResponse(
                json={
                    "path": "demo/team/project",
                    "description": "介绍",
                    "visibility_level": "Public",
                    "languages": {"language": "Python"},
                    "license": "MIT",
                    "star_count": 3,
                    "fork_count": 1,
                }
            ),
            FakeResponse(
                json={
                    "number": 1,
                    "title": "问题",
                    "body": "**说明**",
                    "state": "open",
                    "comment_count": 2,
                }
            ),
        )
        try:
            repo = await parser.parse(*parser.search_url(REPO + "/?ref=demo#top"))
            assert (
                repo.url == REPO
                and repo.title == "demo/team/project"
                and repo.favorite_count == 3
            )
            assert repo.contents[0].text == "介绍" and repo.author.name == "demo"
            assert repo.extra["info"] == "Python · MIT · Fork 1"
            issue = await parser.parse(*parser.search_url(ISSUE))
            assert (
                issue.url == ISSUE
                and issue.title == "问题"
                and issue.extra["info"] == "open"
            )
            assert "说明" in issue.contents[0].text and issue.comment_count == 2
            assert issue.comment_thread is None and len(parser.session.calls) == 2
            assert all(
                "Cookie" not in call[2]["headers"] for call in parser.session.calls
            )
            for url in (
                REPO + "/-/issues/0",
                "文本 " + ISSUE,
                "https://cnb.cool.example.org/demo/repo",
            ):
                with pytest.raises(ParseException):
                    parser.search_url(url)
        finally:
            await parser.close_session()

    asyncio.run(scenario())


@pytest.mark.parametrize("visibility", ["Private", "Internal", "Secret", "Unknown", ""])
@pytest.mark.parametrize("url", [REPO, ISSUE, PULL])
def test_cnb_signed_in_rejects_nonpublic_before_detail(tmp_path, url, visibility):
    async def scenario():
        parser = _parser(tmp_path, _page(visibility), cookies="session=fixture")
        try:
            with pytest.raises(ContentUnavailableError, match="不允许解析|拒绝解析"):
                await parser.parse(*parser.search_url(url))
            (call,) = parser.session.calls
            assert call[2]["headers"]["Accept"].startswith("text/html")
        finally:
            await parser.close_session()

    asyncio.run(scenario())


def test_cnb_rejects_nonpublic_details_and_external_redirect(tmp_path):
    async def scenario():
        parser = _parser(
            tmp_path,
            FakeResponse(json={"path": "team/repo", "visibility_level": "Private"}),
            FakeResponse(json={"path": "team/repo"}),
            FakeResponse(json={"number": 1, "title": "隐藏", "invisible": True}),
            FakeResponse(status=302, headers={"Location": "https://example.org/other"}),
        )
        try:
            for url in (REPO, REPO, ISSUE, PULL):
                with pytest.raises(ContentUnavailableError):
                    await parser.parse(*parser.search_url(url))
            assert len(parser.session.calls) == 4
        finally:
            await parser.close_session()

    asyncio.run(scenario())


def test_cnb_review_and_inline_comments_cursor(tmp_path):
    async def scenario():
        rows = [
            {"type": "commented", "payload": {"body": "意见", "comment_id": 10}},
            {
                "type": "reviewed",
                "payload": {
                    "review_id": 11,
                    "state": "approved",
                    "comments": [
                        {"path": "demo.py", "start_line": 8, "body": "行内意见"},
                        {"deleted": True, "body": "已删"},
                    ],
                },
            },
        ] + [{"type": "renamed"}] * 98
        parser = _parser(
            tmp_path,
            _page("Public"),
            FakeResponse(
                json={
                    "number": 2,
                    "title": "变更",
                    "is_merged": True,
                    "comment_count": 1,
                    "review_count": 1,
                    "review_comment_count": 1,
                }
            ),
            FakeResponse(json=rows),
            FakeResponse(json=rows),
            FakeResponse(json=[]),
            cookies="session=fixture",
            comments=2,
        )
        try:
            post = await parser.parse(*parser.search_url(PULL + "/files?x=1"))
            assert (
                post.url == PULL
                and post.extra["info"] == "merged"
                and post.comment_count == 3
            )
            assert [item.source_id for item in post.comments] == ["10", "review-11"]
            thread = post.comment_thread
            assert thread.next_position == "1:2"
            page = await parser.get_comment_page(thread, thread.next_position)
            assert page.next_position == "2:0" and len(page.items) == 1
            assert page.items[0].source_id == "review-11-inline-0"
            assert "demo.py:8" in page.items[0].contents[0].text
            end = await parser.get_comment_page(thread, page.next_position)
            assert not end.items and end.next_position is None
            assert parser.session.calls[-1][2]["params"] == {
                "page": 2,
                "page_size": 100,
            }
            with pytest.raises(ParseException, match="评论位置无效"):
                await parser.get_comment_page(thread, "-1:2")
        finally:
            await parser.close_session()

    asyncio.run(scenario())


def test_cnb_search_page_filters_and_alternates_public_results(tmp_path):
    async def scenario():
        item = {
            "repo_slug": "demo/team/project",
            "repo_visibility_level": "Public",
            "number": 1,
            "title": "<em>标题</em>",
        }
        repo = {"visibility_level": "Public", "path": "demo/team/project"}
        parser = _parser(
            tmp_path,
            FakeResponse(
                json={
                    "results": [
                        repo,
                        repo,
                        {**repo, "path": "x/y", "visibility_level": "Private"},
                    ]
                }
            ),
            FakeResponse(
                json={
                    "results": [
                        item,
                        {**item, "number": 2, "repo_visibility_level": "Secret"},
                    ]
                }
            ),
            FakeResponse(
                json={
                    "results": [
                        {**item, "number": 2},
                        {**item, "repo_visibility_level": ""},
                    ]
                }
            ),
            cookies="session=fixture",
        )
        try:
            assert parser.supports_search
            posts = await parser.search(" 搜索 ", page=2, count=5)
            assert [post.url for post in posts] == [REPO, ISSUE, PULL]
            assert posts[1].title == "标题" and all(
                post.contents is None for post in posts
            )
            for (_, url, kwargs), kind in zip(
                parser.session.calls, ("repo", "issue", "pull_request"), strict=True
            ):
                assert (
                    url == "https://cnb.cool/search"
                    and "Cookie" not in kwargs["headers"]
                )
                assert (
                    kwargs["params"]["type"] == kind
                    and kwargs["params"]["scope"] == "public"
                )
                assert (
                    kwargs["params"]["page_size"] == 2 and kwargs["params"]["page"] == 2
                )
        finally:
            await parser.close_session()

    asyncio.run(scenario())


def test_cnb_wechat_scan_to_credential(tmp_path, monkeypatch):
    polls = iter([{"nickName": "用户"}, {"confirmed": True}])

    def handler(request):
        assert request.headers["Accept"] == "application/json"
        if request.url.path == "/login/state":
            return httpx.Response(
                200,
                json={"state": "fixture", "uuid": "demo-1"},
                headers={
                    "Set-Cookie": "__Host-cnb_login_bind=bound; Path=/; Secure",
                },
            )
        assert (
            request.url.path == "/login/state/fixture"
            and request.url.params["uuid"] == "demo-1"
        )
        assert "__Host-cnb_login_bind=bound" in request.headers["Cookie"]
        body = next(polls)
        headers = (
            {"Set-Cookie": "session=fixture; Path=/; Secure"}
            if body.get("confirmed")
            else {}
        )
        return httpx.Response(200, json=body, headers=headers)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(asyncio, "sleep", AsyncMock())
            flow = CNBLogin(
                make_engine_config(tmp_path),
                lambda cfg: CNBLoginProvider(cfg, client=client),
            )
            ready, scanned, credential = [item async for item in flow.run()]
            assert ready.status is LoginStatus.QR_READY and ready.qr_code.startswith(
                b"\x89PNG"
            )
            assert (
                scanned.status is LoginStatus.SCANNED
                and "微信" in ready.message
                and "微信" in scanned.message
            )
            assert (
                isinstance(credential, LoginCredential)
                and "session=fixture" in credential.cookies
            )

    asyncio.run(scenario())


def test_cnb_qr_requires_binding_and_session(tmp_path):
    def handler(request):
        if request.url.path == "/login/state":
            return httpx.Response(200, json={"state": "fixture", "uuid": "demo"})
        if request.url.path == "/login/state/expired":
            return httpx.Response(400, json={"code": 3})
        return httpx.Response(
            200, json={"confirmed": True}, headers={"Set-Cookie": "csrftoken=test"}
        )

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = CNBLoginProvider(make_engine_config(tmp_path), client=client)
            with pytest.raises(PlatformLoginError, match="初始化失败"):
                await provider.create_qr_challenge()
            with pytest.raises(PlatformLoginError, match="缺少有效登录凭据"):
                await provider.poll_qr_status("fixture:demo")
            assert (
                await provider.poll_qr_status("expired:demo")
            ).state is LoginPollState.EXPIRED

    asyncio.run(scenario())
