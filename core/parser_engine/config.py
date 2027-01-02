"""解析引擎的配置类型（不依赖 KiraAI 或 AstrBot）。

本文件以 astrbot_plugin_parser v2.4.6 的 core/config.py 为蓝本改写：
保留解析器实际读取的字段与行为，并去掉对 AstrBot 配置对象和路径工具的依赖。
数据目录、临时目录都由插件通过参数传入，必须位于插件数据目录内。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from .compat import logger
from .platform_defaults import LOGIN_TYPES, PLATFORM_DEFAULTS


class ParserConfigError(ValueError):
    """平台设置有问题时抛出，消息可直接展示给使用者。"""


# ParserItem 支持读取的字段，与上游 core/config.py 的注解保持一致。
_PARSER_ITEM_FIELDS: frozenset[str] = frozenset(
    {
        "__template_key",
        "enable",
        "use_proxy",
        "cookies",
        "user_agent",
        "login_type",
        "use_original_image",
        "video_codec_list",
        "video_quality",
        "video_codec",
        "video_format",
        "block_pcdn",
        "metube_url",
        "wait_timeout",
        "delete_after_fetch",
        "nsfw",
        "api_id",
        "api_hash",
        "allow_private",
        "respect_single_param",
        "steam_api_key",
        "download_source",
        "unpack_scene",
    }
)

# 平台模板里实际出现的字段；新增平台字段时由 platform_defaults.py 引入。
_ALL_TEMPLATE_KEYS: frozenset[str] = frozenset().union(
    *(set(values) for values in PLATFORM_DEFAULTS.values())
)
_ALLOWED_OVERRIDE_FIELDS: frozenset[str] = (
    _PARSER_ITEM_FIELDS | _ALL_TEMPLATE_KEYS
) - {"__template_key"}

# 覆盖项的期望类型（JSON 反序列化后的 Python 类型）。
_OVERRIDE_TYPES: dict[str, str] = {
    "enable": "bool",
    "use_proxy": "bool",
    "cookies": "str",
    "use_original_image": "bool",
    "video_codec_list": "list[str]",
    "video_quality": "str",
    "video_codec": "str",
    "video_format": "str",
    "block_pcdn": "bool",
    "metube_url": "str",
    "wait_timeout": "int",
    "delete_after_fetch": "bool",
    "nsfw": "str",
    "user_agent": "str",
    "login_type": "str",
    "api_id": "str",
    "api_hash": "str",
    "allow_private": "bool",
    "respect_single_param": "bool",
    "steam_api_key": "str",
    "download_source": "bool",
    "unpack_scene": "bool",
}

_TYPE_LABELS = {
    "bool": "true 或 false",
    "str": "字符串",
    "int": "整数",
    "list[str]": "字符串列表，例如 [\"AVC\", \"AV1\"]",
}


def _check_override_type(platform: str, key: str, value: Any) -> None:
    expected = _OVERRIDE_TYPES.get(key)
    if expected is None:
        return
    if expected == "bool":
        valid = isinstance(value, bool)
    elif expected == "str":
        valid = isinstance(value, str)
    elif expected == "int":
        valid = isinstance(value, int) and not isinstance(value, bool)
    else:  # list[str]
        valid = isinstance(value, list) and all(isinstance(v, str) for v in value)
    if not valid:
        label = _TYPE_LABELS[expected]
        raise ParserConfigError(
            f"平台 {platform} 的 {key} 类型不对：需要{label}，实际是 {value!r}"
        )


class ParserItem:
    """单个平台的解析器配置，行为对齐上游的 ParserItem。

    已声明但模板中缺失的字段返回 None（上游就是如此）；真正的未知字段会抛
    AttributeError，方便尽早发现平台实现读错配置名。
    """

    __slots__ = ("_data",)

    def __init__(self, data: Mapping[str, Any]) -> None:
        object.__setattr__(self, "_data", dict(data))

    @property
    def name(self) -> str:
        return str(self._data.get("__template_key", ""))

    def __getattr__(self, key: str) -> Any:
        if key not in _PARSER_ITEM_FIELDS:
            raise AttributeError(key)
        return self._data.get(key)

    def __setattr__(self, key: str, value: Any) -> None:
        if key in _PARSER_ITEM_FIELDS:
            self._data[key] = value
            return
        object.__setattr__(self, key, value)

    def raw_data(self) -> dict[str, Any]:
        """返回平台配置副本，供 WebUI 判断可配置项。"""
        return dict(self._data)

    def __repr__(self) -> str:
        return f"ParserItem({self._data!r})"


class ParserConfig:
    """按平台名索引的 ParserItem 集合。"""

    def __init__(self, nodes: list[Mapping[str, Any]]) -> None:
        self._nodes: dict[str, ParserItem] = {}
        for node in nodes:
            key = node.get("__template_key")
            if not key:
                logger.warning("[node] miss __template_key, skipped")
                continue
            if not isinstance(key, str):
                logger.warning("[node] invalid __template_key, skipped")
                continue
            if key in self._nodes:
                logger.warning("[node] %s duplicated, covered", key)
            self._nodes[key] = ParserItem(node)

    def __getattr__(self, name: str) -> ParserItem:
        if name in self._nodes:
            return self._nodes[name]
        raise AttributeError(name)

    def __iter__(self):
        return iter(self._nodes.values())

    def keys(self):
        return self._nodes.keys()

    def items(self):
        return self._nodes.items()

    def platforms(self) -> list[str]:
        return list(self._nodes.keys())

    def enabled_platforms(self) -> list[str]:
        return [k for k, v in self._nodes.items() if getattr(v, "enable", True)]


@dataclass
class ParseRules:
    """解析规则字段；本插件只开放主动工具，这些字段保留用于兼容上游代码。"""

    whitelist: list[str] = field(default_factory=list)
    blacklist: list[str] = field(default_factory=list)
    arbiter: bool = True
    require_at_in_group: bool = False
    enable_reply_parse: bool = False
    search_card_fallback: bool = True
    debounce_interval: int = 300


@dataclass
class CollectionConfig:
    """解析和搜索时向平台请求的评论与候选数量。"""

    max_comments: int = 5
    fetch_comment_replies: bool = False
    search_count: int = 18


@dataclass
class SendConfig:
    """发送相关字段；本插件不发送解析卡片，但卡片渲染会读取单页高度上限。"""

    single_media_mode: str = "smart"
    attach_images: bool = False
    card_page_height: int = 5000
    markdown_threshold: int = 5000
    forward_threshold: int = 2
    forward_batch_size: int = 20
    show_download_fail_tip: bool = True
    recall_results: bool = True


@dataclass
class TranslateConfig:
    """Configure translation support retained from the upstream parser."""

    enable: bool = False
    card_auto: bool = True
    target_language: str = "zh"
    foreign_ratio: float = 0.5
    provider_id: str = ""
    timeout: int = 60
    max_concurrency: int = 4
    max_input_chars: int = 18000


@dataclass
class NetworkConfig:
    """网络请求超时、重试与代理。"""

    common_timeout: float = 15.0
    download_timeout: float = 280.0
    download_retry_times: int = 1
    source_max_size: int = 90
    source_max_minute: int = 15
    # 未配置代理时必须是 None：Pixiv 等上游解析器会把代理直接传给
    # httpx.AsyncClient，传空字符串会报 "Unknown scheme for proxy URL"。
    proxy: str | None = None


def _default_timezone() -> tzinfo:
    # Windows 上缺少 tzdata 时 ZoneInfo 会失败，此时退回固定 UTC+8，
    # 避免因为时区数据缺失而导致整个解析引擎无法初始化。
    try:
        return ZoneInfo("Asia/Shanghai")
    except Exception:
        return timezone(timedelta(hours=8), "Asia/Shanghai")


class PluginConfig:
    """解析引擎需要的全部配置。

    与原插件不同，这里不读取任何宿主框架状态：
    * 数据目录由 KiraAI 插件的 data_dir 传入；
    * 平台启停和 Cookie 的持久化由调用方通过可选回调完成，没有回调时只改内存；
    * context 固定由调用方传入（当前为 None），用于兼容 QQ 空间解析器的可选读取。
    """

    _plugin_name = "astrbot_plugin_parser"

    def __init__(
        self,
        *,
        data_dir: Path,
        parser: ParserConfig,
        temp_dir: Path | None = None,
        cookie_dir: Path | None = None,
        context: Any = None,
        network: NetworkConfig | None = None,
        rules: ParseRules | None = None,
        collection: CollectionConfig | None = None,
        send: SendConfig | None = None,
        translate: TranslateConfig | None = None,
        max_duration: float | None = None,
        max_size: int | None = None,
        timezone_info: tzinfo | None = None,
        plugin_dir: Path | None = None,
        sample_file: Path | None = None,
        on_login_type_changed: Callable[[str, str], None] | None = None,
        on_cookies_changed: Callable[[str, str], None] | None = None,
        on_platform_enabled_changed: Callable[[str, bool], None] | None = None,
    ) -> None:
        self.context = context
        self.admins_id: list[str] = []
        self.emoji_cdn = (
            "https://cdn.jsdelivr.net/npm/emoji-datasource-facebook@14.0.0/img/facebook/64/"
        )
        self.emoji_style = "FACEBOOK"
        self.network = network or NetworkConfig()
        self.max_duration = float(
            max_duration
            if max_duration is not None
            else self.network.source_max_minute * 60
        )
        self.max_size = int(
            max_size
            if max_size is not None
            else self.network.source_max_size * 1024 * 1024
        )
        self.result_ttl = 900

        self.data_dir = Path(data_dir)
        # config.py 位于插件根/core/parser_engine/，默认插件根是上两级目录。
        self.plugin_dir = (
            Path(plugin_dir)
            if plugin_dir
            else Path(__file__).resolve().parents[2]
        )
        self.temp_dir = Path(temp_dir) if temp_dir else self.data_dir / "tmp"
        self.cookie_dir = Path(cookie_dir) if cookie_dir else self.data_dir / "cookies"
        for directory in (self.data_dir, self.temp_dir, self.cookie_dir):
            directory.mkdir(parents=True, exist_ok=True)

        self.timezone = timezone_info or _default_timezone()
        self.parser = parser
        self.rules = rules or ParseRules()
        self.collection = collection or CollectionConfig()
        self.send = send or SendConfig()
        self.translate = translate or TranslateConfig()
        self._on_login_type_changed = on_login_type_changed
        self._on_cookies_changed = on_cookies_changed
        self._on_platform_enabled_changed = on_platform_enabled_changed

        # Blitz 卡片和主题资源都位于插件根目录下。
        resource_dir = self.plugin_dir / "resources"
        self.sample_file = (
            Path(sample_file)
            if sample_file is not None
            else self.plugin_dir / "tests" / "parsers" / "cases.toml"
        )
        self.resource_dir = resource_dir
        self.logo_dir = self.plugin_dir / "views" / "parser" / "logos"
        self.video_button_path = resource_dir / "media_button.png"
        self.font_path = resource_dir / "HYSongYunLangHeiW-1.ttf"

    def get_cookies(self, platform: str) -> str:
        """读取平台 Cookie 请求头文本。"""
        return getattr(self.parser, platform).cookies or ""

    def set_cookies(
        self, platform: str, cookies: str, *, expected: str | None = None
    ) -> bool:
        """替换平台 Cookie，并在提供了持久化回调时通知调用方保存。"""
        item = getattr(self.parser, platform)
        previous = item.cookies
        if expected is not None and (previous or "") != expected:
            return False
        item.cookies = cookies
        callback = self._on_cookies_changed
        if callback is not None:
            try:
                callback(platform, cookies)
            except Exception:
                item.cookies = previous
                raise
        return True

    def set_login_type(self, platform: str, login_type: str) -> None:
        """先保存再更新内存，写入失败时保留原登录方式。"""
        if login_type not in LOGIN_TYPES.get(platform, ()):
            raise ParserConfigError("平台不支持该登录方式")
        item = getattr(self.parser, platform)
        if self._on_login_type_changed is not None:
            self._on_login_type_changed(platform, login_type)
        item.login_type = login_type

    def notify_platform_enabled(self, platform: str, enabled: bool) -> None:
        """通知调用方保存平台启停；没有回调时只保留内存状态。"""
        callback = self._on_platform_enabled_changed
        if callback is not None:
            callback(platform, enabled)

    def save_config(self) -> None:
        """整份配置的保存由宿主页面负责；本方法只保留上游调用兼容。"""
        return None

    def add_blacklist(self, umo: str) -> None:
        if umo not in self.rules.blacklist:
            self.rules.blacklist.append(umo)

    def remove_blacklist(self, umo: str) -> None:
        if umo in self.rules.blacklist:
            self.rules.blacklist.remove(umo)


def build_platform_nodes(
    platform_settings: Mapping[str, Any] | None = None, *, proxy: str | None = None
) -> list[dict[str, Any]]:
    """根据内置默认值和用户覆盖项生成平台节点。

    覆盖项只接受已存在的平台代码和字段名，类型必须正确；出错时抛
    ParserConfigError，由插件在启动时转成可读提示。
    """
    if platform_settings is None:
        platform_settings = {}
    if not isinstance(platform_settings, Mapping):
        raise ParserConfigError("平台设置格式不对：必须按“平台代码 → 设置”的格式填写")
    unknown = sorted(set(platform_settings) - set(PLATFORM_DEFAULTS))
    if unknown:
        raise ParserConfigError(
            "平台设置里有不存在的平台代码：" + "、".join(str(k) for k in unknown)
        )

    proxy = (proxy or "").strip()
    nodes: list[dict[str, Any]] = []
    for name, defaults in PLATFORM_DEFAULTS.items():
        node = copy.deepcopy(defaults)
        node["__template_key"] = name
        override = platform_settings.get(name)
        if override is None:
            override = {}
        if not isinstance(override, Mapping):
            raise ParserConfigError(
                f"平台 {name} 的设置格式不对：必须是“字段 → 值”的格式"
            )
        for key, value in override.items():
            if key not in _ALLOWED_OVERRIDE_FIELDS:
                raise ParserConfigError(f"平台 {name} 不支持配置项 {key}")
            _check_override_type(name, key, value)
            node[key] = copy.deepcopy(value)
        # 用户填了代理时，默认让所有启用平台走代理；仍可在单个平台里
        # 显式写 use_proxy=false 排除。
        if proxy and "use_proxy" not in override:
            node["use_proxy"] = True
        nodes.append(node)
    return nodes


def build_parser_config(
    platform_settings: Mapping[str, Any] | None = None, *, proxy: str | None = None
) -> ParserConfig:
    return ParserConfig(build_platform_nodes(platform_settings, proxy=proxy))


__all__ = [
    "CollectionConfig",
    "NetworkConfig",
    "ParseRules",
    "ParserConfig",
    "ParserConfigError",
    "ParserItem",
    "PluginConfig",
    "SendConfig",
    "build_parser_config",
    "build_platform_nodes",
]
