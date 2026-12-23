"""Bilibili video metadata and direct-link helpers.

Only public metadata and an unauthenticated MP4 direct link are fetched.  WBI
signing, login cookies, DASH merging and multi-segment downloads are out of
scope for these helpers.  Every returned text field comes from an external
site and must be treated as untrusted data by the caller.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import Any

from .errors import InsightError
from .security import DEFAULT_USER_AGENT, clean_text, sanitize_text, validate_url_syntax

API_BASE = "https://api.bilibili.com"
BROWSER_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Referer": "https://www.bilibili.com/",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_BVID_RE = re.compile(r"(?<![0-9A-Za-z])[Bb][Vv]([0-9A-Za-z]{10})(?![0-9A-Za-z])")
_AID_RE = re.compile(r"(?<![0-9A-Za-z])[Aa][Vv](\d+)(?![0-9A-Za-z])")
_SHORT_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(?:https?://)?(?:www\.)?(?:b23\.tv|bili2233\.cn)/[A-Za-z0-9]+"
    r"(?:\?[A-Za-z0-9_=&%.-]+)?",
    re.IGNORECASE,
)
_PAGE_RE = re.compile(r"[?&]p=(\d{1,4})(?![0-9])", re.IGNORECASE)
_BVID_FULL_RE = re.compile(r"BV[0-9A-Za-z]{10}")

_QUALITY_LABELS = {
    6: "240P",
    16: "360P",
    32: "480P",
    64: "720P",
    74: "720P60",
    80: "1080P",
    112: "1080P+",
    116: "1080P60",
    120: "4K",
    125: "HDR",
    126: "Dolby",
    127: "8K",
}


@dataclass(frozen=True)
class BiliReference:
    """A reference extracted from a Bilibili URL, short link or bare ID."""

    kind: str
    value: str
    page: int = 1
    url: str = ""


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _extract_page(text: str, default: int = 1) -> int:
    for match in _PAGE_RE.finditer(text or ""):
        value = int(match.group(1))
        if 1 <= value <= 9999:
            return value
    return default


def extract_reference(text: str) -> BiliReference | None:
    """Find a BV id, av id or b23.tv short link in arbitrary text."""
    if not isinstance(text, str):
        return None
    raw = sanitize_text(text)
    if not raw:
        return None
    match = _BVID_RE.search(raw)
    if match:
        return BiliReference(
            kind="bvid",
            value="BV" + match.group(1),
            page=_extract_page(raw),
            url="",
        )
    match = _AID_RE.search(raw)
    if match:
        return BiliReference(
            kind="aid",
            value=match.group(1),
            page=_extract_page(raw),
            url="",
        )
    match = _SHORT_RE.search(raw)
    if match:
        url = match.group(0)
        if not re.match(r"(?i)https?://", url):
            url = "https://" + url
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        url = urllib.parse.urlunsplit(("https", host, parts.path, parts.query, ""))
        return BiliReference(kind="short", value=url, page=_extract_page(url), url=url)
    return None


def _api_message(payload: dict[str, Any]) -> str:
    raw: Any = payload.get("message")
    if raw is None:
        raw = payload.get("msg")
    if raw is None:
        raw = payload.get("error")
    if isinstance(raw, dict):
        raw = raw.get("message")
    text, _ = clean_text(raw, 200)
    return text


def _api_error(payload: dict[str, Any]) -> InsightError:
    code = _to_int(payload.get("code"), -1)
    message = _api_message(payload)
    hint = ""
    if code in {-412, -352, -509, -799}:
        hint = "（可能触发 B 站风控或限流）"
    return InsightError(f"B 站接口返回错误（code {code}）：{message or '未知错误'}{hint}")


def _metadata_url(value: Any) -> str:
    text, _ = clean_text(value, 2000)
    if not text:
        return ""
    try:
        return validate_url_syntax(text)
    except InsightError:
        return ""


async def _resolve_short(reference: BiliReference, http: Any) -> BiliReference:
    try:
        resolved = await http.resolve_url(reference.value, headers=BROWSER_HEADERS)
    except InsightError as exc:
        raise InsightError(f"无法解析 B 站短链：{exc}") from exc
    nested = extract_reference(resolved)
    if nested is None or nested.kind == "short":
        raise InsightError("无法从 B 站短链中解析出视频编号")
    page = reference.page if reference.page > 1 else nested.page
    return BiliReference(kind=nested.kind, value=nested.value, page=page, url=resolved)


def _page_entries(data: dict[str, Any], duration_sec: int) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    raw_pages = data.get("pages")
    if isinstance(raw_pages, list):
        for entry in raw_pages:
            if not isinstance(entry, dict):
                continue
            number = _to_int(entry.get("page"), 0)
            if number <= 0:
                continue
            part, _ = clean_text(entry.get("part"), 100)
            pages.append(
                {
                    "page": number,
                    "part": part,
                    "duration_sec": max(0, _to_int(entry.get("duration"), 0)),
                    "cid": _to_int(entry.get("cid"), 0),
                }
            )
    if not pages:
        pages.append(
            {
                "page": 1,
                "part": "正片",
                "duration_sec": duration_sec,
                "cid": _to_int(data.get("cid"), 0),
            }
        )
    return pages


def _playurl_media_error(payload: dict[str, Any]) -> str:
    code = _to_int(payload.get("code"), -1)
    if code != 0:
        message = _api_message(payload)
        hint = "（可能触发 B 站风控或限流）" if code in {-412, -352, -509, -799} else ""
        return f"B 站播放地址接口返回错误（code {code}）：{message or '未知错误'}{hint}"
    return "B 站播放地址接口未返回可用的 MP4 直链（未实现 WBI 签名，可能需要登录或通过风控）"


async def parse_bilibili(
    reference: BiliReference,
    http: Any,
    api_base: str | None = None,
) -> dict[str, Any]:
    """Resolve metadata for one Bilibili page and try to get an MP4 URL.

    A metadata success with a missing direct link is returned as ok=True with
    media=None and a readable media_error.  Only metadata/API failures raise
    InsightError.
    """
    base = (api_base if api_base is not None else API_BASE).rstrip("/")
    if reference.kind == "short":
        reference = await _resolve_short(reference, http)
    if reference.kind == "bvid":
        params: dict[str, Any] = {"bvid": reference.value}
    elif reference.kind == "aid":
        params = {"aid": reference.value}
    else:
        raise InsightError("不支持的 B 站引用类型")
    page_no = max(1, _to_int(reference.page, 1))
    view_url = f"{base}/x/web-interface/view?{urllib.parse.urlencode(params)}"
    try:
        payload = await http.fetch_json(view_url, headers=BROWSER_HEADERS)
    except InsightError as exc:
        raise InsightError(f"无法获取 B 站视频信息：{exc}") from exc
    if not isinstance(payload, dict):
        raise InsightError("B 站接口返回了无法解析的视频信息")
    if _to_int(payload.get("code"), -1) != 0:
        raise _api_error(payload)
    data = payload.get("data")
    if not isinstance(data, dict):
        raise InsightError("B 站接口没有返回视频信息")

    bvid, _ = clean_text(data.get("bvid"), 32)
    if not _BVID_FULL_RE.fullmatch(bvid):
        bvid = reference.value if reference.kind == "bvid" else ""
    aid = max(0, _to_int(data.get("aid"), 0))
    title, _ = clean_text(data.get("title"), 200)
    title = title or "（无标题）"
    owner = data.get("owner") if isinstance(data.get("owner"), dict) else {}
    author_name, _ = clean_text(owner.get("name"), 80)
    author_mid = max(0, _to_int(owner.get("mid"), 0))
    duration_sec = max(0, _to_int(data.get("duration"), 0))
    description, description_truncated = clean_text(data.get("desc"), 1000)
    cover_url = _metadata_url(data.get("pic"))

    pages_all = _page_entries(data, duration_sec)
    page_count = len(pages_all)
    if page_no > page_count:
        raise InsightError(f"分P号 p={page_no} 超出范围（该视频共 {page_count} P）")
    selected = next((entry for entry in pages_all if entry["page"] == page_no), None)
    if selected is None:
        raise InsightError(f"找不到第 {page_no} P 的信息")
    pages_out = pages_all[:50]

    media: dict[str, Any] | None = None
    media_error = ""
    cid = _to_int(selected.get("cid"), 0)
    if not bvid and not aid:
        media_error = "B 站接口没有返回视频编号，无法获取播放地址"
    elif cid <= 0:
        media_error = "B 站接口没有返回该分P的 cid，无法获取播放地址"
    else:
        play_params: dict[str, Any] = {
            "cid": cid,
            "fnval": 1,
            "platform": "html5",
            "high_quality": 1,
        }
        if bvid:
            play_params["bvid"] = bvid
        else:
            play_params["avid"] = aid
        play_url = f"{base}/x/player/playurl?{urllib.parse.urlencode(play_params)}"
        try:
            play_payload = await http.fetch_json(play_url, headers=BROWSER_HEADERS)
        except InsightError as exc:
            media_error = f"无法获取 B 站播放地址：{exc}"
        else:
            if not isinstance(play_payload, dict):
                media_error = "B 站播放地址接口返回了无法解析的数据"
            elif _to_int(play_payload.get("code"), -1) != 0:
                media_error = _playurl_media_error(play_payload)
            else:
                play_data = play_payload.get("data")
                if not isinstance(play_data, dict):
                    media_error = "B 站播放地址接口没有返回播放数据"
                else:
                    durl = play_data.get("durl")
                    if isinstance(durl, list) and len(durl) > 1:
                        media_error = (
                            "该视频被 B 站分成多个 MP4 分片，直链补全只支持单文件 MP4，只返回视频信息"
                        )
                    elif isinstance(durl, list) and len(durl) == 1 and isinstance(durl[0], dict):
                        direct = durl[0].get("url")
                        try:
                            if not isinstance(direct, str) or not direct:
                                raise InsightError("缺少媒体链接")
                            validate_url_syntax(direct)
                        except InsightError:
                            media_error = "B 站播放地址接口返回了无效的媒体链接"
                        else:
                            quality = _to_int(play_data.get("quality"), 0)
                            media = {
                                "direct_url": direct,
                                "quality": quality,
                                "quality_label": _QUALITY_LABELS.get(quality, "未知清晰度"),
                                "length_ms": max(0, _to_int(durl[0].get("length"), 0)),
                                "segment_count": 1,
                                "referer": "https://www.bilibili.com/",
                            }
                    else:
                        media_error = _playurl_media_error(play_payload)

    video_key = bvid or f"av{aid}"
    canonical = f"https://www.bilibili.com/video/{video_key}/"
    if page_no > 1:
        canonical += f"?p={page_no}"
    return {
        "ok": True,
        "platform": "bilibili",
        "bvid": bvid,
        "aid": aid,
        "title": title,
        "author": {"name": author_name, "mid": author_mid},
        "duration_sec": duration_sec,
        "description": description,
        "description_truncated": description_truncated,
        "cover_url": cover_url,
        "url": canonical,
        "page_count": page_count,
        "selected_page": page_no,
        "pages_truncated": page_count > 50,
        "pages": pages_out,
        "media": media,
        "media_error": media_error,
    }
