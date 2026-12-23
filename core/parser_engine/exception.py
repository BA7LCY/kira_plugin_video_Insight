"""Define the plugin's exception types."""


class UnsupportedLinkError(ValueError):
    """No enabled parser matched the submitted input."""


class ParseException(Exception):
    """异常基类"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class LoginRequiredError(ParseException):
    """The platform requires valid credentials to access the content."""


class VerificationRequiredError(ParseException):
    """The platform requires interactive verification to access the content."""


class ContentUnavailableError(ParseException):
    """The requested content is unavailable on the platform."""


class TipException(ParseException):
    """提示异常"""

    pass


class DownloadException(ParseException):
    """下载异常"""

    def __init__(self, message: str | None = None):
        super().__init__(message or "媒体下载失败")


class DownloadLimitException(DownloadException):
    """下载超过限制异常"""

    pass


class SizeLimitException(DownloadLimitException):
    """下载大小超过限制异常"""

    def __init__(self):
        super().__init__("媒体大小超过配置限制，取消下载")


class DurationLimitException(DownloadLimitException):
    """下载时长超过限制异常"""

    def __init__(self):
        super().__init__("媒体时长超过配置限制，取消下载")


class ZeroSizeException(DownloadException):
    """下载大小为 0 异常"""

    def __init__(self):
        super().__init__("媒体大小为 0, 取消下载")


class RedirectException(DownloadException):
    """下载重定向异常"""

    def __init__(self):
        super().__init__("媒体链接重定向时出现异常")


class IncompleteDownloadError(DownloadException):
    """下载响应在声明的长度之前结束。"""

    def __init__(self, received: int, expected: int):
        super().__init__(f"媒体下载不完整（已接收 {received}/{expected} 字节）")


class HttpStatusError(ParseException):
    """媒体地址返回了不可重试的 HTTP 状态。"""

    def __init__(self, status: int):
        super().__init__(f"媒体地址返回 HTTP {status}")
        self.status = status


class RetryableHttpError(HttpStatusError):
    """媒体地址返回了可重试的 HTTP 状态。"""


class RangeResponseError(DownloadException):
    """服务器分段响应的范围无法与请求对应。"""

    def __init__(self, message: str = "服务器返回的分段响应范围无效"):
        super().__init__(message)
