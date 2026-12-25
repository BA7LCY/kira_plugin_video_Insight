"""Manifest, schema, settings and documentation consistency tests."""

from __future__ import annotations

import json
from pathlib import Path

from video_insight_plugin.core.parser_form import (
    ADVANCED_SECTION_ORDER,
    COOKIE_FIELD_NAMES,
    COOKIE_SECTION_KEY,
    PLATFORM_FIELD_SPECS,
    default_platform_settings,
    platform_section_key,
)
from video_insight_plugin.core.settings import Settings, load_settings

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

FIELD_ATTRS = {
    ("section_vision", "base_url"): "vision_base_url",
    ("section_vision", "api_key"): "vision_api_key",
    ("section_vision", "model"): "vision_model",
    ("section_vision", "protocol"): "vision_protocol",
    ("section_vision", "gemini_max_mb"): "vision_gemini_max_mb",
    ("section_vision", "max_tokens"): "vision_max_tokens",
    ("section_vision", "timeout_sec"): "vision_timeout_sec",
    ("section_vision", "verify_ssl"): "vision_verify_ssl",
    ("section_parser", "proxy"): "parser_proxy",
    ("section_parser", "max_duration_sec"): "parser_max_duration_sec",
    ("section_parser", "max_comments"): "parser_max_comments",
    ("section_parser", "fetch_comment_replies"): "parser_fetch_comment_replies",
    ("section_parser", "search_count"): "parser_search_count",
    ("section_parser", "qq_video_send_timeout_sec"): "parser_qq_video_send_timeout_sec",
    ("section_parser", "ttl_hours"): "parser_ttl_hours",
    ("section_parser", "ytdlp_fallback"): "parser_ytdlp_fallback",
    ("section_parser", "dedupe_window_sec"): "parser_dedupe_window_sec",
    ("section_search", "result_limit"): "search_result_limit",
    ("section_search", "budget_sec"): "search_budget_sec",
    ("section_media", "max_size_mb"): "max_size_mb",
    ("section_media", "compress_max_mb"): "compress_max_mb",
    ("section_media", "oversize_action"): "oversize_action",
    ("section_media", "max_duration_sec"): "max_duration_sec",
    ("section_media", "audio_max_duration_sec"): "audio_max_duration_sec",
    ("section_media", "compress_crf"): "compress_crf",
    ("section_media", "compress_preset"): "compress_preset",
    ("section_media", "compress_timeout_sec"): "compress_timeout_sec",
    ("section_media", "ffmpeg_path"): "ffmpeg_path",
    ("section_media", "cache_max_mb"): "cache_max_mb",
    ("section_media", "send_preview_frame"): "send_preview_frame",
    ("section_media", "preview_max_width"): "preview_max_width",
    ("section_tasks", "max_parallel_global"): "max_parallel_global",
    ("section_tasks", "max_parallel_per_session"): "max_parallel_per_session",
    ("section_tasks", "queue_timeout_sec"): "queue_timeout_sec",
    ("section_tasks", "task_timeout_sec"): "task_timeout_sec",
    ("section_tasks", "task_keep_minutes"): "task_keep_minutes",
    ("section_tasks", "max_result_chars"): "max_result_chars",
    ("section_cache", "scope"): "video_cache_scope",
    ("section_cache", "max_file_mb"): "video_cache_max_file_mb",
    ("section_cache", "max_total_mb"): "video_cache_max_total_mb",
    ("section_cache", "ttl_hours"): "video_cache_ttl_hours",
    ("section_cache", "session_ttl_hours"): "video_session_ttl_hours",
    ("section_cache", "session_max_count"): "video_session_max_count",
    ("section_security", "allowed_video_dirs"): "allowed_video_dirs",
    ("section_security", "max_download_mb"): "max_download_mb",
    ("section_security", "max_local_mb"): "max_local_mb",
    ("section_security", "request_timeout_sec"): "request_timeout_sec",
    ("section_security", "download_timeout_sec"): "download_timeout_sec",
    ("section_security", "max_redirects"): "max_redirects",
    ("section_security", "allow_private_hosts"): "allow_private_hosts",
    ("section_security", "fake_ip_compat"): "fake_ip_compat",
    ("section_security", "fake_ip_cidrs"): "fake_ip_cidrs",
    ("section_security", "fake_ip_doh_urls"): "fake_ip_doh_urls",
}

EXPECTED_SECTIONS = (
    {
        "section_vision",
        "section_parser",
        "section_search",
        "section_media",
        "section_tasks",
        "section_cache",
        "section_security",
    }
    | {COOKIE_SECTION_KEY}
    | {platform_section_key(code) for code in ADVANCED_SECTION_ORDER}
)

FORM_FIELD_PAIRS = (
    {("section_parser", "disabled_platforms"), ("section_parser", "no_proxy_platforms")}
    | {(COOKIE_SECTION_KEY, code) for code in COOKIE_FIELD_NAMES}
    | {
        (platform_section_key(code), spec.key)
        for code, specs in PLATFORM_FIELD_SPECS.items()
        for spec in specs
    }
)


def _load_json(name: str) -> dict:
    return json.loads((PLUGIN_ROOT / name).read_text(encoding="utf-8"))


def test_manifest_declares_expected_plugin_identity():
    manifest = _load_json("manifest.json")
    assert manifest["plugin_id"] == "video-insight"
    assert manifest["display_name"] == "视界解读"
    assert manifest["version"] == "1.2.0"
    assert (
        manifest["repo"]
        == "https://github.com/BA7LCY/kira_plugin_video_Insight"
    )
    assert manifest["core_version"] == ">=3.5.0"
    assert {"视频理解", "视频解析", "B站", "音频理解"}.issubset(
        set(manifest["tags"])
    )
    assert "音频" in manifest["description"]
    assert manifest["locales"]["zh"]["display_name"] == "视界解读"
    assert manifest["locales"]["en"]["display_name"] == "Video Insight"
    assert "audio" in manifest["locales"]["en"]["description"].lower()
    for locale in ("zh", "en"):
        assert manifest["locales"][locale]["description"]


def test_manifest_icon_is_a_relative_square_png():
    manifest = _load_json("manifest.json")
    icon_value = manifest["icon"]
    assert icon_value == "icon.png"
    icon = PLUGIN_ROOT / icon_value
    assert icon.is_file()
    assert icon.resolve().is_relative_to(PLUGIN_ROOT.resolve())
    assert icon.suffix.lower() == ".png"
    from PIL import Image

    with Image.open(icon) as image:
        assert image.format == "PNG"
        assert image.width == image.height > 0


def test_v22_duration_timeout_and_download_defaults_match_schema():
    schema = _load_json("schema.json")
    vision = schema["section_vision"]["fields"]
    media = schema["section_media"]["fields"]
    parser = schema["section_parser"]["fields"]
    tasks = schema["section_tasks"]["fields"]
    security = schema["section_security"]["fields"]
    assert vision["timeout_sec"]["default"] == 1800
    assert parser["max_duration_sec"]["default"] == 2700
    assert media["max_duration_sec"]["default"] == 2700
    assert media["max_duration_sec"]["maximum"] == 2700
    assert media["audio_max_duration_sec"]["default"] == 2700
    assert media["audio_max_duration_sec"]["minimum"] == 1
    assert media["audio_max_duration_sec"]["maximum"] == 30240
    assert media["compress_timeout_sec"]["default"] == 600
    assert tasks["task_timeout_sec"]["default"] == 3600
    assert security["max_download_mb"]["default"] == 500

    defaults = Settings()
    assert defaults.vision_timeout_sec == 1800.0
    assert defaults.parser_max_duration_sec == 2700.0
    assert defaults.max_duration_sec == 2700.0
    assert defaults.audio_max_duration_sec == 2700.0
    assert defaults.compress_timeout_sec == 600.0
    assert defaults.task_timeout_sec == 3600.0
    assert defaults.max_download_mb == 500.0

    explicit = load_settings(
        {"section_media": {"max_duration_sec": 60, "audio_max_duration_sec": 30}}
    )
    assert explicit.max_duration_sec == 60.0
    assert explicit.audio_max_duration_sec == 30.0
    clamped = load_settings(
        {
            "section_media": {
                "max_duration_sec": 99999,
                "audio_max_duration_sec": 999999,
            }
        }
    )
    assert clamped.max_duration_sec == 2700.0
    assert clamped.audio_max_duration_sec == 30240.0


def test_schema_has_all_sections_fields_and_hints():
    schema = _load_json("schema.json")
    assert set(schema) == EXPECTED_SECTIONS
    allowed_field_types = {
        "string",
        "sensitive",
        "integer",
        "float",
        "switch",
        "list",
        "multi_select",
    }
    actual_pairs = set()
    for section_name, section in schema.items():
        assert section["type"] == "section"
        assert section["name"]
        fields = section["fields"]
        assert isinstance(fields, dict) and fields
        for field_name, spec in fields.items():
            assert spec["type"] in allowed_field_types, (section_name, field_name)
            assert spec["name"], (section_name, field_name)
            assert spec["hint"], (section_name, field_name)
            assert "default" in spec, (section_name, field_name)
            actual_pairs.add((section_name, field_name))
    assert actual_pairs == set(FIELD_ATTRS) | FORM_FIELD_PAIRS
    assert len(schema) == 15
    for section_name, section in schema.items():
        for field_name, spec in section["fields"].items():
            if spec["type"] == "multi_select":
                options = spec["options"]
                assert isinstance(options, list) and options, (section_name, field_name)
                assert len(options) == len(set(options)), (section_name, field_name)
                assert all(isinstance(option, str) and option for option in options)
                assert isinstance(spec["default"], list), (section_name, field_name)
                assert set(spec["default"]) <= set(options), (section_name, field_name)
            if "options" in spec and spec["type"] == "string":
                assert spec["default"] in spec["options"], (section_name, field_name)

    media_fields = schema["section_media"]["fields"]
    assert media_fields["oversize_action"]["options"] == ["compress", "truncate", "reject"]
    assert media_fields["compress_preset"]["options"] == [
        "ultrafast",
        "superfast",
        "veryfast",
        "faster",
        "fast",
        "medium",
    ]
    for field_name in ("oversize_action", "compress_preset"):
        assert media_fields[field_name]["default"] in media_fields[field_name]["options"]


def test_schema_defaults_match_settings_defaults():
    schema = _load_json("schema.json")
    cfg: dict = {}
    expected: dict = {}
    for section_name, section in schema.items():
        cfg[section_name] = {}
        for field_name, spec in section["fields"].items():
            cfg[section_name][field_name] = spec["default"]
            key = (section_name, field_name)
            if key in FIELD_ATTRS:
                expected[FIELD_ATTRS[key]] = spec["default"]

    settings = load_settings(cfg)
    assert settings == Settings()
    assert settings == load_settings({})
    assert settings.parser_platform_settings == default_platform_settings()
    assert settings.parser_platform_settings_error == ""
    for attr, default in expected.items():
        actual = getattr(settings, attr)
        if isinstance(default, list):
            default = tuple(default)
        assert actual == default, attr


def test_settings_clamp_bad_values_and_normalize_directories(tmp_path):
    quoted = '"' + str(tmp_path) + '"'
    cfg = {
        "section_vision": {"max_tokens": 999999, "timeout_sec": 1},
        "section_media": {
            "max_size_mb": 999,
            "compress_max_mb": 999,
            "oversize_action": "unknown",
            "compress_preset": "nope",
        },
        "section_tasks": {"max_parallel_global": 0},
        "section_security": {
            "allowed_video_dirs": [
                str(tmp_path),
                "relative/dir",
                quoted,
                str(tmp_path / "other"),
                "",
            ],
            "allow_private_hosts": "yes",
        },
    }
    settings = load_settings(cfg)
    assert settings.vision_max_tokens == 32768
    assert settings.vision_timeout_sec == 10.0
    assert settings.max_size_mb == 512.0
    assert settings.compress_max_mb == 512.0
    assert settings.oversize_action == "compress"
    assert settings.compress_preset == "veryfast"
    assert settings.max_parallel_global == 1
    assert settings.allowed_video_dirs == (str(tmp_path), str(tmp_path / "other"))
    assert settings.allow_private_hosts is True


def test_fake_ip_settings_defaults_and_list_parsing():
    schema = _load_json("schema.json")
    security_schema = schema["section_security"]["fields"]
    assert security_schema["fake_ip_compat"]["type"] == "switch"
    assert security_schema["fake_ip_compat"]["default"] is True
    assert security_schema["fake_ip_cidrs"]["type"] == "list"
    assert security_schema["fake_ip_cidrs"]["default"] == ["198.18.0.0/15"]
    assert security_schema["fake_ip_doh_urls"]["type"] == "list"
    assert security_schema["fake_ip_doh_urls"]["default"] == [
        "https://dns.alidns.com/resolve",
        "https://doh.pub/dns-query",
    ]
    assert "198.18.0.0/15" in security_schema["fake_ip_cidrs"]["hint"]
    assert "https" in security_schema["fake_ip_doh_urls"]["hint"]

    defaults = Settings()
    assert defaults.fake_ip_compat is True
    assert defaults.fake_ip_cidrs == ("198.18.0.0/15",)
    assert defaults.fake_ip_doh_urls == (
        "https://dns.alidns.com/resolve",
        "https://doh.pub/dns-query",
    )
    empty = load_settings({"section_security": {}})
    assert empty.fake_ip_compat is True
    assert empty.fake_ip_cidrs == defaults.fake_ip_cidrs
    assert empty.fake_ip_doh_urls == defaults.fake_ip_doh_urls

    for raw, expected in ((False, False), ("false", False), ("no", False), (0, False), (True, True), ("yes", True), (1, True), ("unknown", True), (None, True)):
        loaded = load_settings({"section_security": {"fake_ip_compat": raw}})
        assert loaded.fake_ip_compat is expected, raw

    custom = load_settings(
        {
            "section_security": {
                "fake_ip_compat": "off",
                "fake_ip_cidrs": [" 198.18.0.0/15 ", "fc00::/18", "198.18.0.0/15", ""],
                "fake_ip_doh_urls": "https://one.example/dns\n\n https://two.example/q \nhttps://one.example/dns",
            }
        }
    )
    assert custom.fake_ip_compat is False
    assert custom.fake_ip_cidrs == ("198.18.0.0/15", "fc00::/18")
    assert custom.fake_ip_doh_urls == (
        "https://one.example/dns",
        "https://two.example/q",
    )

    tuple_loaded = load_settings(
        {
            "section_security": {
                "fake_ip_cidrs": ("fc00::/18", "fc00::/18", 123, None),
                "fake_ip_doh_urls": ("https://doh.example/query", ""),
            }
        }
    )
    assert tuple_loaded.fake_ip_cidrs == ("fc00::/18",)
    assert tuple_loaded.fake_ip_doh_urls == ("https://doh.example/query",)

    explicit_none = load_settings(
        {
            "section_security": {
                "fake_ip_cidrs": None,
                "fake_ip_doh_urls": None,
            }
        }
    )
    assert explicit_none.fake_ip_cidrs == defaults.fake_ip_cidrs
    assert explicit_none.fake_ip_doh_urls == defaults.fake_ip_doh_urls

    for key in ("fake_ip_cidrs", "fake_ip_doh_urls"):
        for raw in ([], 123, {"x": 1}, True):
            loaded = load_settings({"section_security": {key: raw}})
            assert getattr(loaded, key) == (), (key, raw)


def test_media_size_limits_accept_512_without_changing_defaults():
    schema = _load_json("schema.json")
    media = schema["section_media"]["fields"]
    vision = schema["section_vision"]["fields"]
    assert media["max_size_mb"]["default"] == 13
    assert media["max_size_mb"]["minimum"] == 0.5
    assert media["max_size_mb"]["maximum"] == 512
    assert media["compress_max_mb"]["default"] == 8
    assert media["compress_max_mb"]["minimum"] == 0.2
    assert media["compress_max_mb"]["maximum"] == 512
    assert vision["gemini_max_mb"]["default"] == 100
    assert vision["gemini_max_mb"]["minimum"] == 1
    assert vision["gemini_max_mb"]["maximum"] == 1024
    security = schema["section_security"]["fields"]
    cache = schema["section_cache"]["fields"]
    assert security["max_download_mb"]["maximum"] == 1024
    assert cache["max_file_mb"]["maximum"] == 1024

    defaults = Settings()
    assert defaults.max_size_mb == 13.0
    assert defaults.compress_max_mb == 8.0
    assert defaults.vision_gemini_max_mb == 100.0
    loaded = load_settings(
        {
            "section_media": {"max_size_mb": 512, "compress_max_mb": 512},
            "section_security": {"max_download_mb": 512},
            "section_cache": {"max_file_mb": 512},
        }
    )
    assert loaded.max_size_mb == 512.0
    assert loaded.compress_max_mb == 512.0
    assert loaded.max_download_bytes == 512 * 1024 * 1024
    assert loaded.video_cache_max_file_mb == 512.0
    low = load_settings(
        {"section_media": {"max_size_mb": 0.1, "compress_max_mb": 0.01}}
    )
    assert low.max_size_mb == 0.5
    assert low.compress_max_mb == 0.2


def test_parser_max_comments_defaults_to_five_and_clamps():
    schema = _load_json("schema.json")
    field = schema["section_parser"]["fields"]["max_comments"]
    assert field["default"] == 5
    assert field["minimum"] == 0
    assert field["maximum"] == 10
    assert "parse_link" in field["hint"]

    assert Settings().parser_max_comments == 5
    assert load_settings({}).parser_max_comments == 5
    assert load_settings({"section_parser": {"max_comments": "5"}}).parser_max_comments == 5
    assert load_settings({"section_parser": {"max_comments": 0}}).parser_max_comments == 0
    assert load_settings({"section_parser": {"max_comments": 99}}).parser_max_comments == 10
    assert load_settings({"section_parser": {"max_comments": -3}}).parser_max_comments == 0

    from video_insight_plugin.core.parser_engine.config import CollectionConfig

    assert CollectionConfig().max_comments == 5


def test_settings_ttl_hours_defaults_and_clamps():
    assert Settings().parser_ttl_hours == 72
    assert load_settings({}).parser_ttl_hours == 72
    assert load_settings({"section_parser": {"ttl_hours": 0}}).parser_ttl_hours == 0
    assert load_settings({"section_parser": {"ttl_hours": "24"}}).parser_ttl_hours == 24
    assert load_settings({"section_parser": {"ttl_hours": -5}}).parser_ttl_hours == 0
    assert (
        load_settings({"section_parser": {"ttl_hours": 99999}}).parser_ttl_hours
        == 8760
    )
    assert (
        load_settings({"section_parser": {"ttl_hours": "not-a-number"}})
        .parser_ttl_hours
        == 72
    )


def test_settings_ytdlp_fallback_defaults_and_parses_switch():
    assert Settings().parser_ytdlp_fallback is False
    assert load_settings({}).parser_ytdlp_fallback is False
    assert (
        load_settings({"section_parser": {"ytdlp_fallback": True}})
        .parser_ytdlp_fallback
        is True
    )
    assert (
        load_settings({"section_parser": {"ytdlp_fallback": "on"}})
        .parser_ytdlp_fallback
        is True
    )
    assert (
        load_settings({"section_parser": {"ytdlp_fallback": "off"}})
        .parser_ytdlp_fallback
        is False
    )
    assert (
        load_settings({"section_parser": {"ytdlp_fallback": "maybe"}})
        .parser_ytdlp_fallback
        is False
    )


def test_settings_dedupe_window_defaults_and_clamps():
    assert Settings().parser_dedupe_window_sec == 300
    assert load_settings({}).parser_dedupe_window_sec == 300
    assert (
        load_settings({"section_parser": {"dedupe_window_sec": 0}})
        .parser_dedupe_window_sec
        == 0
    )
    assert (
        load_settings({"section_parser": {"dedupe_window_sec": "24"}})
        .parser_dedupe_window_sec
        == 24
    )
    assert (
        load_settings({"section_parser": {"dedupe_window_sec": -5}})
        .parser_dedupe_window_sec
        == 0
    )
    assert (
        load_settings({"section_parser": {"dedupe_window_sec": 99999}})
        .parser_dedupe_window_sec
        == 600
    )
    assert (
        load_settings({"section_parser": {"dedupe_window_sec": "not-a-number"}})
        .parser_dedupe_window_sec
        == 300
    )


def test_settings_qq_video_send_timeout_defaults_and_clamps():
    assert Settings().parser_qq_video_send_timeout_sec == 180
    assert load_settings({}).parser_qq_video_send_timeout_sec == 180
    assert (
        load_settings(
            {"section_parser": {"qq_video_send_timeout_sec": 10}}
        ).parser_qq_video_send_timeout_sec
        == 10
    )
    assert (
        load_settings(
            {"section_parser": {"qq_video_send_timeout_sec": 600}}
        ).parser_qq_video_send_timeout_sec
        == 600
    )
    assert (
        load_settings(
            {"section_parser": {"qq_video_send_timeout_sec": "240"}}
        ).parser_qq_video_send_timeout_sec
        == 240
    )
    assert (
        load_settings(
            {"section_parser": {"qq_video_send_timeout_sec": 180.9}}
        ).parser_qq_video_send_timeout_sec
        == 180
    )
    assert (
        load_settings(
            {"section_parser": {"qq_video_send_timeout_sec": -5}}
        ).parser_qq_video_send_timeout_sec
        == 10
    )
    assert (
        load_settings(
            {"section_parser": {"qq_video_send_timeout_sec": 99999}}
        ).parser_qq_video_send_timeout_sec
        == 600
    )
    assert (
        load_settings(
            {"section_parser": {"qq_video_send_timeout_sec": "not-a-number"}}
        ).parser_qq_video_send_timeout_sec
        == 180
    )


def test_settings_vision_protocol_and_gemini_limit_defaults_and_clamps():
    assert Settings().vision_protocol == "auto"
    assert Settings().vision_gemini_max_mb == 100
    assert load_settings({}).vision_protocol == "auto"
    assert load_settings({}).vision_gemini_max_mb == 100
    assert (
        load_settings({"section_vision": {"protocol": "gemini_native"}}).vision_protocol
        == "gemini_native"
    )
    assert (
        load_settings({"section_vision": {"protocol": "openai_compat"}}).vision_protocol
        == "openai_compat"
    )
    assert (
        load_settings({"section_vision": {"protocol": "nope"}}).vision_protocol == "auto"
    )
    assert (
        load_settings({"section_vision": {"gemini_max_mb": "50"}}).vision_gemini_max_mb
        == 50
    )
    assert (
        load_settings({"section_vision": {"gemini_max_mb": 0.5}}).vision_gemini_max_mb
        == 1
    )
    assert (
        load_settings({"section_vision": {"gemini_max_mb": 4096}}).vision_gemini_max_mb
        == 1024
    )
    assert (
        load_settings({"section_vision": {"gemini_max_mb": "bad"}}).vision_gemini_max_mb
        == 100
    )

    assert Settings().video_cache_scope == "mentioned"
    assert _cache_settings_values(load_settings({})) == (
        "mentioned",
        20.0,
        2048.0,
        24.0,
        24.0,
        20,
    )
    assert _cache_settings_values(load_settings({"section_cache": {"scope": "off"}}))[
        0
    ] == "off"
    assert _cache_settings_values(load_settings({"section_cache": {"scope": "batch"}}))[
        0
    ] == "batch"
    assert _cache_settings_values(load_settings({"section_cache": {"scope": "all"}}))[
        0
    ] == "all"
    assert _cache_settings_values(
        load_settings({"section_cache": {"scope": "unknown"}})
    )[0] == "mentioned"

    clamped = _cache_settings_values(
        load_settings(
            {
                "section_cache": {
                    "scope": "all",
                    "max_file_mb": 0.5,
                    "max_total_mb": -5,
                    "ttl_hours": 0,
                    "session_ttl_hours": 0,
                    "session_max_count": 0,
                }
            }
        )
    )
    assert clamped == ("all", 1.0, 0.0, 0.1, 1.0, 1)
    raised = _cache_settings_values(
        load_settings(
            {
                "section_cache": {
                    "scope": "all",
                    "max_file_mb": 4096,
                    "max_total_mb": 99999,
                    "ttl_hours": 9999,
                    "session_ttl_hours": 100,
                    "session_max_count": 5000,
                }
            }
        )
    )
    assert raised == ("all", 1024.0, 20480.0, 720.0, 48.0, 1000)
    bad = _cache_settings_values(
        load_settings(
            {
                "section_cache": {
                    "scope": "all",
                    "max_file_mb": "bad",
                    "max_total_mb": "bad",
                    "ttl_hours": "bad",
                    "session_ttl_hours": "bad",
                    "session_max_count": "bad",
                }
            }
        )
    )
    assert bad == ("all", 20.0, 2048.0, 24.0, 24.0, 20)
    numeric = _cache_settings_values(
        load_settings(
            {
                "section_cache": {
                    "scope": "all",
                    "max_file_mb": "30",
                    "max_total_mb": "0",
                    "ttl_hours": "0.5",
                    "session_ttl_hours": "2",
                    "session_max_count": "12",
                }
            }
        )
    )
    assert numeric == ("all", 30.0, 0.0, 0.5, 2.0, 12)


def _cache_settings_values(settings):
    return (
        settings.video_cache_scope,
        settings.video_cache_max_file_mb,
        settings.video_cache_max_total_mb,
        settings.video_cache_ttl_hours,
        settings.video_session_ttl_hours,
        settings.video_session_max_count,
    )


def test_readme_documents_proxy_and_large_upload_guidance():
    readme = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")
    for needle in (
        "client_max_body_size 700m;",
        "proxy_request_buffering off;",
        "proxy_read_timeout 1800s;",
        "proxy_send_timeout 1800s;",
        "Cloudflare",
        "DNS-only",
        "413",
        "524",
    ):
        assert needle in readme, needle


def test_public_files_do_not_name_private_proxy_project():
    for name in (
        "README.md",
        "schema.json",
        "manifest.json",
        "THIRD_PARTY_NOTICES.md",
    ):
        text = (PLUGIN_ROOT / name).read_text(encoding="utf-8")
        # 用拼接保持检查，避免公开测试源码里出现完整名称。
        private_name = "MYGO".join(("PG-", ""))
        assert private_name not in text, name


def test_readme_license_and_notices_are_present():
    readme = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")
    for needle in (
        "video-insight",
        "video_understand",
        "parse_link",
        "search_media",
        "ffmpeg",
        "OpenAI",
        "AGPL-3.0",
        "section_vision",
        "section_parser",
        "section_media",
        "section_tasks",
        "section_cache",
        "section_security",
    ):
        assert needle in readme, needle

    license_text = (PLUGIN_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in license_text
    assert "Version 3" in license_text

    notices = (PLUGIN_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    for needle in (
        "astrbot_plugin_video_vision",
        "KiraAI_video_comprehension_plugin",
        "astrbot_plugin_parser",
        "kira_plugin_aiimg",
        "MIT",
        "AGPL-3.0",
        "GPL-3.0",
    ):
        assert needle in notices, needle

    requirements = (PLUGIN_ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "httpx" in requirements


def test_readme_is_compact_and_covers_main_sections():
    schema = _load_json("schema.json")
    readme = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")

    assert (
        "![version](https://img.shields.io/badge/version-1.2.0-4e9a06)"
        in readme
    )

    warning_blocks = (
        "> [!WARNING]\n> 本插件所有文件内容由 AI 编写，作者主要负责架构设计和上游插件聚合。",
        "> [!WARNING]\n> 本插件和文档由 AI 生成，内容仅供参考，请仔细甄别。",
    )
    for warning in warning_blocks:
        assert warning in readme, warning
    assert readme.count("> [!WARNING]") == 2
    warning_positions = [readme.index(warning) for warning in warning_blocks]
    assert warning_positions == sorted(warning_positions)
    # GitHub only renders alert blocks outside raw HTML; the centered header must close first.
    first_warning = warning_positions[0]
    assert readme.index("</div>") < first_warning
    header = readme[:first_warning]
    assert header.count("<div") == header.count("</div>") == 1
    assert "\n\n> [!WARNING]" in readme

    main_sections = (
        "section_vision",
        "section_parser",
        "section_media",
        "section_tasks",
        "section_cache",
        "section_security",
        "section_search",
    )
    assert set(main_sections) <= set(schema)
    for section_name in main_sections:
        assert f"`{section_name}`" in readme, section_name

    for heading in (
        "## 30 秒上手",
        "## 怎么用",
        "## 配置速查",
        "## 注意事项",
        "## 常见问题",
        "## 开发与测试",
        "## 来源与许可",
    ):
        assert heading in readme, heading

    for token in (
        "`protocol=auto`",
        "`gemini_max_mb=100`",
        "`max_size_mb=13`",
        "`compress_max_mb=8`",
        "`scope=mentioned`",
        "`ttl_hours=24`",
        "`ttl_hours=72`",
        "`dedupe_window_sec=300`",
        "`qq_video_send_timeout_sec=180`",
        "`allow_private_hosts=false`",
        "`section_parser.ttl_hours`",
        "`section_search`",
        "`bot_config.agent.tool_call_timeout`",
    ):
        assert token in readme, token

    for token in (
        "candidate_index",
        "already_sent",
        "30 分钟",
        "64 个聊天",
        "不注入模型上下文",
        "不另设等待时间",
        "后台发送与理解任务不受此限制",
        "parse_link(candidate_index=编号)",
        "Ghost-Downloader-3",
    ):
        assert token in readme, token

    lines = readme.splitlines()
    assert 180 <= len(lines) <= 230, len(lines)
    assert 6000 <= len(readme) <= 8500, len(readme)

    assert "platform_settings" not in readme
    assert "旧版的“平台覆盖设置”已经移除" in readme
    assert "手写 JSON" not in readme
    assert "JSON 编辑器" not in readme
    for label in ("关闭的平台", "不走代理的平台", "平台 Cookie（可选）"):
        assert label in readme, label
