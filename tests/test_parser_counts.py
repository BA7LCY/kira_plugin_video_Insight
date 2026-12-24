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
        (9999, None),
        (10000, "1.0w"),
        (10500, "1.1w"),
        (12345, "1.2w"),
        (45678, "4.6w"),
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
    assert "1.2w 次播放 · 2,300 个赞" in text
    assert "次播放" in text and "个赞" in text
