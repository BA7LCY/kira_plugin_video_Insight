"""Search public GitHub repositories and parse public Issue, PR and Discussion pages."""

import json
import re
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from re import Match, fullmatch
from typing import Any, ClassVar
from urllib.parse import urljoin

from aiohttp import ClientError
from bs4 import BeautifulSoup
from bs4.element import Tag
from markdown_it import MarkdownIt

from ..cache import Page, PagePosition
from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError, ParseException
from ..models import (
    Author,
    Comment,
    CommentThread,
    Content,
    ImageContent,
    MarkdownContent,
    Platform,
    Post,
    TextContent,
)
from ..utils.article import article_contents
from ..utils.comments import parse_comment_count, parse_comment_id
from ..utils.url import is_trusted_https_url
from ..utils.webpage import fetch_public_page
from .base import BaseParser, handle

_API_ROOT = "https://api.github.com"
_MEDIA_DOMAINS = ("github.com", "githubusercontent.com", "githubassets.com")
_HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "astrbot-plugin-parser",
}
_MARKDOWN = MarkdownIt("commonmark", {"html": True}).enable(
    ["table", "strikethrough"]
)
_RESERVED_OWNERS = {
    "apps",
    "collections",
    "explore",
    "features",
    "issues",
    "login",
    "marketplace",
    "notifications",
    "orgs",
    "pulls",
    "settings",
    "signup",
    "sponsors",
    "topics",
    "users",
}
_REVIEW_STATES_WITHOUT_BODY = {"APPROVED", "CHANGES_REQUESTED"}


class GitHubParser(BaseParser):
    """Search public repositories and parse GitHub issues, PRs and discussions."""

    platform: ClassVar[Platform] = Platform("github", "GitHub")
    _OWNER = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}"
    _REPO = r"[A-Za-z0-9_.-]{1,100}"
    _END = r"/?(?:[?#][^\s<>]*)?\s*\Z"
    _PREFIX = r"\A\s*(?<![\w.@/-])https://github\.com/"
    REPOSITORY_PATTERN = (
        _PREFIX + rf"(?P<owner>{_OWNER})/(?P<repo>{_REPO})" + _END
    )
    ISSUE_PATTERN = (
        _PREFIX
        + rf"(?P<owner>{_OWNER})/(?P<repo>{_REPO})/issues/(?P<number>[1-9][0-9]{{0,9}})"
        + _END
    )
    PULL_PATTERN = (
        _PREFIX
        + rf"(?P<owner>{_OWNER})/(?P<repo>{_REPO})/pull/(?P<number>[1-9][0-9]{{0,9}})"
        + r"(?:/(?:checks|commits|files))?"
        + _END
    )
    DISCUSSION_PATTERN = (
        _PREFIX
        + rf"(?P<owner>{_OWNER})/(?P<repo>{_REPO})"
        + r"/discussions/(?P<number>[1-9][0-9]{0,9})"
        + _END
    )

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """Search public repositories using GitHub's anonymous REST API.

        Args:
            keyword: Search terms and optional GitHub repository qualifiers.
            page: One-based result page.
            count: Requested page size, capped at 100.

        Returns:
            Repository results in GitHub's best-match order.

        Raises:
            ParseException: GitHub rate limits or returns an invalid payload.
            aiohttp.ClientResponseError: GitHub returns another HTTP error.
        """
        keyword = keyword.strip()
        page = max(1, page)
        count = min(count, 100)
        if not keyword or count < 1 or (page - 1) * count >= 1000:
            return []

        async with self.session.get(
            f"{_API_ROOT}/search/repositories",
            params={"q": keyword, "page": page, "per_page": count},
            headers=_HEADERS,
        ) as response:
            if response.status == 429 or (
                response.status == 403
                and (
                    response.headers.get("X-RateLimit-Remaining") == "0"
                    or "Retry-After" in response.headers
                )
            ):
                raise ParseException("GitHub 仓库搜索请求过于频繁，请稍后再试")
            response.raise_for_status()
            payload = await response.json()

        rows = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise ParseException("GitHub 仓库搜索返回了无效结果")

        results = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            repo_id, url = row.get("id"), row.get("html_url")
            if not isinstance(repo_id, int) or not isinstance(url, str):
                continue
            if (repo_match := fullmatch(self.REPOSITORY_PATTERN, url)) is None:
                continue
            results.append(
                Post(
                    platform=self.platform,
                    contents=None,
                    source_id=str(repo_id),
                    title=f"{repo_match['owner']}/{repo_match['repo']}",
                    url=url,
                )
            )
        return results

    @handle("github.com/", REPOSITORY_PATTERN)
    async def _parse_repository(self, searched: Match[str]) -> Post:
        owner, repo = searched.group("owner", "repo")
        self._validate_repository(owner, repo)
        url = f"https://github.com/{owner}/{repo}"
        html, final_url = await fetch_public_page(self.session, url, ("github.com",))
        if (repo_match := fullmatch(self.REPOSITORY_PATTERN, final_url)) is None:
            raise ContentUnavailableError("链接不是 GitHub 仓库主页")
        image = BeautifulSoup(html, "html.parser").find("meta", property="og:image")
        source = image.get("content") if image else None
        if isinstance(source, str):
            image_url = urljoin(final_url, source)
            if is_trusted_https_url(
                image_url, ("githubassets.com", "githubusercontent.com")
            ):
                preview = ImageContent(
                    self.downloader.download(image_url, default_suffix=".jpg")
                )
                return Post(
                    platform=self.platform,
                    url=final_url,
                    title=f"{repo_match['owner']}/{repo_match['repo']}",
                    contents=[preview],
                )
        raise ContentUnavailableError("GitHub 未返回仓库预览卡片")

    @handle("/issues/", ISSUE_PATTERN)
    async def _parse_issue(self, searched: Match[str]) -> Post:
        owner, repo = searched.group("owner", "repo")
        self._validate_repository(owner, repo)
        number = int(searched["number"])
        url = f"https://github.com/{owner}/{repo}/issues/{number}"
        try:
            payload = await self._request_json(
                f"{_API_ROOT}/repos/{owner}/{repo}/issues/{number}",
                unavailable_message="GitHub Issue 不存在或无法公开访问",
            )
        except (ClientError, TimeoutError, ParseException) as api_error:
            try:
                return await self._parse_issue_html(owner, repo, number, url)
            except (
                ClientError,
                TimeoutError,
                ParseException,
                ContentUnavailableError,
            ) as html_error:
                raise api_error from html_error
        self._validate_item(payload, number, "GitHub Issue")
        raw_body = payload.get("body")
        contents = self._body_contents(raw_body, url)

        comment_count = parse_comment_count(payload.get("comments"))
        if self.cfg.collection.max_comments > 0:
            if comment_count == 0:
                comments, comment_thread = [], CommentThread("issue", url, state="end")
            else:
                comments, _, comment_thread = await self._initial_comments("issue", url)
        else:
            comments, comment_thread = [], None

        return Post(
            platform=self.platform,
            source_id=self._post_source_id(payload, owner, repo, number),
            url=url,
            title=payload['title'],
            author=self._author_from(payload.get("user")),
            contents=contents,
            timestamp=self._parse_timestamp(payload.get("created_at")),
            updated_at=self._parse_timestamp(payload.get("updated_at")),
            like_count=self._reaction_like_count(payload.get("reactions")),
            comment_count=comment_count,
            comments=comments,
            comment_thread=comment_thread,
            extra=self._state_extra(payload),
        )

    @handle("/pull/", PULL_PATTERN)
    async def _parse_pull(self, searched: Match[str]) -> Post:
        owner, repo = searched.group("owner", "repo")
        self._validate_repository(owner, repo)
        number = int(searched["number"])
        url = f"https://github.com/{owner}/{repo}/pull/{number}"
        try:
            payload = await self._request_json(
                f"{_API_ROOT}/repos/{owner}/{repo}/pulls/{number}",
                unavailable_message="GitHub Pull Request 不存在或无法公开访问",
            )
        except (ClientError, TimeoutError, ParseException) as api_error:
            try:
                return await self._parse_pull_html(owner, repo, number, url)
            except (
                ClientError,
                TimeoutError,
                ParseException,
                ContentUnavailableError,
            ) as html_error:
                raise api_error from html_error
        self._validate_item(payload, number, "GitHub Pull Request")
        contents = self._body_contents(payload.get("body"), url)

        comment_count = self._sum_counts(
            payload.get("comments"), payload.get("review_comments")
        )
        if self.cfg.collection.max_comments > 0:
            comments, _, comment_thread = await self._initial_comments("pull", url)
        else:
            comments, comment_thread = [], None

        return Post(
            platform=self.platform,
            source_id=self._post_source_id(payload, owner, repo, number),
            url=url,
            title=payload['title'],
            author=self._author_from(payload.get("user")),
            contents=contents,
            timestamp=self._parse_timestamp(payload.get("created_at")),
            updated_at=self._parse_timestamp(payload.get("updated_at")),
            like_count=self._reaction_like_count(payload.get("reactions")),
            comment_count=comment_count,
            comments=comments,
            comment_thread=comment_thread,
            extra=self._state_extra(payload),
        )

    async def _parse_issue_html(
        self, owner: str, repo: str, number: int, url: str
    ) -> Post:
        html, final_url = await fetch_public_page(
            self.session, url, ("github.com",)
        )
        if fullmatch(self.ISSUE_PATTERN, final_url) is None:
            raise ContentUnavailableError("GitHub Issue 不存在或无法公开访问")
        issue = self._embedded_issue(html)
        if (
            not isinstance(issue, dict)
            or issue.get("number") != number
            or not isinstance(issue.get("title"), str)
            or not issue["title"].strip()
        ):
            raise ContentUnavailableError("GitHub Issue 不存在或无法公开访问")

        raw_body = issue.get("body")
        contents = self._body_contents(raw_body, url)
        comment_count = parse_comment_count(issue.get("totalCommentsCount"))
        comments: list[Comment] = []
        comment_thread: CommentThread | None = None
        if self.cfg.collection.max_comments > 0:
            all_comments = self._issue_html_comments(issue, url)
            limit = self.cfg.collection.max_comments
            comments = all_comments[:limit]
            total = comment_count if comment_count is not None else len(all_comments)
            state = "preview_only" if len(all_comments) > len(comments) else "end"
            comment_thread = CommentThread("issue", url, state=state)
            if comment_count is None:
                comment_count = total

        return Post(
            platform=self.platform,
            source_id=self._issue_html_source_id(issue, owner, repo, number),
            url=url,
            title=issue['title'].strip(),
            author=self._graphql_author(issue.get("author")),
            contents=contents,
            timestamp=self._parse_timestamp(issue.get("createdAt")),
            updated_at=self._parse_timestamp(issue.get("updatedAt")),
            like_count=self._graphql_like_count(issue.get("reactionGroups")),
            comment_count=comment_count,
            comments=comments,
            comment_thread=comment_thread,
            extra=self._html_state_extra(issue.get("state")),
        )

    async def _parse_pull_html(
        self, owner: str, repo: str, number: int, url: str
    ) -> Post:
        html, final_url = await fetch_public_page(
            self.session, url, ("github.com",)
        )
        if fullmatch(self.PULL_PATTERN, final_url) is None:
            raise ContentUnavailableError(
                "GitHub Pull Request 不存在或无法公开访问"
            )
        soup = BeautifulSoup(html, "html.parser")
        discussion = soup.select_one(".js-discussion")
        description = (
            discussion.select_one(".js-comment-container")
            if discussion is not None
            else None
        )
        if discussion is None or description is None:
            raise ContentUnavailableError(
                "GitHub Pull Request 不存在或无法公开访问"
            )

        title = self._pull_html_title(soup)
        if not title:
            raise ContentUnavailableError("GitHub Pull Request 未返回标题")
        body_node = description.select_one(".js-comment-body")
        contents = (
            article_contents(
                body_node,
                url,
                _MEDIA_DOMAINS,
                self.downloader,
                markdown=True,
                preserve_links=True,
            )
            if body_node is not None
            else []
        )
        if not contents:
            text = body_node.get_text(" ", strip=True) if body_node else ""
            if text:
                contents = [MarkdownContent(text)]

        comments: list[Comment] = []
        comment_thread: CommentThread | None = None
        comment_count: int | None = None
        if self.cfg.collection.max_comments > 0:
            all_comments = self._pull_html_comments(discussion, url)
            comment_count = len(all_comments)
            limit = self.cfg.collection.max_comments
            comments = all_comments[:limit]
            comment_thread = CommentThread(
                "pull",
                url,
                state="preview_only" if len(all_comments) > limit else "end",
            )

        return Post(
            platform=self.platform,
            source_id=f"{owner}/{repo}#{number}",
            url=url,
            title=title,
            author=self._discussion_author(description, url),
            contents=contents,
            timestamp=self._html_timestamp(description),
            updated_at=self._html_timestamp(description),
            comment_count=comment_count,
            comments=comments,
            comment_thread=comment_thread,
            extra=self._html_pull_state_extra(soup),
        )

    @staticmethod
    def _embedded_issue(html: str) -> dict[str, Any] | None:
        soup = BeautifulSoup(html, "html.parser")
        for script in soup.select('script[type="application/json"]'):
            raw = script.string or script.get_text()
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                continue
            payload = data.get("payload") if isinstance(data, dict) else None
            route = (
                payload.get("issueViewerRoute")
                if isinstance(payload, dict)
                else None
            )
            route_data = route.get("data") if isinstance(route, dict) else None
            repository = (
                route_data.get("repository")
                if isinstance(route_data, dict)
                else None
            )
            issue = (
                repository.get("issue")
                if isinstance(repository, dict)
                else None
            )
            if isinstance(issue, dict):
                return issue
        return None

    @staticmethod
    def _issue_html_source_id(
        issue: dict[str, Any], owner: str, repo: str, number: int
    ) -> str:
        item_id = parse_comment_id(issue.get("databaseId"))
        return item_id or f"{owner}/{repo}#{number}"

    def _issue_html_comments(self, issue: dict[str, Any], url: str) -> list[Comment]:
        nodes: list[Any] = []
        for section in ("timelineItems", "backTimelineItems"):
            timeline = issue.get(section)
            edges = timeline.get("edges") if isinstance(timeline, dict) else None
            if not isinstance(edges, list):
                continue
            section_nodes = [
                edge["node"]
                for edge in edges
                if isinstance(edge, dict)
                and isinstance(edge.get("node"), dict)
                and edge["node"].get("__typename") == "IssueComment"
            ]
            if section_nodes:
                nodes = section_nodes
                break
        comments: list[Comment] = []
        for node in nodes:
            contents = self._comment_contents(node.get("body"), url)
            if not contents:
                continue
            author = self._graphql_author(node.get("author"))
            comments.append(
                Comment(
                    author=author.name if author else "",
                    avatar=author.avatar if author else None,
                    contents=contents,
                    source_id=parse_comment_id(node.get("databaseId")),
                    timestamp=self._parse_timestamp(node.get("createdAt")),
                    like_count=self._graphql_like_count(
                        node.get("reactionGroups")
                    ),
                )
            )
        return comments

    def _pull_html_comments(self, discussion: Tag, url: str) -> list[Comment]:
        records: list[tuple[str | None, Comment]] = []
        seen: set[str] = set()
        for node in discussion.select('div[id^="issuecomment-"]'):
            node_id = str(node.get("id") or "")
            if not re.fullmatch(r"issuecomment-\d+", node_id) or node_id in seen:
                continue
            if "timeline-comment" not in " ".join(node.get("class") or []):
                continue
            seen.add(node_id)
            comment = self._html_comment(
                node, url, source_id=node_id.removeprefix("issuecomment-")
            )
            if comment is not None:
                records.append((comment.timestamp, comment))

        for node in discussion.select('div[id^="pullrequestreview-"]'):
            node_id = str(node.get("id") or "")
            if (
                not re.fullmatch(r"pullrequestreview-\d+", node_id)
                or node_id in seen
                or not node.select_one(".js-comment-body")
            ):
                continue
            review_container = node.select_one(
                ":scope > .timeline-comment-group, :scope > .js-comment"
            ) or node
            if review_container.select_one(
                'turbo-frame[id^="review-thread"]'
            ) is not None and review_container is node:
                continue
            body_node = None
            for candidate in review_container.select(".js-comment-body"):
                if candidate.find_parent(
                    attrs={"id": re.compile(r"^review-thread")}
                ) is None:
                    body_node = candidate
                    break
            if body_node is None:
                continue
            seen.add(node_id)
            comment = self._html_comment_node(
                review_container,
                body_node,
                url,
                source_id=f"review-{node_id.removeprefix('pullrequestreview-')}",
                prefix="审查",
            )
            if comment is not None:
                records.append((comment.timestamp, comment))

        for thread in discussion.select('turbo-frame[id^="review-thread"]'):
            path_link = thread.select_one("a.text-mono")
            path = path_link.get_text(" ", strip=True) if path_link else ""
            thread_comments: list[Comment] = []
            for node in thread.select('div[id^="discussion_r"]'):
                node_id = str(node.get("id") or "")
                if not re.fullmatch(r"discussion_r\d+", node_id) or (
                    node.find_parent('div[id^="discussion_r"]') is not None
                ):
                    continue
                body_node = node.select_one(".js-comment-body")
                if body_node is None:
                    continue
                prefix = path if not thread_comments and path else ""
                comment = self._html_comment_node(
                    node,
                    body_node,
                    url,
                    source_id=node_id.removeprefix("discussion_r"),
                    prefix=prefix,
                )
                if comment is not None:
                    thread_comments.append(comment)
            if not thread_comments:
                continue
            parent = thread_comments[0]
            replies = tuple(
                replace(
                    child,
                    reply_id=parent.source_id,
                    reply_name=parent.author,
                    reply_count=None,
                )
                for child in thread_comments[1:]
            )
            records.append(
                (
                    parent.timestamp,
                    replace(
                        parent,
                        replies=replies,
                        reply_count=len(replies) or None,
                    ),
                )
            )

        records.sort(key=lambda item: item[0] or 0)
        return [comment for _, comment in records]

    def _html_comment(
        self, node: Tag, url: str, *, source_id: str | None
    ) -> Comment | None:
        body_node = node.select_one(".js-comment-body")
        if body_node is None:
            return None
        return self._html_comment_node(
            node, body_node, url, source_id=source_id, prefix=""
        )

    def _html_comment_node(
        self,
        container: Tag,
        body_node: Tag,
        url: str,
        *,
        source_id: str | None,
        prefix: str,
    ) -> Comment | None:
        raw_contents = article_contents(
            body_node,
            url,
            _MEDIA_DOMAINS,
            self.downloader,
            markdown=False,
        )
        contents = tuple(self._clean_comment_contents(raw_contents))
        if not contents:
            text = body_node.get_text(" ", strip=True)
            if text:
                contents = (TextContent(text),)
        if not contents:
            return None
        if prefix:
            first = contents[0]
            if isinstance(first, TextContent):
                contents = (
                    TextContent(f"{prefix}\n\n{first.text}"),
                    *contents[1:],
                )
            else:
                contents = (TextContent(prefix), *contents)
        author = self._discussion_author(container, url)
        timestamp = self._html_timestamp(container)
        if timestamp is None:
            for ancestor in container.parents:
                if not isinstance(ancestor, Tag):
                    continue
                timestamp = self._html_timestamp(ancestor)
                if timestamp is not None or "js-discussion" in (
                    ancestor.get("class") or []
                ):
                    break
        return Comment(
            author=author.name if author else "",
            avatar=author.avatar if author else None,
            contents=contents,
            source_id=source_id,
            timestamp=timestamp,
            like_count=self._html_like_count(container),
        )

    @staticmethod
    def _pull_html_title(soup: BeautifulSoup) -> str:
        heading = soup.find("h1")
        if heading is not None:
            for span in heading.select("span"):
                classes = " ".join(span.get("class") or [])
                if "sr-only" in classes:
                    continue
                title = span.get_text(" ", strip=True)
                if title:
                    return title
            title = heading.get_text(" ", strip=True)
            title = re.sub(r"\s*[-–]\s*#\s*\d+\s*$", "", title).strip()
            if title:
                return title
        meta = soup.select_one('meta[property="og:title"]')
        content = meta.get("content") if meta is not None else None
        if isinstance(content, str):
            title = content.split(" by ", 1)[0].strip()
            if title:
                return title
        if soup.title:
            title = soup.title.get_text().split(" · ", 1)[0].strip()
            if title:
                return title
        return ""

    @staticmethod
    def _html_state_extra(value: object) -> dict[str, Any]:
        if not isinstance(value, str) or not value.strip():
            return {}
        state = value.strip().lower()
        if state == "merged":
            state = "closed"
        return {"info": state} if state in {"open", "closed"} else {}

    @staticmethod
    def _html_pull_state_extra(soup: BeautifulSoup) -> dict[str, Any]:
        for node in soup.select('[class*="StateLabel"]'):
            text = node.get_text(" ", strip=True).lower()
            if "merged" in text or "closed" in text:
                return {"info": "closed"}
            if "open" in text or "draft" in text:
                return {"info": "open"}
        return {}

    def _graphql_author(self, value: object) -> Author | None:
        if not isinstance(value, dict):
            return None
        login = value.get("login")
        if not isinstance(login, str) or not login.strip():
            return None
        login = login.strip()
        avatar: Any = None
        avatar_url = value.get("avatarUrl")
        if isinstance(avatar_url, str) and is_trusted_https_url(
            avatar_url, _MEDIA_DOMAINS
        ):
            avatar = self.downloader.download(avatar_url, default_suffix=".jpg")
        profile_url = value.get("profileUrl")
        if not isinstance(profile_url, str) or not is_trusted_https_url(
            profile_url, ("github.com",)
        ):
            profile_url = f"https://github.com/{login}"
        return Author(login, avatar=avatar, profile_url=profile_url)

    @staticmethod
    def _graphql_like_count(value: object) -> int | None:
        if not isinstance(value, list):
            return None
        for group in value:
            if not isinstance(group, dict):
                continue
            if group.get("content") != "THUMBS_UP":
                continue
            reactors = group.get("reactors")
            count = reactors.get("totalCount") if isinstance(reactors, dict) else None
            if type(count) is int and count >= 0:
                return count
        return None

    @handle("/discussions/", DISCUSSION_PATTERN)
    async def _parse_discussion(self, searched: Match[str]) -> Post:
        owner, repo = searched.group("owner", "repo")
        self._validate_repository(owner, repo)
        number = int(searched["number"])
        url = f"https://github.com/{owner}/{repo}/discussions/{number}"
        html, final_url = await fetch_public_page(
            self.session,
            url,
            ("github.com",),
            headers=_HEADERS,
        )
        if fullmatch(self.DISCUSSION_PATTERN, final_url) is None:
            raise ContentUnavailableError("GitHub Discussion 不存在或无法公开访问")

        soup = BeautifulSoup(html, "html.parser")
        discussion = soup.select_one(".js-discussion")
        main = (
            discussion.select_one(
                'div[id^="discussion-"]:not([id^="discussioncomment-"])'
            )
            if discussion is not None
            else None
        )
        if discussion is None or main is None:
            raise ContentUnavailableError("GitHub Discussion 不存在或无法公开访问")

        title_node = soup.select_one("span.js-issue-title") or soup.select_one(
            ".js-issue-title"
        )
        title = title_node.get_text(" ", strip=True) if title_node else ""
        if not title and soup.title:
            title = soup.title.get_text().split(" · ", 1)[0].strip()
        if not title:
            raise ContentUnavailableError("GitHub Discussion 未返回标题")

        body_node = main.select_one(".js-comment-body")
        contents = (
            article_contents(
                body_node,
                url,
                _MEDIA_DOMAINS,
                self.downloader,
                markdown=True,
                preserve_links=True,
            )
            if body_node is not None
            else []
        )
        if not contents:
            text = body_node.get_text(" ", strip=True) if body_node else ""
            contents = [MarkdownContent(text)]

        comments: list[Comment] = []
        comment_count: int | None = None
        comment_thread: CommentThread | None = None
        if self.cfg.collection.max_comments > 0:
            comments = self._read_discussion_comments(discussion, url)
            comment_count = self._discussion_comment_count(soup, len(comments))
            state = (
                "preview_only"
                if comment_count is not None and len(comments) < comment_count
                else "end"
            )
            comment_thread = CommentThread("discussion", url, state=state)
        else:
            comment_count = self._discussion_comment_count(soup, None)

        return Post(
            platform=self.platform,
            source_id=f"{owner}/{repo}#{number}",
            url=url,
            title=title,
            author=self._discussion_author(main, url),
            contents=contents,
            timestamp=self._html_timestamp(main),
            like_count=self._html_like_count(main),
            comment_count=comment_count,
            comments=comments,
            comment_thread=comment_thread,
        )

    async def get_comment_page(
        self, thread: CommentThread, position: PagePosition | None
    ) -> Page[Comment]:
        """Read one GitHub issue or pull request comment page.

        Args:
            thread: Comment thread returned by parsing an Issue or Pull Request.
            position: One-based page number or a combined PR pagination cursor.

        Returns:
            Comments in platform order and the next pagination position.

        Raises:
            ParseException: The thread, cursor or response is invalid.
        """
        if thread.kind == "issue":
            return await self._issue_comment_page(thread, position)
        if thread.kind == "pull":
            return await self._pull_comment_page(thread, position)
        raise ParseException("GitHub 不支持该评论分页类型")

    async def _issue_comment_page(
        self, thread: CommentThread, position: PagePosition | None
    ) -> Page[Comment]:
        match = fullmatch(self.ISSUE_PATTERN, thread.source_id)
        if match is None:
            raise ParseException("Invalid GitHub issue comment resource")
        page = 1 if position is None else position
        if type(page) is not int or page < 1:
            raise ParseException("Invalid GitHub issue comment page")
        owner, repo, number = match["owner"], match["repo"], match["number"]
        limit = min(max(1, self.cfg.collection.max_comments), 100)
        rows = await self._comment_rows(
            f"{_API_ROOT}/repos/{owner}/{repo}/issues/{number}/comments",
            params={"per_page": limit, "page": page},
        )
        comments = [
            comment
            for row in rows
            if (comment := self._api_comment(row, thread.source_id)) is not None
        ]
        return Page(
            tuple(comments),
            next_position=page + 1 if len(rows) == limit else None,
        )

    async def _pull_comment_page(
        self, thread: CommentThread, position: PagePosition | None
    ) -> Page[Comment]:
        match = fullmatch(self.PULL_PATTERN, thread.source_id)
        if match is None:
            raise ParseException("Invalid GitHub pull request comment resource")
        owner, repo, number = match["owner"], match["repo"], match["number"]
        pages = self._parse_pull_cursor(position)
        limit = min(max(1, self.cfg.collection.max_comments), 100)
        base = f"{_API_ROOT}/repos/{owner}/{repo}"
        next_pages = {"comments": 0, "reviews": 0, "review_comments": 0}
        items: list[tuple[int | None, int, Comment]] = []
        order = 0

        if pages["comments"]:
            rows = await self._comment_rows(
                f"{base}/issues/{number}/comments",
                params={"per_page": limit, "page": pages["comments"]},
            )
            if len(rows) == limit:
                next_pages["comments"] = pages["comments"] + 1
            for row in rows:
                if (comment := self._api_comment(row, thread.source_id)) is not None:
                    items.append((comment.timestamp, order, comment))
                    order += 1

        if pages["reviews"]:
            rows = await self._comment_rows(
                f"{base}/pulls/{number}/reviews",
                params={"per_page": limit, "page": pages["reviews"]},
            )
            if len(rows) == limit:
                next_pages["reviews"] = pages["reviews"] + 1
            for row in rows:
                if (comment := self._review_comment(row, thread.source_id)) is not None:
                    items.append((comment.timestamp, order, comment))
                    order += 1

        if pages["review_comments"]:
            rows = await self._comment_rows(
                f"{base}/pulls/{number}/comments",
                params={"per_page": limit, "page": pages["review_comments"]},
            )
            if len(rows) == limit:
                next_pages["review_comments"] = pages["review_comments"] + 1
            for comment in self._review_threads(rows, thread.source_id):
                items.append((comment.timestamp, order, comment))
                order += 1

        items.sort(key=lambda item: (item[0] is None, item[0] or 0, item[1]))
        cursor = (
            json.dumps(next_pages, sort_keys=True, separators=(",", ":"))
            if any(next_pages.values())
            else None
        )
        return Page(tuple(item[2] for item in items), next_position=cursor)

    @staticmethod
    def _parse_pull_cursor(position: PagePosition | None) -> dict[str, int]:
        if position is None:
            return {"comments": 1, "reviews": 1, "review_comments": 1}
        if not isinstance(position, str):
            raise ParseException("Invalid GitHub pull request comment cursor")
        try:
            payload = json.loads(position)
        except ValueError as exc:
            raise ParseException("Invalid GitHub pull request comment cursor") from exc
        if not isinstance(payload, dict):
            raise ParseException("Invalid GitHub pull request comment cursor")
        pages = {}
        for name in ("comments", "reviews", "review_comments"):
            value = payload.get(name, 0)
            if type(value) is not int or value < 0:
                raise ParseException("Invalid GitHub pull request comment cursor")
            pages[name] = value
        if not any(pages.values()):
            raise ParseException("Invalid GitHub pull request comment cursor")
        return pages

    async def _request_json(
        self,
        url: str,
        *,
        unavailable_message: str,
    ) -> Any:
        async with self.session.get(url, headers=_HEADERS) as response:
            if response.status in {404, 410, 451}:
                raise ContentUnavailableError(unavailable_message)
            if response.status == 429 or (
                response.status == 403
                and (
                    response.headers.get("X-RateLimit-Remaining") == "0"
                    or "Retry-After" in response.headers
                )
            ):
                raise ParseException("GitHub API 请求过于频繁，请稍后再试")
            if response.status != 200:
                raise ParseException(f"GitHub API 请求失败（HTTP {response.status}）")
            try:
                payload = await response.json()
            except (ClientError, TimeoutError, ValueError) as exc:
                raise ParseException("GitHub 返回了无效数据") from exc
        if not isinstance(payload, (dict, list)):
            raise ParseException("GitHub 返回了无效数据")
        return payload

    async def _comment_rows(
        self, url: str, *, params: dict[str, int]
    ) -> list[Any]:
        try:
            async with self.session.get(
                url, params=params, headers=_HEADERS
            ) as response:
                if response.status != 200:
                    raise ParseException(
                        f"GitHub 评论接口请求失败（HTTP {response.status}）"
                    )
                payload = await response.json()
        except (ClientError, TimeoutError, ValueError) as exc:
            raise ParseException("GitHub 未返回有效评论数据") from exc
        if not isinstance(payload, list):
            raise ParseException("GitHub 未返回有效评论数据")
        return payload

    def _validate_repository(self, owner: str, repo: str) -> None:
        if owner.casefold() in _RESERVED_OWNERS or repo in {".", ".."}:
            raise ContentUnavailableError("链接不是 GitHub 仓库主页")

    @staticmethod
    def _validate_item(payload: Any, number: int, kind: str) -> None:
        if (
            not isinstance(payload, dict)
            or payload.get("number") != number
            or not isinstance(payload.get("title"), str)
            or not payload["title"].strip()
        ):
            raise ContentUnavailableError(f"{kind} 不存在或无法公开访问")

    @staticmethod
    def _post_source_id(
        payload: dict[str, Any], owner: str, repo: str, number: int
    ) -> str:
        item_id = payload.get("id")
        return str(item_id) if isinstance(item_id, int) else f"{owner}/{repo}#{number}"

    @staticmethod
    def _state_extra(payload: dict[str, Any]) -> dict[str, Any]:
        state = payload.get("state")
        return {"info": state} if isinstance(state, str) and state else {}

    @staticmethod
    def _sum_counts(*values: object) -> int | None:
        counts = [parse_comment_count(value) for value in values]
        if all(count is None for count in counts):
            return None
        return sum(count or 0 for count in counts)

    @staticmethod
    def _parse_timestamp(value: object) -> int | None:
        if not isinstance(value, str) or not value.strip():
            return None
        with suppress(ValueError, OverflowError, OSError):
            return int(
                datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
            )
        return None

    @staticmethod
    def _reaction_like_count(value: object) -> int | None:
        if isinstance(value, dict):
            count = value.get("+1")
            if type(count) is int and count >= 0:
                return count
        return None

    def _author_from(self, value: object) -> Author | None:
        if not isinstance(value, dict):
            return None
        login = value.get("login")
        if not isinstance(login, str) or not login.strip():
            return None
        login = login.strip()
        avatar: Any = None
        avatar_url = value.get("avatar_url")
        if isinstance(avatar_url, str) and is_trusted_https_url(
            avatar_url, _MEDIA_DOMAINS
        ):
            avatar = self.downloader.download(avatar_url, default_suffix=".jpg")
        return Author(
            login,
            avatar=avatar,
            profile_url=f"https://github.com/{login}",
        )

    def _body_contents(self, raw_body: object, url: str) -> list[Content]:
        if isinstance(raw_body, str) and raw_body.strip():
            html = _MARKDOWN.render(raw_body)
            contents = article_contents(
                html,
                url,
                _MEDIA_DOMAINS,
                self.downloader,
                markdown=True,
                preserve_links=True,
            )
            if contents:
                return contents
        text = raw_body.strip() if isinstance(raw_body, str) else ""
        return [MarkdownContent(text)]

    def _comment_contents(
        self, raw_body: object, url: str, *, prefix: str = ""
    ) -> tuple[Content, ...]:
        text = raw_body.strip() if isinstance(raw_body, str) else ""
        if prefix and text:
            markdown_text = f"{prefix}\n\n{text}"
        else:
            markdown_text = prefix or text
        if not markdown_text:
            return ()
        html = _MARKDOWN.render(markdown_text)
        contents = article_contents(
            html,
            url,
            _MEDIA_DOMAINS,
            self.downloader,
            markdown=False,
        )
        cleaned = self._clean_comment_contents(contents)
        if cleaned:
            return tuple(cleaned)
        return (TextContent(markdown_text),)

    @staticmethod
    def _clean_comment_contents(contents: list[Content]) -> list[Content]:
        cleaned: list[Content] = []
        for item in contents:
            if isinstance(item, TextContent):
                text = re.sub(r"[ \t]+\n", "\n", item.text).strip()
                if text:
                    cleaned.append(TextContent(text))
            else:
                cleaned.append(item)
        return cleaned

    def _api_comment(
        self, row: object, url: str, *, prefix: str = ""
    ) -> Comment | None:
        if not isinstance(row, dict):
            return None
        contents = self._comment_contents(row.get("body"), url, prefix=prefix)
        if not contents:
            return None
        author = self._author_from(row.get("user"))
        return Comment(
            author=author.name if author else "",
            avatar=author.avatar if author else None,
            contents=contents,
            source_id=parse_comment_id(row.get("id")),
            timestamp=self._parse_timestamp(
                row.get("created_at") or row.get("submitted_at")
            ),
            like_count=self._reaction_like_count(row.get("reactions")),
        )

    def _review_comment(self, row: object, url: str) -> Comment | None:
        if not isinstance(row, dict):
            return None
        state = row.get("state")
        body = row.get("body")
        state_text = state.strip() if isinstance(state, str) else ""
        has_body = isinstance(body, str) and bool(body.strip())
        if not has_body and state_text not in _REVIEW_STATES_WITHOUT_BODY:
            return None
        prefix = (
            f"审查：{state_text}"
            if state_text and state_text != "COMMENTED"
            else ""
        )
        comment = self._api_comment(row, url, prefix=prefix)
        if comment is not None and comment.source_id is not None:
            comment = replace(comment, source_id=f"review-{comment.source_id}")
        return comment

    def _review_threads(self, rows: list[Any], url: str) -> list[Comment]:
        records: list[tuple[str | None, str | None, Comment]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            parent_id = parse_comment_id(row.get("in_reply_to_id"))
            prefix = ""
            path = row.get("path")
            if parent_id is None and isinstance(path, str) and path.strip():
                line = row.get("line") or row.get("original_line")
                prefix = (
                    f"{path.strip()}:{line}"
                    if isinstance(line, int) and line > 0
                    else path.strip()
                )
            comment = self._api_comment(row, url, prefix=prefix)
            if comment is None:
                continue
            records.append((comment.source_id, parent_id, comment))
        return self._build_threads(records)

    @staticmethod
    def _build_threads(
        records: list[tuple[str | None, str | None, Comment]]
    ) -> list[Comment]:
        if not records:
            return []
        keys: list[str] = []
        by_key: dict[str, Comment] = {}
        raw_parents: dict[str, str | None] = {}
        for index, (source_id, parent_id, comment) in enumerate(records):
            key = source_id or f"__item_{index}"
            keys.append(key)
            by_key[key] = comment
            raw_parents[key] = parent_id
        key_set = set(keys)
        parent_of = {
            key: parent if parent in key_set and parent != key else None
            for key, parent in raw_parents.items()
        }
        children: dict[str, list[str]] = {}
        for key in keys:
            if (parent := parent_of[key]) is not None:
                children.setdefault(parent, []).append(key)

        def descendants(key: str) -> list[str]:
            found: list[str] = []
            for child in children.get(key, []):
                found.append(child)
                found.extend(descendants(child))
            return found

        comments: list[Comment] = []
        for key in keys:
            if parent_of[key] is not None:
                continue
            nested = descendants(key)
            replies = []
            for child in nested:
                parent_id = parent_of[child]
                reply_name = by_key[parent_id].author if parent_id in by_key else ""
                direct_children = children.get(child, [])
                replies.append(
                    replace(
                        by_key[child],
                        reply_id=parent_id,
                        reply_name=reply_name,
                        reply_count=len(direct_children) or None,
                    )
                )
            comments.append(
                replace(
                    by_key[key],
                    replies=tuple(replies),
                    reply_count=len(nested) if nested else None,
                )
            )
        return comments

    def _read_discussion_comments(
        self, discussion: Tag, url: str
    ) -> list[Comment]:
        nodes = [
            node
            for node in discussion.select('[id^="discussioncomment-"]')
            if isinstance(node, Tag)
            and re.fullmatch(r"discussioncomment-\d+", str(node.get("id") or ""))
        ]
        if not nodes:
            return []
        by_id = {str(node["id"]): node for node in nodes}
        parent_of: dict[str, str | None] = {}
        for node in nodes:
            node_id = str(node["id"])
            parent = None
            for ancestor in node.parents:
                if isinstance(ancestor, Tag) and (
                    ancestor_id := str(ancestor.get("id") or "")
                ) in by_id:
                    parent = ancestor_id
                    break
            parent_of[node_id] = parent

        parsed: dict[str, Comment] = {}
        for node in nodes:
            node_id = str(node["id"])
            body_node = node.select_one(".js-comment-body")
            raw_contents = (
                article_contents(
                    body_node,
                    url,
                    _MEDIA_DOMAINS,
                    self.downloader,
                    markdown=False,
                )
                if body_node is not None
                else []
            )
            contents = tuple(self._clean_comment_contents(raw_contents))
            if not contents:
                text = body_node.get_text(" ", strip=True) if body_node else ""
                if text:
                    contents = (TextContent(text),)
            if not contents:
                continue
            author_node = node.select_one("a.author") or node.select_one(
                'a[data-hovercard-type="user"]'
            )
            author = self._discussion_author(node, url, author_node)
            parsed[node_id] = Comment(
                author=author.name if author else "",
                avatar=author.avatar if author else None,
                contents=contents,
                source_id=node_id.removeprefix("discussioncomment-"),
                timestamp=self._html_timestamp(node),
                like_count=self._html_like_count(node),
            )

        children: dict[str, list[str]] = {}
        for node_id in parsed:
            parent = parent_of.get(node_id)
            if parent in parsed:
                children.setdefault(parent, []).append(node_id)

        def descendants(node_id: str) -> list[str]:
            found: list[str] = []
            for child in children.get(node_id, []):
                found.append(child)
                found.extend(descendants(child))
            return found

        comments: list[Comment] = []
        for node in nodes:
            node_id = str(node["id"])
            if node_id not in parsed or parent_of.get(node_id) in parsed:
                continue
            nested = descendants(node_id)
            replies = []
            for child in nested:
                parent = parent_of.get(child)
                reply_name = parsed[parent].author if parent in parsed else ""
                direct_children = children.get(child, [])
                replies.append(
                    replace(
                        parsed[child],
                        reply_id=(
                            parent.removeprefix("discussioncomment-")
                            if parent
                            else None
                        ),
                        reply_name=reply_name,
                        reply_count=len(direct_children) or None,
                    )
                )
            comments.append(
                replace(
                    parsed[node_id],
                    replies=tuple(replies),
                    reply_count=len(nested) if nested else None,
                )
            )
        return comments

    def _discussion_author(
        self,
        container: Tag,
        url: str,
        link: Tag | None = None,
    ) -> Author | None:
        link = link or container.select_one("a.author") or container.select_one(
            'a[data-hovercard-type="user"]'
        )
        if link is None:
            return None
        name = link.get_text(" ", strip=True)
        href = link.get("href")
        href = href if isinstance(href, str) else ""
        if not name and href:
            name = href.strip("/").split("/")[-1]
        if not name:
            return None
        profile_url = None
        if href:
            candidate = urljoin(url, href)
            if is_trusted_https_url(candidate, ("github.com",)):
                profile_url = candidate
        avatar: Any = None
        image = container.select_one(
            "img.avatar-user, img.avatar, img[src*='avatars.githubusercontent.com']"
        )
        if image is not None:
            source = image.get("src")
            if isinstance(source, str):
                image_url = urljoin(url, source.strip())
                if is_trusted_https_url(image_url, _MEDIA_DOMAINS):
                    avatar = self.downloader.download(
                        image_url, default_suffix=".jpg"
                    )
        return Author(name, avatar=avatar, profile_url=profile_url)

    @staticmethod
    def _html_timestamp(container: Tag) -> int | None:
        node = container.select_one("relative-time[datetime]") or container.select_one(
            "time[datetime]"
        )
        if node is None:
            node = container.select_one("[datetime]")
        value = node.get("datetime") if node is not None else None
        return GitHubParser._parse_timestamp(value)

    @staticmethod
    def _html_like_count(container: Tag) -> int | None:
        node = container.select_one('button[data-reaction-content="+1"]')
        if node is None:
            return None
        match = re.search(r"(\d[\d,]*)", node.get_text(" ", strip=True))
        return parse_comment_count(match.group(1)) if match else None

    @staticmethod
    def _discussion_comment_count(
        soup: BeautifulSoup, fallback: int | None
    ) -> int | None:
        node = soup.select_one("#discussion-comment-count")
        if node is not None:
            text = node.get_text(" ", strip=True)
            match = re.search(
                r"([\d,]+)\s*(?:comments?|条评论|条留言|commentaires?|Kommentare?)",
                text,
                re.IGNORECASE,
            )
            if match:
                return parse_comment_count(match.group(1))
            if re.search(r"\b(?:no comments?|0 comments?)\b", text, re.IGNORECASE):
                return 0
        return fallback
