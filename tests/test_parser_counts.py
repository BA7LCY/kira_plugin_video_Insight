"""紧凑计数展示的离线测试。"""

from __future__ import annotations

import pytest

from video_insight_plugin.core.parser_engine.models import (
    Author,
    Platform,
    Post,
)
from video_insight_plugin.core.parser_engine.renderer.search_renderer import (
    SearchCandidateRenderer,
)
from video_insight_plugin.core.parser_engine.utils.counts import format_compact_count


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (None, None),
        (0, None),
        (999, None),
        (99_999, None),
        (100_000, "100.0k"),
        (100_050, "100.1k"),
        (123_456, "123.5k"),
        (456_789, "456.8k"),
        (999_949, "999.9k"),
        (999_950, "1.0M"),
        (1_000_000, "1.0M"),
        (1_234_567, "1.2M"),
        (999_949_999, "999.9M"),
        (999_950_000, "1.0B"),
        (1_234_567_890, "1.2B"),
    ],
)
def test_format_compact_count_rounds_to_one_decimal(count, expected):
    assert format_compact_count(count) == expected


def test_search_renderer_text_keeps_small_counts_raw():
    post = Post(
        Platform("bilibili", "Bilibili"),
        title="Example",
        author=Author("Creator"),
        view_count=12000,
        like_count=2300,
    )
    text = SearchCandidateRenderer.render_text({1: post})
    assert "12,000 次播放 · 2,300 个赞" in text
    assert "次播放" in text and "个赞" in text


def test_search_renderer_text_uses_compact_counts():
    post = Post(
        Platform("bilibili", "Bilibili"),
        title="Example",
        author=Author("Creator"),
        view_count=123_456,
        like_count=2_300_000,
    )
    text = SearchCandidateRenderer.render_text({1: post})
    assert "123.5k 次播放 · 2.3M 个赞" in text
    assert "次播放" in text and "个赞" in text
