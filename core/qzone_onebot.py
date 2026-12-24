"""为 QQ 空间解析提供宿主 OneBot 适配器的只读 Cookie 接入。

本模块不导入 KiraAI 或 AstrBot。调用方传入返回宿主适配器列表的函数，适配器只需提供
info.platform 与 get_client()，客户端只需提供 send_action()；缺能力、异常和超时都由
上游 QZoneApiClient.load_onebot_cookies 静默回退到手动 Cookie。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable, Iterable


class _OneBotClient:
    """把 KiraAI 的 send_action 包装成上游需要的 get_cookies(domain=...) 调用。"""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def get_cookies(self, *, domain: str) -> Any:
        action = getattr(self._client, "send_action", None)
        if not callable(action):
            raise RuntimeError("QQ adapter client cannot send OneBot actions")
        response = await action("get_cookies", {"domain": domain})
        if not isinstance(response, dict):
            return None
        data = response.get("data")
        if isinstance(data, dict):
            return data
        if "cookies" in response:
            return response
        return None


class _OneBotPlatform:
    """供 QQ 空间解析识别的 OneBot 平台对象，只实现取 Cookie 所需接口。"""

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    def meta(self) -> Any:
        return SimpleNamespace(name="aiocqhttp")

    def get_client(self) -> _OneBotClient:
        client = self._adapter.get_client()
        if client is None:
            raise RuntimeError("QQ adapter has no connected client")
        return _OneBotClient(client)


class _PlatformManager:
    """按宿主适配器列表动态生成 QQ 平台对象，不在创建时缓存客户端。"""

    def __init__(self, adapters: Callable[[], Iterable[Any]]) -> None:
        self._adapters = adapters

    @property
    def platform_insts(self) -> list[_OneBotPlatform]:
        try:
            adapters = list(self._adapters())
        except Exception:
            return []
        platforms: list[_OneBotPlatform] = []
        for adapter in adapters:
            info = getattr(adapter, "info", None)
            platform = str(getattr(info, "platform", "") or "").strip().lower()
            if platform != "qq":
                continue
            if not callable(getattr(adapter, "get_client", None)):
                continue
            platforms.append(_OneBotPlatform(adapter))
        return platforms


class QZoneOneBotContext:
    """供解析引擎 context 参数使用的宿主上下文；没有适配器时列表为空。"""

    def __init__(self, adapters: Callable[[], Iterable[Any]]) -> None:
        self.platform_manager = _PlatformManager(adapters)


def build_qzone_context(
    adapters: Callable[[], Iterable[Any]],
) -> QZoneOneBotContext:
    """创建供 QZoneApiClient 读取 OneBot Cookie 的鸭子类型上下文。"""
    return QZoneOneBotContext(adapters)


__all__ = ["QZoneOneBotContext", "build_qzone_context"]
