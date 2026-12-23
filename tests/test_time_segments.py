"""时间段参数与解析测试。"""

from __future__ import annotations

import pytest
from video_insight_plugin.core.errors import InsightError
from video_insight_plugin.core.time_segments import (
    MAX_SEGMENTS,
    ResolvedSegment,
    TimeSelection,
    TimeSpec,
    describe_time_selection,
    parse_time_selection,
    resolve_time_selection,
)


def test_parse_time_selection_empty_means_full_video():
    assert parse_time_selection() == []
    assert parse_time_selection(start_sec=0, end_sec=0) == []
    assert parse_time_selection(segments=[]) == []


def test_parse_time_selection_single_and_segments():
    assert parse_time_selection(start_sec=2, end_sec=5) == [TimeSpec(2.0, 5.0)]
    assert parse_time_selection(start_sec=10, end_sec=0) == [TimeSpec(10.0, None)]
    assert parse_time_selection(segments=[[0, 10], [20, 0]]) == [
        TimeSpec(0.0, 10.0),
        TimeSpec(20.0, None),
    ]


def test_parse_time_selection_accepts_numeric_strings_and_five_segments():
    specs = parse_time_selection(segments=[[0, "1.5"], [2, 3], [4, 5], [6, 7], [8, 9]])
    assert len(specs) == MAX_SEGMENTS
    with pytest.raises(InsightError, match="最多 5 段"):
        parse_time_selection(segments=[[0, 1]] * 6)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"start_sec": -1, "end_sec": 0}, "不能为负数"),
        ({"start_sec": 0, "end_sec": -1}, "想到视频结尾请填 0"),
        ({"start_sec": 5, "end_sec": 5}, "必须大于开始时间"),
        ({"start_sec": 0, "end_sec": 10, "segments": [[0, 2]]}, "不能同时提供"),
        ({"segments": "0-2"}, "必须是"),
        ({"segments": [[0, 2, 3]]}, "两个数字"),
        ({"segments": [[True, 2]]}, "数字秒"),
        ({"segments": [[0, float("nan")]]}, "有限"),
        ({"segments": [[0, 301]]}, "超过单段上限"),
    ],
)
def test_parse_time_selection_rejects_bad_input(kwargs, message):
    with pytest.raises(InsightError) as excinfo:
        parse_time_selection(**kwargs)
    assert message in str(excinfo.value)


def test_resolve_time_selection_uses_actual_duration():
    specs = parse_time_selection(segments=[[0, 10], [20, 0]])
    selection = resolve_time_selection(specs, 30.0)
    assert selection.explicit is True
    assert selection.segments == (
        ResolvedSegment(0.0, 10.0),
        ResolvedSegment(20.0, 30.0),
    )
    assert selection.trimmed_by_duration is False
    assert selection.trimmed_by_limit is False


def test_resolve_time_selection_clamps_end_and_marks_truncation():
    selection = resolve_time_selection(
        parse_time_selection(start_sec=5, end_sec=100), 20.0
    )
    assert selection.segments == (ResolvedSegment(5.0, 20.0),)
    assert selection.trimmed_by_duration is True


def test_resolve_time_selection_rejects_out_of_range_and_overlong():
    with pytest.raises(InsightError, match="超过视频时长"):
        resolve_time_selection(parse_time_selection(start_sec=21, end_sec=22), 20.0)
    with pytest.raises(InsightError, match="超过单段上限"):
        resolve_time_selection(parse_time_selection(start_sec=1, end_sec=0), 302.0)
    with pytest.raises(InsightError, match="不晚于开始时间"):
        resolve_time_selection([TimeSpec(5.0, 5.0)], 20.0)


def test_resolve_time_selection_applies_existing_duration_limit_in_order():
    specs = parse_time_selection(segments=[[0, 4], [10, 14], [20, 24]])
    selection = resolve_time_selection(specs, 30.0, max_total_sec=5.0)
    assert selection.segments == (
        ResolvedSegment(0.0, 4.0),
        ResolvedSegment(10.0, 11.0),
    )
    assert selection.trimmed_by_limit is True


def test_resolve_time_selection_within_limit_keeps_all_segments():
    selection = resolve_time_selection(
        parse_time_selection(segments=[[0, 2], [5, 7]]), 30.0, max_total_sec=60.0
    )
    assert selection.segments == (
        ResolvedSegment(0.0, 2.0),
        ResolvedSegment(5.0, 7.0),
    )
    assert selection.trimmed_by_limit is False


def test_describe_time_selection_lists_ranges_and_truncation():
    selection = resolve_time_selection(
        parse_time_selection(segments=[[0, 2], [5, 7]]), 30.0
    )
    text = describe_time_selection(selection)
    assert "第 1 段：0–2 秒" in text
    assert "第 2 段：5–7 秒" in text
    assert describe_time_selection(TimeSelection()) == ""

    truncated = resolve_time_selection(
        parse_time_selection(start_sec=5, end_sec=100), 20.0
    )
    text = describe_time_selection(truncated)
    assert "第 1 段：5–20 秒" in text
    assert "超过视频实际时长" in text
