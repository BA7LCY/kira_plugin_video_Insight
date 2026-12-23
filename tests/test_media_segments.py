"""分段裁剪与拼接的媒体层测试。"""

from __future__ import annotations

import asyncio

import pytest
from video_insight_plugin.core.errors import InsightError
from video_insight_plugin.core.media import cut_video_segments, probe_media
from video_insight_plugin.core.time_segments import (
    TimeSelection,
    parse_time_selection,
    resolve_time_selection,
)


def _run_tool(source, duration, **kwargs):
    return asyncio.run(probe_media(kwargs.pop("tools"), source))


def test_cut_video_segments_clips_multiple_ranges_and_keeps_audio(
    ffmpeg_tools, sample_video, tmp_path
):
    source_probe = asyncio.run(probe_media(ffmpeg_tools, sample_video))
    duration = source_probe.duration_sec
    selection = resolve_time_selection(
        parse_time_selection(
            segments=[
                [duration * 0.05, duration * 0.35],
                [duration * 0.55, duration * 0.85],
            ]
        ),
        duration,
        max_total_sec=60.0,
    )
    output = tmp_path / "clips.mp4"
    result = asyncio.run(
        cut_video_segments(
            sample_video,
            output,
            selection,
            tools=ffmpeg_tools,
            has_audio=source_probe.has_audio,
        )
    )
    assert result == output
    assert output.stat().st_size > 0
    probe = asyncio.run(probe_media(ffmpeg_tools, output))
    assert probe.has_video is True
    assert probe.has_audio is True
    expected = sum(segment.duration_sec for segment in selection.segments)
    assert abs(probe.duration_sec - expected) < 0.35


def test_cut_video_segments_single_range_to_end(ffmpeg_tools, sample_video, tmp_path):
    source_probe = asyncio.run(probe_media(ffmpeg_tools, sample_video))
    duration = source_probe.duration_sec
    start = duration * 0.25
    selection = resolve_time_selection(
        parse_time_selection(start_sec=start, end_sec=0),
        duration,
        max_total_sec=60.0,
    )
    output = tmp_path / "tail.mp4"
    asyncio.run(
        cut_video_segments(
            sample_video,
            output,
            selection,
            tools=ffmpeg_tools,
            has_audio=source_probe.has_audio,
        )
    )
    probe = asyncio.run(probe_media(ffmpeg_tools, output))
    assert probe.has_audio is True
    assert abs(probe.duration_sec - (duration - start)) < 0.35


def test_cut_video_segments_respects_existing_duration_limit(
    ffmpeg_tools, sample_video, tmp_path
):
    source_probe = asyncio.run(probe_media(ffmpeg_tools, sample_video))
    duration = source_probe.duration_sec
    selection = resolve_time_selection(
        parse_time_selection(
            segments=[
                [0.0, duration * 0.6],
                [duration * 0.7, duration],
            ]
        ),
        duration,
        max_total_sec=duration * 0.7,
    )
    assert selection.trimmed_by_limit is True
    assert len(selection.segments) == 2
    output = tmp_path / "limited.mp4"
    asyncio.run(
        cut_video_segments(
            sample_video,
            output,
            selection,
            tools=ffmpeg_tools,
            has_audio=source_probe.has_audio,
        )
    )
    probe = asyncio.run(probe_media(ffmpeg_tools, output))
    assert probe.has_audio is True
    expected = sum(segment.duration_sec for segment in selection.segments)
    assert abs(probe.duration_sec - expected) < 0.35


def test_cut_video_segments_rejects_empty_selection(
    ffmpeg_tools, sample_video, tmp_path
):
    with pytest.raises(InsightError, match="没有可用于裁剪"):
        asyncio.run(
            cut_video_segments(
                sample_video,
                tmp_path / "none.mp4",
                TimeSelection(),
                tools=ffmpeg_tools,
                has_audio=True,
            )
        )
