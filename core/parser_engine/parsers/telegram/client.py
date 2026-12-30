"""Telethon client pool and official QR login flow for Telegram."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import AsyncGenerator
from contextlib import suppress
from datetime import UTC, datetime
from io import BytesIO
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse

import qrcode
from ...compat import logger
from PIL import Image

from ...models import LoginEvent, LoginStatus
from ...models.login import LoginCredential

if TYPE_CHECKING:
    from ...config import PluginConfig

_UNSET: object = object()
_CREDENTIAL_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@]+@")
_SOCKS_SCHEMES = frozenset({"socks4", "socks4a", "socks5", "socks5h"})
_TELETHON_PROXY_SCHEMES = frozenset({"socks5", "socks5h", "socks4", "socks4a", "http"})
_INVALID_SESSION_ERROR_NAMES = frozenset(
    {
        "UnauthorizedError",
        "AuthKeyError",
        "AuthKeyUnregisteredError",
        "AuthKeyInvalidError",
        "AuthKeyDuplicatedError",
        "AuthKeyPermEmptyError",
        "SessionRevokedError",
        "SessionExpiredError",
        "UserDeactivatedError",
        "UserDeactivatedBanError",
    }
)


def sanitize_error(exc: BaseException) -> str:
    """Redact credentials embedded in URLs inside an exception message."""
    text = str(exc).strip()
    if not text:
        return type(exc).__name__
    return _CREDENTIAL_URL_RE.sub(r"\1***@", text)


def resolve_telegram_proxy(config: PluginConfig) -> str | None:
    """Dynamically read the active proxy URL configured for Telegram."""
    item = getattr(config.parser, "telegram", None)
    if item is None or not getattr(item, "use_proxy", False):
        return None
    raw = getattr(config.network, "proxy", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def is_socks_proxy(proxy_url: str | None) -> bool:
    """Return True if proxy_url uses a SOCKS scheme."""
    if not proxy_url or not proxy_url.strip():
        return False
    return (urlparse(proxy_url.strip()).scheme or "").lower() in _SOCKS_SCHEMES


def build_socks_connector(proxy_url: str) -> Any:
    """Create an aiohttp_socks ProxyConnector for a SOCKS proxy URL.

    Raises ValueError when the URL is invalid or aiohttp-socks is unavailable so
    callers fail closed instead of bypassing the proxy.
    """
    parsed = urlparse(proxy_url.strip())
    scheme = (parsed.scheme or "").lower()
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Telegram 代理端口无效: {exc}") from exc
    if not parsed.hostname or not port or scheme not in _SOCKS_SCHEMES:
        raise ValueError(f"Telegram SOCKS 代理地址格式无效: {scheme or 'unknown'}")

    try:
        from aiohttp_socks import ProxyConnector  # type: ignore[import-not-found]
        from python_socks import ProxyType  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ValueError("已配置 Telegram SOCKS 代理，但未安装 aiohttp-socks") from exc

    proxy_type = (
        ProxyType.SOCKS5 if scheme in {"socks5", "socks5h"} else ProxyType.SOCKS4
    )
    username = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password) if parsed.password is not None else None
    rdns = scheme in {"socks5", "socks5h", "socks4a"}
    return ProxyConnector(
        proxy_type=proxy_type,
        host=parsed.hostname,
        port=port,
        username=username,
        password=password,
        rdns=rdns,
    )


def _ensure_telethon_cryptg() -> bool:
    """Attach cryptg to telethon.crypto.aes if installed after process start."""
    try:
        import cryptg
        from telethon.crypto import aes as telethon_aes
    except ImportError:
        return False
    if getattr(telethon_aes, "cryptg", None) is None:
        telethon_aes.cryptg = cryptg
        logger.info("[telegram] Enabled cryptg acceleration for Telethon")
    return True


_ensure_telethon_cryptg()


def parse_telethon_proxy(proxy_url: str | None) -> Any:
    """Convert an HTTP/SOCKS proxy URL into a Telethon-compatible proxy spec.

    Fails closed (raises ValueError) when a non-empty proxy URL is configured
    but invalid, unsupported, or missing proxy libraries so traffic never
    silently bypasses the proxy.
    """
    if not proxy_url or not proxy_url.strip():
        return None
    parsed = urlparse(proxy_url.strip())
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Telegram 代理端口无效: {exc}") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme == "https":
        raise ValueError(
            "Telegram MTProto 代理暂不支持 https:// 协议，请改用 http:// 或 socks5://"
        )
    if not parsed.hostname or not port or scheme not in _TELETHON_PROXY_SCHEMES:
        raise ValueError(
            f"Telegram 代理地址格式无效或协议不受支持: {scheme or 'unknown'}"
        )

    username = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password) if parsed.password is not None else None
    rdns = scheme in {"socks5", "socks5h", "socks4a", "http"}

    try:
        import python_socks  # type: ignore[import-not-found]

        proto_map = {
            "socks5": python_socks.ProxyType.SOCKS5,
            "socks5h": python_socks.ProxyType.SOCKS5,
            "socks4": python_socks.ProxyType.SOCKS4,
            "socks4a": python_socks.ProxyType.SOCKS4,
            "http": python_socks.ProxyType.HTTP,
        }
        return {
            "proxy_type": proto_map[scheme],
            "addr": parsed.hostname,
            "port": port,
            "username": username,
            "password": password,
            "rdns": rdns,
        }
    except ImportError:
        pass
    try:
        import socks  # type: ignore[import-not-found]

        proto_map = {
            "socks5": socks.SOCKS5,
            "socks5h": socks.SOCKS5,
            "socks4": socks.SOCKS4,
            "socks4a": socks.SOCKS4,
            "http": socks.HTTP,
        }
        return (
            proto_map[scheme],
            parsed.hostname,
            port,
            rdns,
            username,
            password,
        )
    except ImportError as exc:
        raise ValueError(
            "已启用 Telegram 代理，但未安装 python-socks 或 PySocks"
        ) from exc


def read_telethon_app_credentials(config: PluginConfig) -> tuple[int, str] | None:
    """Read api_id and api_hash from parser.telegram config."""
    item = getattr(config.parser, "telegram", None)
    if item is None:
        return None
    raw_id = getattr(item, "api_id", None)
    raw_hash = getattr(item, "api_hash", None)
    if raw_id is None or not raw_hash:
        return None
    try:
        api_id = int(str(raw_id).strip())
    except ValueError:
        return None
    api_hash = str(raw_hash).strip()
    if api_id <= 0 or not api_hash:
        return None
    return api_id, api_hash


def read_telethon_credentials(config: PluginConfig) -> tuple[int, str, str] | None:
    """Read (api_id, api_hash, string_session) when all three are configured."""
    app = read_telethon_app_credentials(config)
    if app is None:
        return None
    session_str = (config.get_cookies("telegram") or "").strip()
    if not session_str:
        return None
    return app[0], app[1], session_str


def _render_qr_png(url: str) -> bytes:
    qr = qrcode.QRCode(border=2, box_size=10)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = BytesIO()
    if isinstance(img, Image.Image):
        img.save(buf, format="PNG")
    else:
        img.get_image().save(buf, format="PNG")
    return buf.getvalue()


def _is_explicit_auth_error(exc: BaseException) -> bool:
    """Return True only when an RPC error explicitly signals an invalid session."""
    for cls in type(exc).__mro__:
        if cls.__name__ in _INVALID_SESSION_ERROR_NAMES:
            return True
    return getattr(exc, "code", None) == 401


class TelegramClientPool:
    """Manage a lazily connected reusable Telethon client using StringSession."""

    _FLOOD_SLEEP_THRESHOLD = 15

    def __init__(
        self, config: PluginConfig, *, proxy: str | None | object = _UNSET
    ) -> None:
        self._config = config
        self._proxy = proxy
        self._lock = asyncio.Lock()
        self._client: Any = None
        self._fingerprint: str = ""
        # Bound concurrent MTProto GetFile requests across all parallel downloads.
        self.part_slots = asyncio.Semaphore(8)

    def _get_proxy(self) -> str | None:
        if self._proxy is _UNSET:
            return resolve_telegram_proxy(self._config)
        return (
            self._proxy
            if isinstance(self._proxy, str) and self._proxy.strip()
            else None
        )

    async def prewarm(self) -> None:
        """Connect and authorize ahead of the first parse; never raises.

        Media often lives on a DC other than the account's home DC. Exporting
        an authorization to each DC costs several seconds on first use, so it
        is done here once; later downloads only need to reconnect.
        """
        try:
            client = await self.get_client()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[telegram] Telethon prewarm failed (%s)", type(exc).__name__
            )
            return
        if client is None:
            return
        borrow = getattr(client, "_borrow_exported_sender", None)
        give_back = getattr(client, "_return_exported_sender", None)
        if borrow is None or give_back is None:
            return
        home_dc = getattr(getattr(client, "session", None), "dc_id", None)
        warmed: list[int] = []
        for dc_id in (1, 2, 3, 4, 5):
            if dc_id == home_dc:
                continue
            sender: Any = None
            try:
                sender = await asyncio.wait_for(borrow(dc_id), timeout=30)
                warmed.append(dc_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(
                    "[telegram] Prewarm DC %s skipped (%s)",
                    dc_id,
                    type(exc).__name__,
                )
            finally:
                if sender is not None:
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(give_back(sender)), timeout=5
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
        logger.info(
            "[telegram] Telethon ready (home DC %s, prewarmed DCs %s)",
            home_dc,
            warmed,
        )

    @staticmethod
    def _calc_fingerprint(
        api_id: int,
        api_hash: str,
        session_str: str,
        proxy: str | None = None,
    ) -> str:
        raw = f"{api_id}:{api_hash}:{session_str}:{proxy or ''}".encode(
            "utf-8", "surrogatepass"
        )
        return hashlib.sha256(raw).hexdigest()

    async def get_client(self) -> Any:
        """Return an authorized Telethon client, or None if unconfigured."""
        creds = read_telethon_credentials(self._config)
        if creds is None:
            async with self._lock:
                if self._client is not None:
                    await self._disconnect_locked()
            return None
        api_id, api_hash, session_str = creds
        proxy_url = self._get_proxy()
        fingerprint = self._calc_fingerprint(api_id, api_hash, session_str, proxy_url)

        async with self._lock:
            if self._client is not None and self._fingerprint != fingerprint:
                await self._disconnect_locked()

            _ensure_telethon_cryptg()
            connect_timeout = max(
                15, int(getattr(self._config.network, "common_timeout", 15) or 15)
            )
            if self._client is None:
                try:
                    from telethon import TelegramClient
                    from telethon.sessions import StringSession
                except ImportError:
                    logger.warning("[telegram] telethon is not installed")
                    return None

                self._client = TelegramClient(
                    StringSession(session_str),
                    api_id,
                    api_hash,
                    proxy=parse_telethon_proxy(proxy_url),
                    timeout=connect_timeout,
                    flood_sleep_threshold=self._FLOOD_SLEEP_THRESHOLD,
                )
                self._fingerprint = fingerprint

            try:
                async with asyncio.timeout(connect_timeout + 5):
                    if not self._client.is_connected():
                        await self._client.connect()

                    authorized = await self._client.is_user_authorized()
            except BaseException:
                await self._disconnect_locked()
                raise

            if not authorized:
                logger.warning(
                    "[telegram] Telethon session is not authorized. Sign in again."
                )
                await self._disconnect_locked()
                return None

            return self._client

    async def _disconnect_locked(self) -> None:
        client = self._client
        self._client = None
        self._fingerprint = ""
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=5)
            except Exception as exc:
                logger.debug(
                    "[telegram] Ignoring disconnect error: %s", sanitize_error(exc)
                )

    async def close(self) -> None:
        async with self._lock:
            await self._disconnect_locked()


class TelegramQRLogin:
    """Official Telegram QR sign-in and session verification for ParserService."""

    _CONNECT_TIMEOUT = 20.0
    _QR_STEP_TIMEOUT = 28.0
    _QR_MAX_ATTEMPTS = 3

    def __init__(
        self, config: PluginConfig, *, proxy: str | None | object = _UNSET
    ) -> None:
        self._config = config
        self._proxy = proxy

    def _get_proxy(self) -> str | None:
        if self._proxy is _UNSET:
            return resolve_telegram_proxy(self._config)
        return (
            self._proxy
            if isinstance(self._proxy, str) and self._proxy.strip()
            else None
        )

    def _compute_qr_wait_timeout(self, qr_login: Any) -> float:
        expires = getattr(qr_login, "expires", None)
        if isinstance(expires, datetime):
            now = datetime.now(tz=expires.tzinfo or UTC)
            remaining = (expires - now).total_seconds() - 2.0
            if remaining > 0:
                return min(self._QR_STEP_TIMEOUT, max(1.0, remaining))
        return self._QR_STEP_TIMEOUT

    async def run(self) -> AsyncGenerator[LoginEvent | LoginCredential, None]:
        """Yield QR image and StringSession credential upon user confirmation."""
        app = read_telethon_app_credentials(self._config)
        if app is None:
            logger.warning(
                "[telegram] QR login requires api_id and api_hash in telegram parser config"
            )
            yield LoginEvent(LoginStatus.FAILED)
            return

        api_id, api_hash = app
        try:
            from telethon import TelegramClient
            from telethon.errors import SessionPasswordNeededError
            from telethon.sessions import StringSession
        except ImportError:
            logger.warning("[telegram] telethon is not installed")
            yield LoginEvent(LoginStatus.FAILED)
            return

        client: Any = None
        try:
            client = TelegramClient(
                StringSession(),
                api_id,
                api_hash,
                proxy=parse_telethon_proxy(self._get_proxy()),
                timeout=int(self._CONNECT_TIMEOUT),
                flood_sleep_threshold=0,
            )
            await asyncio.wait_for(client.connect(), timeout=self._CONNECT_TIMEOUT)
            qr_login = await asyncio.wait_for(
                client.qr_login(), timeout=self._CONNECT_TIMEOUT
            )

            for attempt in range(self._QR_MAX_ATTEMPTS):
                yield LoginEvent(
                    LoginStatus.QR_READY, qr_code=_render_qr_png(qr_login.url)
                )
                wait_timeout = self._compute_qr_wait_timeout(qr_login)
                try:
                    await qr_login.wait(timeout=wait_timeout)
                    break
                except SessionPasswordNeededError:
                    logger.warning(
                        "[telegram] Account has two-step verification (2FA) enabled; "
                        "QR login cannot complete without submitting the 2FA password. "
                        "Configure a StringSession from an authenticated client."
                    )
                    yield LoginEvent(LoginStatus.CREDENTIALS_REJECTED)
                    return
                except TimeoutError:
                    recreate = getattr(qr_login, "recreate", None)
                    if attempt + 1 >= self._QR_MAX_ATTEMPTS or recreate is None:
                        yield LoginEvent(LoginStatus.EXPIRED)
                        return
                    await asyncio.wait_for(recreate(), timeout=self._CONNECT_TIMEOUT)

            session_str = StringSession.save(client.session)
            if session_str:
                yield LoginCredential(session_str)
            else:
                yield LoginEvent(LoginStatus.CREDENTIALS_REJECTED)
        except Exception as exc:
            logger.warning(
                "[telegram] QR login failed (%s): %s",
                type(exc).__name__,
                sanitize_error(exc),
            )
            yield LoginEvent(LoginStatus.FAILED)
        finally:
            if client is not None:
                with suppress(Exception):
                    await asyncio.wait_for(client.disconnect(), timeout=5)

    async def check(self, session_str: str) -> bool | None:
        """Verify whether the stored StringSession is still authorized.

        Returns True when verified active, False only on explicit authorization
        errors, and None when temporary network or RPC errors make the check
        inconclusive.
        """
        app = read_telethon_app_credentials(self._config)
        if app is None or not session_str.strip():
            return None
        api_id, api_hash = app
        try:
            from telethon import TelegramClient
            from telethon.errors import RPCError
            from telethon.sessions import StringSession
            from telethon.tl import functions
        except ImportError:
            return None

        client: Any = None
        try:
            client = TelegramClient(
                StringSession(session_str.strip()),
                api_id,
                api_hash,
                proxy=parse_telethon_proxy(self._get_proxy()),
                timeout=12,
                flood_sleep_threshold=0,
            )
            async with asyncio.timeout(14):
                await client.connect()
                await client(functions.updates.GetStateRequest())
                return True
        except RPCError as exc:
            if _is_explicit_auth_error(exc):
                return False
            logger.debug(
                "[telegram] Session check inconclusive (%s): %s",
                type(exc).__name__,
                sanitize_error(exc),
            )
            return None
        except Exception as exc:
            if _is_explicit_auth_error(exc):
                return False
            logger.debug(
                "[telegram] Session check unavailable (%s): %s",
                type(exc).__name__,
                sanitize_error(exc),
            )
            return None
        finally:
            if client is not None:
                with suppress(Exception):
                    await asyncio.wait_for(client.disconnect(), timeout=5)
