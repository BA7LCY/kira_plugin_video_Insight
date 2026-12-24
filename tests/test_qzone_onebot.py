"""QQ 空间解析通过宿主 QQ OneBot 适配器自动获取 Cookie 的离线测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from _parser_support import FakeResponse, FakeSession, make_engine_config
from video_insight_plugin.core.parser_engine import compat
from video_insight_plugin.core.parser_engine.parsers.qzone import QZoneParser
from video_insight_plugin.core.parser_engine.parsers.qzone.api import QZoneApiClient
from video_insight_plugin.core.parser_engine.utils.cookie import CookieJar
from video_insight_plugin.core.qzone_onebot import build_qzone_context

QZONE_SHARE_URL = (
    "https://mobile.qzone.qq.com/l?a=311&banner_type=0&feed_action_domain_type=1"
    "&i=4277bd189b6b6b6a5b3e0100&sharetag=e10061dc-fa8c-11f1-a5eb-5254004610ce"
    "&u=415070018&sg=84&jumptoqzone=1&loginfrom=4&g=1502"
)
MANUAL_COOKIES = "uin=o555; p_skey=manual; extra=keep"
AUTO_COOKIES = "uin=o12345; p_skey=auto; qq_photo_key=photo"


class _Client:
    """可控的 QQ OneBot 协议端替身。"""

    def __init__(
        self,
        *,
        response=None,
        error: Exception | None = None,
        gate: asyncio.Event | None = None,
    ) -> None:
        self.response = response
        self.error = error
        self.gate = gate
        self.calls: list[dict] = []

    async def send_action(self, action, params, timeout=10.0):
        self.calls.append(
            {"action": action, "params": params, "timeout": timeout}
        )
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return self.response


def _adapter(client, platform: str = "qq"):
    return SimpleNamespace(
        info=SimpleNamespace(platform=platform),
        get_client=lambda: client,
    )


class _BrokenAdapter:
    """拿客户端时抛异常的适配器。"""

    info = SimpleNamespace(platform="qq")

    def __init__(self, error: Exception) -> None:
        self.error = error

    def get_client(self):
        raise self.error


class _NoClientAdapter:
    """get_client 返回空值的适配器。"""

    info = SimpleNamespace(platform="qq")

    def get_client(self):
        return None


class _RecordingSink:
    """记录解析引擎日志，用于确认异常文本没有进入日志。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def debug(self, message, *args, **kwargs) -> None:
        self.lines.append(str(message) % args if args else str(message))

    def info(self, message, *args, **kwargs) -> None:
        self.debug(message, *args, **kwargs)

    def warning(self, message, *args, **kwargs) -> None:
        self.debug(message, *args, **kwargs)

    def error(self, message, *args, **kwargs) -> None:
        self.debug(message, *args, **kwargs)

    def exception(self, message, *args, **kwargs) -> None:
        self.debug(message, *args, **kwargs)

    def critical(self, message, *args, **kwargs) -> None:
        self.debug(message, *args, **kwargs)


def _manual_api(tmp_path, context=None) -> QZoneApiClient:
    config = make_engine_config(tmp_path, context=context)
    assert config.set_cookies("qzone", MANUAL_COOKIES)
    jar = CookieJar(config, config.parser.qzone, "qzone.qq.com")
    return QZoneApiClient(None, jar)


@pytest.mark.parametrize(
    "response",
    [
        {"status": "ok", "retcode": 0, "data": {"cookies": AUTO_COOKIES}},
        {"status": "ok", "retcode": 0, "cookies": AUTO_COOKIES},
    ],
    ids=["data", "top-level"],
)
def test_onebot_cookie_wins_and_requests_qzone_domain(tmp_path, response):
    async def scenario():
        client = _Client(response=response)
        context = build_qzone_context(lambda: [_adapter(client)])
        api = _manual_api(tmp_path, context)

        await api.load_onebot_cookies(context, 1.0)

        assert client.calls == [
            {
                "action": "get_cookies",
                "params": {"domain": "user.qzone.qq.com"},
                "timeout": 10.0,
            }
        ]
        assert api.available
        auth = api.auth()
        assert auth is not None
        assert (auth.uin, auth.p_skey) == ("12345", "auto")
        headers = api.api_headers()
        assert "p_skey=auto" in headers["Cookie"]
        assert "manual" not in headers["Cookie"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "response",
    [
        {"status": "failed", "retcode": -1, "data": None},
        {"status": "ok", "retcode": 0, "data": {"cookies": "uin=abc; p_skey="}},
        {"status": "ok", "retcode": 0, "data": ["not", "a", "dict"]},
        None,
    ],
    ids=["failed", "invalid-cookie", "unexpected-data", "non-dict"],
)
def test_failed_or_invalid_onebot_cookie_falls_back_to_manual(tmp_path, response):
    async def scenario():
        client = _Client(response=response)
        context = build_qzone_context(lambda: [_adapter(client)])
        api = _manual_api(tmp_path, context)

        await api.load_onebot_cookies(context, 1.0)

        auth = api.auth()
        assert auth is not None
        assert (auth.uin, auth.p_skey) == ("555", "manual")
        assert "extra=keep" in api.api_headers()["Cookie"]

    asyncio.run(scenario())


def test_missing_or_empty_adapters_keep_manual_cookie(tmp_path):
    async def scenario():
        for context in (
            None,
            build_qzone_context(lambda: []),
            build_qzone_context(lambda: [_adapter(_Client(response={}), "telegram")]),
            build_qzone_context(lambda: [SimpleNamespace(info=SimpleNamespace(platform="qq"))]),
        ):
            api = _manual_api(tmp_path, context)
            await api.load_onebot_cookies(context, 1.0)
            auth = api.auth()
            assert auth is not None
            assert (auth.uin, auth.p_skey) == ("555", "manual")

    asyncio.run(scenario())


def test_adapter_provider_error_yields_no_platforms():
    def adapters():
        raise RuntimeError("adapter list failed")

    context = build_qzone_context(adapters)
    assert context.platform_manager.platform_insts == []


@pytest.mark.parametrize(
    "case",
    ["send-error", "missing-action", "no-client", "get-client-error", "no-adapters"],
)
def test_adapter_errors_fall_back_without_leaking_cookie(tmp_path, case):
    secret = "SECRET-COOKIE-VALUE"

    async def scenario():
        sink = _RecordingSink()
        previous = compat.logger._sink
        compat.set_logger_sink(sink)
        try:
            if case == "send-error":
                client = _Client(error=RuntimeError(f"send failed {secret}"))
                context = build_qzone_context(lambda: [_adapter(client)])
            elif case == "missing-action":
                context = build_qzone_context(lambda: [_adapter(object())])
            elif case == "no-client":
                context = build_qzone_context(lambda: [_NoClientAdapter()])
            elif case == "get-client-error":
                context = build_qzone_context(
                    lambda: [_BrokenAdapter(RuntimeError(f"client failed {secret}"))]
                )
            else:
                context = None
            api = _manual_api(tmp_path, context)

            await api.load_onebot_cookies(context, 1.0)

            auth = api.auth()
            assert auth is not None
            assert (auth.uin, auth.p_skey) == ("555", "manual")
            headers = api.api_headers()
            assert secret not in headers["Cookie"]
            assert all(secret not in line for line in sink.lines)
        finally:
            compat.set_logger_sink(previous)

    asyncio.run(scenario())


def test_hanging_onebot_client_times_out_to_manual_cookie(tmp_path):
    async def scenario():
        client = _Client(gate=asyncio.Event())
        context = build_qzone_context(lambda: [_adapter(client)])
        api = _manual_api(tmp_path, context)

        await asyncio.wait_for(api.load_onebot_cookies(context, 0.05), 2.0)

        auth = api.auth()
        assert auth is not None
        assert (auth.uin, auth.p_skey) == ("555", "manual")
        assert client.calls[0]["action"] == "get_cookies"

    asyncio.run(scenario())


def test_qzone_parser_uses_onebot_context(tmp_path):
    async def scenario():
        client = _Client(response={"data": {"cookies": AUTO_COOKIES}})
        context = build_qzone_context(lambda: [_adapter(client)])
        parser = QZoneParser(
            make_engine_config(tmp_path, max_comments=0, context=context)
        )
        html = (
            '<div class="feed" data-hook="info-detail">'
            '<div class="feed-bd"><div class="txt">Public update</div></div>'
            "</div>"
        )
        parser._session = FakeSession([FakeResponse(text=html)])
        try:
            result = await parser.parse(*parser.search_url(QZONE_SHARE_URL))
        finally:
            await parser.close_session()

        assert [item.text for item in result.contents if hasattr(item, "text")] == [
            "Public update"
        ]
        assert [call["action"] for call in client.calls] == ["get_cookies"]

    asyncio.run(scenario())


def test_plugin_passes_host_qq_adapter_into_parser_context(tmp_path, ffmpeg_tools):
    pytest.importorskip("core.plugin")
    from _support import (
        FakeAdapter,
        FakePluginContext,
        FakeQQClient,
        make_base_config,
        start_plugin,
    )

    async def scenario():
        client = FakeQQClient(
            responses=[{"status": "ok", "retcode": 0, "data": {"cookies": AUTO_COOKIES}}]
        )
        adapter = FakeAdapter(name="qq-main", platform="qq", client=client)
        ctx = FakePluginContext(tmp_path / "data", adapter)
        plugin = await start_plugin(ctx, make_base_config(ffmpeg_tools.ffmpeg))
        try:
            parser_config = plugin._parser_plugin_config
            assert parser_config is not None
            context = parser_config.context
            assert context is not None
            platforms = context.platform_manager.platform_insts
            assert [platform.meta().name for platform in platforms] == ["aiocqhttp"]

            api = _manual_api(tmp_path, context)
            await api.load_onebot_cookies(context, 1.0)
            auth = api.auth()
            assert auth is not None
            assert (auth.uin, auth.p_skey) == ("12345", "auto")
            assert client.calls == [
                {
                    "action": "get_cookies",
                    "params": {"domain": "user.qzone.qq.com"},
                    "timeout": 10.0,
                }
            ]
        finally:
            await plugin.terminate()

    asyncio.run(scenario())
