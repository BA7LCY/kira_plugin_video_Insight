"""KiraAI-free fixtures shared by pure unit tests for link parsing."""

from __future__ import annotations

import copy


def bilibili_view_payload() -> dict:
    return {
        "code": 0,
        "message": "0",
        "data": {
            "bvid": "BV1xx411c7mD",
            "aid": 170001,
            "title": "测试视频 标题",
            "owner": {"name": "测试UP主", "mid": 42},
            "duration": 125,
            "desc": "这是测试简介。",
            "pic": "https://i0.hdslb.com/bfs/archive/cover.jpg",
            "cid": 111111,
            "pages": [
                {"page": 1, "part": "第一集", "duration": 60, "cid": 111111},
                {"page": 2, "part": "第二集", "duration": 65, "cid": 222222},
            ],
        },
    }


def bilibili_play_payload() -> dict:
    return {
        "code": 0,
        "message": "0",
        "data": {
            "quality": 32,
            "durl": [
                {
                    "url": "https://upos-sz-mirror.example.com/video.mp4?deadline=1",
                    "length": 60000,
                    "size": 1000000,
                }
            ],
        },
    }


class FakeBiliHTTP:
    """Small stand-in for SafeHTTP used by the Bilibili parser unit tests."""

    def __init__(
        self,
        view_payload: dict | None = None,
        play_payload: dict | None = None,
        *,
        resolved_url: str | None = None,
    ) -> None:
        self.view_payload = view_payload if view_payload is not None else bilibili_view_payload()
        self.play_payload = play_payload if play_payload is not None else bilibili_play_payload()
        self.resolved_url = resolved_url
        self.urls: list[str] = []
        self.header_sets: list[dict] = []
        self.resolved: list[str] = []
        self.view_exception: Exception | None = None
        self.play_exception: Exception | None = None
        self.closed = False

    async def fetch_json(
        self,
        url: str,
        headers: dict | None = None,
        *,
        timeout: float | None = None,
        max_bytes: int = 5 * 1024 * 1024,
    ):
        del timeout, max_bytes
        self.urls.append(url)
        self.header_sets.append(dict(headers or {}))
        if "/x/web-interface/view" in url:
            if self.view_exception is not None:
                raise self.view_exception
            return copy.deepcopy(self.view_payload)
        if "/x/player/playurl" in url:
            if self.play_exception is not None:
                raise self.play_exception
            return copy.deepcopy(self.play_payload)
        raise AssertionError(f"unexpected Bilibili URL: {url}")

    async def resolve_url(
        self,
        url: str,
        headers: dict | None = None,
        *,
        timeout: float | None = None,
        follow_redirects: bool = True,
    ) -> str:
        del headers, timeout, follow_redirects
        self.resolved.append(url)
        if self.resolved_url is None:
            raise RuntimeError("no resolved URL configured for this fake")
        return self.resolved_url

    async def aclose(self) -> None:
        self.closed = True
