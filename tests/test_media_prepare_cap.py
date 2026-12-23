"""媒体预处理大小上限覆盖测试。"""

from __future__ import annotations

import asyncio

import pytest
from video_insight_plugin.core.errors import InsightError
from video_insight_plugin.core.media import MediaProcessor
from video_insight_plugin.core.settings import load_settings


def test_prepare_accepts_custom_cap_above_default_data_uri_limit(
    ffmpeg_tools, large_video, tmp_path
):
    settings = load_settings(
        {"section_media": {"max_size_mb": 0.5, "oversize_action": "reject"}}
    )
    processor = MediaProcessor(settings, ffmpeg_tools)
    source_size = large_video.stat().st_size
    assert source_size > processor.effective_max_bytes
    with pytest.raises(InsightError, match="当前设置为拒绝处理超限视频"):
        asyncio.run(processor.prepare(large_video, tmp_path / "rejected"))
    prepared = asyncio.run(
        processor.prepare(
            large_video, tmp_path / "native", max_bytes=source_size + 1024
        )
    )
    assert prepared.path == large_video
    assert prepared.processing == "as_is"
    assert prepared.final_size_bytes == source_size


def test_effective_cap_accepts_limits_above_previous_data_uri_bound(ffmpeg_tools):
    for limit_mb in (60, 512):
        settings = load_settings({"section_media": {"max_size_mb": limit_mb}})
        processor = MediaProcessor(settings, ffmpeg_tools)
        assert processor.effective_max_bytes == int(limit_mb * 1024 * 1024)
