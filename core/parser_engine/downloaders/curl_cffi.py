"""Download direct media URLs with curl_cffi through the shared HTTP engine."""

from __future__ import annotations

from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any

from curl_cffi import CurlError, CurlOpt
from curl_cffi.requests import AsyncSession, BrowserTypeLiteral, Response

from ..config import PluginConfig
from ..models import DownloadPlan, DownloadTrack, MediaSource
from ..utils.media_files import generate_file_name
from .base import BaseDownloader
from .http_engine import HttpEngine, infer_download_kind


class _CurlCffiContent:
    """Expose curl_cffi's async content iterator with the aiohttp interface."""

    def __init__(self, response: Response) -> None:
        self._response = response

    def iter_chunked(self, size: int) -> Any:
        # libcurl controls chunk sizes internally; the argument is only part of
        # the shared response interface.
        return self._response.aiter_content()


class _CurlCffiResponse:
    """Map curl_cffi response fields to what HttpEngine reads."""

    def __init__(self, response: Response) -> None:
        self.status = response.status_code
        self.headers = response.headers
        self.content = _CurlCffiContent(response)


class CurlCffiDownloader(BaseDownloader):
    """Download direct media through curl_cffi and the shared HTTP engine.

    Args:
        config: Plugin configuration for storage, limits, and retries.
        headers: Default request headers. The browser profile supplies defaults
            for headers omitted here.
        proxy: Proxy URL, or None to connect directly.
        impersonate: Browser profile to use for requests.
    """

    def __init__(
        self,
        config: PluginConfig,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        impersonate: BrowserTypeLiteral = "chrome",
    ) -> None:
        self.cfg = config
        self.default_headers = headers.copy() if headers is not None else None
        self.proxy = proxy or None
        self.impersonate: BrowserTypeLiteral = impersonate
        self._client: AsyncSession[Response] | None = None

    @property
    def client(self) -> AsyncSession[Response]:
        """Return the HTTP session, creating it on first access."""
        if self._client is None:
            curl_options = {
                CurlOpt.PROTOCOLS_STR: "http,https",
                CurlOpt.REDIR_PROTOCOLS_STR: "http,https",
            }
            if self.proxy is None:
                curl_options[CurlOpt.PROXY] = ""
            self._client = AsyncSession(
                proxy=self.proxy,
                timeout=self.cfg.network.download_timeout,
                impersonate=self.impersonate,
                curl_options=curl_options,
            )
        return self._client

    @asynccontextmanager
    async def _open_response(
        self,
        url: str,
        headers: dict[str, str],
        impersonate: BrowserTypeLiteral | None,
    ):
        """Open one streamed response for HttpEngine."""
        async with self.client.stream(
            "GET",
            url,
            headers=headers,
            impersonate=impersonate,
        ) as response:
            yield _CurlCffiResponse(response)

    async def close(self) -> None:
        """Close the session if a download opened it."""
        if self._client is not None:
            await self._client.close()
            self._client = None

    async def execute_plan(self, plan: DownloadPlan) -> Path:
        """Execute a download plan and return the local path."""
        impersonate = plan.options.get("impersonate")
        engine = HttpEngine(
            self.cfg,
            open_response=partial(self._open_response, impersonate=impersonate),
            retryable_errors=(CurlError,),
        )
        return await engine.download(plan)

    def build_download_plan(
        self,
        url: str,
        *,
        file_name: str | None = None,
        default_suffix: str = "",
        headers: dict[str, str] | None = None,
        impersonate: BrowserTypeLiteral | None = None,
        backup_urls: tuple[str, ...] = (),
        retries: int | None = None,
        max_size: int | None = None,
        kind: str | None = None,
    ) -> DownloadPlan:
        """Build a single-file HTTP download plan.

        Args:
            url: Preferred media URL.
            file_name: Explicit cache filename; generated from the URL if omitted.
            default_suffix: Extension used when format detection is unavailable.
            headers: Request headers; None uses the downloader defaults.
            impersonate: Per-request browser profile; None uses the session default.
            backup_urls: Alternate media URLs in preference order.
            retries: Retry rounds; None uses the network configuration.
            max_size: Byte limit; None uses the configured limit.
            kind: Explicit media kind; inferred from the filename if omitted.

        Returns:
            The download plan for the URL.
        """
        source_headers = self.default_headers if headers is None else headers
        request_headers = source_headers.copy() if source_headers else {}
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
        )
        return DownloadPlan(
            tracks=(track,),
            output_path=self.cfg.temp_dir / name,
            backend="http",
            max_size=limit,
            retries=plan_retries,
            options={"impersonate": impersonate} if impersonate is not None else {},
        )

    def download(
        self,
        url: str,
        *,
        file_name: str | None = None,
        default_suffix: str = "",
        headers: dict[str, str] | None = None,
        impersonate: BrowserTypeLiteral | None = None,
        backup_urls: tuple[str, ...] = (),
        retries: int | None = None,
        kind: str | None = None,
    ) -> MediaSource:
        """Create a source that runs the download plan when loaded.

        Args:
            url: Direct HTTP(S) media URL.
            file_name: Local file name, generated from the URL if omitted.
            default_suffix: Extension to use when other format information is unavailable.
            headers: Request headers to use in place of the downloader defaults.
            impersonate: Browser profile to use in place of the session default.
            backup_urls: Alternate media URLs in preference order.
            retries: Retry rounds, defaulting to the configured network limit.
            kind: Explicit media kind, inferred from the filename when omitted.

        Returns:
            The media source for the cached file.
        """
        plan = self.build_download_plan(
            url,
            file_name=file_name,
            default_suffix=default_suffix,
            headers=headers,
            impersonate=impersonate,
            backup_urls=backup_urls,
            retries=retries,
            kind=kind,
        )

        async def load() -> Path:
            return await self.execute_plan(plan)

        return MediaSource.from_url(url, load, plan=plan)
