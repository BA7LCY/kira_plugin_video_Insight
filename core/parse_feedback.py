"""登录/Cookie 类解析失败的中立文案与日志脱敏。"""

from __future__ import annotations

import re
from typing import Any

from .errors import CredentialRequiredError
from .parser_engine.exception import (
    LoginRequiredError,
    ParseException,
    VerificationRequiredError,
)

LINK_UNAVAILABLE_NOTICE = "这个链接暂时打不开，没法查看里面的内容。"
LINK_UNAVAILABLE_ERROR = f"链接解析失败：{LINK_UNAVAILABLE_NOTICE}"
LINK_UNAVAILABLE_TOOL_ERROR = (
    f"{LINK_UNAVAILABLE_ERROR} "
    "请只用一句自然的话告诉用户这个链接暂时打不开，"
    "不要解释登录、账号或后台设置，也不要主动提供其他替代方式。"
)
SEND_LINK_UNAVAILABLE_GUIDANCE = (
    "后台媒体发送任务最终失败。本次失败是链接暂时打不开："
    "请只用一句自然的话告诉用户链接打不开、没法查看里面的内容，"
    "不要解释登录、账号或后台设置，也不要主动提供其他替代方式。"
    "不要声称已经发出媒体；不要编造字段里没有的原因或状态。"
    "不要在本轮调用工具、重复提交发送任务或重发媒体。"
)
_CREDENTIAL_TEXT_RE = re.compile(r"cookie|登[录陆入]|凭据", re.IGNORECASE)
_SECRET_HEADER_RE = re.compile(
    r"(?i)\b(set-cookie|cookie|authorization)\s*[:=]\s*[^\r\n]+"
)
_SECRET_QUERY_RE = re.compile(
    r"(?i)([?&](?:token|access_token|sig|signature|key|expires|auth|code|"
    r"sessionid|sessdata|bili_jct|dedeuserid)=)[^&\s]+"
)
_SECRET_VALUE_RE = re.compile(
    r"(?i)\b(sessdata|bili_jct|dedeuserid|sessionid|access_token|token)\s*=\s*"
    r"[^;\s&]+"
)


def is_credential_failure(exc: BaseException) -> bool:
    """判断解析失败是否属于登录/Cookie 等凭据类。"""
    if isinstance(exc, CredentialRequiredError):
        return True
    if isinstance(exc, VerificationRequiredError):
        return False
    if isinstance(exc, LoginRequiredError):
        return True
    if isinstance(exc, ParseException):
        return bool(_CREDENTIAL_TEXT_RE.search(str(exc)))
    return False


def is_neutral_link_unavailable(text: str) -> bool:
    """判断错误文本是否已经换成中立的打不开说明。"""
    return LINK_UNAVAILABLE_NOTICE in text


def link_unavailable_notification_guidance(media_noun: str) -> str:
    """构造后台理解失败的临时提示，避免模型转述登录或配置要求。"""
    return (
        "任务失败。请只用一句自然的话告诉用户这个链接暂时打不开，"
        "没法查看里面的内容，不要解释登录、账号或后台设置，"
        "也不要主动提供其他替代方式。"
        f"不要编造{media_noun}内容；不要在本轮调用工具或重发媒体。"
    )


def _sanitized_log_detail(exc: BaseException) -> str:
    text = str(exc)
    text = _SECRET_HEADER_RE.sub(r"\1: <已隐藏>", text)
    text = _SECRET_QUERY_RE.sub(r"\1<已隐藏>", text)
    text = _SECRET_VALUE_RE.sub(r"\1=<已隐藏>", text)
    return " ".join(text.split())[:500]


def log_credential_failure(
    exc: BaseException, *, logger: Any, context: str
) -> None:
    """把凭据类解析失败的原始详情脱敏后写入插件日志。"""
    if logger is None:
        return
    logger.warning(
        "Video Insight hid a credential parse failure (%s): %s: %s",
        context,
        type(exc).__name__,
        _sanitized_log_detail(exc),
    )
