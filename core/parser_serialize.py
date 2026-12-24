"""把 Post 序列化为解析引擎对外的字段集合。

本模块移植自 astrbot_plugin_parser core/public_api.py 的 serialize_post，
保留上游字段及其出现条件，供解析 WebUI 搜索接口等使用。
"""

from __future__ import annotations

from collections.abc import Iterable
from math import isfinite
from typing import Any

from .parser_engine.models import (
    AudioContent,
    Comment,
    Content,
    FileContent,
    GalleryContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    LiveRoomContent,
    MarkdownContent,
    MediaContent,
    MediaSource,
    PollContent,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from .parser_engine.utils.chat import format_live_details
from .parser_engine.utils.counts import interaction_count_labels

# 与上游 service_protocol 中 TypedDict 对应的宽松类型别名。
MediaAsset = dict[str, Any]
ContentItem = dict[str, Any]
AuthorInfo = dict[str, Any]
CommentResponse = dict[str, Any]
GalleryInfo = dict[str, Any]
PostResponse = dict[str, Any]

_MEDIA_KINDS: dict[type[MediaContent], str] = {
    AudioContent: "audio",
    LivePhotoContent: "dynamic",
    FileContent: "file",
    ImageContent: "image",
    VideoContent: "video",
}


def serialize_post(
    post: Post,
    assets: dict[MediaSource, MediaAsset],
    *,
    include_reference: bool = True,
) -> PostResponse:
    """Serialize post contents in order and collect the exposed media sources.

    Args:
        post: The parsed post to serialize.
        assets: Payloads keyed by original source so one download can update
            every reference to the same media.
        include_reference: Whether to expand a quote or repost.

    Returns:
        The post payload with ordered reference items.
    """

    def media_asset(source: MediaSource) -> MediaAsset:
        if source not in assets:
            assets[source] = {
                "url": source.url or None,
                "path": None,
                "filename": source.filename or None,
                "format": None,
                "size_bytes": None,
                "error": None,
            }
        return assets[source]

    author: AuthorInfo | None = None
    if post.author is not None:
        avatar = post.author.avatar
        author = {
            "name": post.author.name,
            "description": post.author.description,
            "avatar": media_asset(avatar) if avatar is not None else None,
            "source_id": post.author.source_id,
            "profile_url": post.author.profile_url,
        }

    def serialize_contents(
        values: Iterable[Content], galleries: list[GalleryInfo] | None = None
    ) -> tuple[list[ContentItem], list[str]]:
        contents: list[ContentItem] = []
        text_parts: list[str] = []
        for content in values:
            if isinstance(content, GalleryContent):
                items, text = serialize_contents(content.items)
                if galleries is not None:
                    galleries.append(
                        {
                            "start_index": len(contents),
                            "item_count": len(items),
                            "background_audio": media_asset(content.background_audio)
                            if content.background_audio is not None
                            else None,
                            "background_start": content.background_start,
                        }
                    )
                contents.extend(items)
                text_parts.extend(text)
                continue
            if isinstance(content, (TextContent, MarkdownContent)):
                markdown = (
                    content.text
                    if isinstance(content, MarkdownContent)
                    else content.markdown
                )
                contents.append(
                    {
                        "kind": "markdown"
                        if markdown or isinstance(content, MarkdownContent)
                        else "text",
                        "text": markdown or content.text,
                    }
                )
                text_parts.append(content.text)
                continue
            if isinstance(content, PostReferenceContent):
                if include_reference or content.is_embedded:
                    contents.append(
                        {
                            "kind": "post_reference",
                            "relation": content.relation,
                            "post": serialize_post(
                                content.post,
                                assets,
                                include_reference=include_reference
                                and content.is_embedded,
                            ),
                        }
                    )
                continue
            if isinstance(content, LiveRoomContent):
                text = format_live_details(content)
                text_parts.append(text)
                room: ContentItem = {
                    "kind": "live_room",
                    "text": text,
                    "live_status": content.status,
                    "viewer_count": content.viewer_count,
                    "viewer_label": content.viewer_label,
                    "categories": list(content.categories),
                    "tags": list(content.tags),
                }
                if content.cover is not None:
                    room["cover"] = media_asset(content.cover.source)
                if content.keyframe is not None:
                    room["keyframe"] = media_asset(content.keyframe.source)
                contents.append(room)
                continue
            if isinstance(content, LinkContent):
                text_parts.append(content.plain_text)
                link: ContentItem = {"kind": "link", "url": content.url}
                if content.title:
                    link["title"] = content.title
                if content.description:
                    link["description"] = content.description
                if content.preview is not None:
                    link["preview"] = media_asset(content.preview)
                contents.append(link)
                continue
            if isinstance(content, PollContent):
                text = content.plain_text
                text_parts.append(text)
                contents.append(
                    {
                        "kind": "poll",
                        "text": text,
                        "options": [
                            {"text": option.text, "votes": option.votes}
                            for option in content.options
                        ],
                        "total_votes": content.total_votes,
                        "total_voters": content.total_voters,
                        "closed": content.closed,
                        "close_at": content.close_at,
                    }
                )
                continue
            if isinstance(content, StickerContent):
                text_parts.append(content.alt)
                contents.append(
                    {
                        "kind": "text",
                        "text": content.alt,
                        "media": media_asset(content.source),
                        "block": content.block,
                    }
                )
                continue
            if not isinstance(content, MediaContent):
                continue

            kind = _MEDIA_KINDS.get(type(content), "file")
            if isinstance(content, VideoContent) and content.animated:
                kind = "dynamic"
            item: ContentItem = {
                "kind": kind,
                "media": media_asset(content.source),
            }
            if (
                isinstance(
                    content, (AudioContent, FileContent, ImageContent, VideoContent)
                )
                and content.description
            ):
                item["description"] = content.description
                text_parts.append(content.description)
            if isinstance(content, ImageContent) and content.alt:
                item["alt"] = content.alt
            if isinstance(content, (ImageContent, VideoContent)) and content.dimensions:
                item["width"], item["height"] = content.dimensions
            if isinstance(content, (AudioContent, VideoContent)):
                if content.cover is not None:
                    item["cover"] = media_asset(content.cover)
                if content.title:
                    item["title"] = content.title
            if isinstance(content, AudioContent) and content.transcript:
                item["transcript"] = content.transcript
            if isinstance(content, VideoContent):
                if content.view_count is not None:
                    item["view_count"] = content.view_count
                if content.chapters:
                    item["chapters"] = [
                        {
                            "title": chapter.title,
                            "start": chapter.start,
                            "end": chapter.end,
                        }
                        for chapter in content.chapters
                    ]
                if content.subtitle_tracks:
                    item["subtitle_tracks"] = [
                        {
                            "language": track.language,
                            "format": track.format,
                            "url": track.source.url or None,
                            "automatic": track.automatic,
                            "name": track.name,
                        }
                        for track in content.subtitle_tracks
                    ]
                if content.ai_summary:
                    item["ai_summary"] = content.ai_summary
                    text_parts.append(content.ai_summary)
            if isinstance(content, LivePhotoContent):
                if content.preview is not None:
                    item["cover"] = media_asset(content.preview.source)
            if isinstance(content, (AudioContent, VideoContent, LivePhotoContent)):
                if content.duration > 0 and isfinite(content.duration):
                    item["duration"] = content.duration
            contents.append(item)
        return contents, text_parts

    def serialize_comment(comment: Comment) -> CommentResponse:
        contents, _ = serialize_contents(comment.contents)
        return {
            "author": comment.author,
            "avatar": media_asset(comment.avatar)
            if comment.avatar is not None
            else None,
            "contents": contents,
            "source_id": comment.source_id,
            "reply_id": comment.reply_id,
            "reply_name": comment.reply_name,
            "replies": [serialize_comment(reply) for reply in comment.replies],
            "pinned": comment.pinned,
            "timestamp": comment.timestamp,
            "reply_count": comment.reply_count,
            "like_count": comment.like_count,
            "location": comment.location,
            "author_liked": comment.author_liked,
            "device": comment.device,
        }

    galleries: list[GalleryInfo] = []
    contents, text_parts = serialize_contents(post.contents or (), galleries)
    response: PostResponse = {
        "platform": {
            "name": post.platform.name,
            "display_name": post.platform.display_name,
        },
        "source_id": post.source_id,
        "url": post.url,
        "title": post.title,
        "summary": post.summary,
        "author": author,
        "timestamp": post.timestamp,
        "updated_at": post.updated_at,
        "tags": list(post.tags),
        "cover": media_asset(post.cover.source) if post.cover is not None else None,
        "contents": contents if post.contents is not None else None,
        "text": "\n".join(part for part in text_parts if part.strip())
        if post.contents is not None
        else None,
        "duration": post.duration,
        "view_count": post.view_count,
    }
    if galleries:
        response["galleries"] = galleries
    if post.comments or post.comment_count is not None:
        response["comments"] = [serialize_comment(comment) for comment in post.comments]
        response["comment_count"] = post.comment_count
    if post.like_count is not None:
        response["like_count"] = post.like_count
    if post.favorite_count is not None:
        response["favorite_count"] = post.favorite_count
    if post.share_count is not None:
        response["share_count"] = post.share_count
    if labels := interaction_count_labels(post.approximate_counts):
        response["approximate_counts"] = labels
    return response
