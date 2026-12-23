"""时间段参数的校验与解析，供 video_understand 和媒体处理共用。"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .errors import InsightError

MAX_SEGMENTS = 5
MAX_SEGMENT_SEC = 300.0


@dataclass(frozen=True)
class TimeSpec:
    """用户请求的单段时间；end_sec 为 None 表示到视频结尾。"""

    start_sec: float
    end_sec: float | None


@dataclass(frozen=True)
class ResolvedSegment:
    """按视频实际时长校验后的时间段。"""

    start_sec: float
    end_sec: float

    @property
    def duration_sec(self) -> float:
        return self.end_sec - self.start_sec


@dataclass(frozen=True)
class TimeSelection:
    """解析后的时间选择；segments 为空表示整段视频。"""

    segments: tuple[ResolvedSegment, ...] = ()
    explicit: bool = False
    trimmed_by_duration: bool = False
    trimmed_by_limit: bool = False


def _to_number(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise InsightError(f"{label}必须是数字秒，例如 30")
    if value is None:
        return 0.0
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise InsightError(f"{label}必须是数字秒，例如 30") from None
    if not math.isfinite(number):
        raise InsightError(f"{label}必须是有限的数字秒，例如 30")
    return number


def _add_spec(specs: list[TimeSpec], start: Any, end: Any, *, label: str = "") -> None:
    start_sec = _to_number(start, f"{label}开始时间")
    end_sec = _to_number(end, f"{label}结束时间")
    if start_sec < 0:
        raise InsightError(f"{label}开始时间不能为负数")
    if end_sec < 0:
        raise InsightError(f"{label}结束时间不能为负数；如果想到视频结尾请填 0")
    if end_sec != 0 and end_sec <= start_sec:
        raise InsightError(f"{label}结束时间必须大于开始时间")
    if end_sec != 0 and end_sec - start_sec > MAX_SEGMENT_SEC + 1e-6:
        raise InsightError(
            f"{label}时长 {end_sec - start_sec:g} 秒超过单段上限 "
            f"{MAX_SEGMENT_SEC:g} 秒，请拆成多段"
        )
    specs.append(TimeSpec(start_sec, None if end_sec == 0 else end_sec))


def parse_time_selection(
    start_sec: Any = 0, end_sec: Any = 0, segments: Any = None
) -> list[TimeSpec]:
    """解析并校验工具参数；返回空列表表示分析整段视频。

    Args:
        start_sec: 单个时间段的开始秒数。
        end_sec: 单个时间段的结束秒数，0 表示到视频结尾。
        segments: 多段列表，每项为 [开始秒数, 结束秒数]。

    Returns:
        规范化后的时间段列表；空列表表示整段视频。

    Raises:
        InsightError: 参数格式错误、越界或段数/单段时长超过上限。
    """
    items: list[Any] = []
    if segments is not None:
        if not isinstance(segments, (list, tuple)):
            raise InsightError("segments 必须是 [[起秒, 止秒], ...] 形式的数组")
        items = list(segments)

    if items:
        start_value = _to_number(start_sec, "start_sec ")
        end_value = _to_number(end_sec, "end_sec ")
        if start_value or end_value:
            raise InsightError(
                "不能同时提供 segments 和 start_sec/end_sec，请只用其中一种时间段写法"
            )
        if len(items) > MAX_SEGMENTS:
            raise InsightError(f"最多 {MAX_SEGMENTS} 段，当前 {len(items)} 段")
        specs: list[TimeSpec] = []
        for index, item in enumerate(items, 1):
            if (
                isinstance(item, (str, bytes))
                or not isinstance(item, (list, tuple))
                or len(item) != 2
            ):
                raise InsightError(
                    f"segments 第 {index} 段必须是 [起秒, 止秒] 两个数字"
                )
            _add_spec(specs, item[0], item[1], label=f"segments 第 {index} 段")
        return specs

    start_value = _to_number(start_sec, "start_sec ")
    end_value = _to_number(end_sec, "end_sec ")
    if not start_value and not end_value:
        return []
    specs = []
    _add_spec(specs, start_value, end_value)
    return specs


def resolve_time_selection(
    specs: Sequence[TimeSpec],
    duration_sec: float,
    *,
    max_total_sec: float | None = None,
) -> TimeSelection:
    """按视频实际时长校验时间段，并可按现有单次时长上限截断。

    Args:
        specs: parse_time_selection 返回的时间段列表。
        duration_sec: 探测到的视频实际时长。
        max_total_sec: 可选的单次分析总时长上限；超过时按顺序保留前面的内容。

    Returns:
        解析后的时间段信息；未指定时间段时 segments 为空。

    Raises:
        InsightError: 开始时间超出视频、单段超过 300 秒或时间段为空。
    """
    if not specs:
        return TimeSelection()
    if not math.isfinite(duration_sec) or duration_sec <= 0:
        raise InsightError("无法读取视频时长，不能按时间段分析")

    resolved: list[ResolvedSegment] = []
    trimmed_by_duration = False
    for index, spec in enumerate(specs, 1):
        start = max(0.0, float(spec.start_sec))
        if start >= duration_sec:
            raise InsightError(
                f"第 {index} 段开始时间 {start:g} 秒超过视频时长 {duration_sec:.1f} 秒"
            )
        end = duration_sec if spec.end_sec is None else float(spec.end_sec)
        if end > duration_sec:
            end = duration_sec
            trimmed_by_duration = True
        if end <= start:
            raise InsightError(
                f"第 {index} 段结束时间 {end:g} 秒不晚于开始时间 {start:g} 秒"
            )
        if end - start > MAX_SEGMENT_SEC + 1e-6:
            raise InsightError(
                f"第 {index} 段时长 {end - start:g} 秒超过单段上限 "
                f"{MAX_SEGMENT_SEC:g} 秒，请拆成多段"
            )
        resolved.append(ResolvedSegment(start, end))

    trimmed_by_limit = False
    if max_total_sec is not None and math.isfinite(max_total_sec) and max_total_sec > 0:
        limit = float(max_total_sec)
        if sum(segment.duration_sec for segment in resolved) > limit + 0.05:
            trimmed_by_limit = True
            remaining = limit
            limited: list[ResolvedSegment] = []
            for segment in resolved:
                if remaining <= 1e-6:
                    break
                take = min(segment.duration_sec, remaining)
                limited.append(
                    ResolvedSegment(segment.start_sec, segment.start_sec + take)
                )
                remaining -= take
            resolved = limited

    return TimeSelection(
        segments=tuple(resolved),
        explicit=True,
        trimmed_by_duration=trimmed_by_duration,
        trimmed_by_limit=trimmed_by_limit,
    )


def describe_time_selection(selection: TimeSelection) -> str:
    """生成给模型提示用的时间段说明；整段视频返回空字符串。"""
    if not selection.segments:
        return ""
    parts = [
        f"第 {index} 段：{segment.start_sec:g}–{segment.end_sec:g} 秒"
        for index, segment in enumerate(selection.segments, 1)
    ]
    text = "；".join(parts)
    notes: list[str] = []
    if selection.trimmed_by_duration:
        notes.append("请求的结束时间超过视频实际时长，已按实际结尾截断")
    if selection.trimmed_by_limit:
        notes.append("超过当前单次分析时长上限，后面部分已截断")
    if notes:
        text += "（" + "；".join(notes) + "）"
    return text
