"""Readable error type shared by the Video Insight helper modules."""

from __future__ import annotations


class InsightError(Exception):
    """An error whose message is safe and useful to show to the LLM/user.

    Helpers must not put API keys, signed query strings or raw response bodies
    into these messages. Unexpected exceptions are logged separately and only
    reduced to a short, generic message for delivery.
    """

    def __init__(self, message: str):
        text = str(message).strip() or "未知错误"
        super().__init__(text)


class CredentialRequiredError(InsightError):
    """登录或 Cookie 等凭据不足的解析失败，对模型只显示中立说明。"""


class TaskRejected(InsightError):
    """Raised when the plugin cannot accept a new background task."""


class ParserWebError(Exception):
    """解析页面接口的可读错误，携带前端使用的错误码和 HTTP 状态码。"""

    def __init__(self, code: str, status_code: int = 400):
        super().__init__(code)
        self.code = code
        self.status_code = status_code
