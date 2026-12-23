"""解析引擎的宿主兼容层。

上游 astrbot_plugin_parser 代码直接使用 Python 3.12+ 的 asyncio.timeout、
asyncio.timeout_at、enum.StrEnum 以及 PEP 695 泛型和 type 别名，
本插件不再提供 Python 3.10/3.11 的回退实现。
这个模块只保留日志代理：把解析引擎的日志转接到 KiraAI 插件的 logger。
"""

from __future__ import annotations

import logging
from typing import Any


class _LoggerProxy:
    """Forward parser log calls to an injected standard logging.Logger.

    The upstream parser code uses printf-style logging arguments, which the
    standard logging module and KiraAI's logger both support.  When no sink is
    installed (for example in unit tests), a namespaced standard logger is used.
    """

    __slots__ = ("_name", "_sink")

    def __init__(self, name: str) -> None:
        self._name = name
        self._sink: Any = None

    def set_sink(self, sink: Any) -> None:
        """Install the logger supplied by the host plugin."""
        self._sink = sink

    def _emit(self, level: str, message: Any, *args: Any, **kwargs: Any) -> None:
        sink = self._sink if self._sink is not None else logging.getLogger(self._name)
        method = getattr(sink, level, None)
        if method is None:
            fallback_level = "error" if level in {"exception", "critical"} else "info"
            method = getattr(sink, fallback_level)
        if isinstance(sink, logging.Logger):
            method(message, *args, **kwargs)
            return
        # Best-effort printf formatting for non-standard logger objects.
        try:
            text = str(message) % args if args else str(message)
        except Exception:
            text = " ".join([str(message), *(str(arg) for arg in args)])
        if level == "exception":
            try:
                method(text, exc_info=True)
            except TypeError:
                method(text)
        else:
            method(text)

    def debug(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("debug", message, *args, **kwargs)

    def info(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("info", message, *args, **kwargs)

    def warning(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("warning", message, *args, **kwargs)

    def error(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("error", message, *args, **kwargs)

    def exception(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("exception", message, *args, **kwargs)

    def critical(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("critical", message, *args, **kwargs)


logger = _LoggerProxy("video_insight.parser_engine")


def set_logger_sink(sink: Any) -> None:
    """Route parser logs to the host logger (called from the plugin entry point)."""
    logger.set_sink(sink)


__all__ = ["logger", "set_logger_sink"]
