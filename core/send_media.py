"""parse_link 媒体异步发送所需的纯逻辑（不依赖 KiraAI 或 AstrBot 运行时）。

这里只处理“要发送哪些媒体类型”的校验与说明，以及把解析结果里的原始媒体类型
映射为发送类型；下载在 parse_media，聊天发送在 main.py。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

SEND_MEDIA_KINDS: tuple[str, ...] = ("video", "image", "audio", "file")
SEND_MEDIA_LABELS: dict[str, str] = {
    "video": "视频",
    "image": "图片",
    "audio": "音频",
    "file": "文件",
}
_RAW_KIND_TO_SEND_KIND: dict[str, str] = {
    "video": "video",
    "image": "image",
    "graphics": "image",
    "audio": "audio",
    "file": "file",
}
_SEND_MEDIA_ERROR = (
    "参数 send_media 只能填 video、image、audio、file 中的一种或多种，"
    '例如 ["video"] 表示发送视频。'
)


def send_kind_for_media_kind(raw_kind: Any) -> str:
    """把解析结果的原始媒体类型映射成发送类型；不支持发送的类型返回空串。"""
    return _RAW_KIND_TO_SEND_KIND.get(str(raw_kind or "").strip().lower(), "")


def describe_send_media(kinds: Iterable[str]) -> str:
    """把发送类型列表转成给人和模型看的中文说明。"""
    if isinstance(kinds, str):
        kinds = [kinds]
    labels: list[str] = []
    for kind in kinds:
        key = str(kind or "").strip().lower()
        label = SEND_MEDIA_LABELS.get(key, key)
        if label and label not in labels:
            labels.append(label)
    return "、".join(labels)


def normalize_send_media(value: Any) -> tuple[list[str], str]:
    """把工具参数 send_media 规范为去重后的发送类型列表，返回 (类型列表, 错误文字)。

    省略、None、空字符串或空列表表示只解析不发送。除了真正的列表，也兼容模型偶尔
    把列表写成 JSON 字符串或逗号分隔字符串的情况。
    """
    if value is None:
        return [], ""
    items: Any = value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return [], ""
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                return [], _SEND_MEDIA_ERROR
            if not isinstance(parsed, list):
                return [], _SEND_MEDIA_ERROR
            items = parsed
        else:
            for separator in ("，", ";", "；"):
                raw = raw.replace(separator, ",")
            items = raw.split(",")
    if not isinstance(items, (list, tuple)):
        return [], _SEND_MEDIA_ERROR
    kinds: list[str] = []
    for item in items:
        if not isinstance(item, str):
            return [], _SEND_MEDIA_ERROR
        kind = item.strip().lower()
        if kind not in SEND_MEDIA_KINDS:
            return [], _SEND_MEDIA_ERROR
        if kind not in kinds:
            kinds.append(kind)
    return kinds, ""


__all__ = [
    "SEND_MEDIA_KINDS",
    "SEND_MEDIA_LABELS",
    "describe_send_media",
    "normalize_send_media",
    "send_kind_for_media_kind",
]
