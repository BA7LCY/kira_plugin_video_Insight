"""Offline tests for Bilibili av id extraction and the video reuse index."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("core.plugin")

from video_insight_plugin.core.bilibili import extract_reference
from video_insight_plugin.core.links import classify_source
from video_insight_plugin.core.video_reuse import (
    VideoReuseIndex,
    normalize_url_key,
    video_reuse_keys,
)


@pytest.mark.parametrize(
    "aid",
    [
        "170001",
        "117795668892929",
        "1177956688929290",
        "99999999999999999999",
    ],
)
def test_bilibili_av_ids_of_any_length_are_recognized(aid):
    text = f"https://www.bilibili.com/video/av{aid}/?p=2"

    reference = extract_reference(text)
    assert reference is not None
    assert reference.kind == "aid"
    assert reference.value == aid
    assert reference.page == 2

    spec = classify_source(f"看看这个 https://www.bilibili.com/video/av{aid}/")
    assert spec.kind == "bilibili"
    assert spec.reference is not None
    assert spec.reference.kind == "aid"
    assert spec.reference.value == aid


def test_long_av_url_does_not_raise_invalid_link_error():
    spec = classify_source("https://www.bilibili.com/video/av117795668892929/")
    assert spec.kind == "bilibili"
    assert spec.reference is not None
    assert spec.reference.value == "117795668892929"


def test_normalize_url_key_lowercases_host_and_drops_fragment():
    assert (
        normalize_url_key("HTTPS://Example.COM:443/Path/?b=2&a=1#frag")
        == "https://example.com/Path?b=2&a=1"
    )
    assert normalize_url_key("not a url") == ""
    assert normalize_url_key("ftp://example.com/v.mp4") == ""


def test_video_reuse_keys_cover_bilibili_ids_and_result_urls():
    text = "https://www.bilibili.com/video/av117795668892929/?p=2 快看"
    result_url = "https://www.bilibili.com/video/av117795668892929?p=2"

    keys = video_reuse_keys(text, extra_urls=(result_url, result_url))

    assert keys == (
        "bilibili:aid:117795668892929:p2",
        "url:https://www.bilibili.com/video/av117795668892929?p=2",
    )

    douyin_keys = video_reuse_keys(
        "share https://v.douyin.com/abc123/ and more",
        extra_urls=("https://www.douyin.com/video/123",),
    )
    assert douyin_keys == (
        "url:https://v.douyin.com/abc123",
        "url:https://www.douyin.com/video/123",
    )


def test_video_reuse_index_accepts_downloads_and_session_roots(tmp_path):
    downloads = tmp_path / "downloads"
    sessions = tmp_path / "sessions"
    outside = tmp_path / "outside"
    for directory in (downloads, sessions, outside):
        directory.mkdir()
    first = downloads / "first.mp4"
    second = sessions / "second.mp4"
    rejected = outside / "rejected.mp4"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    rejected.write_bytes(b"rejected")

    index = VideoReuseIndex(
        allowed_roots=[downloads, sessions],
        max_bytes=100,
        ttl_sec=60.0,
        clock=lambda: 100.0,
    )
    assert index.remember(("first",), first) is True
    assert index.remember(("second",), second) is True
    assert index.remember(("rejected",), rejected) is False
    assert index.lookup(("first",)) == first.resolve()
    assert index.lookup(("second",)) == second.resolve()
    assert index.lookup(("rejected",)) is None
    assert set(index.roots) == {downloads.resolve(), sessions.resolve()}


def test_video_reuse_index_rejects_bad_paths_and_oversized_files(tmp_path):
    root = tmp_path / "downloads"
    root.mkdir()
    oversized = root / "large.mp4"
    oversized.write_bytes(b"x" * 11)
    empty = root / "empty.mp4"
    empty.write_bytes(b"")
    subdir = root / "folder.mp4"
    subdir.mkdir()
    index = VideoReuseIndex(allowed_roots=[root], max_bytes=10)

    assert index.remember(("large",), oversized) is False
    assert index.remember(("empty",), empty) is False
    assert index.remember(("folder",), subdir) is False
    assert index.remember(("relative",), Path("downloads/v.mp4")) is False
    assert len(index) == 0


def test_video_reuse_index_expires_missing_and_tampered_entries(tmp_path):
    root = tmp_path / "downloads"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    video = root / "video.mp4"
    outside_video = outside / "outside.mp4"
    video.write_bytes(b"video")
    outside_video.write_bytes(b"outside")
    now = [100.0]

    index = VideoReuseIndex(
        allowed_roots=[root],
        max_bytes=100,
        ttl_sec=10.0,
        clock=lambda: now[0],
    )
    assert index.remember(("expires",), video) is True
    now[0] = 111.0
    assert index.lookup(("expires",)) is None
    assert len(index) == 0

    assert index.remember(("missing",), video) is True
    video.unlink()
    assert index.lookup(("missing",)) is None
    assert len(index) == 0

    video.write_bytes(b"video")
    assert index.remember(("tampered",), video) is True
    index._entries["tampered"].path = outside_video.resolve()
    assert index.lookup(("tampered",)) is None
    assert len(index) == 0


def test_video_reuse_index_ttl_zero_never_expires(tmp_path):
    root = tmp_path / "downloads"
    root.mkdir()
    video = root / "video.mp4"
    video.write_bytes(b"video")
    index = VideoReuseIndex(
        allowed_roots=[root],
        max_bytes=100,
        ttl_sec=0.0,
        clock=lambda: 1_000_000.0,
    )
    assert index.remember(("key",), video) is True
    assert index.lookup(("key",)) == video.resolve()
