"""Video-source classification and Bilibili public-API helpers.

video_understand accepts either a directly downloadable video URL or a
Bilibili page reference.  parse_link is handled by core.parser_engine; the
Bilibili-only helpers here normalize input for video_understanding and
supplement a missing direct link when parse_link runs in parse-only mode.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import Any

from .bilibili import BiliReference, parse_bilibili
from .bilibili import extract_reference as extract_bili_reference
from .errors import InsightError
from .security import clean_text, safe_url_label, validate_url_syntax

_URL_RE = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%-]+", re.IGNORECASE)
_TRAILING_SOFT = ".,;:!?"
_TRAILING_CJK = "。，；：！？）】》”’、"
_PLATFORM_PARSERS = {"bilibili": parse_bilibili}
_BILIBILI_SHORT_HOSTS = frozenset({"b23.tv", "bili2233.cn"})


@dataclass(frozen=True)
class SourceSpec:
    """A validated video source before any network access."""

    kind: str
    url: str = ""
    reference: BiliReference | None = None
    label: str = ""
    platform: str = ""


@dataclass(frozen=True)
class ResolvedSource:
    """A downloadable video plus safe metadata for facts and logs.

    metadata never contains the signed CDN URL; only the page URL and public
    video fields are kept for injection into the completion notice.
    """

    url: str
    headers: dict[str, str]
    platform: str
    label: str
    title: str
    metadata: dict[str, Any]


def _strip_trailing_punctuation(url: str) -> str:
    pairs = {")": "(", "]": "[", "}": "{"}
    while url:
        last = url[-1]
        if last in _TRAILING_SOFT or last in _TRAILING_CJK:
            url = url[:-1]
            continue
        if last in pairs and url.count(pairs[last]) < url.count(last):
            url = url[:-1]
            continue
        break
    return url


def first_url(text: str) -> str:
    """Return the first http(s) URL found in text, trimmed of chat punctuation."""
    if not isinstance(text, str):
        return ""
    match = _URL_RE.search(text)
    if not match:
        return ""
    return _strip_trailing_punctuation(match.group(0))


def _clean_input(raw: Any) -> str:
    if not isinstance(raw, str):
        raise InsightError("链接必须是字符串")
    text, _ = clean_text(raw, 8192)
    if not text:
        raise InsightError("链接不能为空")
    return text


def is_bilibili_host(host: str | None) -> bool:
    normalized = (host or "").lower().rstrip(".")
    if not normalized:
        return False
    return (
        normalized == "bilibili.com"
        or normalized.endswith(".bilibili.com")
        or normalized in _BILIBILI_SHORT_HOSTS
    )


def _is_short_host(host: str | None) -> bool:
    return (host or "").lower().rstrip(".") in _BILIBILI_SHORT_HOSTS


def _unsupported_stream_link(url: str) -> bool:
    path = urllib.parse.urlsplit(url).path.lower()
    return path.endswith(".m3u8") or path.endswith(".mpd")


def classify_source(raw: str) -> SourceSpec:
    """Classify tool input synchronously; raises readable InsightError."""
    text = _clean_input(raw)
    url = first_url(text)
    reference: BiliReference | None = None
    if url:
        url = validate_url_syntax(url)
        host = urllib.parse.urlsplit(url).hostname
        if is_bilibili_host(host):
            if _is_short_host(host):
                reference = extract_bili_reference(url)
            else:
                reference = extract_bili_reference(text) or extract_bili_reference(url)
            if reference is None:
                raise InsightError(
                    "未能从 B 站链接中识别视频编号（支持 BV 号、av 号和 b23.tv 短链）"
                )
        else:
            if _unsupported_stream_link(url):
                raise InsightError(
                    "暂不支持 HLS/DASH 播放列表链接，请提供可直接下载的 MP4 等视频直链"
                )
            return SourceSpec(kind="direct", url=url, label=safe_url_label(url, 200))
    else:
        reference = extract_bili_reference(text)
        if reference is None:
            raise InsightError(
                "请提供可直接下载的视频链接（http/https），或 B 站 BV 号、av 号、b23.tv 短链"
            )
    if reference.kind == "short":
        label = "bilibili:" + safe_url_label(reference.value, 180)
    elif reference.kind == "bvid":
        label = "bilibili:" + reference.value
    else:
        label = "bilibili:av" + reference.value
    if reference.page > 1:
        label += f" P{reference.page}"
    return SourceSpec(
        kind="bilibili",
        url=url,
        reference=reference,
        label=label[:200],
    )


def extract_bilibili_reference(raw: str) -> BiliReference:
    """Extract a Bilibili reference for parse_link, rejecting other platforms."""
    text = _clean_input(raw)
    url = first_url(text)
    if url:
        url = validate_url_syntax(url)
        host = urllib.parse.urlsplit(url).hostname
        if not is_bilibili_host(host):
            raise InsightError(
                "B 站直链补全工具仅支持 B 站视频链接（BV 号、av 号或 b23.tv 短链）"
            )
        reference = extract_bili_reference(url)
    else:
        reference = extract_bili_reference(text)
    if reference is None:
        raise InsightError(
            "未能从输入中识别 B 站视频编号；请提供 BV 号、av 号、b23.tv 短链或 B 站视频页链接"
        )
    return reference


async def parse_link_input(raw: str, http: Any) -> dict[str, Any]:
    """Run the Bilibili-only compatibility parser (video_understand and link supplementation)."""
    reference = extract_bilibili_reference(raw)
    parser = _PLATFORM_PARSERS.get("bilibili")
    if parser is None:
        raise InsightError("当前没有可用的 B 站解析器")
    return await parser(reference, http)


async def resolve_source(spec: SourceSpec, http: Any) -> ResolvedSource:
    """Turn a validated SourceSpec into a downloadable URL and safe metadata."""
    if spec.kind == "direct":
        url = validate_url_syntax(spec.url)
        return ResolvedSource(
            url=url,
            headers={},
            platform="direct",
            label=spec.label or safe_url_label(url, 200),
            title="",
            metadata={"url": safe_url_label(url, 200)},
        )
    if spec.kind != "bilibili" or spec.reference is None:
        raise InsightError("不支持的视频来源类型")
    public = await parse_bilibili(spec.reference, http)
    media = public.get("media")
    if not isinstance(media, dict):
        reason, _ = clean_text(public.get("media_error"), 300)
        detail = f"：{reason}" if reason else ""
        raise InsightError(
            f"无法获取 B 站视频直链{detail}。可先用 parse_link 查看视频信息"
        )
    direct = media.get("direct_url")
    if not isinstance(direct, str) or not direct:
        raise InsightError("B 站播放地址接口没有返回可用的 MP4 直链")
    direct = validate_url_syntax(direct)
    headers: dict[str, str] = {}
    referer = media.get("referer")
    if isinstance(referer, str) and referer:
        try:
            headers["Referer"] = validate_url_syntax(referer)
        except InsightError:
            headers["Referer"] = "https://www.bilibili.com/"
    owner = public.get("author") if isinstance(public.get("author"), dict) else {}
    title, _ = clean_text(public.get("title"), 200)
    metadata = {
        "bvid": public.get("bvid", ""),
        "aid": public.get("aid", 0),
        "title": title,
        "author": owner.get("name", ""),
        "duration_sec": public.get("duration_sec", 0),
        "description": public.get("description", ""),
        "description_truncated": public.get("description_truncated", False),
        "selected_page": public.get("selected_page", 1),
        "page_count": public.get("page_count", 1),
        "page_url": public.get("url", ""),
        "quality": media.get("quality", 0),
        "quality_label": media.get("quality_label", ""),
    }
    return ResolvedSource(
        url=direct,
        headers=headers,
        platform="bilibili",
        label=spec.label[:200],
        title=title,
        metadata=metadata,
    )


async def classify_video_source(raw: str, parser: Any = None) -> SourceSpec:
    """识别视频理解来源；非 B 站平台页面链接交给解析引擎判断。"""
    spec = classify_source(raw)
    if spec.kind != "direct" or parser is None or not spec.url:
        return spec
    matcher = getattr(parser, "match_platform", None)
    if not callable(matcher):
        return spec
    try:
        platform_name = await matcher(spec.url)
    except Exception:  # noqa: BLE001 - 解析器匹配异常时按直链处理
        return spec
    platform_text = str(platform_name or "").strip().lower()
    if not platform_text:
        return spec
    label = f"{platform_text}:{safe_url_label(spec.url, 180)}"[:200]
    return SourceSpec(kind="parser", url=spec.url, label=label, platform=platform_text)


def parser_input_for_source(spec: SourceSpec) -> str:
    """给解析引擎准备可重新匹配的链接（B 站编号或原 URL）。"""
    if spec.kind == "bilibili" and spec.reference is not None:
        reference = spec.reference
        if reference.kind == "short":
            return reference.url or spec.url or ""
        if reference.kind == "bvid":
            base = f"https://www.bilibili.com/video/{reference.value}"
        elif reference.kind == "aid":
            base = f"https://www.bilibili.com/video/av{reference.value}"
        else:
            return spec.url or ""
        if reference.page > 1:
            base += f"?p={int(reference.page)}"
        return base
    return spec.url or ""
