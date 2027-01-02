"""抖音搜索区分未登录、需验证、请求异常和空结果。"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from _parser_support import FakeResponse, FakeSession, make_engine_config
from video_insight_plugin.core.parser_engine.exception import (
    LoginRequiredError,
    ParseException,
    VerificationRequiredError,
)
from video_insight_plugin.core.parser_engine.parsers.douyin import DouyinParser
from video_insight_plugin.core.parser_engine.parsers.douyin import search
from video_insight_plugin.core.parser_engine.utils.cookie import CookieJar


def _client(tmp_path, session, cookies="sessionid=test; msToken=cookie_ms"):
    config = make_engine_config(tmp_path, {"douyin": {"cookies": cookies}})
    return search.DouyinSearchClient(
        lambda: session,
        CookieJar(config, config.parser.douyin, domain="douyin.com"),
        retry_times=2,
        platform=DouyinParser.platform,
        cover_source=Mock(side_effect=AssertionError("不应加载封面")),
    )


def test_search_requires_cookie_before_request(tmp_path):
    session = FakeSession()
    with pytest.raises(LoginRequiredError, match="Cookie"):
        asyncio.run(_client(tmp_path, session, "").search_videos("example"))
    assert not session.calls


@pytest.mark.parametrize(
    "payload, error, message, attempts",
    [
        ({"status_code": 8, "status_msg": "未登录"}, LoginRequiredError, "登录态", 1),
        ({"status_code": 2483}, LoginRequiredError, "登录态", 1),
        ({"status_code": 1001, "status_msg": "请先登录后重试"}, LoginRequiredError, "登录态", 1),
        ({"status_code": 1001, "message": "login required"}, LoginRequiredError, "登录态", 1),
        ({"status_code": 1001, "status_msg": "请完成风控验证"}, VerificationRequiredError, "verification check", 1),
        ({"status_code": 0, "search_nil_info": {"search_nil_type": "verify_check"}}, VerificationRequiredError, "verification check", 1),
        ({"status_code": 12345, "status_msg": "sessionid=private-value"}, ParseException, "status_code=12345", 2),
        (RuntimeError("https://example.org/?token=private-value"), ParseException, "请求失败", 2),
    ],
)
def test_search_error_does_not_look_empty_or_leak_credentials(
    tmp_path, monkeypatch, payload, error, message, attempts
):
    logger = Mock()
    monkeypatch.setattr(search, "logger", logger)
    monkeypatch.setattr(search.asyncio, "sleep", AsyncMock())
    response = payload if isinstance(payload, Exception) else FakeResponse(json=payload)
    session = FakeSession([response] * attempts)
    with pytest.raises(error, match=message) as caught:
        asyncio.run(_client(tmp_path, session).search_videos("example"))
    assert type(caught.value) is error
    assert len(session.calls) == attempts
    assert "private-value" not in str(caught.value)
    assert "private-value" not in str(logger.mock_calls)


def test_search_allows_real_empty_result(tmp_path):
    session = FakeSession([FakeResponse(json={"status_code": 0, "data": []})])
    assert asyncio.run(_client(tmp_path, session).search_videos("example")) == []
    assert len(session.calls) == 1
