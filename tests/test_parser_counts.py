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
        (1_000, "1.0k"),
        (1_050, "1.1k"),
        (12_345, "12.3k"),
        (45_678, "45.7k"),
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


def test_search_renderer_text_uses_compact_counts():
    post = Post(
        Platform("bilibili", "Bilibili"),
        title="Example",
        author=Author("Creator"),
        view_count=12000,
        like_count=2300,
    )
    text = SearchCandidateRenderer.render_text({1: post})
    assert "12.0k 次播放 · 2.3k 个赞" in text
    assert "次播放" in text and "个赞" in text
