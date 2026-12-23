"""Unit tests for URL security, local-path limits and Bilibili link parsing."""

from __future__ import annotations

import asyncio
import ipaddress

import httpx
import pytest

from _data import (
    FakeBiliHTTP,
    bilibili_play_payload,
    bilibili_view_payload,
)
from video_insight_plugin.core.bilibili import (
    BiliReference,
    extract_reference,
    parse_bilibili,
)
from video_insight_plugin.core.errors import InsightError
from video_insight_plugin.core.links import (
    classify_source,
    extract_bilibili_reference,
    parse_link_input,
    resolve_source,
)
from video_insight_plugin.core.security import (
    SafeHTTP,
    clean_text,
    redact_secret,
    resolve_local_video,
    safe_url_label,
    sanitize_text,
    validate_url_syntax,
)


def run(coro):
    return asyncio.run(coro)


# -- text helpers ---------------------------------------------------------


def test_text_helpers_normalize_clip_and_redact():
    assert sanitize_text("  a\r\nb\tc\x00d  ") == "a\nb cd"
    assert clean_text("abcdef", 4) == ("abc…", True)
    assert clean_text("abc", 4) == ("abc", False)
    assert clean_text("   ", 4) == ("", False)
    assert clean_text("abc", 0) == ("", True)
    assert redact_secret("key=sk-secret-123", "sk-secret-123") == "key=***"
    assert redact_secret("nothing", "") == "nothing"

    label = safe_url_label(
        "https://user:pass@Example.com:8443/video.mp4?token=secret#frag"
    )
    assert label == "https://example.com:8443/video.mp4"
    assert "secret" not in label
    assert safe_url_label("") == "(链接)"


# -- URL syntax and SSRF --------------------------------------------------


def test_validate_url_syntax_rejects_unsafe_shapes():
    assert validate_url_syntax(" https://example.com/v.mp4 ") == "https://example.com/v.mp4"
    bad = {
        "": "链接不能为空",
        "ftp://example.com/v.mp4": "只支持 http/https 链接",
        "https://": "链接缺少主机名",
        "https://user:pass@example.com/v.mp4": "链接不能包含用户名或密码",
        "https://example.com/video name.mp4": "链接包含空白或控制字符",
        "https://example.com\\video.mp4": "链接包含反斜杠",
        "http://2130706433/v.mp4": "混淆的数字 IP",
        "https://example.com:abc/v.mp4": "链接端口不正确",
    }
    for url, expected in bad.items():
        with pytest.raises(InsightError) as excinfo:
            validate_url_syntax(url)
        assert expected in str(excinfo.value), url

    # Syntax allows a literal private IP; SafeHTTP.check_url rejects it later.
    assert validate_url_syntax("http://127.0.0.1:8080/v.mp4") == "http://127.0.0.1:8080/v.mp4"


def test_check_url_blocks_private_literals_and_localhost():
    async def scenario():
        http = SafeHTTP()
        try:
            with pytest.raises(InsightError, match="内网或保留地址"):
                await http.check_url("http://127.0.0.1/v.mp4")
            with pytest.raises(InsightError, match="内网或保留地址"):
                await http.check_url("http://[::1]/v.mp4")
            with pytest.raises(InsightError, match="本机或内网主机名"):
                await http.check_url("http://localhost/v.mp4")
            with pytest.raises(InsightError, match="本机或内网主机名"):
                await http.check_url("http://printer.local/v.mp4")
            assert await http.check_url("http://93.184.216.34/v.mp4") == (
                "http://93.184.216.34/v.mp4"
            )
        finally:
            await http.aclose()

    run(scenario())


def test_check_url_rejects_dnswhich_resolves_private(monkeypatch):
    async def scenario():
        http = SafeHTTP()

        async def fake_resolve(host, port):
            assert host == "video.example.com"
            return [ipaddress.ip_address("10.0.0.8")]

        monkeypatch.setattr(http, "_resolve_host", fake_resolve)
        try:
            with pytest.raises(InsightError, match="目标域名解析到内网或保留地址"):
                await http.check_url("https://video.example.com/v.mp4")
        finally:
            await http.aclose()

    run(scenario())


def test_allow_private_hosts_is_explicit_opt_in():
    async def scenario():
        http = SafeHTTP(allow_private_hosts=True)
        try:
            assert await http.check_url("http://127.0.0.1:8123/v.mp4") == (
                "http://127.0.0.1:8123/v.mp4"
            )
            assert await http.check_url("http://localhost:8123/v.mp4") == (
                "http://localhost:8123/v.mp4"
            )
        finally:
            await http.aclose()

    run(scenario())


# -- SafeHTTP fake-IP compatibility --------------------------------------


class _RecordingLogger:
    def __init__(self) -> None:
        self.entries: list[tuple[str, str]] = []

    def __getattr__(self, level: str):
        def record(message, *args) -> None:
            text = str(message)
            if args:
                try:
                    text = text % args
                except (TypeError, ValueError):
                    text = f"{text} {args!r}"
            self.entries.append((level, text))

        return record


def _public_doh_answer(qtype: str) -> dict:
    if qtype == "A":
        return {"Status": 0, "Answer": [{"type": 1, "data": "93.184.216.34"}]}
    return {
        "Status": 0,
        "Answer": [{"type": 28, "data": "2606:4700:4700::1111"}],
    }


def test_fake_ip_defaults_and_public_doh_check(monkeypatch):
    calls: list[dict] = []
    logger = _RecordingLogger()

    def doh_handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "host": request.url.host,
                "path": request.url.path,
                "name": request.url.params.get("name"),
                "type": request.url.params.get("type"),
                "accept": request.headers.get("accept", ""),
            }
        )
        return httpx.Response(
            200, json=_public_doh_answer(request.url.params.get("type", ""))
        )

    http = SafeHTTP(
        logger=logger, doh_transport=httpx.MockTransport(doh_handler)
    )
    assert http.fake_ip_compat is True
    assert tuple(str(item) for item in http.fake_ip_networks) == ("198.18.0.0/15",)
    assert http.fake_ip_doh_urls == (
        "https://dns.alidns.com/resolve",
        "https://doh.pub/dns-query",
    )

    async def fake_resolve(host, port):
        assert host == "video.example.com"
        return [
            ipaddress.ip_address("198.18.0.12"),
            ipaddress.ip_address("198.18.0.13"),
        ]

    monkeypatch.setattr(http, "_resolve_host", fake_resolve)

    async def scenario():
        try:
            return await http.check_url("https://video.example.com/v.mp4")
        finally:
            await http.aclose()

    assert run(scenario()) == "https://video.example.com/v.mp4"
    # 首个 DoH 端点成功即放行，不再请求备用端点；A/AAAA 都要查询。
    assert len(calls) == 2
    assert {item["host"] for item in calls} == {"dns.alidns.com"}
    assert {item["type"] for item in calls} == {"A", "AAAA"}
    for item in calls:
        assert item["path"] == "/resolve"
        assert item["name"] == "video.example.com"
        assert "application/dns-json" in item["accept"]
    assert any(
        level == "info"
        and "fake-IP DNS check passed: host=video.example.com" in text
        and "doh=dns.alidns.com" in text
        and "93.184.216.34" in text
        for level, text in logger.entries
    )


def test_fake_ip_doh_failures_fail_closed_with_readable_reasons(monkeypatch):
    cases = {
        "http-fail.example": "DoH HTTP 503",
        "json-fail.example": "DoH 返回的不是合法 JSON",
        "nonlist-fail.example": "DoH 返回的 JSON 格式不正确",
        "status-fail.example": "DoH 查询失败（Status=2）",
        "string-status.example": "DoH 响应缺少状态码",
        "empty.example": "DoH 没有返回地址",
        "cname-only.example": "DoH 没有返回地址",
        "private.example": "独立 DNS 解析到内网或保留地址（10.0.0.7）",
        "private-v6.example": "独立 DNS 解析到内网或保留地址（fc00::1）",
        "truncated.example": "DoH 响应被截断",
        "tc-string.example": "DoH 响应 TC 字段格式不正确",
        "oversized.example": "DoH 响应超过 64 KiB",
        "wrong-family.example": "DoH 响应地址族不匹配",
        "bad-answer.example": "DoH 响应 Answer 格式不正确",
        "redirect-doh.example": "DoH HTTP 302",
    }

    def bad_handler(request: httpx.Request) -> httpx.Response:
        name = request.url.params.get("name", "")
        qtype = request.url.params.get("type", "")
        if name.startswith("http-fail"):
            return httpx.Response(503, text="down")
        if name.startswith("json-fail"):
            return httpx.Response(200, text="not json")
        if name.startswith("nonlist-fail"):
            return httpx.Response(200, json=[])
        if name.startswith("status-fail"):
            return httpx.Response(200, json={"Status": 2})
        if name.startswith("string-status"):
            return httpx.Response(200, json={"Status": "0", "Answer": []})
        if name.startswith("empty"):
            return httpx.Response(200, json={"Status": 0, "Answer": []})
        if name.startswith("cname-only"):
            return httpx.Response(
                200,
                json={
                    "Status": 0,
                    "Answer": [{"type": 5, "data": "alias.example"}],
                },
            )
        if name.startswith("private.example"):
            answers = (
                [
                    {"type": 1, "data": "93.184.216.34"},
                    {"type": 1, "data": "10.0.0.7"},
                ]
                if qtype == "A"
                else []
            )
            return httpx.Response(200, json={"Status": 0, "Answer": answers})
        if name.startswith("private-v6"):
            answers = (
                [{"type": 1, "data": "93.184.216.34"}]
                if qtype == "A"
                else [{"type": 28, "data": "fc00::1"}]
            )
            return httpx.Response(200, json={"Status": 0, "Answer": answers})
        if name.startswith("truncated"):
            return httpx.Response(
                200,
                json={
                    "Status": 0,
                    "TC": True,
                    "Answer": [{"type": 1, "data": "93.184.216.34"}],
                },
            )
        if name.startswith("tc-string"):
            return httpx.Response(
                200,
                json={
                    "Status": 0,
                    "TC": "true",
                    "Answer": [{"type": 1, "data": "93.184.216.34"}],
                },
            )
        if name.startswith("oversized"):
            return httpx.Response(200, content=b"{" + b" " * (64 * 1024 + 10))
        if name.startswith("wrong-family"):
            answers = (
                [{"type": 1, "data": "2606:4700:4700::1111"}]
                if qtype == "A"
                else []
            )
            return httpx.Response(200, json={"Status": 0, "Answer": answers})
        if name.startswith("bad-answer"):
            return httpx.Response(200, json={"Status": 0, "Answer": {"x": 1}})
        if name.startswith("redirect-doh"):
            return httpx.Response(
                302, headers={"location": "https://other.example/dns-query"}
            )
        raise AssertionError(f"unexpected DoH query: {name} {qtype}")

    async def fake_resolve(host, port):
        return [ipaddress.ip_address("198.18.0.9")]

    async def scenario():
        http = SafeHTTP(
            fake_ip_doh_urls=["https://doh.example/resolve"],
            doh_transport=httpx.MockTransport(bad_handler),
            logger=_RecordingLogger(),
        )
        monkeypatch.setattr(http, "_resolve_host", fake_resolve)
        try:
            for host, expected in cases.items():
                with pytest.raises(InsightError) as excinfo:
                    await http.check_url(f"https://{host}/v.mp4")
                message = str(excinfo.value)
                assert "目标域名解析到 fake-IP（198.18.0.9）" in message, host
                assert expected in message, (host, message)
                assert message.endswith("拒绝访问"), message
        finally:
            await http.aclose()

    run(scenario())


def test_fake_ip_doh_timeout_and_endpoint_fallback(monkeypatch):
    slow_calls: list[tuple[str, str]] = []

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        slow_calls.append(
            (request.url.host, request.url.params.get("name", ""))
        )
        await asyncio.sleep(0.5)
        return httpx.Response(200, json={"Status": 0, "Answer": []})

    async def fake_resolve(host, port):
        return [ipaddress.ip_address("198.18.0.20")]

    async def timeout_scenario():
        http = SafeHTTP(
            fake_ip_doh_urls=[
                "https://slow1.example/dns",
                "https://slow2.example/dns",
            ],
            doh_transport=httpx.MockTransport(slow_handler),
            logger=_RecordingLogger(),
        )
        monkeypatch.setattr(http, "_resolve_host", fake_resolve)
        monkeypatch.setattr(http, "_doh_timeout", lambda: 0.02)
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            with pytest.raises(InsightError) as excinfo:
                await http.check_url("https://slow-video.example/v.mp4")
        finally:
            await http.aclose()
        elapsed = loop.time() - started
        message = str(excinfo.value)
        assert elapsed < 0.5, elapsed
        assert "slow1.example 超时" in message
        assert "slow2.example 超时" in message
        assert "独立 DNS 校验失败" in message
        assert message.endswith("拒绝访问")
        assert {host for host, _name in slow_calls} == {
            "slow1.example",
            "slow2.example",
        }

    run(timeout_scenario())

    fallback_calls: list[str] = []
    logger = _RecordingLogger()

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        fallback_calls.append(host)
        if host == "first.example":
            return httpx.Response(500, text="down")
        return httpx.Response(
            200, json=_public_doh_answer(request.url.params.get("type", ""))
        )

    async def fallback_scenario():
        http = SafeHTTP(
            fake_ip_doh_urls=[
                "https://first.example/dns-json",
                "https://second.example/resolve",
            ],
            doh_transport=httpx.MockTransport(fallback_handler),
            logger=logger,
        )
        monkeypatch.setattr(http, "_resolve_host", fake_resolve)
        try:
            result = await http.check_url("https://fallback-video.example/v.mp4")
        finally:
            await http.aclose()
        assert result == "https://fallback-video.example/v.mp4"
        assert set(fallback_calls) == {"first.example", "second.example"}
        assert max(i for i, host in enumerate(fallback_calls) if host == "first.example") < min(
            i for i, host in enumerate(fallback_calls) if host == "second.example"
        )
        assert any(
            level == "info"
            and "fake-IP DNS check passed: host=fallback-video.example"
            in text
            and "doh=second.example" in text
            for level, text in logger.entries
        )

    run(fallback_scenario())

    def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    async def all_failed_scenario():
        http = SafeHTTP(
            fake_ip_doh_urls=[
                "https://first.example/dns-json",
                "https://second.example/resolve",
            ],
            doh_transport=httpx.MockTransport(failing_handler),
            logger=_RecordingLogger(),
        )
        monkeypatch.setattr(http, "_resolve_host", fake_resolve)
        try:
            with pytest.raises(InsightError) as excinfo:
                await http.check_url("https://all-failed.example/v.mp4")
        finally:
            await http.aclose()
        message = str(excinfo.value)
        assert "first.example" in message and "second.example" in message
        assert "DoH HTTP 503" in message
        assert message.endswith("拒绝访问")

    run(all_failed_scenario())


def test_fake_ip_invalid_configuration_logs_and_fails_closed(monkeypatch):
    logger = _RecordingLogger()
    doh_calls: list[str] = []

    def unexpected_doh(request: httpx.Request) -> httpx.Response:
        doh_calls.append(str(request.url))
        return httpx.Response(200, json={"Status": 0, "Answer": []})

    http = SafeHTTP(
        logger=logger,
        fake_ip_cidrs=[
            "not-a-cidr",
            "198.18.0.0/15",
            "198.18.0.0/15",
            "",
            "fc00::/18",
        ],
        fake_ip_doh_urls=[
            "http://plain.example/resolve",
            "https://fragment.example/resolve#part",
            "https://doh.example/resolve",
            "https://doh.example/resolve",
            "",
        ],
        doh_transport=httpx.MockTransport(unexpected_doh),
    )
    assert tuple(str(item) for item in http.fake_ip_networks) == (
        "198.18.0.0/15",
        "fc00::/18",
    )
    assert http.fake_ip_doh_urls == ("https://doh.example/resolve",)
    warnings = [text for level, text in logger.entries if level == "warning"]
    assert any(
        "ignored invalid, empty or duplicate fake-IP CIDR entries: count=3"
        in text
        and "not-a-cidr" in text
        for text in warnings
    )
    assert any(
        "ignored invalid, empty or duplicate fake-IP DoH URLs: count=4" in text
        for text in warnings
    )

    async def fake_resolve(host, port):
        return [ipaddress.ip_address("198.18.0.9")]

    async def scenario():
        try:
            with pytest.raises(InsightError) as excinfo:
                await http._verify_fake_ip_with_doh("video.example")
            # 列表本身格式有效，但传输层返回空地址，校验仍必须失败。
            assert "DoH 没有返回地址" in str(excinfo.value)
            doh_calls.clear()

            no_networks = SafeHTTP(
                fake_ip_cidrs=["also-bad"],
                fake_ip_doh_urls=["https://doh.example/resolve"],
                doh_transport=httpx.MockTransport(unexpected_doh),
                logger=_RecordingLogger(),
            )
            monkeypatch.setattr(no_networks, "_resolve_host", fake_resolve)
            try:
                with pytest.raises(InsightError, match="目标域名解析到内网或保留地址"):
                    await no_networks.check_url("https://video.example/v.mp4")
                with pytest.raises(InsightError, match="没有可用的网段配置"):
                    await no_networks._verify_fake_ip_with_doh("video.example")
            finally:
                await no_networks.aclose()

            no_doh = SafeHTTP(
                fake_ip_cidrs=["198.18.0.0/15"],
                fake_ip_doh_urls=[
                    "http://plain.example/resolve",
                    "https://fragment.example/resolve#part",
                ],
                logger=_RecordingLogger(),
            )
            monkeypatch.setattr(no_doh, "_resolve_host", fake_resolve)
            try:
                with pytest.raises(InsightError) as excinfo:
                    await no_doh.check_url("https://video.example/v.mp4")
                message = str(excinfo.value)
                assert "没有可用的 DoH 地址" in message
                assert message.endswith("拒绝访问")
            finally:
                await no_doh.aclose()
        finally:
            await http.aclose()

    run(scenario())
    assert doh_calls == []


def test_fake_ip_custom_network_and_doh_url(monkeypatch):
    calls: list[tuple[str, str, str, str]] = []

    def custom_doh(request: httpx.Request) -> httpx.Response:
        calls.append(
            (
                request.url.host,
                request.url.path,
                request.url.params.get("name", ""),
                request.url.params.get("type", ""),
            )
        )
        return httpx.Response(
            200, json=_public_doh_answer(request.url.params.get("type", ""))
        )

    http = SafeHTTP(
        fake_ip_cidrs=["203.0.113.0/24"],
        fake_ip_doh_urls=["https://custom-doh.example/query"],
        doh_transport=httpx.MockTransport(custom_doh),
        logger=_RecordingLogger(),
    )

    async def fake_resolve(host, port):
        if host == "configured.example":
            return [ipaddress.ip_address("203.0.113.9")]
        return [ipaddress.ip_address("198.18.0.5")]

    monkeypatch.setattr(http, "_resolve_host", fake_resolve)

    async def scenario():
        try:
            assert (
                await http.check_url("https://configured.example/v.mp4")
                == "https://configured.example/v.mp4"
            )
            assert calls
            assert {item[0] for item in calls} == {"custom-doh.example"}
            assert {item[1] for item in calls} == {"/query"}
            assert {item[2] for item in calls} == {"configured.example"}
            assert {item[3] for item in calls} == {"A", "AAAA"}
            queried = len(calls)
            # 默认的 198.18.0.0/15 已被替换，不再算作 fake-IP，直接拒绝。
            with pytest.raises(
                InsightError, match="目标域名解析到内网或保留地址"
            ):
                await http.check_url("https://default-range.example/v.mp4")
            assert len(calls) == queried
        finally:
            await http.aclose()

    run(scenario())


def test_fake_ip_mixed_private_literals_and_disabled_switch(monkeypatch):
    doh_names: list[str] = []
    disabled_doh: list[str] = []

    def doh_handler(request: httpx.Request) -> httpx.Response:
        doh_names.append(request.url.params.get("name", ""))
        return httpx.Response(
            200, json=_public_doh_answer(request.url.params.get("type", ""))
        )

    def disabled_handler(request: httpx.Request) -> httpx.Response:
        disabled_doh.append(request.url.params.get("name", ""))
        return httpx.Response(200, json={"Status": 0, "Answer": []})

    addresses = {
        "fake-ip.example": [ipaddress.ip_address("198.18.0.9")],
        "private.example": [ipaddress.ip_address("10.0.0.8")],
        "mixed-bad.example": [
            ipaddress.ip_address("198.18.0.9"),
            ipaddress.ip_address("10.0.0.8"),
        ],
    }

    async def fake_resolve(host, port):
        return addresses[host]

    async def scenario():
        http = SafeHTTP(
            fake_ip_doh_urls=["https://doh.example/resolve"],
            doh_transport=httpx.MockTransport(doh_handler),
            logger=_RecordingLogger(),
        )
        disabled = SafeHTTP(
            fake_ip_compat=False,
            fake_ip_doh_urls=["https://disabled.example/resolve"],
            doh_transport=httpx.MockTransport(disabled_handler),
            logger=_RecordingLogger(),
        )
        monkeypatch.setattr(http, "_resolve_host", fake_resolve)
        monkeypatch.setattr(disabled, "_resolve_host", fake_resolve)
        try:
            for url in (
                "http://198.18.0.1/v.mp4",
                "http://[::ffff:198.18.0.1]/v.mp4",
            ):
                with pytest.raises(InsightError, match="内网或保留地址"):
                    await http.check_url(url)
            for url in (
                "https://localhost/v.mp4",
                "https://printer.local/v.mp4",
                "https://service.internal/v.mp4",
            ):
                with pytest.raises(InsightError, match="本机或内网主机名"):
                    await http.check_url(url)
            with pytest.raises(
                InsightError, match="目标域名解析到内网或保留地址"
            ):
                await http.check_url("https://private.example/v.mp4")
            with pytest.raises(
                InsightError, match="目标域名解析到内网或保留地址"
            ):
                await http.check_url("https://mixed-bad.example/v.mp4")
            assert doh_names == []

            with pytest.raises(
                InsightError, match="目标域名解析到内网或保留地址"
            ):
                await disabled.check_url("https://fake-ip.example/v.mp4")
            assert disabled_doh == []
            # 显式 trust_private_dns 仍按原行为放行，不因关闭兼容开关改变。
            assert (
                await disabled.check_url(
                    "https://fake-ip.example/v.mp4", trust_private_dns=True
                )
                == "https://fake-ip.example/v.mp4"
            )
            assert disabled_doh == []
        finally:
            await http.aclose()
            await disabled.aclose()

    run(scenario())


def test_fake_ip_mixed_public_resolution_and_trust_private_dns(monkeypatch):
    doh_names: list[str] = []

    def doh_handler(request: httpx.Request) -> httpx.Response:
        doh_names.append(request.url.params.get("name", ""))
        return httpx.Response(
            200, json=_public_doh_answer(request.url.params.get("type", ""))
        )

    async def fake_resolve(host, port):
        if host == "mixed-ok.example":
            return [
                ipaddress.ip_address("198.18.0.9"),
                ipaddress.ip_address("93.184.216.34"),
            ]
        assert host == "trusted.example"
        return [ipaddress.ip_address("198.18.0.10")]

    async def scenario():
        http = SafeHTTP(
            fake_ip_doh_urls=["https://doh.example/resolve"],
            doh_transport=httpx.MockTransport(doh_handler),
            logger=_RecordingLogger(),
        )
        monkeypatch.setattr(http, "_resolve_host", fake_resolve)
        try:
            assert (
                await http.check_url("https://mixed-ok.example/v.mp4")
                == "https://mixed-ok.example/v.mp4"
            )
            assert doh_names == ["mixed-ok.example", "mixed-ok.example"]

            before = list(doh_names)
            assert (
                await http.check_url(
                    "https://trusted.example/v.mp4", trust_private_dns=True
                )
                == "https://trusted.example/v.mp4"
            )
            assert doh_names == before
            with pytest.raises(InsightError, match="拒绝访问内网或保留地址"):
                await http.check_url(
                    "http://198.18.0.10/v.mp4", trust_private_dns=True
                )
            with pytest.raises(InsightError, match="本机或内网主机名"):
                await http.check_url(
                    "http://localhost/v.mp4", trust_private_dns=True
                )
        finally:
            await http.aclose()

    run(scenario())


def test_fake_ip_redirects_validate_each_hop(monkeypatch):
    main_seen: list[str] = []
    doh_names: list[str] = []

    def main_handler(request: httpx.Request) -> httpx.Response:
        main_seen.append(str(request.url))
        if request.url.path == "/start":
            return httpx.Response(
                302, headers={"location": "https://hop2.example/final"}
            )
        if request.url.path == "/to-bad":
            return httpx.Response(
                302, headers={"location": "https://hop3.example/final"}
            )
        return httpx.Response(200, text="ok")

    def doh_handler(request: httpx.Request) -> httpx.Response:
        name = request.url.params.get("name", "")
        qtype = request.url.params.get("type", "")
        doh_names.append(name)
        if name == "hop3.example":
            if qtype == "A":
                return httpx.Response(
                    200,
                    json={
                        "Status": 0,
                        "Answer": [{"type": 1, "data": "10.0.0.9"}],
                    },
                )
            return httpx.Response(200, json={"Status": 0, "Answer": []})
        return httpx.Response(200, json=_public_doh_answer(qtype))

    async def fake_resolve(host, port):
        assert host in {"hop1.example", "hop2.example", "hop3.example"}
        return [ipaddress.ip_address("198.18.0.5")]

    async def scenario():
        http = SafeHTTP(
            transport=httpx.MockTransport(main_handler),
            fake_ip_doh_urls=["https://doh.example/resolve"],
            doh_transport=httpx.MockTransport(doh_handler),
            logger=_RecordingLogger(),
        )
        monkeypatch.setattr(http, "_resolve_host", fake_resolve)
        try:
            assert (
                await http.resolve_url("https://hop1.example/start")
                == "https://hop2.example/final"
            )
            assert set(doh_names) == {"hop1.example", "hop2.example"}
            assert main_seen == [
                "https://hop1.example/start",
                "https://hop2.example/final",
            ]

            with pytest.raises(InsightError) as excinfo:
                await http.resolve_url("https://hop1.example/to-bad")
            message = str(excinfo.value)
            assert "目标域名解析到 fake-IP（198.18.0.5）" in message
            assert "独立 DNS 解析到内网或保留地址（10.0.0.9）" in message
            assert message.endswith("拒绝访问")
            assert "hop3.example" in doh_names
            assert all("hop3.example" not in item for item in main_seen)
        finally:
            await http.aclose()

    run(scenario())


# -- SafeHTTP redirects, JSON and downloads -------------------------------


def _transport(handler):
    return httpx.MockTransport(handler)


def test_redirect_to_private_address_is_blocked():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1/secret.mp4"})

    async def scenario():
        http = SafeHTTP(transport=_transport(handler))
        try:
            with pytest.raises(InsightError, match="内网或保留地址"):
                await http.resolve_url("http://93.184.216.34/start.mp4")
            assert seen == ["http://93.184.216.34/start.mp4"]
        finally:
            await http.aclose()

    run(scenario())


def test_redirect_limit_and_missing_location_are_readable():
    def redirects(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/a":
            return httpx.Response(302, headers={"location": "/b"})
        if path == "/b":
            return httpx.Response(302, headers={"location": "/c"})
        return httpx.Response(200, json={"ok": True})

    def missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302)

    async def scenario():
        limited = SafeHTTP(max_redirects=1, transport=_transport(redirects))
        missing_location = SafeHTTP(transport=_transport(missing))
        try:
            with pytest.raises(InsightError, match="重定向次数超过上限（1 次）"):
                await limited.fetch_json("http://93.184.216.34/a")
            with pytest.raises(InsightError, match="重定向响应缺少地址（HTTP 302）"):
                await missing_location.fetch_json("http://93.184.216.34/a")
        finally:
            await limited.aclose()
            await missing_location.aclose()

    run(scenario())


def test_resolve_url_follows_redirects_and_reports_final_url():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/short":
            return httpx.Response(301, headers={"location": "/video/BV1xx411c7mD/"})
        return httpx.Response(200, text="ignored body")

    async def scenario():
        http = SafeHTTP(transport=_transport(handler))
        try:
            final = await http.resolve_url("http://93.184.216.34/short")
            assert final == "http://93.184.216.34/video/BV1xx411c7mD/"
        finally:
            await http.aclose()

    run(scenario())


def test_fetch_json_validates_status_and_json():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ok":
            return httpx.Response(200, json={"value": 1})
        if request.url.path == "/missing":
            return httpx.Response(404, text="nope")
        if request.url.path == "/bad":
            return httpx.Response(200, text="<html>not json</html>")
        return httpx.Response(200, content=b"x" * 64, headers={"content-type": "application/json"})

    async def scenario():
        http = SafeHTTP(transport=_transport(handler))
        try:
            assert await http.fetch_json("http://93.184.216.34/ok") == {"value": 1}
            with pytest.raises(InsightError, match="请求失败（HTTP 404）"):
                await http.fetch_json("http://93.184.216.34/missing")
            with pytest.raises(InsightError, match="接口返回的不是有效 JSON"):
                await http.fetch_json("http://93.184.216.34/bad")
            with pytest.raises(InsightError, match="响应超过"):
                await http.fetch_json("http://93.184.216.34/large", max_bytes=8)
        finally:
            await http.aclose()

    run(scenario())


def test_download_file_accepts_video_and_writes_suffix(tmp_path):
    payload = b"\x00\x00\x00\x18ftypmp42fake-video-bytes"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=payload,
            headers={"content-type": "video/mp4", "content-length": str(len(payload))},
        )

    async def scenario():
        http = SafeHTTP(transport=_transport(handler))
        try:
            info = await http.download_file(
                "http://93.184.216.34/video", tmp_path / "download", max_bytes=1024
            )
            assert info.path == tmp_path / "download.mp4"
            assert info.path.read_bytes() == payload
            assert info.size_bytes == len(payload)
            assert info.content_type == "video/mp4"
            assert not (tmp_path / "download.mp4.part").exists()
        finally:
            await http.aclose()

    run(scenario())


def test_download_file_rejects_non_video_audio_and_oversize(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/json":
            return httpx.Response(200, text="{}", headers={"content-type": "application/json"})
        if request.url.path == "/audio":
            return httpx.Response(200, content=b"a" * 16, headers={"content-type": "audio/mpeg"})
        if request.url.path == "/stream.m3u8":
            return httpx.Response(200, content=b"#EXTM3U", headers={"content-type": "video/mp2t"})
        if request.url.path == "/large":
            return httpx.Response(200, content=b"v" * 4096, headers={"content-type": "video/mp4"})
        return httpx.Response(200, content=b"v" * 8, headers={"content-type": "video/mp4"})

    async def scenario():
        http = SafeHTTP(transport=_transport(handler))
        try:
            with pytest.raises(InsightError, match="不是视频（Content-Type: application/json）"):
                await http.download_file(
                    "http://93.184.216.34/json", tmp_path / "a", max_bytes=1024
                )
            with pytest.raises(InsightError, match="音频而不是视频"):
                await http.download_file(
                    "http://93.184.216.34/audio", tmp_path / "b", max_bytes=1024
                )
            with pytest.raises(InsightError, match="HLS/DASH"):
                await http.download_file(
                    "http://93.184.216.34/stream.m3u8", tmp_path / "c", max_bytes=1024
                )
            with pytest.raises(InsightError, match="视频超过下载大小上限"):
                await http.download_file(
                    "http://93.184.216.34/large", tmp_path / "d", max_bytes=128
                )
            assert not list(tmp_path.glob("*.part"))
        finally:
            await http.aclose()

    run(scenario())


def test_download_file_trusts_private_dns_only_for_explicit_call(tmp_path, monkeypatch):
    payload = b"\x00\x00\x00\x18ftypmp42trusted-video"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redirect":
            return httpx.Response(
                302, headers={"location": "http://127.0.0.1/secret.mp4"}
            )
        return httpx.Response(
            200,
            content=payload,
            headers={"content-type": "video/mp4", "content-length": str(len(payload))},
        )

    async def scenario():
        http = SafeHTTP(transport=_transport(handler))

        async def fake_resolve(host, port):
            assert host == "qq-media.example.com"
            return [ipaddress.ip_address("10.0.0.8")]

        monkeypatch.setattr(http, "_resolve_host", fake_resolve)
        try:
            with pytest.raises(InsightError, match="目标域名解析到内网或保留地址"):
                await http.download_file(
                    "https://qq-media.example.com/video.mp4",
                    tmp_path / "blocked",
                    max_bytes=1024,
                )
            info = await http.download_file(
                "https://qq-media.example.com/video.mp4",
                tmp_path / "allowed",
                max_bytes=1024,
                trust_private_dns=True,
            )
            assert info.path.read_bytes() == payload
            with pytest.raises(InsightError, match="拒绝访问内网或保留地址"):
                await http.download_file(
                    "http://127.0.0.1/video.mp4",
                    tmp_path / "literal",
                    max_bytes=1024,
                    trust_private_dns=True,
                )
            with pytest.raises(InsightError, match="本机或内网主机名"):
                await http.download_file(
                    "http://localhost/video.mp4",
                    tmp_path / "localhost",
                    max_bytes=1024,
                    trust_private_dns=True,
                )
            with pytest.raises(InsightError, match="拒绝访问内网或保留地址"):
                await http.download_file(
                    "https://qq-media.example.com/redirect",
                    tmp_path / "redirect",
                    max_bytes=1024,
                    trust_private_dns=True,
                )
            assert not list(tmp_path.glob("*.part"))
        finally:
            await http.aclose()

    run(scenario())


def test_download_file_timeout_is_readable_and_removes_partial(tmp_path):
    class StalledStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"01234567"
            await asyncio.sleep(5)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "video/mp4"},
            stream=StalledStream(),
        )

    async def scenario():
        http = SafeHTTP(
            transport=_transport(handler),
            request_timeout_sec=5.0,
            download_timeout_sec=0.05,
        )
        try:
            with pytest.raises(InsightError, match="视频下载超时"):
                await http.download_file(
                    "http://93.184.216.34/slow.mp4",
                    tmp_path / "slow",
                    max_bytes=1024,
                )
            assert not (tmp_path / "slow.mp4").exists()
            assert not list(tmp_path.glob("*.part"))
        finally:
            await http.aclose()

    run(scenario())


# -- local path validation -------------------------------------------------


def test_local_path_must_be_absolute_inside_roots_and_bounded(tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    clip = root / "clip.mp4"
    clip.write_bytes(b"0123456789")
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"0123456789")
    empty = root / "empty.mp4"
    empty.write_bytes(b"")
    folder = root / "folder"
    folder.mkdir()

    resolved = resolve_local_video(str(clip), [root], 100)
    assert resolved == clip.resolve()
    with pytest.raises(InsightError, match="必须是绝对路径"):
        resolve_local_video("clip.mp4", [root], 100)
    with pytest.raises(InsightError, match="不在允许读取的目录内"):
        resolve_local_video(str(outside), [root], 100)
    with pytest.raises(InsightError, match="超过"):
        resolve_local_video(str(clip), [root], 5)
    with pytest.raises(InsightError, match="本地文件为空"):
        resolve_local_video(str(empty), [root], 100)
    with pytest.raises(InsightError, match="不是文件"):
        resolve_local_video(str(folder), [root], 100)
    with pytest.raises(InsightError, match="不存在或无法访问"):
        resolve_local_video(str(root / "missing.mp4"), [root], 100)
    with pytest.raises(InsightError, match="未配置允许读取的本地目录"):
        resolve_local_video(str(clip), [], 100)


# -- Bilibili parsing ------------------------------------------------------


def test_extract_reference_supports_bv_av_short_and_page():
    bv = extract_reference("看这个 https://www.bilibili.com/video/BV1xx411c7mD/?p=2")
    assert bv is not None
    assert (bv.kind, bv.value, bv.page) == ("bvid", "BV1xx411c7mD", 2)

    av = extract_reference("av170001")
    assert av is not None
    assert (av.kind, av.value) == ("aid", "170001")

    short = extract_reference("分享 b23.tv/AbCd123")
    assert short is not None
    assert short.kind == "short"
    assert short.value == "https://b23.tv/AbCd123"

    assert extract_reference("没有视频编号") is None


def test_parse_bilibili_returns_metadata_and_selected_page_media():
    http = FakeBiliHTTP()

    async def scenario():
        result = await parse_bilibili(
            BiliReference(kind="bvid", value="BV1xx411c7mD", page=2), http
        )
        assert result["ok"] is True
        assert result["platform"] == "bilibili"
        assert result["bvid"] == "BV1xx411c7mD"
        assert result["aid"] == 170001
        assert result["title"] == "测试视频 标题"
        assert result["author"] == {"name": "测试UP主", "mid": 42}
        assert result["duration_sec"] == 125
        assert result["description"] == "这是测试简介。"
        assert result["page_count"] == 2
        assert result["selected_page"] == 2
        assert result["pages"][1] == {
            "page": 2,
            "part": "第二集",
            "duration_sec": 65,
            "cid": 222222,
        }
        assert result["url"] == "https://www.bilibili.com/video/BV1xx411c7mD/?p=2"
        assert result["media"]["direct_url"] == "https://upos-sz-mirror.example.com/video.mp4?deadline=1"
        assert result["media"]["quality_label"] == "480P"
        assert result["media"]["segment_count"] == 1
        assert result["media_error"] == ""
        assert len(http.urls) == 2
        assert "x/web-interface/view?bvid=BV1xx411c7mD" in http.urls[0]
        assert "cid=222222" in http.urls[1]
        assert "fnval=1" in http.urls[1]

    run(scenario())


def test_parse_bilibili_resolves_short_link_before_view():
    http = FakeBiliHTTP(resolved_url="https://www.bilibili.com/video/BV1xx411c7mD/?p=2")

    async def scenario():
        result = await parse_bilibili(
            BiliReference(kind="short", value="https://b23.tv/AbCd123"), http
        )
        assert http.resolved == ["https://b23.tv/AbCd123"]
        assert result["bvid"] == "BV1xx411c7mD"
        assert result["selected_page"] == 2
        assert "x/web-interface/view" in http.urls[0]
        assert "bvid=BV1xx411c7mD" in http.urls[0]

    run(scenario())


def test_parse_bilibili_readable_errors():
    async def scenario():
        with pytest.raises(InsightError, match="分P号 p=3 超出范围"):
            await parse_bilibili(
                BiliReference(kind="bvid", value="BV1xx411c7mD", page=3), FakeBiliHTTP()
            )

        rate_limited = FakeBiliHTTP(view_payload={"code": -412, "message": "请求被拦截"})
        with pytest.raises(InsightError, match="可能触发 B 站风控或限流"):
            await parse_bilibili(
                BiliReference(kind="bvid", value="BV1xx411c7mD"), rate_limited
            )

        bad = FakeBiliHTTP(view_payload={"code": 10001, "message": "啥都木有"})
        with pytest.raises(InsightError) as excinfo:
            await parse_bilibili(BiliReference(kind="bvid", value="BV1xx411c7mD"), bad)
        assert "B 站接口返回错误（code 10001）：啥都木有" in str(excinfo.value)

        broken = FakeBiliHTTP(view_payload={"code": 0, "data": "bad"})
        with pytest.raises(InsightError, match="B 站接口没有返回视频信息"):
            await parse_bilibili(BiliReference(kind="bvid", value="BV1xx411c7mD"), broken)

    run(scenario())


def test_parse_bilibili_keeps_metadata_when_playurl_fails():
    http = FakeBiliHTTP(play_payload={"code": -404, "message": "啥都木有"})

    async def scenario():
        result = await parse_bilibili(BiliReference(kind="bvid", value="BV1xx411c7mD"), http)
        assert result["ok"] is True
        assert result["title"] == "测试视频 标题"
        assert result["media"] is None
        assert "B 站播放地址接口返回错误（code -404）" in result["media_error"]

    run(scenario())


def test_parse_bilibili_rejects_multi_segment_media():
    payload = bilibili_play_payload()
    payload["data"]["durl"].append({"url": "https://upos-sz-mirror.example.com/part2.mp4", "length": 1})
    http = FakeBiliHTTP(play_payload=payload)

    async def scenario():
        result = await parse_bilibili(BiliReference(kind="bvid", value="BV1xx411c7mD"), http)
        assert result["media"] is None
        assert "多个 MP4 分片" in result["media_error"]

    run(scenario())


# -- source classification and platform dispatch ---------------------------


def test_classify_source_knows_direct_links_and_bilibili_forms():
    direct = classify_source(" https://cdn.example.com/a/video.mp4?token=abc ")
    assert direct.kind == "direct"
    assert direct.url == "https://cdn.example.com/a/video.mp4?token=abc"
    assert direct.label == "https://cdn.example.com/a/video.mp4"

    page = classify_source("分享 https://www.bilibili.com/video/BV1xx411c7mD/?p=2 看看吧")
    assert page.kind == "bilibili"
    assert page.reference is not None
    assert (page.reference.kind, page.reference.value, page.reference.page) == (
        "bvid",
        "BV1xx411c7mD",
        2,
    )
    assert page.label == "bilibili:BV1xx411c7mD P2"

    aid = classify_source("av170001")
    assert aid.reference is not None
    assert (aid.reference.kind, aid.reference.value) == ("aid", "170001")
    assert aid.label == "bilibili:av170001"

    short = classify_source("https://b23.tv/AbCd123")
    assert short.reference is not None
    assert short.reference.kind == "short"
    assert short.label == "bilibili:https://b23.tv/AbCd123"


def test_classify_source_errors_are_actionable():
    with pytest.raises(InsightError, match="暂不支持 HLS/DASH"):
        classify_source("https://cdn.example.com/live/play.m3u8")
    with pytest.raises(InsightError, match="未能从 B 站链接中识别视频编号"):
        classify_source("https://www.bilibili.com/bangumi/play/ep12345")
    with pytest.raises(InsightError, match="请提供可直接下载的视频链接"):
        classify_source("这里没有任何链接或编号")


def test_parse_link_input_dispatches_to_bilibili_and_rejects_other_sites():
    auth = FakeBiliHTTP()

    async def scenario():
        result = await parse_link_input("https://www.bilibili.com/video/BV1xx411c7mD/", auth)
        assert result["ok"] is True
        assert result["media"] is not None
        assert len(auth.urls) == 2

        with pytest.raises(InsightError, match="仅支持 B 站视频链接"):
            await parse_link_input("https://example.com/video/BV1xx411c7mD", auth)
        with pytest.raises(InsightError, match="未能从输入中识别 B 站视频编号"):
            await parse_link_input("https://www.bilibili.com/", auth)
        with pytest.raises(InsightError, match="仅支持 B 站视频链接"):
            await parse_link_input("https://example.com/watch?v=1", auth)

    run(scenario())


def test_resolve_source_for_direct_and_bilibili():
    async def scenario():
        direct_spec = classify_source("https://cdn.example.com/v.mp4")
        direct = await resolve_source(direct_spec, FakeBiliHTTP())
        assert direct.platform == "direct"
        assert direct.url == "https://cdn.example.com/v.mp4"
        assert direct.headers == {}
        assert direct.metadata == {"url": "https://cdn.example.com/v.mp4"}

        bili_spec = classify_source("BV1xx411c7mD")
        bili = await resolve_source(bili_spec, FakeBiliHTTP())
        assert bili.platform == "bilibili"
        assert bili.url == "https://upos-sz-mirror.example.com/video.mp4?deadline=1"
        assert bili.headers == {"Referer": "https://www.bilibili.com/"}
        assert bili.metadata["bvid"] == "BV1xx411c7mD"
        assert bili.metadata["title"] == "测试视频 标题"
        assert bili.metadata["author"] == "测试UP主"
        assert bili.metadata["quality_label"] == "480P"
        assert bili.metadata["page_url"] == "https://www.bilibili.com/video/BV1xx411c7mD/"

        no_media = FakeBiliHTTP(play_payload={"code": -404, "message": "啥都木有"})
        with pytest.raises(InsightError, match="无法获取 B 站视频直链"):
            await resolve_source(bili_spec, no_media)

    run(scenario())
