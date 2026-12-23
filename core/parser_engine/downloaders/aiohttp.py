"""Download media over HTTP using aiohttp."""

import socket
from asyncio import gather
from ipaddress import IPv6Address, ip_address
from pathlib import Path

from aiohttp import (
    AddrInfoType,
    ClientError,
    ClientHandlerType,
    ClientRequest,
    ClientResponse,
    ClientSession,
    ClientTimeout,
    TCPConnector,
)
from yarl import URL

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..exception import RedirectException
from ..models import DownloadPlan, DownloadTrack, MediaSource
from ..utils.media_files import generate_file_name
from ..utils.transcode import merge_av
from ..utils.url import is_trusted_https_url
from .base import BaseDownloader
from .http_engine import STREAM_STALL_TIMEOUT, HttpEngine, infer_download_kind


class AiohttpDownloader(BaseDownloader):
    """通过可复用的 aiohttp 会话执行 HTTP 下载计划。

    Args:
        config: 插件配置，提供存储目录、大小与重试设置。
        headers: 默认请求头。
        proxy: 代理地址，None 表示直连。
        timeout: 调用方自定义的 aiohttp 超时。
        trusted_hosts: 允许请求和重定向的 HTTPS 主机；直连时还要求地址为公网。
            配置代理后由代理代为解析媒体主机。
        preserve_url_encoding: 保留调用方已编码 URL 的原始编码。
    """

    def __init__(
        self,
        config: PluginConfig,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        timeout: ClientTimeout | None = None,
        trusted_hosts: tuple[str, ...] = (),
        preserve_url_encoding: bool = False,
    ) -> None:
        self.cfg = config
        self.default_headers = (COMMON_HEADER if headers is None else headers).copy()
        self.proxy = proxy or None
        self._trusted_hosts = trusted_hosts
        self._preserve_url_encoding = preserve_url_encoding
        if timeout is None:
            total = float(config.network.download_timeout)
            timeout = ClientTimeout(
                total=total,
                sock_connect=total if total > 0 else None,
                sock_read=min(STREAM_STALL_TIMEOUT, total) if total > 0 else None,
            )
        self._timeout = timeout
        request_timeout = (
            float(timeout.total)
            if isinstance(timeout.total, (int, float))
            else 0.0
        )
        stall_timeout = (
            float(timeout.sock_read)
            if isinstance(timeout.sock_read, (int, float))
            else None
        )
        self._engine = HttpEngine(
            config,
            open_response=self._open_response,
            retryable_errors=(ClientError, ConnectionError),
            merger=merge_av,
            request_timeout=request_timeout,
            stall_timeout=stall_timeout,
        )
        self._client: ClientSession | None = None

    @property
    def client(self) -> ClientSession:
        """Return the HTTP session, creating it on first access."""
        if self._client is None:
            self._client = ClientSession(
                proxy=self.proxy,
                timeout=self._timeout,
                connector=TCPConnector(socket_factory=self._public_socket)
                if self._trusted_hosts and self.proxy is None
                else None,
                middlewares=(self._check_media_host,) if self._trusted_hosts else (),
            )
        return self._client

    @staticmethod
    def _public_socket(addr_info: AddrInfoType) -> socket.socket:
        family, kind, protocol, _, address = addr_info
        ip = ip_address(address[0])
        if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise OSError("Media host resolved to a non-public address")
        return socket.socket(family, kind, protocol)

    async def _check_media_host(
        self, request: ClientRequest, handler: ClientHandlerType
    ) -> ClientResponse:
        if request.url.raw_host not in self._trusted_hosts or not is_trusted_https_url(
            str(request.url), self._trusted_hosts
        ):
            raise RedirectException()
        return await handler(request)

    def _open_response(self, url: str, headers: dict[str, str]):
        request_url = URL(url, encoded=True) if self._preserve_url_encoding else url
        return self.client.get(request_url, headers=headers, allow_redirects=True)

    async def close(self) -> None:
        """Close the session if a download opened it."""
        if self._client is not None:
            await self._client.close()
            self._client = None

    async def execute_plan(self, plan: DownloadPlan) -> Path:
        """按下载计划执行请求或合并，返回本地路径。"""
        return await self._engine.download(plan)

    def build_download_plan(
        self,
        url: str,
        *,
        file_name: str | None = None,
        default_suffix: str = "",
        headers: dict[str, str] | None = None,
        backup_urls: tuple[str, ...] = (),
        retries: int | None = None,
        max_size: int | None = None,
        duration: float | None = None,
        max_duration: float | None = None,
        kind: str | None = None,
        expected_size: int | None = None,
    ) -> DownloadPlan:
        """为单个媒体地址生成下载计划。

        Args:
            url: 首选媒体地址。
            file_name: 显式缓存文件名，省略时按地址生成。
            default_suffix: 无法识别格式时使用的后缀。
            headers: 请求头；None 使用下载器默认请求头。
            backup_urls: 备用地址。
            retries: 重试轮数；None 使用网络配置。
            max_size: 大小上限；None 使用配置上限。
            duration: 已知媒体时长（秒）。
            max_duration: 允许的最大时长（秒）。
            kind: 显式媒体类型；省略时按文件名或后缀判断。
            expected_size: 已知字节数。

        Returns:
            单条媒体流的下载计划。
        """
        request_headers = (self.default_headers if headers is None else headers).copy()
        explicit_name = file_name or None
        name = explicit_name or generate_file_name(url)
        limit = self.cfg.max_size if max_size is None else max_size
        plan_retries = (
            self.cfg.network.download_retry_times if retries is None else retries
        )
        track = DownloadTrack(
            kind=kind or infer_download_kind(name, default_suffix),
            url=url,
            backup_urls=tuple(backup_urls),
            headers=request_headers,
            file_name=explicit_name,
            default_suffix=default_suffix,
            max_size=limit,
            expected_size=expected_size,
            duration=duration,
            max_duration=max_duration,
        )
        return DownloadPlan(
            tracks=(track,),
            output_path=self.cfg.temp_dir / name,
            backend="http",
            max_size=limit,
            retries=plan_retries,
        )

    def download(
        self,
        url: str,
        *,
        file_name: str | None = None,
        default_suffix: str = "",
        headers: dict[str, str] | None = None,
        backup_urls: tuple[str, ...] = (),
        retries: int | None = None,
        kind: str | None = None,
    ) -> MediaSource:
        """Create a deferred download for a direct media URL.

        Args:
            url: Primary media URL.
            file_name: Cache filename, generated from the URL when omitted.
            default_suffix: Extension to use when other format information is unavailable.
            headers: Request headers that replace downloader defaults.
            backup_urls: Alternate URLs in preference order.
            retries: Retry limit, defaulting to the configured network limit.
            kind: Explicit media kind, inferred from the filename when omitted.

        Returns:
            The media source for the cached file.
        """
        plan = self.build_download_plan(
            url,
            file_name=file_name,
            default_suffix=default_suffix,
            headers=headers,
            backup_urls=backup_urls,
            retries=retries,
            kind=kind,
        )

        async def load() -> Path:
            return await self.execute_plan(plan)

        return MediaSource.from_url(url, load, plan=plan)

    async def download_imgs_without_raise(
        self,
        urls: list[str],
        *,
        headers: dict[str, str] | None = None,
    ) -> list[Path]:
        paths_or_errs = await gather(
            *(
                self.download(url, default_suffix=".jpg", headers=headers)
                for url in urls
            ),
            return_exceptions=True,
        )
        return [p for p in paths_or_errs if isinstance(p, Path)]

    def build_merge_plan(
        self,
        v_url: str,
        a_url: str,
        *,
        output_path: Path,
        headers: dict[str, str] | None = None,
        video_backups: tuple[str, ...] = (),
        audio_backups: tuple[str, ...] = (),
        check_total_size: bool = False,
        duration: float | None = None,
        max_duration: float | None = None,
    ) -> DownloadPlan:
        """为分离的音视频流生成合并下载计划。"""
        request_headers = (self.default_headers if headers is None else headers).copy()
        video_track = DownloadTrack(
            kind="video",
            url=v_url,
            backup_urls=tuple(video_backups),
            headers=request_headers.copy(),
            file_name=f"video-{generate_file_name(v_url, '.mp4')}",
            default_suffix=".mp4",
            max_size=self.cfg.max_size,
            duration=duration,
            max_duration=max_duration,
        )
        audio_track = DownloadTrack(
            kind="audio",
            url=a_url,
            backup_urls=tuple(audio_backups),
            headers=request_headers.copy(),
            file_name=f"audio-{generate_file_name(a_url, '.mp3')}",
            default_suffix=".mp3",
            max_size=self.cfg.max_size,
            duration=duration,
            max_duration=max_duration,
        )
        return DownloadPlan(
            tracks=(video_track, audio_track),
            output_path=output_path,
            backend="http",
            merge="mux_av",
            max_size=self.cfg.max_size,
            retries=self.cfg.network.download_retry_times,
            check_total_size=check_total_size,
        )

    def download_av_and_merge(
        self,
        v_url: str,
        a_url: str,
        *,
        output_path: Path,
        headers: dict[str, str] | None = None,
        video_backups: tuple[str, ...] = (),
        audio_backups: tuple[str, ...] = (),
        check_total_size: bool = False,
        duration: float | None = None,
        max_duration: float | None = None,
    ) -> MediaSource:
        """Download and merge separate video and audio streams.

        Args:
            v_url: Primary video URL.
            a_url: Primary audio URL.
            output_path: Destination for the merged media.
            headers: Request headers for both streams.
            video_backups: Alternate URLs for the video stream.
            audio_backups: Alternate URLs for the audio stream.
            check_total_size: Enforce the combined limit across both input tracks.
            duration: Known media duration in seconds.
            max_duration: Maximum allowed duration in seconds.

        Returns:
            A media source that merges the tracks on demand.
        """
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

        async def load() -> Path:
            return await self.execute_plan(plan)

        return MediaSource(load, plan=plan)
