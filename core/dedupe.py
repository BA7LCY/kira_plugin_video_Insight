"""同会话、同动作、同链接的短期调用去重。

语义参考 astrbot_plugin_parser 的 Debouncer（AGPL-3.0）：
处理中的请求先占位，成功后记录保护时间，失败或取消立即释放。
这里只按会话、动作和链接文字判断，不计算资源指纹，也不写入磁盘。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Hashable

CLAIM_ALLOWED = "allowed"
CLAIM_ACTIVE = "active"
CLAIM_RECENT = "recent"


class RecentCallDeduper:
    """暂时拦截相同调用；状态只保存在内存里。"""

    def __init__(
        self,
        window_sec: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # 配置为 0 时完全关闭；负数按 0 处理。
        self.window_sec = max(0.0, float(window_sec))
        self._clock = clock
        self._active: set[Hashable] = set()
        self._recent: dict[Hashable, float] = {}

    def claim(self, key: Hashable | None) -> str:
        """尝试为一次调用占位。

        Args:
            key: 由调用方组合的去重键；None 表示这次不参与去重。

        Returns:
            allowed 表示可以执行；active 表示相同调用正在处理；
            recent 表示相同调用在保护时间内已经成功。
        """
        if key is None or self.window_sec <= 0:
            return CLAIM_ALLOWED
        now = self._clock()
        self._prune(now)
        if key in self._active:
            return CLAIM_ACTIVE
        if key in self._recent:
            return CLAIM_RECENT
        self._active.add(key)
        return CLAIM_ALLOWED

    def finish(self, key: Hashable | None, *, success: bool) -> None:
        """结束占位；只有成功时才写入保护时间。"""
        if key is None or self.window_sec <= 0:
            return
        if key not in self._active:
            return
        self._active.discard(key)
        if success:
            self._recent[key] = self._clock()

    def clear(self) -> None:
        """清空所有占位和成功记录。"""
        self._active.clear()
        self._recent.clear()

    def _prune(self, now: float) -> None:
        window = self.window_sec
        expired = [
            key for key, timestamp in self._recent.items() if now - timestamp >= window
        ]
        for key in expired:
            self._recent.pop(key, None)
