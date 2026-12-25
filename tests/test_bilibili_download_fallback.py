"""B 站下载回退：DASH 失败后应继续尝试 HTML5，并给出可读错误。"""

from __future__ import annotations

import asyncio

import pytest

from video_insight_plugin.core.parser_engine.config import (
    CollectionConfig,
    PluginConfig,
    build_parser_config,
)
from video_insight_plugin.core.parser_engine.downloaders.aiohttp import (
    AiohttpDownloader,
)
from video_insight_plugin.core.parser_engine.exception import DownloadException
from video_insight_plugin.core.parser_engine.models import (
    DownloadPlan,
    DownloadTrack,
    MediaSource,
    VideoContent,
)
from video_insight_plugin.core.parser_engine.parsers.bilibili.parser import BilibiliParser
from video_insight_plugin.core.parser_engine.utils.media_files import generate_file_name

VIDEO_URL = "https://www.bilibili.com/video/BV1xx411c7mD"
HTML5_URL = "https://media.example.test/html5.mp4"
DASH_VIDEO = "https://media.example.test/dash-video.m4s"
DASH_VIDEO_BACKUP = "https://media.example.test/dash-video-backup.m4s"
DASH_AUDIO = "https://media.example.test/dash-audio.m4s"
DASH_AUDIO_BACKUP = "https://media.example.test/dash-audio-backup.m4s"


class _FakeCredential:
    def has_sessdata(self) -> bool:
        return False


class _FakeVideo:
    """只实现解析与回退会调用到的 B 站视频对象接口。"""

    credential = _FakeCredential()

    def __init__(self, html5_payload: dict) -> None:
        self.html5_payload = html5_payload
        self.download_url_calls: list[dict] = []

    async def get_info(self) -> dict:
        return {
            "bvid": "BV1xx411c7mD",
            "title": "回退测试视频",
            "desc": "简介正文",
            "duration": 61,
            "owner": {"mid": 7, "name": "测试UP主", "face": ""},
            "stat": {
                "view": 3,
                "danmaku": 3,
                "reply": 3,
                "favorite": 3,
                "coin": 3,
                "share": 3,
                "like": 3,
            },
            "pubdate": 1700000000,
            "ctime": 1700000000,
        }

    async def get_download_url(self, *, page_index: int = 0, html5: bool = False) -> dict:
        self.download_url_calls.append({"page_index": page_index, "html5": html5})
        if not html5:
            raise AssertionError("回退测试不应直接请求 DASH 接口")
        return self.html5_payload

    def get_aid(self) -> int:
        return 42


class _FakeDownloader:
    """模拟下载器：DASH 合并失败，HTML5 下载写出测试文件。"""

    def __init__(self, temp_dir, merge_error: BaseException) -> None:
        self.temp_dir = temp_dir
        self.merge_error = merge_error
        self.merge_calls: list[dict] = []
        self.download_calls: list[dict] = []
        self.download_plans: list[dict] = []
        self.last_plan = None

    def build_merge_plan(self, v_url, a_url, **kwargs):
        self.merge_calls.append({"v_url": v_url, "a_url": a_url, **kwargs})
        return DownloadPlan(
            tracks=(
                DownloadTrack(
                    kind="video",
                    url=v_url,
                    backup_urls=tuple(kwargs.get("video_backups", ())),
                ),
                DownloadTrack(
                    kind="audio",
                    url=a_url,
                    backup_urls=tuple(kwargs.get("audio_backups", ())),
                ),
            ),
            output_path=kwargs["output_path"],
            merge="mux_av",
            check_total_size=kwargs.get("check_total_size", False),
        )

    def build_download_plan(self, url, **kwargs):
        self.download_plans.append({"url": url, **kwargs})
        plan = DownloadPlan(
            tracks=(
                DownloadTrack(
                    kind=kwargs.get("kind", "video"),
                    url=url,
                    backup_urls=tuple(kwargs.get("backup_urls", ())),
                ),
            ),
            output_path=self.temp_dir / kwargs["file_name"],
        )
        self.last_plan = plan
        return plan

    def download(
        self,
        url,
        *,
        file_name=None,
        default_suffix="",
        headers=None,
        backup_urls=(),
        retries=None,
        kind=None,
    ):
        plan = self.build_download_plan(
            url,
            file_name=file_name,
            default_suffix=default_suffix,
            headers=headers,
            backup_urls=backup_urls,
            retries=retries,
            kind=kind,
        )

        async def load():
            return await self.execute_plan(plan)

        return MediaSource.from_url(url, load, plan=plan)

    def download_av_and_merge(
        self,
        v_url,
        a_url,
        *,
        output_path,
        headers=None,
        video_backups=(),
        audio_backups=(),
        check_total_size=False,
        duration=None,
        max_duration=None,
    ):
        plan = self.build_merge_plan(
            v_url,
            a_url,
            output_path=output_path,
            headers=headers,
            video_backups=video_backups,
            audio_backups=audio_backups,
            check_total_size=check_total_size,
            duration=duration,
            max_duration=max_duration,
        )

        async def load():
            return await self.execute_plan(plan)

        return MediaSource(load, plan=plan)

    async def execute_plan(self, plan):
        self.last_plan = plan
        if plan.merge == "mux_av":
            raise self.merge_error
        track = plan.tracks[0]
        self.download_calls.append(
            {
                "url": track.url,
                "file_name": plan.output_path.name,
                "backup_urls": track.backup_urls,
            }
        )
        path = plan.output_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"html5-video")
        return path


def _prepare_parser(tmp_path, html5_payload: dict, merge_error: BaseException):
    config = PluginConfig(
        data_dir=tmp_path / "data",
        parser=build_parser_config(),
        temp_dir=tmp_path / "tmp",
        collection=CollectionConfig(max_comments=0),
        max_duration=2700.0,
    )
    parser = BilibiliParser(config)
    video = _FakeVideo(html5_payload)
    extract_calls: list[int] = []

    async def get_video(*, bvid=None, avid=None):
        del bvid, avid
        return video

    async def extract_download_urls(
        video=None, *, bvid=None, avid=None, page_index: int = 0
    ):
        del video, bvid, avid
        extract_calls.append(page_index)
        return (DASH_VIDEO, DASH_VIDEO_BACKUP), (DASH_AUDIO, DASH_AUDIO_BACKUP)

    parser._get_video = get_video
    parser.extract_download_urls = extract_download_urls
    downloader = _FakeDownloader(config.temp_dir, merge_error)
    parser.downloader = downloader
    return parser, video, downloader, extract_calls


async def _parse_video(parser: BilibiliParser):
    keyword, matched = parser.search_url(VIDEO_URL)
    return await parser.parse(keyword, matched)


def _html5_payload(**overrides) -> dict:
    payload = {
        "format": "mp4",
        "durl": [{"url": HTML5_URL}],
    }
    payload.update(overrides)
    return {"video_info": payload}


def test_bilibili_dash_failure_falls_back_to_html5(tmp_path):
    async def scenario():
        parser, video, downloader, extract_calls = _prepare_parser(
            tmp_path,
            _html5_payload(),
            DownloadException("下载超时，请稍后重试"),
        )
        try:
            result = await _parse_video(parser)
            content = result.contents[0]
            assert isinstance(content, VideoContent)

            path = await content.source.get_path()

            expected_path = tmp_path / "tmp" / "BV1xx411c7mD-1.mp4"
            assert path == expected_path
            assert path.read_bytes() == b"html5-video"
            assert content.source.url == HTML5_URL
            assert extract_calls == [0]
            assert video.download_url_calls == [{"page_index": 0, "html5": True}]
            assert len(downloader.merge_calls) == 1
            merge = downloader.merge_calls[0]
            assert merge["v_url"] == DASH_VIDEO
            assert merge["a_url"] == DASH_AUDIO
            assert merge["output_path"] == expected_path
            assert merge["video_backups"] == (DASH_VIDEO_BACKUP,)
            assert merge["audio_backups"] == (DASH_AUDIO_BACKUP,)
            assert merge["check_total_size"] is True
            assert merge["headers"] is None
            assert merge["duration"] is None
            assert merge["max_duration"] is None
            assert downloader.download_calls == [
                {
                    "url": HTML5_URL,
                    "file_name": "BV1xx411c7mD-1.mp4",
                    "backup_urls": (),
                }
            ]
            assert downloader.download_plans == [
                {
                    "url": HTML5_URL,
                    "file_name": "BV1xx411c7mD-1.mp4",
                    "default_suffix": "",
                    "headers": None,
                    "backup_urls": (),
                    "retries": None,
                    "kind": None,
                }
            ]
            assert downloader.last_plan is not None
            assert downloader.last_plan.merge == "none"
        finally:
            await parser.close_session()

    asyncio.run(scenario())

def test_bilibili_fallback_reports_readable_error_when_mobile_mp4_missing(tmp_path):
    async def scenario():
        parser, video, downloader, _ = _prepare_parser(
            tmp_path,
            _html5_payload(format="flv"),
            DownloadException("下载超时，请稍后重试"),
        )
        try:
            result = await _parse_video(parser)
            content = result.contents[0]
            assert isinstance(content, VideoContent)

            with pytest.raises(DownloadException) as caught:
                await content.source.get_path()

            assert str(caught.value) == "B站移动端未返回完整的 MP4 下载地址"
            assert len(video.download_url_calls) == 1
            assert len(downloader.merge_calls) == 1
            assert downloader.download_calls == []
        finally:
            await parser.close_session()

    asyncio.run(scenario())


def test_bilibili_parser_builds_real_dash_and_html5_download_plans(tmp_path):
    """解析器闭包应调用真实下载器生成 DASH 合并计划和 HTML5 回退计划。"""

    async def scenario():
        config = PluginConfig(
            data_dir=tmp_path / "data",
            parser=build_parser_config(),
            temp_dir=tmp_path / "tmp",
            collection=CollectionConfig(max_comments=0),
            max_duration=2700.0,
        )
        parser = BilibiliParser(config)
        video = _FakeVideo(_html5_payload())

        async def get_video(*, bvid=None, avid=None):
            del bvid, avid
            return video

        async def extract_download_urls(
            video=None, *, bvid=None, avid=None, page_index: int = 0
        ):
            del video, bvid, avid, page_index
            return (DASH_VIDEO, DASH_VIDEO_BACKUP), (
                DASH_AUDIO,
                DASH_AUDIO_BACKUP,
            )

        parser._get_video = get_video
        parser.extract_download_urls = extract_download_urls
        assert isinstance(parser.downloader, AiohttpDownloader)
        plans: list[DownloadPlan] = []

        async def execute_plan(plan: DownloadPlan):
            plans.append(plan)
            if plan.merge == "mux_av":
                raise DownloadException("下载超时，请稍后重试")
            plan.output_path.parent.mkdir(parents=True, exist_ok=True)
            plan.output_path.write_bytes(b"html5-video")
            return plan.output_path

        parser.downloader.execute_plan = execute_plan
        try:
            result = await _parse_video(parser)
            content = result.contents[0]
            assert isinstance(content, VideoContent)
            path = await content.source.get_path()

            expected_path = tmp_path / "tmp" / "BV1xx411c7mD-1.mp4"
            assert path == expected_path
            assert len(plans) == 2
            dash, html5 = plans

            assert dash.backend == "http"
            assert dash.merge == "mux_av"
            assert dash.output_path == expected_path
            assert dash.check_total_size is True
            assert dash.retries == config.network.download_retry_times
            assert dash.max_size == config.max_size
            assert len(dash.tracks) == 2
            video_track, audio_track = dash.tracks
            assert video_track.kind == "video"
            assert video_track.url == DASH_VIDEO
            assert video_track.backup_urls == (DASH_VIDEO_BACKUP,)
            assert video_track.file_name == "video-" + generate_file_name(
                DASH_VIDEO, ".mp4"
            )
            assert video_track.default_suffix == ".mp4"
            assert video_track.duration is None
            assert video_track.max_duration is None
            assert video_track.max_size == config.max_size
            assert audio_track.kind == "audio"
            assert audio_track.url == DASH_AUDIO
            assert audio_track.backup_urls == (DASH_AUDIO_BACKUP,)
            assert audio_track.file_name == "audio-" + generate_file_name(
                DASH_AUDIO, ".mp3"
            )
            assert audio_track.default_suffix == ".mp3"
            assert audio_track.duration is None
            assert audio_track.max_duration is None
            assert audio_track.max_size == config.max_size

            assert html5.backend == "http"
            assert html5.merge == "none"
            assert html5.output_path == expected_path
            assert html5.check_total_size is False
            assert len(html5.tracks) == 1
            track = html5.tracks[0]
            assert track.kind == "video"
            assert track.url == HTML5_URL
            assert track.backup_urls == ()
            assert track.file_name == "BV1xx411c7mD-1.mp4"
            assert track.duration is None
            assert track.max_duration is None
            assert content.source.url == HTML5_URL
        finally:
            await parser.close_session()

    asyncio.run(scenario())
