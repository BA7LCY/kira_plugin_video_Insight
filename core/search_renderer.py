"""搜索候选卡片的 Blitz 渲染入口与封面诊断。

上游 astrbot_plugin_parser v2.4.2 的搜索渲染器位于 parser_engine/renderer，
这里保留本插件原有的封面失败分阶段诊断工具，并把渲染工作交给上游 Blitz 实现。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .parser_engine.renderer import SearchCandidateRenderer

_THUMBNAIL_STAGE_ORDER = (
    "no_thumbnail",
    "safe_http",
    "download",
    "decode",
    "render",
    "write",
    "send",
)


def host_from_url(url: str) -> str:
    """只返回链接主机名，不把路径或查询串写入诊断。"""
    try:
        return urlsplit(str(url or "").strip()).hostname or ""
    except ValueError:
        return ""


def sanitize_thumbnail_reason(value: object, *, limit: int = 240) -> str:
    """清理封面错误文本里的链接凭据/查询串，并按字符数截断。"""
    text = " ".join(str(value or "").split())
    if not text:
        return "未知错误"

    def _strip_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        scheme = raw.split(":", 1)[0]
        host = host_from_url(raw)
        return f"{scheme}://{host or '[已隐藏]'}/…"

    text = re.sub(r"https?://[^\s<>\"']+", _strip_url, text)
    text = re.sub(r"([?&][^=\s&]+)=([^\s&]*)", r"\1=…", text)
    if len(text) > limit:
        text = text[: max(1, limit - 1)].rstrip() + "…"
    return text


class ThumbnailLoadError(Exception):
    """封面加载失败的分阶段错误，供诊断汇总使用。"""

    def __init__(self, stage: str, reason: str, *, host: str = "") -> None:
        self.stage = str(stage or "download")
        self.reason = sanitize_thumbnail_reason(reason)
        self.host = str(host or "").strip()
        super().__init__(self.reason)


@dataclass(slots=True)
class SearchCardDiagnostics:
    """一次搜索候选图处理的封面与发送诊断汇总。"""

    candidate_count: int = 0
    covers_loaded: int = 0
    covers_failed: int = 0
    stage_counts: dict[str, int] = field(default_factory=dict)
    first_error: str = ""
    hosts: list[str] = field(default_factory=list)

    def record_cover_failure(
        self, stage: str, reason: object, *, host: str = ""
    ) -> None:
        self.covers_failed += 1
        self.record_failure(stage, reason, host=host)

    def record_failure(self, stage: str, reason: object, *, host: str = "") -> None:
        stage_key = str(stage or "unknown")
        clean_reason = sanitize_thumbnail_reason(reason)
        self.stage_counts[stage_key] = self.stage_counts.get(stage_key, 0) + 1
        if not self.first_error:
            self.first_error = f"{stage_key}: {clean_reason}"
        host_text = str(host or "").strip()
        if host_text and host_text not in self.hosts:
            self.hosts.append(host_text)

    @property
    def has_failures(self) -> bool:
        return bool(self.stage_counts)

    def format_summary(self, *, card_status: str = "not_sent") -> str:
        ordered = [
            stage for stage in _THUMBNAIL_STAGE_ORDER if stage in self.stage_counts
        ]
        ordered.extend(
            sorted(
                stage
                for stage in self.stage_counts
                if stage not in _THUMBNAIL_STAGE_ORDER
            )
        )
        stages = (
            ",".join(f"{stage}={self.stage_counts[stage]}" for stage in ordered)
            or "none"
        )
        hosts = ",".join(self.hosts) or "-"
        return (
            f"covers={self.covers_loaded}/{self.candidate_count} "
            f"covers_loaded={self.covers_loaded} covers_failed={self.covers_failed} "
            f"stages={stages} first_error={self.first_error or '-'} "
            f"hosts={hosts} card={card_status}"
        )


__all__ = [
    "SearchCandidateRenderer",
    "SearchCardDiagnostics",
    "ThumbnailLoadError",
    "host_from_url",
    "sanitize_thumbnail_reason",
]
