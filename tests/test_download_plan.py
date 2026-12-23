"""下载计划生成：直链、B 站 DASH、yt-dlp 与 HLS。"""

from __future__ import annotations

import pytest

from _parser_support import make_engine_config
from video_insight_plugin.core.parser_engine.downloaders.aiohttp import AiohttpDownloader
from video_insight_plugin.core.parser_engine.downloaders.ytdlp import (
    YtDlpDownloader,
    YtDlpVideoInfo,
)
from video_insight_plugin.core.parser_engine.models import (
    DownloadPlan,
    DownloadTrack,
    MediaSource,
    ParseResult,
    Platform,
    VideoContent,
)
from video_insight_plugin.core.parser_engine.utils.media_files import generate_file_name

VIDEO_URL = "https://media.example.test/video.mp4"
AUDIO_URL = "https://media.example.test/audio.m4s"
VIDEO_BACKUP_URL = "https://backup.example.test/video.mp4"
AUDIO_BACKUP_URL = "https://backup.example.test/audio.m4s"


def test_download_plan_validation(tmp_path):
    track = DownloadTrack(kind="video", url=VIDEO_URL)
    with pytest.raises(ValueError):
        DownloadTrack(kind="video", url="")
    with pytest.raises(ValueError):
        DownloadPlan(tracks=(), output_path=tmp_path / "out.mp4")
    with pytest.raises(ValueError):
        DownloadPlan(
            tracks=(track,), output_path=tmp_path / "out.mp4", merge="mux_av"
        )
    with pytest.raises(ValueError):
        DownloadPlan(tracks=(track,), output_path=tmp_path / "out.mp4", retries=-1)


def test_infer_download_kind_by_name_and_suffix(tmp_path):
    config = make_engine_config(tmp_path)
    downloader = AiohttpDownloader(config)
    assert downloader.build_download_plan("https://x.test/a.mp4").tracks[0].kind == "video"
    assert downloader.build_download_plan("https://x.test/a.mp3").tracks[0].kind == "audio"
    assert downloader.build_download_plan("https://x.test/a.jpg").tracks[0].kind == "image"
    assert downloader.build_download_plan("https://x.test/a.bin").tracks[0].kind == "file"
    assert (
        downloader.build_download_plan("https://x.test/a", default_suffix=".png")
        .tracks[0]
        .kind
        == "image"
    )


def test_aiohttp_build_download_plan_and_download_source(tmp_path):
    config = make_engine_config(tmp_path)
    downloader = AiohttpDownloader(
        config, headers={"User-Agent": "test-agent", "Cookie": "session=secret"}
    )
    plan = downloader.build_download_plan(
        "https://media.example.test/stream",
        file_name="clip.mp4",
        backup_urls=(VIDEO_BACKUP_URL,),
        retries=3,
        duration=12.5,
        max_duration=60.0,
        expected_size=1024,
    )
    assert plan.backend == "http"
    assert plan.merge == "none"
    assert plan.output_path == config.temp_dir / "clip.mp4"
    assert plan.retries == 3
    assert plan.max_size == config.max_size

    track = plan.tracks[0]
    assert track.kind == "video"
    assert track.url == "https://media.example.test/stream"
    assert track.backup_urls == (VIDEO_BACKUP_URL,)
    assert track.headers == downloader.default_headers
    assert track.headers is not downloader.default_headers
    assert track.file_name == "clip.mp4"
    assert track.default_suffix == ""
    assert track.max_size == config.max_size
    assert track.expected_size == 1024
    assert track.duration == 12.5
    assert track.max_duration == 60.0

    source = downloader.download("https://media.example.test/song.mp3")
    assert isinstance(source, MediaSource)
    assert source.url == "https://media.example.test/song.mp3"
    assert source.plan is not None
    assert source.plan.backend == "http"
    assert source.plan.tracks[0].kind == "audio"
    assert source.plan.tracks[0].file_name is None
    assert source.plan.output_path == config.temp_dir / generate_file_name(
        "https://media.example.test/song.mp3"
    )


def test_aiohttp_build_merge_plan_for_dash(tmp_path):
    config = make_engine_config(tmp_path, max_size=5000)
    downloader = AiohttpDownloader(config)
    output_path = config.temp_dir / "BV1xx411c7mD-1.mp4"
    plan = downloader.build_merge_plan(
        VIDEO_URL,
        AUDIO_URL,
        output_path=output_path,
        video_backups=(VIDEO_BACKUP_URL,),
        audio_backups=(AUDIO_BACKUP_URL,),
        check_total_size=True,
        duration=61.0,
        max_duration=2700.0,
    )
    assert plan.backend == "http"
    assert plan.merge == "mux_av"
    assert plan.output_path == output_path
    assert plan.max_size == 5000
    assert plan.retries == config.network.download_retry_times
    assert plan.check_total_size is True

    video_track, audio_track = plan.tracks
    assert video_track.kind == "video"
    assert video_track.url == VIDEO_URL
    assert video_track.backup_urls == (VIDEO_BACKUP_URL,)
    assert video_track.file_name == "video-" + generate_file_name(
        VIDEO_URL, ".mp4"
    )
    assert video_track.max_size == 5000
    assert video_track.duration == 61.0
    assert video_track.max_duration == 2700.0
    assert audio_track.kind == "audio"
    assert audio_track.url == AUDIO_URL
    assert audio_track.backup_urls == (AUDIO_BACKUP_URL,)
    assert audio_track.file_name == "audio-" + generate_file_name(
        AUDIO_URL, ".mp3"
    )
    assert audio_track.max_size == 5000
    assert audio_track.duration == 61.0
    assert audio_track.max_duration == 2700.0
    assert video_track.headers == audio_track.headers
    assert video_track.headers is not audio_track.headers

    source = downloader.download_av_and_merge(
        VIDEO_URL,
        AUDIO_URL,
        output_path=output_path,
        check_total_size=True,
    )
    assert source.plan is not None
    assert source.plan.merge == "mux_av"
    assert source.plan.output_path == output_path
    assert source.url == ""


def test_ytdlp_plan_builders_include_network_and_media_metadata(tmp_path):
    config = make_engine_config(tmp_path)
    config.network.download_retry_times = 4
    downloader = YtDlpDownloader(config, headers={"User-Agent": "test-agent"})
    url = "https://example.test/watch?v=1"
    info = YtDlpVideoInfo(
        title="测试",
        channel="channel",
        uploader="uploader",
        duration=42,
        timestamp=1700000000,
        thumbnail="https://example.test/thumb.jpg",
        description="",
        channel_id="channel-id",
    )
    downloader.info_cache[(url, "best", False)] = info

    plan = downloader.build_download_plan(
        url, backup_urls=("https://backup.example.test/watch?v=1",)
    )
    assert plan.backend == "yt_dlp"
    assert plan.merge == "none"
    assert plan.output_path == config.temp_dir / generate_file_name(url, ".mp4")
    assert plan.retries == 0
    assert plan.options == {"mode": "best"}
    track = plan.tracks[0]
    assert track.kind == "video"
    assert track.url == url
    assert track.backup_urls == ("https://backup.example.test/watch?v=1",)
    assert track.headers == {"User-Agent": "test-agent"}
    assert track.headers is not downloader.default_headers
    assert track.duration == 42.0
    assert track.max_duration == config.max_duration
    assert track.options == {
        "mode": "best",
        "format": "best",
        "cookiefile": None,
        "node": False,
    }
    source = downloader.download(url)
    assert source.plan is not None
    assert source.plan.backend == "yt_dlp"
    assert source.plan.tracks[0].duration == 42.0

    relaxed = downloader.build_video_relaxed_plan(url, format="bestvideo")
    assert relaxed.backend == "yt_dlp"
    assert relaxed.retries == 4
    assert relaxed.options == {"mode": "relaxed"}
    assert relaxed.output_path == config.temp_dir / (generate_file_name(url) + ".mp4")
    relaxed_track = relaxed.tracks[0]
    assert relaxed_track.kind == "video"
    assert relaxed_track.duration == 42.0
    assert relaxed_track.max_duration == config.max_duration
    assert relaxed_track.options["mode"] == "relaxed"
    assert relaxed_track.options["format"] == "bestvideo"
    relaxed_source = downloader.download_video_relaxed(url)
    assert relaxed_source.plan is not None
    assert relaxed_source.plan.backend == "yt_dlp"

    hls_url = "https://example.test/master.m3u8"
    hls = downloader.build_hls_plan(
        hls_url,
        video_name="clip.mp4",
        legacy_cache_name="old.ts",
        backup_urls=("https://backup.example.test/master.m3u8",),
    )
    assert hls.backend == "yt_dlp"
    assert hls.retries == 4
    assert hls.output_path == config.temp_dir / "clip.mp4"
    assert hls.options == {"mode": "hls"}
    hls_track = hls.tracks[0]
    assert hls_track.kind == "video"
    assert hls_track.url == hls_url
    assert hls_track.backup_urls == ("https://backup.example.test/master.m3u8",)
    assert hls_track.file_name == "clip.mp4"
    assert hls_track.default_suffix == ".mp4"
    assert hls_track.max_size == config.max_size
    assert hls_track.max_duration == config.max_duration
    assert hls_track.options == {"mode": "hls", "legacy_cache_name": "old.ts"}
    hls_source = downloader.download_hls_video(
        hls_url, video_name="clip.mp4", legacy_cache_name="old.ts"
    )
    assert hls_source.url == hls_url
    assert hls_source.plan is not None
    assert hls_source.plan.options == {"mode": "hls"}


def test_parse_result_collects_unique_download_plans(tmp_path):
    config = make_engine_config(tmp_path)
    downloader = AiohttpDownloader(config)
    plan_a = downloader.build_download_plan(
        "https://example.test/a.mp4", file_name="a.mp4"
    )
    plan_b = downloader.build_download_plan(
        "https://example.test/b.jpg", file_name="b.jpg"
    )
    source_a1 = MediaSource.from_path(tmp_path / "a1.mp4", plan=plan_a)
    source_a2 = MediaSource.from_path(tmp_path / "a2.mp4", plan=plan_a)
    source_b = MediaSource.from_path(tmp_path / "b.jpg", plan=plan_b)
    result = ParseResult(
        platform=Platform("test", "测试"),
        contents=[
            VideoContent(source_a1),
            VideoContent(source_a2),
            VideoContent(source_b),
        ],
    )
    assert list(result.iter_download_plans()) == [plan_a, plan_b]
