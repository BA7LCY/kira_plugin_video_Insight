"""把 KiraAI 配置页面的平台表单转换为解析引擎的平台设置。

平台开关、不走代理的平台名单、平台 Cookie 和 11 个平台的高级项都是普通
表单控件；这里集中定义字段规格，负责把显示名映射回平台代码、校验取值并
组装成 `build_platform_nodes()` 接受的映射。配置有误时返回可读的中文
错误，由插件只禁用 parse_link，不影响视频理解。
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .parser_engine.platform_defaults import (
    COOKIE_PLATFORMS,
    DEFAULT_DISABLED_PLATFORMS,
    PLATFORM_DEFAULTS,
    PLATFORM_DISPLAY_NAMES,
)

PARSER_SECTION_KEY = "section_parser"
COOKIE_SECTION_KEY = "parser_cookies"
ADVANCED_SECTION_PREFIX = "parser_platform_"

# 配置页面选项顺序：与平台默认表一致，使用中文显示名。
PLATFORM_LABEL_OPTIONS: tuple[str, ...] = tuple(
    PLATFORM_DISPLAY_NAMES[code] for code in PLATFORM_DEFAULTS
)
DEFAULT_DISABLED_LABELS: tuple[str, ...] = tuple(
    PLATFORM_DISPLAY_NAMES[code] for code in DEFAULT_DISABLED_PLATFORMS
)
COOKIE_FIELD_NAMES: dict[str, str] = {
    code: f"{PLATFORM_DISPLAY_NAMES[code]} Cookie" for code in COOKIE_PLATFORMS
}

# 同时接受平台代码和中文显示名，方便手工改配置时仍能工作。
_PLATFORM_ALIASES: dict[str, str] = {}
for _code in PLATFORM_DEFAULTS:
    _PLATFORM_ALIASES[_code.casefold()] = _code
    _PLATFORM_ALIASES[PLATFORM_DISPLAY_NAMES[_code].casefold()] = _code

_INTEGER_RE = re.compile(r"[+-]?\d+")
_TRUE_WORDS = frozenset({"true", "1", "yes", "on"})
_FALSE_WORDS = frozenset({"false", "0", "no", "off"})


@dataclass(frozen=True)
class FieldSpec:
    """一个平台高级项在表单里的字段规格。"""

    key: str
    label: str
    kind: str
    options: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None


_BILIBILI_VIDEO_QUALITIES = (
    "_360P",
    "_480P",
    "_720P",
    "_1080P",
    "_1080P_PLUS",
    "_1080P_60",
    "_4K",
    "HDR",
    "DOLBY",
    "_8K",
    "AI_REPAIR",
)
_DOUYIN_VIDEO_QUALITIES = ("auto", "720", "1080")
_WECHAT_VIDEO_QUALITIES = ("270", "480", "720", "1080")
_AVC_HEV_CODECS = ("AVC", "HEV")
_AVC_AV1_HEV_CODECS = ("AVC", "AV1", "HEV")
_XIAOHEIHE_VIDEO_MODES = ("none", "first", "all")
_METUBE_VIDEO_QUALITIES = (
    "best",
    "worst",
    "2160",
    "1440",
    "1080",
    "720",
    "480",
    "360",
    "240",
)
_METUBE_VIDEO_CODECS = ("auto", "h264", "h265", "av1", "vp9")
_METUBE_VIDEO_FORMATS = ("mp4", "any", "ios")

# 只有解析器实际读取、会影响 parse_link 结果或下载的字段才放到这里。
PLATFORM_FIELD_SPECS: dict[str, tuple[FieldSpec, ...]] = {
    "bilibili": (
        FieldSpec(
            "video_quality", "视频画质", "choice", options=_BILIBILI_VIDEO_QUALITIES
        ),
        FieldSpec(
            "video_codec_list",
            "优先视频编码",
            "multi",
            options=_AVC_AV1_HEV_CODECS,
        ),
        FieldSpec("block_pcdn", "避开 PCDN/MCDN 节点", "switch"),
    ),
    "douyin": (
        FieldSpec(
            "video_quality", "清晰度上限", "choice", options=_DOUYIN_VIDEO_QUALITIES
        ),
    ),
    "xiaohongshu": (
        FieldSpec("video_codec_list", "优先视频编码", "multi", options=_AVC_HEV_CODECS),
    ),
    "xiaoheihe": (
        FieldSpec("show_body_text", "正文单独返回为文本", "switch"),
        FieldSpec("use_original_image", "取原图", "switch"),
        FieldSpec("mixed_layout", "图文混合排版", "switch"),
        FieldSpec(
            "video_send_mode",
            "视频保留方式",
            "choice",
            options=_XIAOHEIHE_VIDEO_MODES,
        ),
    ),
    "zhihu": (FieldSpec("card_text_limit", "正文最大字数", "integer", minimum=0),),
    "wechat_article": (
        FieldSpec("show_cover", "包含文章封面", "switch"),
        FieldSpec(
            "video_quality", "清晰度上限", "choice", options=_WECHAT_VIDEO_QUALITIES
        ),
    ),
    "qzone": (FieldSpec("send_blue_links", "附带外链标题和地址", "switch"),),
    "allcpp": (
        FieldSpec("show_work_content", "显示图文正文", "switch"),
        FieldSpec("text_max_length", "图文正文最大字数", "integer", minimum=0),
    ),
    "pixiv": (FieldSpec("max_page", "漫画最多解析页数", "integer", minimum=0),),
    "metube": (
        FieldSpec("metube_url", "MeTube 服务地址", "text"),
        FieldSpec(
            "video_quality", "清晰度上限", "choice", options=_METUBE_VIDEO_QUALITIES
        ),
        FieldSpec("video_codec", "目标编码", "choice", options=_METUBE_VIDEO_CODECS),
        FieldSpec(
            "video_format", "目标文件格式", "choice", options=_METUBE_VIDEO_FORMATS
        ),
        FieldSpec(
            "wait_timeout",
            "最长等待秒数",
            "integer",
            minimum=60,
            maximum=3600,
        ),
        FieldSpec("delete_after_fetch", "取回后删除 MeTube 记录", "switch"),
    ),
    "tiktok": (
        FieldSpec("video_codec_list", "优先视频编码", "multi", options=_AVC_HEV_CODECS),
    ),
}

# 页面里平台高级选项分组的顺序（与上方字典一致）。
ADVANCED_SECTION_ORDER: tuple[str, ...] = tuple(PLATFORM_FIELD_SPECS)


def platform_section_key(code: str) -> str:
    """返回某平台高级选项在配置字典里的分组键。"""

    return f"{ADVANCED_SECTION_PREFIX}{code}"


def platform_section_title(code: str) -> str:
    """返回某平台高级选项在配置页面里的分组标题。"""

    return f"{PLATFORM_DISPLAY_NAMES[code]}高级选项"


def _integer_range_text(spec: FieldSpec) -> str:
    if spec.minimum is not None and spec.maximum is not None:
        return f"可填 {spec.minimum}-{spec.maximum} 的整数"
    if spec.minimum is not None:
        return f"可填不小于 {spec.minimum} 的整数"
    if spec.maximum is not None:
        return f"可填不大于 {spec.maximum} 的整数"
    return "必须是整数"


def _parse_integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and _INTEGER_RE.fullmatch(value.strip()):
        return int(value.strip())
    return None


def _read_field_value(
    section_label: str,
    spec: FieldSpec,
    raw: Any,
    default: Any,
    errors: list[str],
) -> Any:
    """读取并校验一个平台高级项；出错时记录原因并返回默认值。"""

    context = f"“{section_label}”里的“{spec.label}”"
    # 空白单值视为没填，使用默认值；0、False 和空列表不算空白。
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default

    if spec.kind == "choice":
        if not isinstance(raw, str):
            errors.append(
                f"{context}必须是文本，只能是：{'、'.join(spec.options)}；当前值无法识别。"
            )
            return default
        value = raw.strip()
        if value not in spec.options:
            errors.append(
                f"{context}填了“{value}”，只能是：{'、'.join(spec.options)}。"
            )
            return default
        return value

    if spec.kind == "multi":
        if not isinstance(raw, (list, tuple)):
            errors.append(
                f"{context}必须是多选列表，只能从：{'、'.join(spec.options)} 里选择；"
                "当前值无法识别。"
            )
            return default
        selected: list[str] = []
        invalid: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                invalid.append(str(item))
                continue
            cleaned = item.strip()
            if not cleaned:
                continue
            if cleaned not in spec.options:
                invalid.append(cleaned)
                continue
            if cleaned not in selected:
                selected.append(cleaned)
        if invalid:
            errors.append(
                f"{context}里有不支持的取值：{'、'.join(invalid)}；"
                f"只能选择：{'、'.join(spec.options)}。"
            )
            return default
        if not selected:
            errors.append(
                f"{context}至少要选择一项，可选项：{'、'.join(spec.options)}。"
            )
            return default
        return selected

    if spec.kind == "switch":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, int) and raw in (0, 1):
            return bool(raw)
        if isinstance(raw, str):
            lowered = raw.strip().lower()
            if lowered in _TRUE_WORDS:
                return True
            if lowered in _FALSE_WORDS:
                return False
        errors.append(f"{context}只能是开启或关闭（true / false）；当前值无法识别。")
        return default

    if spec.kind == "integer":
        parsed = _parse_integer(raw)
        if parsed is None:
            errors.append(
                f"{context}必须是整数（{_integer_range_text(spec)}）；当前值无法识别。"
            )
            return default
        if (spec.minimum is not None and parsed < spec.minimum) or (
            spec.maximum is not None and parsed > spec.maximum
        ):
            errors.append(
                f"{context}填了 {parsed}，超出范围（{_integer_range_text(spec)}）。"
            )
            return default
        return parsed

    if spec.kind == "text":
        if not isinstance(raw, str):
            errors.append(f"{context}必须是文本；当前值无法识别。")
            return default
        value = raw.strip()
        if spec.key == "metube_url":
            parsed_url = urlsplit(value)
            if (
                parsed_url.scheme.lower() not in ("http", "https")
                or not parsed_url.netloc
            ):
                errors.append(
                    f"{context}必须是以 http:// 或 https:// 开头并包含主机名的地址，"
                    "例如 http://127.0.0.1:8081；当前值无法使用。"
                )
                return default
        return value

    errors.append(f"{context}的类型不受支持，已使用默认值。")
    return default


def _read_platform_selection(
    section: Mapping[str, Any],
    key: str,
    label: str,
    default_codes: tuple[str, ...],
    errors: list[str],
) -> set[str]:
    """读取一个平台多选列表，返回平台代码集合。"""

    raw = section.get(key)
    if raw is None or raw == "":
        return set(default_codes)
    if not isinstance(raw, (list, tuple)):
        errors.append(
            f'“{label}”必须是多选列表（例如 ["B站", "抖音"]）；'
            "当前值无法识别，请重新在配置页面选择。"
        )
        return set(default_codes)

    codes: set[str] = set()
    unknown: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            unknown.append(str(item))
            continue
        cleaned = item.strip()
        if not cleaned:
            continue
        code = _PLATFORM_ALIASES.get(cleaned.casefold())
        if code is None:
            unknown.append(cleaned)
        else:
            codes.add(code)
    if unknown:
        errors.append(
            f"“{label}”里有无法识别的平台：{'、'.join(dict.fromkeys(unknown))}；"
            "请使用配置页面列表里的平台名。"
        )
    return codes


def _read_cookies(cfg: Mapping[str, Any], errors: list[str]) -> dict[str, str]:
    raw_section = cfg.get(COOKIE_SECTION_KEY)
    if raw_section is None:
        return {}
    if not isinstance(raw_section, Mapping):
        errors.append("“平台 Cookie”分组的格式不对，请重置该分组后重新填写。")
        return {}

    cookies: dict[str, str] = {}
    for code in COOKIE_PLATFORMS:
        value = raw_section.get(code)
        if value is None:
            continue
        field_name = COOKIE_FIELD_NAMES[code]
        if not isinstance(value, str):
            errors.append(
                f"“平台 Cookie”里的“{field_name}”必须是文本；请重新粘贴 Cookie。"
            )
            continue
        cleaned = value.strip()
        if cleaned:
            cookies[code] = cleaned
    return cookies


def _read_advanced_fields(
    cfg: Mapping[str, Any], errors: list[str]
) -> dict[str, dict[str, Any]]:
    advanced: dict[str, dict[str, Any]] = {}
    for code in ADVANCED_SECTION_ORDER:
        section_label = platform_section_title(code)
        raw_section = cfg.get(platform_section_key(code))
        if raw_section is None:
            raw_section = {}
        elif not isinstance(raw_section, Mapping):
            errors.append(f"“{section_label}”分组的格式不对，请重置该分组后重新填写。")
            raw_section = {}

        values: dict[str, Any] = {}
        for spec in PLATFORM_FIELD_SPECS[code]:
            default = copy.deepcopy(PLATFORM_DEFAULTS[code][spec.key])
            values[spec.key] = _read_field_value(
                section_label,
                spec,
                raw_section.get(spec.key),
                default,
                errors,
            )
        advanced[code] = values
    return advanced


def build_parser_platform_settings(
    cfg: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], str]:
    """把配置字典转换成解析引擎的平台映射，并返回可读错误。

    返回值的第二项为空字符串表示成功；否则第一项是空字典，插件会只禁用
    parse_link，并把错误作为“解析器配置有误：...”显示出来。
    """

    if cfg is None:
        cfg = {}
    if not isinstance(cfg, Mapping):
        return {}, "插件配置的格式不对，无法读取平台设置，请重置插件配置后重新填写。"

    errors: list[str] = []
    raw_parser = cfg.get(PARSER_SECTION_KEY)
    if raw_parser is None:
        parser_section: Mapping[str, Any] = {}
    elif isinstance(raw_parser, Mapping):
        parser_section = raw_parser
    else:
        errors.append("“链接解析”分组的格式不对，请重置该分组后重新填写。")
        parser_section = {}

    disabled = _read_platform_selection(
        parser_section,
        "disabled_platforms",
        "关闭的平台",
        DEFAULT_DISABLED_PLATFORMS,
        errors,
    )
    no_proxy = _read_platform_selection(
        parser_section,
        "no_proxy_platforms",
        "不走代理的平台",
        (),
        errors,
    )
    cookies = _read_cookies(cfg, errors)
    advanced = _read_advanced_fields(cfg, errors)

    if errors:
        return {}, "；".join(errors)

    settings: dict[str, Any] = {}
    for code in PLATFORM_DEFAULTS:
        item: dict[str, Any] = {"enable": code not in disabled}
        if code in no_proxy:
            item["use_proxy"] = False
        if code in cookies:
            item["cookies"] = cookies[code]
        if code in advanced:
            item.update(advanced[code])
        settings[code] = item
    return settings, ""


def default_platform_settings() -> dict[str, Any]:
    """返回全新的一份默认平台设置，供 Settings 默认值和测试使用。"""

    settings, _ = build_parser_platform_settings({})
    return settings


__all__ = [
    "ADVANCED_SECTION_ORDER",
    "ADVANCED_SECTION_PREFIX",
    "COOKIE_FIELD_NAMES",
    "COOKIE_SECTION_KEY",
    "DEFAULT_DISABLED_LABELS",
    "PARSER_SECTION_KEY",
    "PLATFORM_FIELD_SPECS",
    "PLATFORM_LABEL_OPTIONS",
    "FieldSpec",
    "build_parser_platform_settings",
    "default_platform_settings",
    "platform_section_key",
    "platform_section_title",
]
