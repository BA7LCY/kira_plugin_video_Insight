"""凭据类解析失败的中立提示与日志脱敏测试。"""

from __future__ import annotations

from typing import Any

import pytest

from video_insight_plugin.core.errors import CredentialRequiredError
from video_insight_plugin.core.parse_feedback import (
    LINK_UNAVAILABLE_ERROR,
    LINK_UNAVAILABLE_NOTICE,
    LINK_UNAVAILABLE_TOOL_ERROR,
    SEND_LINK_UNAVAILABLE_GUIDANCE,
    is_credential_failure,
    is_neutral_link_unavailable,
    link_unavailable_notification_guidance,
    log_credential_failure,
)
from video_insight_plugin.core.parser_engine.exception import (
    LoginRequiredError,
    ParseException,
    UnsupportedLinkError,
    VerificationRequiredError,
)


class _RecordingLogger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message: str, *args: Any) -> None:
        self.warnings.append(message % args)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (CredentialRequiredError("需要登录"), True),
        (LoginRequiredError("视频号解析需要配置 Cookie"), True),
        (ParseException("接口要求 Cookie"), True),
        (ParseException("请先登录"), True),
        (ParseException("请先登陆"), True),
        (ParseException("需要登入"), True),
        (ParseException("凭据已过期"), True),
        (ParseException("平台未启用或不存在: x"), False),
        (ParseException("解析失败"), False),
        (VerificationRequiredError("需要完成验证码验证"), False),
        (UnsupportedLinkError("未匹配到支持的解析器"), False),
        (RuntimeError("请先登录"), False),
    ],
)
def test_is_credential_failure_classifies_login_and_cookie_errors(
    error: BaseException, expected: bool
) -> None:
    assert is_credential_failure(error) is expected


def test_neutral_texts_avoid_configuration_details_and_suggestions() -> None:
    assert LINK_UNAVAILABLE_ERROR == f"链接解析失败：{LINK_UNAVAILABLE_NOTICE}"
    assert is_neutral_link_unavailable(LINK_UNAVAILABLE_NOTICE)
    assert is_neutral_link_unavailable(LINK_UNAVAILABLE_ERROR)
    assert not is_neutral_link_unavailable("链接解析失败：平台未启用")

    video_guidance = link_unavailable_notification_guidance("视频")
    audio_guidance = link_unavailable_notification_guidance("音频")
    texts = (
        LINK_UNAVAILABLE_TOOL_ERROR,
        SEND_LINK_UNAVAILABLE_GUIDANCE,
        video_guidance,
        audio_guidance,
    )
    for text in texts:
        assert "链接暂时打不开" in text
        assert "请只用一句自然的话" in text
        assert "不要解释登录、账号或后台设置" in text
        assert "不要主动提供其他替代方式" in text
        for forbidden in (
            "腾讯元宝",
            "Cookie",
            "cookie",
            "yuanbao.tencent.com",
            "插件配置",
            "录屏",
            "口述",
        ):
            assert forbidden not in text
    assert "不要声称已经发出媒体" in SEND_LINK_UNAVAILABLE_GUIDANCE
    assert "不要编造字段里没有的原因或状态" in SEND_LINK_UNAVAILABLE_GUIDANCE
    assert "不要在本轮调用工具、重复提交发送任务或重发媒体" in (
        SEND_LINK_UNAVAILABLE_GUIDANCE
    )
    assert "不要编造视频内容" in video_guidance
    assert "不要编造音频内容" in audio_guidance
    assert "不要在本轮调用工具或重发媒体" in video_guidance
    assert "不要在本轮调用工具或重发媒体" in audio_guidance


def test_log_credential_failure_redacts_values_and_truncates_detail() -> None:
    error = LoginRequiredError(
        "视频号解析需要配置「腾讯元宝」Cookie：\n"
        "Cookie: SESSDATA=topsecret; bili_jct=abc123\n"
        "请求 https://example.test/v?token=tok123&sig=sig456 失败\n"
        "Authorization: Bearer fakesecret\n"
        "token=qwerty\n" + "长" * 600
    )
    logger = _RecordingLogger()
    log_credential_failure(error, logger=logger, context="parse_link")

    assert len(logger.warnings) == 1
    text = logger.warnings[0]
    assert text.startswith(
        "Video Insight hid a credential parse failure (parse_link): "
        "LoginRequiredError: "
    )
    for secret in (
        "topsecret",
        "abc123",
        "tok123",
        "sig456",
        "fakesecret",
        "qwerty",
    ):
        assert secret not in text
    assert "腾讯元宝" in text
    assert "<已隐藏>" in text
    assert "长" * 501 not in text
    assert "\n" not in text

    log_credential_failure(error, logger=None, context="parse_link")
