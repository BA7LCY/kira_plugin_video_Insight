"""QQ OneBot 视频直发的协议端辅助。

这里只做平台识别、OneBot 请求组装、超时与失败的归类，不导入 KiraAI
运行时模块；发出历史、日志和去重由插件入口处理。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

QQ_VIDEO_SENT = "sent"
QQ_VIDEO_FAILED = "failed"
QQ_VIDEO_UNCONFIRMED = "unconfirmed"

_MAX_DETAIL_CHARS = 300


@dataclass(frozen=True)
class QQVideoTarget:
    """已经确认可直发的 QQ OneBot 视频目标和协议端客户端。"""

    client: Any
    action: str
    target_field: str
    target_id: int


@dataclass(frozen=True)
class QQVideoOutcome:
    """一次协议端视频发送的归类结果。"""

    status: str
    detail: str = ""
    message_id: str | None = None
    error_type: str = ""


def _clip(text: str) -> str:
    value = " ".join(str(text).split())
    if len(value) <= _MAX_DETAIL_CHARS:
        return value
    return value[: _MAX_DETAIL_CHARS - 1] + "…"


def _response_detail(response: Any) -> str:
    if isinstance(response, dict):
        parts: list[str] = []
        for key in ("status", "retcode", "message", "wording"):
            value = response.get(key)
            if value not in (None, "", False):
                parts.append(str(value))
        if parts:
            return _clip("；".join(parts))
    return _clip(repr(response))


def _is_timeout_error(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    text = str(exc).lower()
    return "timeout" in text or "超时" in text


def resolve_qq_video_target(
    adapter: Any,
    *,
    session_type: str,
    session_id: str,
) -> QQVideoTarget | None:
    """在适配器属于 QQ OneBot 且客户端可用时返回直发目标。

    Args:
        adapter: KiraAI 的适配器对象，不要求具体类型。
        session_type: 目标类型，群聊为 gm，私聊为 dm。
        session_id: 群号或 QQ 号。

    Returns:
        QQVideoTarget，或 None 表示应回退现有的发送链。
    """
    info = getattr(adapter, "info", None)
    platform = str(getattr(info, "platform", "") or "").strip().lower()
    if platform != "qq":
        return None
    if session_type not in {"gm", "dm"}:
        return None
    try:
        target_id = int(str(session_id or "").strip())
    except (TypeError, ValueError):
        return None
    getter = getattr(adapter, "get_client", None)
    if not callable(getter):
        return None
    try:
        client = getter()
    # 协议端适配器可能抛出任意异常；拿不到客户端时回退宿主发送链。
    except Exception:  # noqa: BLE001
        return None
    if client is None or not callable(getattr(client, "send_action", None)):
        return None
    if session_type == "gm":
        return QQVideoTarget(client, "send_group_msg", "group_id", target_id)
    return QQVideoTarget(client, "send_private_msg", "user_id", target_id)


async def send_qq_video(
    target: QQVideoTarget,
    path: Path,
    *,
    timeout: float,
) -> QQVideoOutcome:
    """通过 QQ OneBot 协议端发送一个本地视频文件。

    Args:
        target: resolve_qq_video_target 返回的目标。
        path: 本地视频文件路径。
        timeout: 等待协议端回执的最长秒数。

    Returns:
        归类为 sent、failed 或 unconfirmed 的结果。
    """
    payload = {
        target.target_field: target.target_id,
        "message": [
            {
                "type": "video",
                "data": {"file": str(path), "name": path.name},
            }
        ],
    }
    try:
        response = await target.client.send_action(
            target.action, payload, timeout=float(timeout)
        )
    except TimeoutError as exc:
        return QQVideoOutcome(
            status=QQ_VIDEO_UNCONFIRMED,
            detail=_clip(str(exc) or f"请求 {target.action} 超时"),
            error_type=type(exc).__name__,
        )
    # 协议端调用可能抛出各类连接异常；超时记为未确认，其余记为失败。
    except Exception as exc:  # noqa: BLE001
        if _is_timeout_error(exc):
            return QQVideoOutcome(
                status=QQ_VIDEO_UNCONFIRMED,
                detail=_clip(str(exc) or "协议端请求超时"),
                error_type=type(exc).__name__,
            )
        return QQVideoOutcome(
            status=QQ_VIDEO_FAILED,
            detail=_clip(f"{type(exc).__name__}: {exc}"),
            error_type=type(exc).__name__,
        )

    if not isinstance(response, dict) or response.get("status") != "ok":
        return QQVideoOutcome(
            status=QQ_VIDEO_FAILED,
            detail=_response_detail(response),
            error_type="ResponseError",
        )
    data = response.get("data")
    message_id = data.get("message_id") if isinstance(data, dict) else None
    return QQVideoOutcome(
        status=QQ_VIDEO_SENT,
        message_id=str(message_id) if message_id is not None else None,
    )


__all__ = [
    "QQ_VIDEO_FAILED",
    "QQ_VIDEO_SENT",
    "QQ_VIDEO_UNCONFIRMED",
    "QQVideoOutcome",
    "QQVideoTarget",
    "resolve_qq_video_target",
    "send_qq_video",
]
