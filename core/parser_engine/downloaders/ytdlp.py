"""Extract metadata and download media with yt-dlp."""

import asyncio
from asyncio import to_thread
from collections import OrderedDict
from contextlib import suppress
from gc import collect
from io import StringIO
from pathlib import Path
from re import fullmatch
from sys import float_info
from tempfile import TemporaryDirectory
from threading import Event
from traceback import clear_frames
from typing import Any
from urllib.parse import urlsplit

import yt_dlp
from msgspec import Struct, convert
from yt_dlp.utils import DownloadCancelled, DownloadError

from ..compat import logger

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..exception import (
    DownloadException,
    DurationLimitException,
    ParseException,
    SizeLimitException,
    ZeroSizeException,
)
from ..models import DownloadPlan, DownloadTrack, MediaSource, SubtitleTrack, VideoChapter
from ..utils.counts import parse_count
from ..utils.media_files import generate_file_name
from ..utils.transcode import write_mp4_with_aac_lc
from ..utils.url import is_trusted_https_url
from .aiohttp import AiohttpDownloader
from .base import BaseDownloader
from .common import download_candidates


class YtDlpVideoInfo(Struct):
    title: str
    """标题"""
    channel: str
    """频道名称"""
    uploader: str
    """上传者 id"""
    duration: int
    """时长"""
    timestamp: int
    """发布时间戳"""
    thumbnail: str
    """封面图片"""
    description: str
    """简介"""
    channel_id: str
    """频道 id"""
    width: int | None = None
    height: int | None = None
    url: str = ""
    size: int = 0
    webpage_url: str | None = None
    view_count: int | None = None
    comment_count: int | None = None
    tags: tuple[str, ...] = ()
    like_count: int | None = None
    save_count: int | None = None
    repost_count: int | None = None
    chapters: tuple[VideoChapter, ...] = ()
    subtitles: dict[str, Any] = {}
    automatic_captions: dict[str, Any] = {}

    @property
    def author_name(self) -> str:
        return f"{self.channel}@{self.uploader}"


def read_video_chapters(raw: object) -> tuple[VideoChapter, ...]:
    """Normalize chapters in the extractor's original order.

    Args:
        raw: yt-dlp chapter list.

    Returns:
        Chapters with valid start times, in seconds.
    """
    if not isinstance(raw, list):
        return ()
    chapters = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        start, end = entry.get("start_time"), entry.get("end_time")
        if type(start) not in (int, float) or not 0 <= start <= float_info.max:
            continue
        title = entry.get("title")
        chapters.append(
            VideoChapter(
                title if isinstance(title, str) else "",
                float(start),
                float(end)
                if type(end) in (int, float) and start <= end <= float_info.max
                else None,
            )
        )
    return tuple(chapters)


def read_subtitle_tracks(
    subtitles: object,
    automatic_captions: object,
    downloader: AiohttpDownloader,
    *,
    hosts: tuple[str, ...],
) -> tuple[SubtitleTrack, ...]:
    """Build deferred subtitle sources from existing extractor metadata.

    Args:
        subtitles: Manual renditions keyed by language.
        automatic_captions: Automatic renditions keyed by language.
        downloader: Owner of the deferred track requests.
        hosts: Approved subtitle hosts.

    Returns:
        The available renditions in extractor order within each group.
    """
    tracks = []
    for automatic, group in ((False, subtitles), (True, automatic_captions)):
        if not isinstance(group, dict):
            continue
        for language, renditions in group.items():
            if (
                not isinstance(language, str)
                or not language
                or not isinstance(renditions, list)
            ):
                continue
            for rendition in renditions:
                if not isinstance(rendition, dict):
                    continue
                url, fmt, name = (rendition.get(key) for key in ("url", "ext", "name"))
                if not (
                    isinstance(url, str)
                    and is_trusted_https_url(url, hosts)
                    and urlsplit(url).hostname in hosts
                    and isinstance(fmt, str)
                    and fullmatch(r"[A-Za-z0-9]+", fmt)
                ):
                    continue
                tracks.append(
                    SubtitleTrack(
                        language,
                        fmt,
                        downloader.download(url, default_suffix=f".{fmt}"),
                        automatic,
                        name if isinstance(name, str) else "",
                    )
                )
    return tuple(tracks)


class YtDlpDownloader(BaseDownloader):
    """Extract media metadata and load video on demand.

    Args:
        config: Plugin configuration.
        headers: Default request headers, copied at construction.
        proxy: Proxy URL for yt-dlp, or None to connect directly.
    """

    def __init__(
        self,
        config: PluginConfig,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
    ) -> None:
        self.cfg = config
        self.temp_dir = self.cfg.temp_dir
        self.default_headers = (COMMON_HEADER if headers is None else headers).copy()
        # An empty proxy disables yt-dlp's automatic proxy discovery.
        self.proxy = proxy or ""
        self.info_cache: OrderedDict[tuple[str, str | None, bool], YtDlpVideoInfo] = (
            OrderedDict()
        )

    @staticmethod
    def client(opts: dict[str, Any]) -> yt_dlp.YoutubeDL:
        """Create a yt-dlp client for a single operation.

        Args:
            opts: yt-dlp options for the operation.

        Returns:
            A client to use as a context manager.
        """
        if cookiefile := opts.get("cookiefile"):
            opts = opts.copy()
            try:
                # yt-dlp saves its session cookies when the client closes.
                contents = Path(cookiefile).read_text(encoding="utf-8")
            except FileNotFoundError:
                opts.pop("cookiefile")
            else:
                opts["cookiefile"] = StringIO(contents)
        return yt_dlp.YoutubeDL(opts)  # pyright: ignore[reportArgumentType]

    async def extract_info(
        self,
        url: str,
        *,
        cookiefile: Path | None = None,
        headers: dict[str, str] | None = None,
        format: str | None = None,
        node: bool = False,
    ) -> YtDlpVideoInfo:
        opts = {
            "quiet": True,
            "skip_download": True,
            "ignore_no_formats_error": True,
            "http_headers": self.default_headers if headers is None else headers,
            "proxy": self.proxy,
        }
        if cookiefile and cookiefile.is_file():
            opts["cookiefile"] = str(cookiefile)
        if format:
            opts["format"] = format
        if node:
            opts["js_runtimes"] = {"node": {}}
        with self.client(opts) as ydl:
            raw = await to_thread(ydl.extract_info, url, download=False)
            if not raw:
                raise ParseException("获取视频信息失败")
        # Merged formats describe two streams, so there is no single media URL.
        media_url = ""
        size = 0
        direct_url = raw.get("url")
        if (
            not raw.get("requested_formats")
            and raw.get("protocol") not in ("http_dash_segments", "mhtml")
            and isinstance(direct_url, str)
            and direct_url.startswith(("http://", "https://"))
        ):
            media_url = direct_url
            filesize = raw.get("filesize")
            if isinstance(filesize, int) and filesize > 0:
                size = filesize
        tags = raw.get("tags")
        info = convert(
            {
                **raw,
                "url": media_url,
                "size": size,
                "view_count": parse_count(raw.get("view_count")),
                "comment_count": parse_count(raw.get("comment_count")),
                "tags": tuple(tag for tag in tags if isinstance(tag, str) and tag)
                if isinstance(tags, (list, tuple))
                else (),
                "like_count": parse_count(raw.get("like_count")),
                "save_count": parse_count(raw.get("save_count")),
                "repost_count": parse_count(raw.get("repost_count")),
                "chapters": read_video_chapters(raw.get("chapters")),
                "subtitles": raw["subtitles"]
                if isinstance(raw.get("subtitles"), dict)
                else {},
                "automatic_captions": raw["automatic_captions"]
                if isinstance(raw.get("automatic_captions"), dict)
                else {},
            },
            YtDlpVideoInfo,
        )
        self.info_cache[url, format, node] = info
        if len(self.info_cache) > 20:
            self.info_cache.popitem(last=False)
        return info

    async def extract_raw(
        self,
        url: str,
        *,
        cookiefile: Path | None = None,
        headers: dict[str, str] | None = None,
        format: str | None = None,
        node: bool = False,
        no_warnings: bool = False,
    ) -> dict[str, Any] | None:
        """Extract the original yt-dlp metadata for platform-specific processing.

        Args:
            url: Page or media URL to inspect.
            cookiefile: Path to a Netscape-format cookie file.
            headers: HTTP headers used for extraction.
            format: Optional yt-dlp format selector.
            node: Enable the Node.js runtime.
            no_warnings: Suppress yt-dlp warning output.

        Returns:
            The extracted metadata, or None if no mapping was returned.
        """
        opts = {
            "quiet": True,
            "skip_download": True,
            "http_headers": self.default_headers if headers is None else headers,
            "proxy": self.proxy,
        }
        if cookiefile and cookiefile.is_file():
            opts["cookiefile"] = str(cookiefile)
        if format:
            opts["format"] = format
        if node:
            opts["js_runtimes"] = {"node": {}}
        if no_warnings:
            opts["no_warnings"] = True

        with self.client(opts) as ydl:
            raw = await to_thread(ydl.extract_info, url, download=False)
        return dict(raw) if isinstance(raw, dict) else None

    def build_download_plan(
        self,
        url: str,
        *,
        file_name: str | None = None,
        cookiefile: Path | None = None,
        headers: dict[str, str] | None = None,
        format: str | None = None,
        node: bool = False,
        backup_urls: tuple[str, ...] = (),
    ) -> DownloadPlan:
        """为 yt-dlp 下载生成计划，已知时长取自缓存的信息。"""
        download_format = format or "best"
        info = self.info_cache.get((url, download_format, node))
        if info is None and format != download_format:
            info = self.info_cache.get((url, format, node))
        if info is None:
            info = self.info_cache.get((url, None, node))
        video_path = self.temp_dir / (file_name or generate_file_name(url, ".mp4"))
        request_headers = (self.default_headers if headers is None else headers).copy()
        track = DownloadTrack(
            kind="video",
            url=url,
            backup_urls=tuple(backup_urls),
            headers=request_headers,
            file_name=file_name or None,
            default_suffix=".mp4",
            max_size=self.cfg.max_size,
            duration=float(info.duration) if info is not None else None,
            max_duration=float(self.cfg.max_duration),
            options={
                "mode": "best",
                "format": download_format,
                "cookiefile": cookiefile,
                "node": bool(node),
            },
        )
        return DownloadPlan(
            tracks=(track,),
            output_path=video_path,
            backend="yt_dlp",
            max_size=self.cfg.max_size,
            retries=0,
            options={"mode": "best"},
        )

    def download(
        self,
        url: str,
        *,
        file_name: str | None = None,
        cookiefile: Path | None = None,
        headers: dict[str, str] | None = None,
        format: str | None = None,
        node: bool = False,
        backup_urls: tuple[str, ...] = (),
    ) -> MediaSource:
        """创建按需下载的视频来源，备用地址按顺序回退。

        Args:
            url: 首选页面或媒体地址。
            file_name: 可选的缓存文件名。
            cookiefile: Netscape 格式 Cookie 文件。
            headers: 请求头覆盖项。
            format: yt-dlp 格式选择器。
            node: 是否启用 Node.js 运行时。
            backup_urls: 同一媒体的备用地址。

        Returns:
            按需下载的视频来源，附带下载计划。
        """
        plan = self.build_download_plan(
            url,
            file_name=file_name,
            cookiefile=cookiefile,
            headers=headers,
            format=format,
            node=node,
            backup_urls=backup_urls,
        )

        async def load() -> Path:
            candidates = plan.tracks[0].backup_urls
            if candidates:

                async def load_candidate(candidate: str) -> Path:
                    return await self._download_best(
                        candidate,
                        file_name=file_name,
                        cookiefile=cookiefile,
                        headers=headers,
                        format=format,
                        node=node,
                    )

                return await download_candidates(
                    url,
                    candidates,
                    load_candidate,
                    fallback_errors=(DownloadError, ParseException),
                )
            return await self._download_best(
                url,
                file_name=file_name,
                cookiefile=cookiefile,
                headers=headers,
                format=format,
                node=node,
            )

        return MediaSource(load, plan=plan)

    async def _download_best(
        self,
        url: str,
        *,
        file_name: str | None,
        cookiefile: Path | None,
        headers: dict[str, str] | None,
        format: str | None,
        node: bool,
    ) -> Path:
        download_format = format or "best"
        info = self.info_cache.get((url, download_format, node))
        if info is None:
            info = await self.extract_info(
                url,
                cookiefile=cookiefile,
                headers=headers,
                format=download_format,
                node=node,
            )
        if info.duration > self.cfg.max_duration:
            raise DurationLimitException

        video_path = self.temp_dir / (file_name or generate_file_name(url, ".mp4"))
        if video_path.is_file() and video_path.stat().st_size:
            if video_path.stat().st_size > self.cfg.max_size:
                raise SizeLimitException
            return video_path

        opts = {
            "merge_output_format": "mp4",
            # "format": f"bv[filesize<={info.duration // 10 + 10}M]+ba/b[filesize<={info.duration // 8 + 10}M]",
            # "format": "bv*[height<=720]+ba/b[height<=720]",
            "format": download_format,
            "postprocessors": [
                {"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}
            ],
            "http_headers": self.default_headers if headers is None else headers,
            "proxy": self.proxy,
        }
        if cookiefile and cookiefile.is_file():
            opts["cookiefile"] = str(cookiefile)
        if node:
            opts["js_runtimes"] = {"node": {}}

        await self._write_video(url, video_path, opts)
        return video_path

    def build_video_relaxed_plan(
        self,
        url: str,
        *,
        cookiefile: Path | None = None,
        headers: dict[str, str] | None = None,
        format: str | None = None,
        node: bool = False,
        backup_urls: tuple[str, ...] = (),
    ) -> DownloadPlan:
        """为宽松模式 yt-dlp 下载生成计划。"""
        file_stem = generate_file_name(url)
        video_path = self.temp_dir / f"{file_stem}.mp4"
        info = self.info_cache.get((url, format, node))
        if info is None:
            info = self.info_cache.get((url, None, node))
        if info is None:
            info = self.info_cache.get((url, "best", node))
        request_headers = (self.default_headers if headers is None else headers).copy()
        track = DownloadTrack(
            kind="video",
            url=url,
            backup_urls=tuple(backup_urls),
            headers=request_headers,
            default_suffix=".mp4",
            max_size=self.cfg.max_size,
            duration=float(info.duration) if info is not None else None,
            max_duration=float(self.cfg.max_duration),
            options={
                "mode": "relaxed",
                "format": format,
                "cookiefile": cookiefile,
                "node": bool(node),
            },
        )
        return DownloadPlan(
            tracks=(track,),
            output_path=video_path,
            backend="yt_dlp",
            max_size=self.cfg.max_size,
            retries=self.cfg.network.download_retry_times,
            options={"mode": "relaxed"},
        )

    def download_video_relaxed(
        self,
        url: str,
        *,
        cookiefile: Path | None = None,
        headers: dict[str, str] | None = None,
        format: str | None = None,
        node: bool = False,
        backup_urls: tuple[str, ...] = (),
    ) -> MediaSource:
        """创建宽松模式的视频来源，备用地址按顺序回退。"""
        plan = self.build_video_relaxed_plan(
            url,
            cookiefile=cookiefile,
            headers=headers,
            format=format,
            node=node,
            backup_urls=backup_urls,
        )

        async def load() -> Path:
            candidates = plan.tracks[0].backup_urls
            if candidates:

                async def load_candidate(candidate: str) -> Path:
                    return await self._download_video_relaxed(
                        candidate,
                        cookiefile=cookiefile,
                        headers=headers,
                        format=format,
                        node=node,
                    )

                return await download_candidates(
                    url,
                    candidates,
                    load_candidate,
                    fallback_errors=(DownloadError, DownloadException),
                )
            return await self._download_video_relaxed(
                url,
                cookiefile=cookiefile,
                headers=headers,
                format=format,
                node=node,
            )

        return MediaSource(load, plan=plan)

    async def _download_video_relaxed(
        self,
        url: str,
        *,
        cookiefile: Path | None,
        headers: dict[str, str] | None,
        format: str | None,
        node: bool,
    ) -> Path:
        file_stem = generate_file_name(url)
        video_path = self.temp_dir / f"{file_stem}.mp4"
        if video_path.is_file() and video_path.stat().st_size:
            if video_path.stat().st_size > self.cfg.max_size:
                raise SizeLimitException
            return video_path

        opts = {
            "merge_output_format": "mp4",
            "format": format or None,
            "postprocessors": [
                {"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}
            ],
            "http_headers": self.default_headers if headers is None else headers,
            "proxy": self.proxy,
            "socket_timeout": self.cfg.network.download_timeout,
            "retries": self.cfg.network.download_retry_times,
            "fragment_retries": self.cfg.network.download_retry_times,
            "quiet": True,
            "no_warnings": True,
        }
        if not opts["format"]:
            opts.pop("format")
        if cookiefile and cookiefile.is_file():
            opts["cookiefile"] = str(cookiefile)
        if node:
            opts["js_runtimes"] = {"node": {}}

        await self._write_video(url, video_path, opts)
        return video_path

    async def _write_video(
        self, url: str, video_path: Path, options: dict[str, Any]
    ) -> None:
        with TemporaryDirectory(dir=self.temp_dir) as directory:
            template = Path(directory) / "video.%(ext)s"
            with self.client({**options, "outtmpl": str(template)}) as ydl:
                worker = asyncio.create_task(to_thread(ydl.download, [url]))
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    await asyncio.gather(worker, return_exceptions=True)
                    raise
            downloaded = Path(directory) / "video.mp4"
            if not downloaded.is_file():
                raise DownloadException("yt-dlp video download did not produce an MP4")
            size = downloaded.stat().st_size
            if size == 0:
                raise ZeroSizeException
            if size > self.cfg.max_size:
                raise SizeLimitException
            downloaded.replace(video_path)

    def build_hls_plan(
        self,
        url: str,
        *,
        video_name: str,
        legacy_cache_name: str | None = None,
        backup_urls: tuple[str, ...] = (),
    ) -> DownloadPlan:
        """为 HLS 播放列表下载生成计划。"""
        video_path = self.temp_dir / video_name
        track = DownloadTrack(
            kind="video",
            url=url,
            backup_urls=tuple(backup_urls),
            headers=self.default_headers.copy(),
            file_name=video_name,
            default_suffix=".mp4",
            max_size=self.cfg.max_size,
            max_duration=float(self.cfg.max_duration),
            options={"mode": "hls", "legacy_cache_name": legacy_cache_name},
        )
        return DownloadPlan(
            tracks=(track,),
            output_path=video_path,
            backend="yt_dlp",
            max_size=self.cfg.max_size,
            retries=self.cfg.network.download_retry_times,
            options={"mode": "hls"},
        )

    def download_hls_video(
        self,
        url: str,
        *,
        video_name: str,
        legacy_cache_name: str | None = None,
        backup_urls: tuple[str, ...] = (),
    ) -> MediaSource:
        """创建 HLS 视频来源，按需下载并封装为 MP4。"""
        plan = self.build_hls_plan(
            url,
            video_name=video_name,
            legacy_cache_name=legacy_cache_name,
            backup_urls=backup_urls,
        )

        async def load() -> Path:
            return await self._download_hls(
                url,
                video_name=video_name,
                legacy_cache_name=legacy_cache_name,
                backup_urls=plan.tracks[0].backup_urls,
            )

        return MediaSource.from_url(url, load, plan=plan)

    async def _download_hls(
        self,
        url: str,
        *,
        video_name: str,
        legacy_cache_name: str | None,
        backup_urls: tuple[str, ...],
    ) -> Path:
        video_path = self.temp_dir / video_name
        if video_path.is_file():
            if video_path.stat().st_size > self.cfg.max_size:
                raise SizeLimitException
            return video_path

        async def load_playlist(candidate: str) -> Path:
            try:
                with TemporaryDirectory(dir=self.cfg.temp_dir) as directory:
                    temp_dir = Path(directory)
                    source = (
                        self.temp_dir / legacy_cache_name
                        if legacy_cache_name and candidate == url
                        else None
                    )
                    if source is None or not source.is_file():
                        source = temp_dir / "video.ts"
                        cancelled = Event()
                        download = asyncio.create_task(
                            to_thread(
                                self._download_hls_stream, candidate, source, cancelled
                            )
                        )
                        try:
                            await asyncio.shield(download)
                        except asyncio.CancelledError:
                            cancelled.set()
                            with suppress(DownloadException, OSError):
                                await download
                            raise

                    if source.stat().st_size > self.cfg.max_size:
                        raise SizeLimitException
                    output = temp_dir / "video.mp4"
                    try:
                        await write_mp4_with_aac_lc(
                            source, output, stream_maps=("0:v:0", "0:a:0?")
                        )
                    except RuntimeError as exc:
                        logger.warning(f"Could not remux HLS video: {exc}")
                        raise DownloadException("HLS 视频封装失败") from exc
                    if output.stat().st_size > self.cfg.max_size:
                        raise SizeLimitException
                    if not video_path.is_file():
                        output.replace(video_path)
            except OSError as exc:
                logger.warning(f"Could not prepare HLS video {video_name}: {exc!r}")
                raise DownloadException("HLS 视频下载失败") from exc
            return video_path

        return await download_candidates(url, backup_urls, load_playlist)

    def _download_hls_stream(self, url: str, path: Path, cancelled: Event) -> None:
        """Use yt-dlp's fragment downloader for an already selected playlist.

        Args:
            url: Direct URL of the HLS media playlist.
            path: Temporary path for the assembled stream.
            cancelled: Flag set when the caller stops waiting for the download.

        Raises:
            DownloadException: yt-dlp could not complete the download.
            SizeLimitException: The downloaded fragments exceed the limit.
        """
        too_large = Event()

        def check_progress(progress: dict) -> None:
            if progress.get("downloaded_bytes", 0) > self.cfg.max_size:
                too_large.set()
            if cancelled.is_set() or too_large.is_set():
                raise DownloadCancelled("HLS download stopped")

        retries = self.cfg.network.download_retry_times
        opts = {
            "outtmpl": str(path),
            "proxy": self.proxy,
            "socket_timeout": min(self.cfg.network.download_timeout, 60),
            "retries": retries,
            "fragment_retries": retries,
            "concurrent_fragment_downloads": 3,
            "skip_unavailable_fragments": False,
            "hls_use_mpegts": True,
            "fixup": "never",
            "quiet": True,
            "noprogress": True,
            "no_warnings": True,
            "progress_hooks": [check_progress],
        }
        failed = False
        try:
            with self.client(opts) as ydl:
                ydl.process_ie_result(
                    {
                        "id": path.stem,
                        "title": path.stem,
                        "formats": [
                            {
                                "url": url,
                                "ext": "ts",
                                "protocol": "m3u8_native",
                                "http_headers": self.default_headers,
                            }
                        ],
                    }
                )
        except (DownloadCancelled, DownloadError) as exc:
            clear_frames(exc.__traceback__)
            failed = True

        if failed:
            # Release yt-dlp's fragment progress callbacks and their open files.
            ydl = None
            collect()
        if cancelled.is_set():
            return
        if too_large.is_set():
            raise SizeLimitException
        if failed or not path.is_file() or not path.stat().st_size:
            raise DownloadException("HLS 视频下载失败")
