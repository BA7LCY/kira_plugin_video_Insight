"""Normalize Zhihu search_v3 results into parser search candidates."""

import re
from typing import Any

from ...downloaders import BaseDownloader
from ...models import Author, ImageContent, Platform, Post
from ...utils.counts import parse_count
from ...utils.url import is_trusted_https_url
from .common import ARTICLE_BASE_URL, BASE_URL
from .content import normalize_text, pin_plain_text
from .models import AuthorData, Page, PostData

MAX_PAGE_SIZE = 20
MAX_SUMMARY_LENGTH = 200
MEDIA_DOMAINS = ("zhimg.com", "zhihu.com")
_ID_PATTERN = re.compile(r"[1-9]\d{0,29}")
_SEARCH_KINDS = {"answer", "article", "question", "pin"}


def _item_id(value: object) -> str | None:
    """Read a Zhihu entity identifier from a number or numeric string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        return None
    item_id = value.strip()
    return item_id if _ID_PATTERN.fullmatch(item_id) else None


def _plain_text(value: object) -> str:
    """Strip search highlight markup and normalize whitespace."""
    if not isinstance(value, str):
        return ""
    return normalize_text(re.sub(r"<[^>]+>", "", value))


def _media_url(value: object) -> str:
    """Read a trusted Zhihu HTTPS media URL from a string or object."""
    if isinstance(value, dict):
        value = value.get("url")
    if not isinstance(value, str):
        return ""
    url = value.strip()
    if not url or not is_trusted_https_url(url, MEDIA_DOMAINS):
        return ""
    return url


def _media_headers(page: Page) -> dict[str, str]:
    """Copy request headers without credentials or API signatures for media hosts."""
    excluded = {"cookie", "x-zse-93", "x-zse-96"}
    return {
        name: value
        for name, value in page.headers.items()
        if name.lower() not in excluded
    }


def _search_cover(
    obj: dict[str, Any], page: Page, downloader: BaseDownloader
) -> ImageContent | None:
    """Build the cover candidate from thumbnails supplied by search_v3."""
    candidates: list[object] = []
    info = obj.get("thumbnail_info")
    if isinstance(info, dict) and isinstance(thumbs := info.get("thumbnails"), list):
        candidates.extend(thumbs)
    candidates.extend(obj.get(key) for key in ("thumbnail", "image_url", "cover"))
    headers = _media_headers(page)
    for candidate in candidates:
        if url := _media_url(candidate):
            return ImageContent(
                downloader.download(
                    url,
                    default_suffix=".jpg",
                    headers=headers,
                    impersonate=page.browser,
                )
            )
    return None


def _search_author(
    author: AuthorData | None, page: Page, downloader: BaseDownloader
) -> Author | None:
    """Build the author candidate with the parser's avatar handling."""
    if author is None:
        return None
    avatar_url = (
        author.avatar_url
        if author.avatar_url and is_trusted_https_url(author.avatar_url, MEDIA_DOMAINS)
        else ""
    )
    return Author(
        author.name,
        avatar=downloader.download(
            avatar_url,
            default_suffix=".jpg",
            headers=_media_headers(page),
            impersonate=page.browser,
        )
        if avatar_url
        else None,
        description=normalize_text(author.headline),
        source_id=author.source_id,
        profile_url=f"{BASE_URL}{author.profile_path}" if author.profile_path else None,
    )


def _build_search_post(
    obj: dict[str, Any], page: Page, platform: Platform, downloader: BaseDownloader
) -> Post | None:
    """Convert one search_result object into a parseable candidate."""
    kind = obj.get("type")
    item_id = _item_id(obj.get("id"))
    if not isinstance(kind, str) or kind not in _SEARCH_KINDS or item_id is None:
        return None
    match kind:
        case "answer":
            question = obj.get("question")
            question_id = (
                _item_id(question.get("id")) if isinstance(question, dict) else None
            )
            if question_id is None:
                return None
            url = f"{BASE_URL}/question/{question_id}/answer/{item_id}"
            title = _plain_text(
                question.get("title") or question.get("name") or obj.get("title")
            )
            label = "回答"
        case "article":
            url = f"{ARTICLE_BASE_URL}/p/{item_id}"
            title = _plain_text(obj.get("title"))
            label = "文章"
        case "question":
            url = f"{BASE_URL}/question/{item_id}"
            title = _plain_text(obj.get("title") or obj.get("name"))
            label = "问题"
        case _:
            url = f"{BASE_URL}/pin/{item_id}"
            title = _plain_text(obj.get("excerpt_title") or obj.get("title"))
            label = "想法"

    summary = _plain_text(obj.get("excerpt")) or _plain_text(obj.get("content"))
    if kind == "pin" and not summary:
        summary = normalize_text(pin_plain_text(obj))
    if not title and kind == "pin":
        title = summary
    if not title:
        title = f"知乎{label}"
    if summary == title:
        summary = ""
    if len(summary) > MAX_SUMMARY_LENGTH:
        summary = summary[:MAX_SUMMARY_LENGTH].rstrip() + "…"

    post_data = PostData.from_payload(obj)
    return Post(
        platform=platform,
        contents=None,
        source_id=item_id,
        url=url,
        title=title,
        summary=summary,
        cover=_search_cover(obj, page, downloader),
        author=_search_author(post_data.author, page, downloader),
        timestamp=post_data.timestamp,
        updated_at=post_data.updated_at,
        like_count=post_data.voteups,
        favorite_count=post_data.favorites,
        comment_count=post_data.comments,
        view_count=parse_count(obj.get("visit_count")) if kind == "question" else None,
    )


def search_posts(
    page: Page, *, platform: Platform, downloader: BaseDownloader
) -> list[Post]:
    """Convert one search_v3 response into deduplicated candidates.

    Args:
        page: Search page state returned by ``ZhihuClient.search``.
        platform: The platform recorded on the returned posts.
        downloader: The parser's downloader for covers and avatars.

    Returns:
        Answer, article, question, and pin candidates in response order.
    """
    rows = page.data.get("data")
    if not isinstance(rows, list):
        return []
    results: list[Post] = []
    seen: set[str] = set()
    for entry in rows:
        if not isinstance(entry, dict) or entry.get("type") != "search_result":
            continue
        obj = entry.get("object")
        if not isinstance(obj, dict):
            continue
        post = _build_search_post(obj, page, platform, downloader)
        if post is None or post.url is None or post.url in seen:
            continue
        seen.add(post.url)
        results.append(post)
    return results
