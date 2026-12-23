"""SSRF-safe HTTP access, local path checks and untrusted-text helpers.

The plugin accepts links and local paths from an LLM tool call.  This module is
the single choke point for those untrusted inputs: URL syntax validation, DNS
resolution checks, redirect re-validation, download limits and text clipping.
It has no KiraAI imports so it can be unit tested in isolation.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import socket
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import httpx

from .errors import InsightError

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 VideoInsight/0.1"
)
MAX_JSON_BYTES = 5 * 1024 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
DEFAULT_FAKE_IP_CIDRS = ("198.18.0.0/15",)
DEFAULT_FAKE_IP_DOH_URLS = (
    "https://dns.alidns.com/resolve",
    "https://doh.pub/dns-query",
)
_DOH_MAX_RESPONSE_BYTES = 64 * 1024
_DOH_QUERY_TIMEOUT_SEC = 10.0
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".m4v", ".webm", ".mov", ".mkv", ".avi", ".flv", ".ts", ".wmv", ".mpeg", ".mpg", ".3gp", ".ogv"}
)
_AUDIO_EXTENSIONS = frozenset(
    {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".amr", ".mka"}
)
_VIDEO_CONTENT_TYPE_EXTENSIONS = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "video/x-msvideo": ".avi",
    "video/x-flv": ".flv",
    "video/mp2t": ".ts",
    "video/3gpp": ".3gp",
    "video/ogg": ".ogv",
}
_AUDIO_CONTENT_TYPE_EXTENSIONS = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/mp4": ".m4a",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/x-aac": ".aac",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/ogg": ".ogg",
    "audio/webm": ".webm",
    "audio/amr": ".amr",
}
_STREAM_CONTENT_TYPES = (
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "application/dash+xml",
)
_OPAQUE_VIDEO_TYPES = frozenset(
    {
        "application/octet-stream",
        "binary/octet-stream",
        "application/mp4",
        "application/x-matroska",
        "application/ogg",
        "application/vnd.rn-realmedia",
    }
)


@dataclass(frozen=True)
class DownloadInfo:
    """Result of a size-limited HTTP download to a temporary file."""

    path: Path
    size_bytes: int
    content_type: str
    final_url: str


def human_size(num_bytes: float) -> str:
    """Format a byte count without locale-dependent separators."""
    size = float(max(0.0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(size)} B"
            if unit == "GB":
                return f"{size:.2f} GB"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.2f} GB"


def sanitize_text(value: Any) -> str:
    """Normalise untrusted text without interpreting its content."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    text = _CONTROL_RE.sub("", text)
    return text.strip()


def clean_text(value: Any, max_chars: int) -> tuple[str, bool]:
    """Return sanitized, clipped text and a flag telling whether it was cut."""
    text = sanitize_text(value)
    if not isinstance(max_chars, int) or max_chars <= 0:
        return "", bool(text)
    if len(text) <= max_chars:
        return text, False
    if max_chars == 1:
        return "…", True
    return text[: max_chars - 1].rstrip() + "…", True


def redact_secret(value: Any, secret: str) -> str:
    """Remove a secret from a string that may be surfaced in an error."""
    text = value if isinstance(value, str) else str(value)
    if secret:
        text = text.replace(secret, "***")
    return text


def safe_url_label(url: str, max_chars: int = 200) -> str:
    """Return scheme://host[:port]/path without query, fragment or userinfo.

    Signed CDN and API URLs must never end up in logs or tool results, so this
    helper deliberately drops query strings and credentials.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        try:
            port = parts.port
        except ValueError:
            port = None
        netloc = host + (f":{port}" if port is not None else "")
        path = parts.path or "/"
        if parts.scheme and host:
            label = f"{parts.scheme.lower()}://{netloc}{path}"
        else:
            # No usable scheme/host: prefer a neutral label over a bare path.
            label = ""
    except (ValueError, TypeError):
        label = ""
    label = sanitize_text(label) or "(链接)"
    return label[:max_chars]


def _looks_like_numeric_host(host: str) -> bool:
    """Detect shorthand IPv4 forms such as 2130706433, 0177.0.0.1 or 0x7f.1."""
    labels = host.split(".")
    if not labels:
        return False
    for label in labels:
        if not label:
            return False
        if re.fullmatch(r"0x[0-9a-f]+", label, re.IGNORECASE):
            continue
        if re.fullmatch(r"0[0-7]+", label):
            continue
        if label.isdigit():
            continue
        return False
    return True


def _normalize_ip(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _is_public_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(_normalize_ip(address).is_global)


def _parse_fake_ip_networks(
    values: Iterable[Any],
) -> tuple[
    tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...], tuple[str, ...], int
]:
    if isinstance(values, str):
        values = [values]
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    invalid: list[str] = []
    skipped = 0
    for raw in values:
        text = raw.strip() if isinstance(raw, str) else ""
        if not text:
            skipped += 1
            continue
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError:
            invalid.append(text)
            continue
        if network not in networks:
            networks.append(network)
        else:
            skipped += 1
    return tuple(networks), tuple(invalid), skipped


def _valid_doh_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        clean = validate_url_syntax(text)
        parts = urllib.parse.urlsplit(clean)
    except (InsightError, ValueError):
        return None
    if parts.scheme.lower() != "https" or parts.fragment:
        return None
    return clean


def _parse_doh_urls(values: Iterable[Any]) -> tuple[tuple[str, ...], int]:
    if isinstance(values, str):
        values = [values]
    urls: list[str] = []
    skipped = 0
    for raw in values:
        clean = _valid_doh_url(raw)
        if clean is None:
            skipped += 1
            continue
        if clean not in urls:
            urls.append(clean)
        else:
            skipped += 1
    return tuple(urls), skipped


def _check_host_text(host: str, *, allow_private_hosts: bool) -> None:
    """Reject names and literal addresses that are never valid public targets."""
    if not host:
        raise InsightError("链接缺少主机名")
    if "%" in host:
        raise InsightError("链接主机名包含不支持的转义字符")
    normalized = host.lower().rstrip(".")
    if not normalized or normalized.startswith(".") or ".." in normalized:
        raise InsightError("链接主机名格式不正确")
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        address = None
    if address is not None:
        if not allow_private_hosts and not _is_public_ip(address):
            raise InsightError("出于安全考虑，拒绝访问内网或保留地址")
        return
    if _looks_like_numeric_host(normalized):
        raise InsightError("链接主机名是混淆的数字 IP，拒绝访问")
    if not allow_private_hosts:
        if normalized in {"localhost", "localhost.localdomain"} or normalized.endswith(
            (".localhost", ".local", ".internal")
        ):
            raise InsightError("出于安全考虑，拒绝访问本机或内网主机名")


def validate_url_syntax(url: str) -> str:
    """Validate an http(s) URL and return its stripped form.

    This is synchronous and performs no DNS lookups.  Use SafeHTTP.check_url()
    (or any SafeHTTP request) for the full SSRF check.
    """
    if not isinstance(url, str):
        raise InsightError("链接必须是字符串")
    text = url.strip()
    if not text:
        raise InsightError("链接不能为空")
    if len(text) > 8192:
        raise InsightError("链接过长")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise InsightError("链接包含空白或控制字符")
    if "\\" in text:
        raise InsightError("链接包含反斜杠，拒绝访问")
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError as exc:
        raise InsightError("链接格式不正确") from exc
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise InsightError("只支持 http/https 链接")
    if not parts.netloc or not parts.hostname:
        raise InsightError("链接缺少主机名")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise InsightError("链接不能包含用户名或密码")
    try:
        parts.port
    except ValueError as exc:
        raise InsightError("链接端口不正确") from exc
    _check_host_text(parts.hostname, allow_private_hosts=True)
    return text


def resolve_local_media(
    raw_path: str,
    allowed_roots: Iterable[Path],
    max_bytes: int,
    *,
    media_label: str = "媒体",
) -> Path:
    """Resolve and validate a local media path against the allowed roots.

    Symlinks are resolved before the containment check, so a link inside an
    allowed directory cannot escape it.  Relative paths and directory paths are
    rejected.  The returned path is the canonical path to read.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise InsightError("本地路径不能为空")
    candidate = Path(raw_path.strip().strip('"').strip("'")).expanduser()
    if not candidate.is_absolute():
        raise InsightError("本地路径必须是绝对路径")
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        raise InsightError("本地文件不存在或无法访问")
    if not resolved.is_file():
        raise InsightError("本地路径不是文件")
    roots: list[Path] = []
    for root in allowed_roots:
        try:
            roots.append(Path(root).expanduser().resolve(strict=False))
        except (OSError, RuntimeError):
            continue
    if not roots:
        raise InsightError("未配置允许读取的本地目录")
    normalized_path = os.path.normcase(str(resolved))
    inside = False
    for root in roots:
        normalized_root = os.path.normcase(str(root))
        try:
            if os.path.commonpath([normalized_path, normalized_root]) == normalized_root:
                inside = True
                break
        except ValueError:
            continue
    if not inside:
        raise InsightError("该本地路径不在允许读取的目录内")
    try:
        size = resolved.stat().st_size
    except OSError:
        raise InsightError("无法读取本地文件信息")
    if size > max_bytes:
        raise InsightError(f"本地{media_label}超过 {human_size(max_bytes)} 的大小上限")
    if size <= 0:
        raise InsightError("本地文件为空")
    return resolved


def resolve_local_video(
    raw_path: str,
    allowed_roots: Iterable[Path],
    max_bytes: int,
) -> Path:
    """Resolve and validate a local video path (kept for existing callers)."""
    return resolve_local_media(
        raw_path, allowed_roots, max_bytes, media_label="视频"
    )


class SafeHTTP:
    """Async GET client with SSRF checks, manual redirects and byte limits."""

    def __init__(
        self,
        *,
        allow_private_hosts: bool = False,
        max_redirects: int = 3,
        request_timeout_sec: float = 30.0,
        download_timeout_sec: float = 300.0,
        verify_ssl: bool = True,
        user_agent: str = DEFAULT_USER_AGENT,
        logger: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
        fake_ip_compat: bool = True,
        fake_ip_cidrs: Iterable[str] | None = None,
        fake_ip_doh_urls: Iterable[str] | None = None,
        doh_transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.allow_private_hosts = bool(allow_private_hosts)
        self.max_redirects = max(0, int(max_redirects))
        self.request_timeout_sec = float(request_timeout_sec)
        self.download_timeout_sec = float(download_timeout_sec)
        self.verify_ssl = bool(verify_ssl)
        self.user_agent = user_agent or DEFAULT_USER_AGENT
        self.logger = logger
        self.fake_ip_compat = bool(fake_ip_compat)
        self.fake_ip_networks, invalid_networks, skipped_networks = (
            _parse_fake_ip_networks(
                DEFAULT_FAKE_IP_CIDRS if fake_ip_cidrs is None else fake_ip_cidrs
            )
        )
        self.fake_ip_doh_urls, invalid_doh_count = _parse_doh_urls(
            DEFAULT_FAKE_IP_DOH_URLS if fake_ip_doh_urls is None else fake_ip_doh_urls
        )
        if invalid_networks or skipped_networks:
            self._log(
                "warning",
                "Video Insight ignored invalid, empty or duplicate fake-IP CIDR entries: "
                "count=%s entries=%s",
                len(invalid_networks) + skipped_networks,
                ", ".join(invalid_networks[:3])[:120],
            )
        if invalid_doh_count:
            self._log(
                "warning",
                "Video Insight ignored invalid, empty or duplicate fake-IP DoH URLs: "
                "count=%s (only https URLs without fragments are used)",
                invalid_doh_count,
            )
        self._transport = transport
        self._doh_transport = doh_transport
        self._client: httpx.AsyncClient | None = None
        self._doh_client: httpx.AsyncClient | None = None

    def _log(self, level: str, message: str, *args: Any) -> None:
        method = getattr(self.logger, level, None)
        if callable(method):
            method(message, *args)

    # -- client lifecycle -------------------------------------------------
    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            kwargs: dict[str, Any] = {
                "trust_env": False,
                "follow_redirects": False,
                "verify": self.verify_ssl,
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    def _doh_timeout(self) -> float:
        # 独立 DNS 复核不应长时间阻塞；单项最多等待 10 秒。
        return max(1.0, min(self.request_timeout_sec, _DOH_QUERY_TIMEOUT_SEC))

    def _get_doh_client(self) -> httpx.AsyncClient:
        if self._doh_client is None:
            kwargs: dict[str, Any] = {
                "trust_env": False,
                "follow_redirects": False,
                "verify": self.verify_ssl,
                "timeout": self._doh_timeout(),
            }
            if self._doh_transport is not None:
                kwargs["transport"] = self._doh_transport
            self._doh_client = httpx.AsyncClient(**kwargs)
        return self._doh_client

    async def aclose(self) -> None:
        client = self._client
        doh_client = self._doh_client
        self._client = None
        self._doh_client = None
        try:
            if client is not None:
                await client.aclose()
        finally:
            if doh_client is not None:
                await doh_client.aclose()

    def clone(self) -> "SafeHTTP":
        """创建校验配置相同但客户端独立的副本，供其他事件循环使用。"""
        return SafeHTTP(
            allow_private_hosts=self.allow_private_hosts,
            max_redirects=self.max_redirects,
            request_timeout_sec=self.request_timeout_sec,
            download_timeout_sec=self.download_timeout_sec,
            verify_ssl=self.verify_ssl,
            user_agent=self.user_agent,
            logger=self.logger,
            transport=self._transport,
            fake_ip_compat=self.fake_ip_compat,
            fake_ip_cidrs=tuple(str(network) for network in self.fake_ip_networks),
            fake_ip_doh_urls=self.fake_ip_doh_urls,
            doh_transport=self._doh_transport,
        )

    # -- validation -------------------------------------------------------
    async def _resolve_host(self, host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
        loop = asyncio.get_running_loop()
        try:
            infos = await asyncio.wait_for(
                loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
                timeout=min(self.request_timeout_sec, 10.0),
            )
        except (OSError, asyncio.TimeoutError) as exc:
            raise InsightError(f"域名解析失败：{host}") from exc
        addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for family, _type, _proto, _canonname, sockaddr in infos:
            if family not in (socket.AF_INET, socket.AF_INET6):
                continue
            text = str(sockaddr[0]).split("%", 1)[0]
            try:
                addresses.append(ipaddress.ip_address(text))
            except ValueError:
                continue
        if not addresses:
            raise InsightError(f"域名解析失败：{host}")
        return addresses

    def _is_fake_ip(
        self, address: ipaddress.IPv4Address | ipaddress.IPv6Address
    ) -> bool:
        normalized = _normalize_ip(address)
        return any(
            normalized.version == network.version and normalized in network
            for network in self.fake_ip_networks
        )

    @staticmethod
    def _doh_query_name(host: str) -> str:
        try:
            return host.encode("idna").decode("ascii")
        except UnicodeError:
            return host

    async def _doh_query_ipv4_or_ipv6(
        self, endpoint: str, name: str, qtype: str
    ) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
        """查询一次 DoH JSON 的 A 或 AAAA 记录；任何异常响应都按失败处理。"""
        client = self._get_doh_client()
        url = httpx.URL(endpoint).copy_merge_params({"name": name, "type": qtype})
        request = client.build_request(
            "GET", url, headers={"accept": "application/dns-json"}
        )
        response = await client.send(request, stream=True)
        try:
            if response.status_code != 200:
                raise InsightError(f"DoH HTTP {response.status_code}")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > _DOH_MAX_RESPONSE_BYTES:
                    raise InsightError("DoH 响应超过 64 KiB")
        finally:
            await response.aclose()
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise InsightError("DoH 返回的不是合法 JSON") from exc
        if not isinstance(payload, dict):
            raise InsightError("DoH 返回的 JSON 格式不正确")
        status = payload.get("Status")
        if type(status) is not int:
            raise InsightError("DoH 响应缺少状态码")
        if status != 0:
            raise InsightError(f"DoH 查询失败（Status={status}）")
        tc = payload.get("TC")
        if tc is not None and not isinstance(tc, bool):
            raise InsightError("DoH 响应 TC 字段格式不正确")
        if tc:
            raise InsightError("DoH 响应被截断")
        answers = payload.get("Answer") or []
        if not isinstance(answers, list):
            raise InsightError("DoH 响应 Answer 格式不正确")
        expected_type = 1 if qtype == "A" else 28
        expected_version = 4 if qtype == "A" else 6
        addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for answer in answers:
            if not isinstance(answer, dict):
                raise InsightError("DoH 响应 Answer 项格式不正确")
            if answer.get("type") != expected_type:
                continue
            raw = answer.get("data")
            if not isinstance(raw, str):
                raise InsightError("DoH 响应地址格式不正确")
            try:
                address = ipaddress.ip_address(raw.strip())
            except ValueError as exc:
                raise InsightError("DoH 响应包含无效 IP 地址") from exc
            if address.version != expected_version:
                raise InsightError("DoH 响应地址族不匹配")
            addresses.append(address)
        return addresses

    async def _doh_resolve_endpoint(
        self, endpoint: str, name: str
    ) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
        results = await asyncio.gather(
            self._doh_query_ipv4_or_ipv6(endpoint, name, "A"),
            self._doh_query_ipv4_or_ipv6(endpoint, name, "AAAA"),
            return_exceptions=True,
        )
        addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        seen: set[str] = set()
        for item in results:
            if isinstance(item, BaseException):
                if isinstance(item, InsightError):
                    raise item
                raise InsightError(f"DoH 请求失败：{type(item).__name__}") from item
            for address in item:
                text = str(address)
                if text not in seen:
                    seen.add(text)
                    addresses.append(address)
        if not addresses:
            raise InsightError("DoH 没有返回地址")
        return addresses

    async def _verify_fake_ip_with_doh(self, host: str) -> None:
        """fake-IP 解析结果只作为线索；必须经独立 DoH 得到公网地址才放行。"""
        if not self.fake_ip_networks:
            raise InsightError("fake-IP 兼容没有可用的网段配置")
        if not self.fake_ip_doh_urls:
            raise InsightError("fake-IP 兼容没有可用的 DoH 地址")
        name = self._doh_query_name(host)
        errors: list[str] = []
        for endpoint in self.fake_ip_doh_urls:
            endpoint_host = urllib.parse.urlsplit(endpoint).hostname or "DoH"
            try:
                addresses = await asyncio.wait_for(
                    self._doh_resolve_endpoint(endpoint, name),
                    timeout=self._doh_timeout(),
                )
            except asyncio.TimeoutError:
                errors.append(f"{endpoint_host} 超时")
                continue
            except InsightError as exc:
                errors.append(f"{endpoint_host}：{str(exc)[:160]}")
                continue
            except Exception as exc:  # noqa: BLE001 - 网络异常一律按校验失败处理
                errors.append(f"{endpoint_host}：{type(exc).__name__}")
                continue
            non_public = [
                _normalize_ip(address)
                for address in addresses
                if not _is_public_ip(address)
            ]
            if non_public:
                shown = ", ".join(str(address) for address in non_public[:3])
                raise InsightError(f"独立 DNS 解析到内网或保留地址（{shown}）")
            self._log(
                "info",
                "Video Insight fake-IP DNS check passed: host=%s doh=%s addresses=%s",
                host,
                endpoint_host,
                ", ".join(str(address) for address in addresses[:4]),
            )
            return
        raise InsightError(f"独立 DNS 校验失败（{'；'.join(errors)[:300]}）")

    async def check_url(self, url: str, *, trust_private_dns: bool = False) -> str:
        """Validate syntax and (unless private hosts are allowed) DNS results.

        trust_private_dns only relaxes the DNS result check for callers that
        already trust the URL source (QQ adapter media). Literal private IPs,
        localhost-style hostnames and every redirect target still go through
        the normal checks.
        """
        text = validate_url_syntax(url)
        parts = urllib.parse.urlsplit(text)
        host = (parts.hostname or "").rstrip(".")
        if not host:
            raise InsightError("链接缺少主机名")
        try:
            address = ipaddress.ip_address(host.lower())
        except ValueError:
            address = None
        if self.allow_private_hosts:
            return text
        if address is not None:
            if not _is_public_ip(address):
                raise InsightError("出于安全考虑，拒绝访问内网或保留地址")
            return text
        _check_host_text(host, allow_private_hosts=False)
        try:
            port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        except ValueError as exc:
            raise InsightError("链接端口不正确") from exc
        addresses = await self._resolve_host(host, port)
        if trust_private_dns:
            return text
        non_public = [resolved for resolved in addresses if not _is_public_ip(resolved)]
        if not non_public:
            return text
        if self.fake_ip_compat and all(
            self._is_fake_ip(resolved) for resolved in non_public
        ):
            try:
                await self._verify_fake_ip_with_doh(host)
            except InsightError as exc:
                fake_text = ", ".join(
                    str(_normalize_ip(resolved)) for resolved in non_public[:3]
                )
                raise InsightError(
                    f"目标域名解析到 fake-IP（{fake_text}），{exc}，拒绝访问"
                ) from exc
            return text
        raise InsightError("目标域名解析到内网或保留地址，拒绝访问")

    # -- request internals ------------------------------------------------
    def _merged_headers(self, headers: dict[str, str] | None) -> dict[str, str]:
        merged = {"user-agent": self.user_agent, "accept": "*/*"}
        if headers:
            for key, value in headers.items():
                if value is None:
                    continue
                merged[str(key).lower()] = str(value)
        return merged

    async def _open_stream(
        self,
        url: str,
        headers: dict[str, str],
        timeout: float,
        *,
        trust_private_dns: bool = False,
    ) -> httpx.Response:
        client = self._get_client()
        current = await self.check_url(url, trust_private_dns=trust_private_dns)
        for hop in range(self.max_redirects + 1):
            request = client.build_request("GET", current, headers=headers, timeout=timeout)
            response = await client.send(request, stream=True)
            if response.status_code not in _REDIRECT_STATUSES:
                return response
            location = response.headers.get("location")
            await response.aclose()
            if not location:
                raise InsightError(f"重定向响应缺少地址（HTTP {response.status_code}）")
            if hop >= self.max_redirects:
                raise InsightError(f"重定向次数超过上限（{self.max_redirects} 次）")
            target = urllib.parse.urljoin(current, location.strip())
            current = await self.check_url(target, trust_private_dns=trust_private_dns)
        # The loop always returns or raises; this is only a static guard.
        raise InsightError("重定向次数超过上限")

    @staticmethod
    def _network_error(exc: BaseException, label: str) -> InsightError:
        if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError)):
            return InsightError(f"请求超时：{label}")
        if isinstance(exc, httpx.ConnectError):
            return InsightError(f"无法连接目标站点（{type(exc).__name__}）：{label}")
        return InsightError(f"网络请求失败（{type(exc).__name__}）：{label}")

    async def _fetch_json_inner(
        self,
        url: str,
        headers: dict[str, str],
        max_bytes: int,
        per_request_timeout: float,
    ) -> Any:
        response: httpx.Response | None = None
        try:
            response = await self._open_stream(url, headers, per_request_timeout)
            label = safe_url_label(str(response.url))
            if response.status_code != 200:
                raise InsightError(f"请求失败（HTTP {response.status_code}）：{label}")
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise InsightError(f"响应超过 {human_size(max_bytes)} 上限：{label}")
                chunks.append(chunk)
            body = b"".join(chunks)
        except InsightError:
            raise
        except (httpx.HTTPError, httpx.InvalidURL, OSError, UnicodeError) as exc:
            raise self._network_error(exc, safe_url_label(url)) from exc
        finally:
            if response is not None:
                await response.aclose()
        try:
            return json.loads(body)
        except (ValueError, UnicodeError) as exc:
            raise InsightError("接口返回的不是有效 JSON") from exc

    async def fetch_json(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        timeout: float | None = None,
        max_bytes: int = MAX_JSON_BYTES,
    ) -> Any:
        """GET a JSON document with SSRF checks and a hard response-size cap."""
        per_request = float(timeout or self.request_timeout_sec)
        merged = self._merged_headers(headers)
        try:
            return await asyncio.wait_for(
                self._fetch_json_inner(url, merged, max_bytes, per_request),
                timeout=per_request + 5.0,
            )
        except asyncio.TimeoutError as exc:
            raise InsightError(f"请求超时：{safe_url_label(url)}") from exc

    async def _resolve_url_inner(
        self,
        url: str,
        headers: dict[str, str],
        per_request_timeout: float,
        follow_redirects: bool,
    ) -> str:
        response: httpx.Response | None = None
        try:
            # For short-link resolution the final URL is all that matters.
            if follow_redirects:
                response = await self._open_stream(url, headers, per_request_timeout)
            else:
                client = self._get_client()
                checked = await self.check_url(url)
                request = client.build_request("GET", checked, headers=headers, timeout=per_request_timeout)
                response = await client.send(request, stream=True)
            if response.status_code != 200:
                raise InsightError(f"请求失败（HTTP {response.status_code}）：{safe_url_label(str(response.url))}")
            return str(response.url)
        except InsightError:
            raise
        except (httpx.HTTPError, httpx.InvalidURL, OSError, UnicodeError) as exc:
            raise self._network_error(exc, safe_url_label(url)) from exc
        finally:
            if response is not None:
                await response.aclose()

    async def resolve_url(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        timeout: float | None = None,
        follow_redirects: bool = True,
    ) -> str:
        """Return the final URL without reading the response body."""
        per_request = float(timeout or self.request_timeout_sec)
        merged = self._merged_headers(headers)
        try:
            return await asyncio.wait_for(
                self._resolve_url_inner(url, merged, per_request, follow_redirects),
                timeout=per_request + 5.0,
            )
        except asyncio.TimeoutError as exc:
            raise InsightError(f"请求超时：{safe_url_label(url)}") from exc

    # -- downloads --------------------------------------------------------
    @staticmethod
    def _media_label(media: str) -> str:
        return {"video": "视频", "audio": "音频", "auto": "媒体"}.get(media, "媒体")

    @staticmethod
    def _media_extension(content_type: str, final_url: str, media: str = "video") -> str:
        if media == "video":
            extensions = _VIDEO_CONTENT_TYPE_EXTENSIONS
            allowed_suffixes = _VIDEO_EXTENSIONS
        elif media == "audio":
            extensions = _AUDIO_CONTENT_TYPE_EXTENSIONS
            allowed_suffixes = _AUDIO_EXTENSIONS
        else:
            extensions = {
                **_VIDEO_CONTENT_TYPE_EXTENSIONS,
                **_AUDIO_CONTENT_TYPE_EXTENSIONS,
            }
            allowed_suffixes = _VIDEO_EXTENSIONS | _AUDIO_EXTENSIONS
        if content_type in extensions:
            return extensions[content_type]
        path = urllib.parse.urlsplit(final_url).path
        suffix = Path(path).suffix.lower()
        if suffix in allowed_suffixes:
            return suffix
        return ".bin"

    @classmethod
    def _check_media_response(
        cls, response: httpx.Response, final_url: str, media: str = "video"
    ) -> str:
        path = urllib.parse.urlsplit(final_url).path.lower()
        if path.endswith((".m3u8", ".mpd")):
            raise InsightError("当前工具暂不支持 HLS/DASH 流媒体清单")
        content_type = (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if content_type in _STREAM_CONTENT_TYPES or "mpegurl" in content_type or "dash+xml" in content_type:
            raise InsightError("当前工具暂不支持 HLS/DASH 流媒体")
        if not content_type or content_type in _OPAQUE_VIDEO_TYPES:
            return content_type
        is_video = content_type.startswith("video/")
        is_audio = content_type.startswith("audio/")
        if media == "auto":
            if is_video or is_audio:
                return content_type
            label = "视频或音频"
        elif media == "audio":
            if is_audio:
                return content_type
            if is_video:
                raise InsightError("该链接返回的是视频而不是音频，当前要求的是音频")
            label = "音频"
        else:
            if is_video:
                return content_type
            if is_audio:
                raise InsightError("该链接返回的是音频而不是视频，当前工具仅支持视频")
            label = "视频"
        raise InsightError(f"链接返回的内容不是{label}（Content-Type: {content_type}）")

    async def _download_inner(
        self,
        url: str,
        dest_without_suffix: Path,
        headers: dict[str, str],
        max_bytes: int,
        per_request_timeout: float,
        media: str = "video",
        *,
        trust_private_dns: bool = False,
    ) -> DownloadInfo:
        dest = Path(dest_without_suffix)
        response: httpx.Response | None = None
        part_path: Path | None = None
        final_path: Path | None = None
        try:
            response = await self._open_stream(
                url,
                headers,
                per_request_timeout,
                trust_private_dns=trust_private_dns,
            )
            final_url = str(response.url)
            label = safe_url_label(final_url)
            if response.status_code != 200:
                raise InsightError(f"下载失败（HTTP {response.status_code}）：{label}")
            content_type = self._check_media_response(response, final_url, media)
            media_label = self._media_label(media)
            length_header = response.headers.get("content-length")
            if length_header:
                try:
                    declared = int(length_header)
                except ValueError:
                    declared = None
                if declared is not None and declared > max_bytes:
                    raise InsightError(f"{media_label}超过下载大小上限（{human_size(max_bytes)}）：{label}")
            extension = self._media_extension(content_type, final_url, media)
            dest.parent.mkdir(parents=True, exist_ok=True)
            final_path = Path(str(dest) + extension)
            part_path = Path(str(dest) + extension + ".part")
            try:
                part_path.unlink()
            except FileNotFoundError:
                pass
            total = 0
            with part_path.open("wb") as handle:
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise InsightError(f"{media_label}超过下载大小上限（{human_size(max_bytes)}）：{label}")
                    handle.write(chunk)
            if total <= 0:
                raise InsightError("下载结果为空")
            os.replace(part_path, final_path)
            part_path = None
            if self.logger is not None:
                try:
                    self.logger.debug(
                        "video-insight downloaded %s media (%s) from %s",
                        human_size(total),
                        media,
                        label,
                    )
                except Exception:
                    pass
            return DownloadInfo(
                path=final_path,
                size_bytes=total,
                content_type=content_type,
                final_url=final_url,
            )
        except InsightError:
            raise
        except (httpx.HTTPError, httpx.InvalidURL, OSError, UnicodeError) as exc:
            raise self._network_error(exc, safe_url_label(url)) from exc
        finally:
            if response is not None:
                await response.aclose()
            if part_path is not None:
                try:
                    part_path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass

    async def download_file(
        self,
        url: str,
        dest_without_suffix: Path,
        *,
        headers: dict[str, str] | None = None,
        max_bytes: int,
        timeout: float | None = None,
        media: str = "video",
        trust_private_dns: bool = False,
    ) -> DownloadInfo:
        """Stream video/audio into dest with suffix appended, enforcing size limits.

        The default media=video keeps the original strict behavior.  Use auto
        when the caller must discover the kind through ffprobe after download.
        trust_private_dns is reserved for QQ adapter media URLs; it allows a
        hostname to resolve to a private address while keeping literal IP,
        hostname and redirect checks in place.
        """
        if max_bytes <= 0:
            raise InsightError("下载大小上限配置无效")
        normalized = media if media in {"video", "audio", "auto"} else "video"
        overall = float(timeout or self.download_timeout_sec)
        merged = self._merged_headers(headers)
        try:
            return await asyncio.wait_for(
                self._download_inner(
                    url,
                    dest_without_suffix,
                    merged,
                    int(max_bytes),
                    self.request_timeout_sec,
                    normalized,
                    trust_private_dns=trust_private_dns,
                ),
                timeout=overall,
            )
        except asyncio.TimeoutError as exc:
            label = self._media_label(normalized)
            raise InsightError(f"{label}下载超时：{safe_url_label(url)}") from exc
