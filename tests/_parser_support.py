"""解析器离线测试用的轻量 aiohttp 假对象。"""

from __future__ import annotations

import json as json_module
from collections import deque
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from aiohttp import ClientResponseError

from video_insight_plugin.core.parser_engine.config import (
    CollectionConfig,
    PluginConfig,
    build_parser_config,
)


class FakeHeaders(dict[str, str]):
    """响应头；额外提供 aiohttp 响应头使用的 getall。"""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        super().__init__(values or {})
        self._all: dict[str, list[str]] = {
            key.lower(): [value] for key, value in self.items()
        }

    def getall(self, key: str, default: Any = None) -> list[str] | Any:
        return self._all.get(key.lower(), default if default is not None else [])


class FakeContent:
    """按固定块大小返回响应体内容。"""

    def __init__(self, body: bytes) -> None:
        self.body = body

    async def iter_chunked(self, size: int):
        step = max(1, size)
        for offset in range(0, len(self.body), step):
            yield self.body[offset : offset + step]


class FakeResponse:
    """支持 async with、text()、json() 与流式读取的假响应。"""

    def __init__(
        self,
        *,
        status: int = 200,
        text: str | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        charset: str = "utf-8",
        reason: str = "OK",
    ) -> None:
        if json is not None and text is None:
            text = json_module.dumps(json, ensure_ascii=False)
        body = (text or "").encode(charset)
        self.status = status
        self.reason = reason
        self.headers = FakeHeaders(headers)
        self.charset = charset
        self._text = text or ""
        self._json = json
        self.content = FakeContent(body)

    async def text(self, *args: Any, **kwargs: Any) -> str:
        return self._text

    async def json(self, *args: Any, **kwargs: Any) -> Any:
        if self._json is not None:
            return self._json
        return json_module.loads(self._text)

    async def read(self) -> bytes:
        return self.content.body

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise ClientResponseError(
                None,
                (),
                status=self.status,
                message=self.reason,
            )

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


class _FakeRequest:
    def __init__(
        self, session: "FakeSession", method: str, url: str, kwargs: dict[str, Any]
    ) -> None:
        self._session = session
        self._method = method
        self._url = url
        self._kwargs = kwargs

    async def __aenter__(self) -> FakeResponse:
        return self._session._next(self._method, self._url, self._kwargs)

    async def __aexit__(self, *args: object) -> bool:
        return False

    def __await__(self):
        return self.__aenter__().__await__()


class FakeSession:
    """按顺序返回预设响应并记录调用的假 ClientSession。"""

    def __init__(self, responses: Iterable[FakeResponse | BaseException] = ()) -> None:
        self.responses = deque(responses)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.closed = False

    def _next(self, method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        self.calls.append((method, str(url), kwargs))
        if not self.responses:
            raise AssertionError(f"unexpected request: {method} {url}")
        response = self.responses.popleft()
        if isinstance(response, BaseException):
            raise response
        return response

    def get(self, url: str, **kwargs: Any) -> _FakeRequest:
        return _FakeRequest(self, "GET", url, kwargs)

    def post(self, url: str, **kwargs: Any) -> _FakeRequest:
        return _FakeRequest(self, "POST", url, kwargs)

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeRequest:
        return _FakeRequest(self, method, url, kwargs)

    async def close(self) -> None:
        self.closed = True


def make_engine_config(
    tmp_path: Path,
    platform_settings: dict[str, dict[str, Any]] | None = None,
    *,
    max_comments: int = 0,
    max_size: int | None = None,
    max_duration: float | None = None,
    context: Any = None,
) -> PluginConfig:
    """按测试需要构造解析引擎配置；默认关闭评论请求。"""

    config = PluginConfig(
        data_dir=tmp_path / "parser-engine",
        parser=build_parser_config(platform_settings or {}),
        collection=CollectionConfig(max_comments=max_comments),
    )
    if max_size is not None:
        config.max_size = max_size
    if max_duration is not None:
        config.max_duration = max_duration
    if context is not None:
        config.context = context
    return config
