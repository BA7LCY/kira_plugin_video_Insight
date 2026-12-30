"""从 KiraAI 插件配置字典读取并整理设置。

WebUI schema 按 section 分组；这里把它们压平成强类型的 Settings。
配置文件也可能被手工编辑，所以数值都会做范围收敛。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .parser_form import build_parser_platform_settings, default_platform_settings
from .security import DEFAULT_FAKE_IP_CIDRS, DEFAULT_FAKE_IP_DOH_URLS
from .vision_protocols import VISION_PROTOCOLS, effective_protocol

_OVERSIZE_ACTIONS = ("compress", "truncate", "reject")
_COMPRESS_PRESETS = (
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
)
_VISION_PROTOCOLS = VISION_PROTOCOLS
_CACHE_SCOPES = ("off", "mentioned", "batch", "all")


def _section(cfg: dict[str, Any], name: str) -> dict[str, Any]:
    value = cfg.get(name)
    return value if isinstance(value, dict) else {}


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return (value if isinstance(value, str) else str(value)).strip()


def _number(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _clamped_float(
    value: Any,
    default: float,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    parsed = _number(value, default)
    if minimum is not None:
        parsed = max(minimum, parsed)
    if maximum is not None:
        parsed = min(maximum, parsed)
    return parsed


def _clamped_int(
    value: Any,
    default: int,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    try:
        parsed = int(float(value))
    except (TypeError, ValueError, OverflowError):
        parsed = default
    if minimum is not None:
        parsed = max(minimum, parsed)
    if maximum is not None:
        parsed = min(maximum, parsed)
    return parsed


def _bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    return default


def _choice(value: Any, default: str, choices: tuple[str, ...]) -> str:
    parsed = _text(value, default).lower()
    return parsed if parsed in choices else default


def _directory_list(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        raw_items: list[Any] = value.splitlines()
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        return ()
    clean: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            continue
        raw = item.strip().strip('"').strip("'")
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        # Relative entries are ambiguous and therefore ignored.  Existence is
        # checked when the plugin computes its allowed roots at initialize().
        if candidate.is_absolute():
            clean.append(str(candidate))
    # Preserve order while dropping duplicates.
    return tuple(dict.fromkeys(clean))


def _text_list(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    """读取字符串列表配置；缺省用默认值，无法识别的类型按空列表处理。"""
    if value is None:
        return tuple(default)
    if isinstance(value, str):
        raw_items: list[Any] = value.splitlines()
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        return ()
    clean: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            continue
        raw = item.strip().strip('"').strip("'")
        if raw:
            clean.append(raw)
    return tuple(dict.fromkeys(clean))


@dataclass(frozen=True)
class Settings:
    """经过校验的插件设置；可安全保存在内存里。"""

    # Vision endpoint (OpenAI-compatible chat/completions or responses API).
    vision_base_url: str = ""
    vision_api_key: str = field(default="", repr=False)
    vision_model: str = ""
    vision_max_tokens: int = 2048
    vision_timeout_sec: float = 1800.0
    vision_verify_ssl: bool = True

    # Link parser (astrbot_plugin_parser v2.4.6 engine, tool-only).
    parser_platform_settings: dict[str, Any] = field(
        default_factory=default_platform_settings, repr=False
    )
    parser_platform_settings_error: str = ""
    parser_proxy: str = field(default="", repr=False)
    parser_max_duration_sec: float = 2700.0
    parser_max_comments: int = 5
    parser_fetch_comment_replies: bool = False
    parser_search_count: int = 18
    parser_dedupe_window_sec: int = 300
    parser_qq_video_send_timeout_sec: int = 180
    parser_ttl_hours: int = 72
    parser_ytdlp_fallback: bool = False

    # Active search tool (numbered text candidates and optional thumbnail grid).
    search_result_limit: int = 9
    search_budget_sec: float = 45.0

    # Video preprocessing.
    max_size_mb: float = 13.0
    compress_max_mb: float = 8.0
    oversize_action: str = "compress"
    max_duration_sec: float = 2700.0
    audio_max_duration_sec: float = 2700.0
    compress_crf: int = 30
    compress_preset: str = "veryfast"
    compress_timeout_sec: float = 600.0
    ffmpeg_path: str = ""
    cache_max_mb: float = 512.0
    send_preview_frame: bool = True
    preview_max_width: int = 960

    # Background tasks.
    max_parallel_global: int = 2
    max_parallel_per_session: int = 1
    queue_timeout_sec: float = 300.0
    task_timeout_sec: float = 3600.0
    task_keep_minutes: int = 30
    max_result_chars: int = 8000

    # Security and resource limits.
    allowed_video_dirs: tuple[str, ...] = ()
    max_download_mb: float = 500.0
    max_local_mb: float = 1024.0
    request_timeout_sec: float = 30.0
    download_timeout_sec: float = 300.0
    max_redirects: int = 3
    allow_private_hosts: bool = False
    fake_ip_compat: bool = True
    fake_ip_cidrs: tuple[str, ...] = DEFAULT_FAKE_IP_CIDRS
    fake_ip_doh_urls: tuple[str, ...] = DEFAULT_FAKE_IP_DOH_URLS

    # Vision protocol and Gemini native limits.
    vision_protocol: str = "auto"
    vision_gemini_max_mb: float = 100.0

    # Automatic video cache and follow-up video sessions.
    video_cache_scope: str = "mentioned"
    video_cache_max_file_mb: float = 20.0
    video_cache_max_total_mb: float = 2048.0
    video_cache_ttl_hours: float = 24.0
    video_session_ttl_hours: float = 24.0
    video_session_max_count: int = 20

    @property
    def vision_configured(self) -> bool:
        protocol = effective_protocol(
            self.vision_protocol, self.vision_base_url, self.vision_model
        )
        if protocol == "gemini_native":
            return bool(self.vision_model)
        return bool(self.vision_base_url and self.vision_model)

    @property
    def max_download_bytes(self) -> int:
        return int(self.max_download_mb * 1024 * 1024)

    @property
    def max_local_bytes(self) -> int:
        return int(self.max_local_mb * 1024 * 1024)


def load_settings(cfg: Any) -> Settings:
    """把分组的 KiraAI 配置整理成带默认值和范围保护的 Settings。"""
    if not isinstance(cfg, dict):
        try:
            cfg = dict(cfg or {})
        except (TypeError, ValueError):
            cfg = {}
    vision = _section(cfg, "section_vision")
    media = _section(cfg, "section_media")
    tasks = _section(cfg, "section_tasks")
    security = _section(cfg, "section_security")
    parser = _section(cfg, "section_parser")
    search = _section(cfg, "section_search")
    cache = _section(cfg, "section_cache")
    platform_settings, platform_settings_error = build_parser_platform_settings(cfg)

    return Settings(
        vision_base_url=_text(vision.get("base_url")),
        vision_api_key=_text(vision.get("api_key")),
        vision_model=_text(vision.get("model")),
        vision_max_tokens=_clamped_int(vision.get("max_tokens"), 2048, 128, 32768),
        vision_timeout_sec=_clamped_float(vision.get("timeout_sec"), 1800.0, 10, 1800),
        vision_verify_ssl=_bool(vision.get("verify_ssl"), True),
        parser_platform_settings=platform_settings,
        parser_platform_settings_error=platform_settings_error,
        parser_proxy=_text(parser.get("proxy")),
        parser_max_duration_sec=_clamped_float(
            parser.get("max_duration_sec"), 2700.0, 10, 7200
        ),
        parser_max_comments=_clamped_int(parser.get("max_comments"), 5, 0, 10),
        parser_fetch_comment_replies=_bool(
            parser.get("fetch_comment_replies"), False
        ),
        parser_search_count=_clamped_int(parser.get("search_count"), 18, 1, 20),
        parser_dedupe_window_sec=_clamped_int(
            parser.get("dedupe_window_sec"), 300, 0, 600
        ),
        parser_qq_video_send_timeout_sec=_clamped_int(
            parser.get("qq_video_send_timeout_sec"), 180, 10, 600
        ),
        parser_ttl_hours=_clamped_int(parser.get("ttl_hours"), 72, 0, 8760),
        parser_ytdlp_fallback=_bool(parser.get("ytdlp_fallback"), False),
        search_result_limit=_clamped_int(search.get("result_limit"), 9, 1, 18),
        search_budget_sec=_clamped_float(search.get("budget_sec"), 45.0, 5, 50),
        max_size_mb=_clamped_float(media.get("max_size_mb"), 13.0, 0.5, 512.0),
        compress_max_mb=_clamped_float(media.get("compress_max_mb"), 8.0, 0.2, 512.0),
        oversize_action=_choice(media.get("oversize_action"), "compress", _OVERSIZE_ACTIONS),
        max_duration_sec=_clamped_float(media.get("max_duration_sec"), 2700.0, 1, 2700),
        audio_max_duration_sec=_clamped_float(
            media.get("audio_max_duration_sec"), 2700.0, 1, 30240
        ),
        compress_crf=_clamped_int(media.get("compress_crf"), 30, 0, 51),
        compress_preset=_choice(media.get("compress_preset"), "veryfast", _COMPRESS_PRESETS),
        compress_timeout_sec=_clamped_float(media.get("compress_timeout_sec"), 600.0, 5, 600),
        ffmpeg_path=_text(media.get("ffmpeg_path")),
        cache_max_mb=_clamped_float(media.get("cache_max_mb"), 512.0, 0, 10240),
        send_preview_frame=_bool(media.get("send_preview_frame"), True),
        preview_max_width=_clamped_int(media.get("preview_max_width"), 960, 160, 1920),
        max_parallel_global=_clamped_int(tasks.get("max_parallel_global"), 2, 1, 8),
        max_parallel_per_session=_clamped_int(tasks.get("max_parallel_per_session"), 1, 1, 4),
        queue_timeout_sec=_clamped_float(tasks.get("queue_timeout_sec"), 300.0, 5, 3600),
        task_timeout_sec=_clamped_float(tasks.get("task_timeout_sec"), 3600.0, 30, 3600),
        task_keep_minutes=_clamped_int(tasks.get("task_keep_minutes"), 30, 1, 1440),
        max_result_chars=_clamped_int(tasks.get("max_result_chars"), 8000, 500, 30000),
        allowed_video_dirs=_directory_list(security.get("allowed_video_dirs")),
        max_download_mb=_clamped_float(security.get("max_download_mb"), 500.0, 1, 1024),
        max_local_mb=_clamped_float(security.get("max_local_mb"), 1024.0, 1, 10240),
        request_timeout_sec=_clamped_float(security.get("request_timeout_sec"), 30.0, 3, 300),
        download_timeout_sec=_clamped_float(security.get("download_timeout_sec"), 300.0, 10, 3600),
        max_redirects=_clamped_int(security.get("max_redirects"), 3, 0, 10),
        allow_private_hosts=_bool(security.get("allow_private_hosts"), False),
        fake_ip_compat=_bool(security.get("fake_ip_compat"), True),
        fake_ip_cidrs=_text_list(security.get("fake_ip_cidrs"), DEFAULT_FAKE_IP_CIDRS),
        fake_ip_doh_urls=_text_list(
            security.get("fake_ip_doh_urls"), DEFAULT_FAKE_IP_DOH_URLS
        ),
        vision_protocol=_choice(vision.get("protocol"), "auto", _VISION_PROTOCOLS),
        vision_gemini_max_mb=_clamped_float(
            vision.get("gemini_max_mb"), 100.0, 1, 1024
        ),
        video_cache_scope=_choice(cache.get("scope"), "mentioned", _CACHE_SCOPES),
        video_cache_max_file_mb=_clamped_float(
            cache.get("max_file_mb"), 20.0, 1, 1024
        ),
        video_cache_max_total_mb=_clamped_float(
            cache.get("max_total_mb"), 2048.0, 0, 20480
        ),
        video_cache_ttl_hours=_clamped_float(
            cache.get("ttl_hours"), 24.0, 0.1, 720
        ),
        video_session_ttl_hours=_clamped_float(
            cache.get("session_ttl_hours"), 24.0, 1, 48
        ),
        video_session_max_count=_clamped_int(
            cache.get("session_max_count"), 20, 1, 1000
        ),
    )
