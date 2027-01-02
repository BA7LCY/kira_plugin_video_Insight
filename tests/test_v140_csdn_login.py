"""CSDN 扫码登录、凭据检查与文章请求的离线回归测试。"""

import asyncio
import base64
import json
from functools import partial
from io import BytesIO

import httpx
import pytest
from _parser_support import FakeResponse, FakeSession, make_engine_config
from PIL import Image
from video_insight_plugin.core.parser_engine.login.base import (
    LoginPollState,
    PlatformLoginError,
    PlatformVerificationRequired,
)
from video_insight_plugin.core.parser_engine.models.login import (
    LoginCredential,
    LoginStatus,
)
from video_insight_plugin.core.parser_engine.parsers.csdn import CSDNParser
from video_insight_plugin.core.parser_engine.parsers.csdn_login import CSDNLoginProvider

APP_URL = "https://passport.csdn.net/v1/api/app/scan/login/app_1"
ARTICLE = "https://blog.csdn.net/ada/article/details/12345"


def _wechat_image():
    output = BytesIO()
    Image.new("L", (8, 8)).save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode()


def _offline_login(monkeypatch, handler):
    client = partial(
        httpx.AsyncClient, transport=httpx.MockTransport(handler), trust_env=False
    )
    monkeypatch.setattr(httpx, "AsyncClient", client)


def test_csdn_switches_qr_method_and_reuses_login(tmp_path, monkeypatch):
    provider = CSDNLoginProvider
    endpoints = []

    def handler(request):
        assert request.method == "POST"
        assert request.headers["Referer"] == provider.LOGIN_URL
        url = str(request.url)
        endpoints.append(url)
        if url == provider.WECHAT_CREATE_URL:
            data = {"sceneId": "wx_1", "qrCodeUrl": _wechat_image()}
        elif url == provider.APP_CREATE_URL:
            data = {"url": APP_URL, "token": "app_1"}
        elif url == provider.WECHAT_CHECK_SCAN_URL:
            assert json.loads(request.content) == {"sceneId": "wx_1"}
            data = {}
        elif url in (provider.WECHAT_DO_LOGIN_URL, provider.APP_POLL_URL):
            app = url == provider.APP_POLL_URL
            expected = {"token": "app_1"} if app else {"sceneId": "wx_1"}
            assert json.loads(request.content) == expected
            mode = "app" if app else "wechat"
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "data": {"code": 2, "redirectUrl": "https://www.csdn.net/"},
                },
                headers=[
                    (
                        "Set-Cookie",
                        f"UserToken={mode}; Domain=.csdn.net; Path=/; Secure",
                    ),
                    ("Set-Cookie", "PassportOnly=local; Path=/; Secure"),
                ],
            )
        else:
            raise AssertionError(url)
        return httpx.Response(200, json={"status": True, "data": data})

    _offline_login(monkeypatch, handler)

    async def scenario():
        config = make_engine_config(tmp_path, max_comments=1)
        parser = CSDNParser(config)
        http = FakeSession()
        parser._session = http
        try:
            for mode in ("wechat", "app"):
                if mode == "app":
                    config.parser.csdn.login_type = mode
                ready, credential = [event async for event in parser.login_flow()]
                assert ready.status == LoginStatus.QR_READY
                assert ready.qr_code.startswith(b"\x89PNG\r\n\x1a\n")
                assert isinstance(credential, LoginCredential)
                assert credential.cookies.startswith("# Netscape HTTP Cookie File\n")
                assert "PassportOnly" in credential.cookies
                assert config.set_cookies("csdn", credential.cookies)
                http.responses.extend(
                    [
                        FakeResponse(
                            json={"result_vos": [{"url": ARTICLE, "title": "Title"}]}
                        ),
                        FakeResponse(
                            text='<h1 id="articleContentId">Title</h1>'
                            '<div id="content_views"><p>Body</p></div>'
                        ),
                        FakeResponse(
                            json={"code": 200, "data": {"list": [], "count": 0}}
                        ),
                    ]
                )
                (candidate,) = await parser.search("python")
                post = await parser.parse(*parser.search_url(candidate.url))
                assert post.title == "Title" and post.comment_count == 0
                search, article, comments = http.calls[-3:]
                assert search[1].startswith("https://so.csdn.net/api/v3/search?")
                assert article[1] == ARTICLE
                assert comments[1].endswith("/comment/list/12345")
                assert comments[2]["headers"]["Referer"] == ARTICLE
                for _, _, kwargs in (search, article, comments):
                    assert kwargs["headers"]["Cookie"] == f"UserToken={mode}"
            assert config.set_cookies("csdn", "")
            http.responses.append(FakeResponse(json={"result_vos": []}))
            assert await parser.search("python") == []
            assert "Cookie" not in http.calls[-1][2]["headers"]
        finally:
            await parser.close_session()

    asyncio.run(scenario())
    assert endpoints == [
        provider.WECHAT_CREATE_URL,
        provider.WECHAT_CHECK_SCAN_URL,
        provider.WECHAT_DO_LOGIN_URL,
        provider.APP_CREATE_URL,
        provider.APP_POLL_URL,
    ]


@pytest.mark.parametrize(
    ("key", "payloads", "expected"),
    [
        ("wechat:wx", [{"status": False, "code": "1070"}], LoginPollState.WAITING),
        (
            "wechat:wx",
            [{"status": True}, {"status": False, "code": "1070"}],
            LoginPollState.SCANNED,
        ),
        ("wechat:wx", [{"status": False, "code": "1071"}], LoginPollState.EXPIRED),
        (
            "wechat:wx",
            [{"status": True}, {"code": "1233"}],
            PlatformVerificationRequired,
        ),
        ("app:app_1", [{"status": True, "data": {"code": 0}}], LoginPollState.WAITING),
        ("app:app_1", [{"status": True, "data": {"code": 1}}], LoginPollState.SCANNED),
        ("app:app_1", [{"status": True, "data": {"code": 4}}], LoginPollState.EXPIRED),
        ("app:app_1", [{"err_code": "1233"}], PlatformVerificationRequired),
        ("app:app_1", [{"status": True, "data": {"code": 2}}], PlatformLoginError),
    ],
)
def test_csdn_poll_requires_confirmation_and_credentials(
    tmp_path, key, payloads, expected
):
    responses = iter(payloads)

    def handler(request):
        return httpx.Response(200, json=next(responses))

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = CSDNLoginProvider(make_engine_config(tmp_path), client=client)
            if isinstance(expected, LoginPollState):
                result = await provider.poll_qr_status(key)
                assert result.state is expected and not result.cookie_header
            else:
                with pytest.raises(expected):
                    await provider.poll_qr_status(key)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("mode", "data"),
    [
        (
            "app",
            {
                "token": "app_1",
                "url": APP_URL.replace("passport.csdn.net", "example.org"),
            },
        ),
        ("app", {"token": "other", "url": APP_URL}),
        (
            "wechat",
            {"sceneId": "wx_1", "qrCodeUrl": "data:image/png;base64,bm90LXBuZw=="},
        ),
    ],
)
def test_csdn_rejects_untrusted_qr(tmp_path, mode, data):
    def handler(request):
        return httpx.Response(200, json={"status": True, "data": data})

    async def scenario():
        config = make_engine_config(tmp_path, {"csdn": {"login_type": mode}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(PlatformLoginError, match="二维码"):
                await CSDNLoginProvider(config, client=client).create_qr_challenge()

    asyncio.run(scenario())


def test_csdn_scoped_cookie_validation_and_comment_path(tmp_path, monkeypatch):
    raw = (
        "# Netscape HTTP Cookie File\n"
        ".csdn.net\tTRUE\t/\tTRUE\t0\tUserToken\tshared\n"
        "passport.csdn.net\tFALSE\t/\tTRUE\t0\tPassport\tlogin\n"
        "blog.csdn.net\tFALSE\t/phoenix\tTRUE\t0\tComment\tcomment\n"
        "so.csdn.net\tFALSE\t/\tTRUE\t0\tSearch\tsearch\n"
        "example.org\tFALSE\t/\tTRUE\t0\tForeign\tother\n"
    )
    replies = iter([200, 403, 503])

    def handler(request):
        assert str(request.url) == CSDNLoginProvider.USER_STATUS_URL
        assert set(request.headers["Cookie"].split("; ")) == {
            "UserToken=shared",
            "Passport=login",
        }
        return httpx.Response(next(replies), json={"status": True, "data": {"id": 1}})

    _offline_login(monkeypatch, handler)

    async def scenario():
        parser = CSDNParser(make_engine_config(tmp_path, {"csdn": {"cookies": raw}}))
        try:
            assert await parser.check_login("UserNick=Ada") is False
            assert await parser.check_login(raw) is True
            assert await parser.check_login(raw) is False
            assert await parser.check_login(raw) is None
            assert (
                parser.cookiejar.get_cookie_header_for_url(ARTICLE)
                == "UserToken=shared"
            )
            headers = parser._comment_headers(
                ARTICLE, "https://blog.csdn.net/phoenix/web/v1/comment/list/12345"
            )
            assert set(headers["Cookie"].split("; ")) == {
                "UserToken=shared",
                "Comment=comment",
            }
        finally:
            await parser.close_session()

    asyncio.run(scenario())
