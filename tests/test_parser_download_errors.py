"""下载错误链：传输层异常要变成可读原因，且不泄露直链。"""

from __future__ import annotations

import asyncio

import pytest

from video_insight_plugin.core.parser_engine.downloaders.common import download_http
from video_insight_plugin.core.parser_engine.exception import (
    ContentUnavailableError,
    DownloadException,
    IncompleteDownloadError,
)

URL = "https://cdn.example.test/private/video.mp4?token=secret-token"


class _HttpStatusError(Exception):
    """模拟带 HTTP 状态的第三方响应异常。"""

    def __init__(self, status: int) -> None:
        super().__init__(f"{status} for {URL}")
        self.status = status


class ReadTimeout(Exception):
    """模拟类名含 Timeout 的第三方超时异常。"""


@pytest.mark.parametrize(
    ("error_factory", "retryable", "expected"),
    [
        (TimeoutError, (TimeoutError,), "下载超时，请稍后重试"),
        (
            lambda: ReadTimeout(f"connect timeout for {URL}"),
            (ReadTimeout,),
            "下载超时，请稍后重试",
        ),
        (
            lambda: _HttpStatusError(403),
            (_HttpStatusError,),
            "服务器返回 HTTP 403，下载失败",
        ),
        (
            lambda: IncompleteDownloadError(3, 8),
            (IncompleteDownloadError,),
            "媒体下载不完整（已接收 3/8 字节）",
        ),
        (
            lambda: ContentUnavailableError("Invalid media URL"),
            (),
            "媒体链接格式无效",
        ),
        (
            lambda: ContentUnavailableError("Media URL is unavailable"),
            (),
            "媒体地址不可用（服务器返回 404 或 410）",
        ),
        (
            lambda: RuntimeError(f"connection reset for {URL}"),
            (RuntimeError,),
            "下载连接中断或网络异常，请稍后重试",
        ),
    ],
)
def test_download_http_maps_failures_to_readable_messages(
    tmp_path, error_factory, retryable, expected
):
    async def scenario():
        async def transfer(url, path):
            del url, path
            raise error_factory()

        with pytest.raises(DownloadException) as caught:
            await download_http(
                URL,
                tmp_path,
                transfer,
                retries=0,
                retryable_errors=retryable,
                max_size=1024,
            )
        return str(caught.value), sorted(path.name for path in tmp_path.iterdir())

    message, leftovers = asyncio.run(scenario())

    assert message == expected
    assert "secret-token" not in message
    assert "cdn.example.test" not in message
    assert leftovers == []
