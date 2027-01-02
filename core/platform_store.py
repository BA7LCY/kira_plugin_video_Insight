"""保存 WebUI 里修改过的平台启停、登录方式和 Cookie。

这些值不改写 KiraAI 的插件配置（宿主的配置保存会重载插件），而是单独存到插件
数据目录；启动时叠加在基础平台设置之上。WebUI 里的平台启停、登录方式和 Cookie 因此优先于
配置页的对应字段。
"""

from __future__ import annotations

import copy
import json
import os
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .parser_engine.platform_defaults import COOKIE_PLATFORMS, LOGIN_TYPES, PLATFORM_DEFAULTS

_MAX_COOKIE_LENGTH = 65536


class PlatformStoreError(OSError):
    """平台覆盖设置读写失败，消息可直接写进日志。"""


class PlatformOverrideStore:
    """把平台启停、登录方式和 Cookie 覆盖项保存为插件数据目录下的 JSON。"""

    VERSION = 1

    def __init__(self, path: Path, *, logger: Any) -> None:
        self._path = Path(path)
        self._logger = logger
        self._lock = threading.Lock()
        self._enabled: dict[str, bool] = {}
        self._cookies: dict[str, str] = {}
        self._login_types: dict[str, str] = {}

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> None:
        """读取覆盖设置；文件缺失或损坏时按空覆盖处理并写警告。"""
        with self._lock:
            self._enabled = {}
            self._cookies = {}
            self._login_types = {}
            if not self._path.exists():
                return
            try:
                raw = self._path.read_text(encoding="utf-8")
                data = json.loads(raw)
            except (OSError, ValueError, UnicodeError) as exc:
                self._logger.warning(
                    "Video Insight could not read WebUI platform settings (%s); using defaults",
                    type(exc).__name__,
                )
                return
            if not isinstance(data, dict):
                self._logger.warning(
                    "Video Insight ignored WebUI platform settings: root is not an object"
                )
                return
            enabled = data.get("enabled", {})
            cookies = data.get("cookies", {})
            if not isinstance(enabled, dict) or not isinstance(cookies, dict):
                self._logger.warning(
                    "Video Insight ignored WebUI platform settings: invalid structure"
                )
                return
            login_types = data.get("login_types", {})
            if isinstance(login_types, dict):
                self._login_types = {
                    code: value for code, value in login_types.items()
                    if value in LOGIN_TYPES.get(code, ())
                }
            for code, value in enabled.items():
                if (
                    isinstance(code, str)
                    and code in PLATFORM_DEFAULTS
                    and isinstance(value, bool)
                ):
                    self._enabled[code] = value
                else:
                    self._logger.warning(
                        "Video Insight ignored an invalid WebUI enabled flag for %s",
                        code if isinstance(code, str) else type(code).__name__,
                    )
            for code, value in cookies.items():
                if (
                    isinstance(code, str)
                    and code in COOKIE_PLATFORMS
                    and isinstance(value, str)
                    and value.strip()
                    and len(value) <= _MAX_COOKIE_LENGTH
                    and "\x00" not in value
                ):
                    self._cookies[code] = value
                else:
                    self._logger.warning(
                        "Video Insight ignored an invalid WebUI Cookie for %s",
                        code if isinstance(code, str) else type(code).__name__,
                    )

    def apply(
        self, platform_settings: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """把覆盖项叠加到基础平台设置上，返回新映射。"""
        merged: dict[str, dict[str, Any]] = {
            code: copy.deepcopy(dict(values))
            for code, values in platform_settings.items()
        }
        for code, enabled in self._enabled.items():
            if code in merged:
                merged[code]["enable"] = enabled
        for code, cookies in self._cookies.items():
            if code in merged and code in COOKIE_PLATFORMS:
                merged[code]["cookies"] = cookies
        for code, login_type in self._login_types.items():
            if code in merged:
                merged[code]["login_type"] = login_type
        return merged

    def set_enabled(self, platform: str, enabled: bool) -> None:
        """保存单个平台的启用开关，失败时抛出 PlatformStoreError。"""
        if platform not in PLATFORM_DEFAULTS:
            raise PlatformStoreError(f"未知的平台代码：{platform}")
        if not isinstance(enabled, bool):
            raise PlatformStoreError("平台启用开关必须是布尔值")
        with self._lock:
            next_enabled = dict(self._enabled)
            next_enabled[platform] = enabled
            self._write(next_enabled, self._cookies)
            self._enabled = next_enabled

    def set_cookies(self, platform: str, cookies: str) -> None:
        """保存平台 Cookie，失败时抛出 PlatformStoreError。"""
        if platform not in COOKIE_PLATFORMS:
            raise PlatformStoreError(f"平台 {platform} 不支持保存 Cookie")
        if not isinstance(cookies, str) or not cookies.strip():
            raise PlatformStoreError("Cookie 不能为空")
        if len(cookies) > _MAX_COOKIE_LENGTH:
            raise PlatformStoreError("Cookie 太长，请检查是否粘贴了多余内容")
        if "\x00" in cookies:
            raise PlatformStoreError("Cookie 里不能包含空字符")
        with self._lock:
            next_cookies = dict(self._cookies)
            next_cookies[platform] = cookies
            self._write(self._enabled, next_cookies)
            self._cookies = next_cookies

    def set_login_type(self, platform: str, login_type: str) -> None:
        """与平台开关共用原子写入，不触发宿主重载。"""
        if login_type not in LOGIN_TYPES.get(platform, ()):
            raise PlatformStoreError("平台不支持该登录方式")
        with self._lock:
            updated = {**self._login_types, platform: login_type}
            self._write(self._enabled, self._cookies, updated)
            self._login_types = updated

    def _write(
        self, enabled: Mapping[str, bool], cookies: Mapping[str, str],
        login_types: Mapping[str, str] | None = None,
    ) -> None:
        payload = {
            "version": self.VERSION,
            "enabled": dict(enabled),
            "cookies": dict(cookies),
        }
        selected = self._login_types if login_types is None else login_types
        if selected:
            payload["login_types"] = dict(selected)
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        tmp_path = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(text, encoding="utf-8")
            os.replace(tmp_path, self._path)
        except OSError as exc:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise PlatformStoreError(
                f"无法保存平台设置，请检查插件数据目录是否可写：{exc}"
            ) from exc


__all__ = ["PlatformOverrideStore", "PlatformStoreError"]
