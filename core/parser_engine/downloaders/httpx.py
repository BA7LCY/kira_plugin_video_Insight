"""Download direct media URLs with HTTPX through the shared HTTP engine."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..models import DownloadPlan, DownloadTrack, MediaSource
from ..utils.media_files import generate_file_name
from .base import BaseDownloader
from .http_engine import HttpEngine, infer_download_kind


class _HttpxContent:
    """Expose HTTPX's async byte iterator with the aiohttp interface."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    def iter_chunked(self, size: int) -> Any:
        return self._response.aiter_bytes(chunk_size=size)


class _HttpxResponse:
    """Map HTTPX response fields to what HttpEngine reads."""

    def __init__(self, response: httpx.Response) -> None:
        self.status = response.status_code
        self.headers = response.headers
        self.content = _HttpxContent(response)


class HttpxDownloader(BaseDownloader):
    """Download direct media through HTTPX and the shared HTTP engine.

    Args:
        config: Plugin configuration for storage, limits, and retries.
        headers: Default request headers, copied at construction.
        proxy: Explicit proxy URL, or None to connect directly.
    """

    def __init__(
        self,
        config: PluginConfig,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
    ) -> None:
        self.cfg = config
        self.default_headers = (COMMON_HEADER if headers is None else headers).copy()
        self.proxy = proxy or None
        self._client: httpx.AsyncClient | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        """Return the HTTP client, creating it on first access."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                proxy=self.proxy,
                follow_redirects=True,
                timeout=self.cfg.network.download_timeout,
                trust_env=False,
            )
        return self._client

    @asynccontextmanager
    async def _open_response(self, url: str, headers: dict[str, str]):
        """Open one streamed response for HttpEngine."""
        async with self.client.stream("GET", url, headers=headers) as response:
            yield _HttpxResponse(response)

    async def close(self) -> None:
        """Close the client if it was opened."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def execute_plan(self, plan: DownloadPlan) -> Path:
        """Execute a download plan and return the local path."""
        engine = HttpEngine(
            self.cfg,
            open_response=self._open_response,
            retryable_errors=(httpx.HTTPError,),
        )
        return await engine.download(plan)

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
        kind: str | None = None,
    ) -> DownloadPlan:
        """Build a single-file HTTP download plan.

        Args:
            url: Preferred media URL.
            file_name: Explicit cache filename; generated from the URL if omitted.
            default_suffix: Extension used when format detection is unavailable.
            headers: Request headers; None uses the downloader defaults.
            backup_urls: Alternate media URLs in preference order.
            retries: Retry rounds; None uses the network configuration.
            max_size: Byte limit; None uses the configured limit.
            kind: Explicit media kind; inferred from the filename if omitted.

        Returns:
            The download plan for the URL.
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
        """Create a source that runs the download plan when loaded.

        Args:
            url: Preferred direct media URL.
            file_name: Cache filename, generated from the URL when omitted.
            default_suffix: Extension to use when format information is unavailable.
            headers: Request headers that replace the downloader defaults.
            backup_urls: Alternate URLs for the same media in preference order.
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
            backup_urls=backup_urls,
            retries=retries,
            kind=kind,
        )

        async def load() -> Path:
            return await self.execute_plan(plan)

        return MediaSource.from_url(url, load, plan=plan)
