"""配置页面的平台表单到解析引擎平台设置的转换测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from _support import (
    FakePluginContext,
    make_base_config,
    merge_config,
    start_plugin,
)
from video_insight_plugin.core.parser_engine.config import build_platform_nodes
from video_insight_plugin.core.parser_engine.platform_defaults import (
    COOKIE_PLATFORMS,
    PLATFORM_DEFAULTS,
)
from video_insight_plugin.core.parser_form import (
    ADVANCED_SECTION_ORDER,
    COOKIE_FIELD_NAMES,
    COOKIE_SECTION_KEY,
    DEFAULT_DISABLED_LABELS,
    DISABLED_LABEL_OPTIONS,
    PARSER_SECTION_KEY,
    PLATFORM_FIELD_SPECS,
    PLATFORM_LABEL_OPTIONS,
    build_parser_platform_settings,
    platform_section_key,
    platform_section_title,
)
from video_insight_plugin.core.settings import Settings, load_settings

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _build(cfg: dict) -> tuple[dict, str]:
    return build_parser_platform_settings(cfg)


def test_default_and_empty_config_enable_10_platforms():
    for cfg in ({}, {PARSER_SECTION_KEY: {}}):
        settings = load_settings(cfg)
        assert settings.parser_platform_settings_error == ""
        platforms = settings.parser_platform_settings
        assert list(platforms) == list(PLATFORM_DEFAULTS)
        assert len(platforms) == 41
        disabled = {code for code, item in platforms.items() if not item["enable"]}
        assert disabled == set(PLATFORM_DEFAULTS) - {"bilibili", "douyin", "kuaishou", "xiaohongshu", "xiaoheihe", "weibo", "zhihu", "wechat_article", "hongguo", "github"}
        for item in platforms.values():
            assert "cookies" not in item
            assert "use_proxy" not in item
        assert settings == Settings()

    fresh = Settings().parser_platform_settings
    fresh["bilibili"]["video_codec_list"].append("BAD")
    assert Settings().parser_platform_settings["bilibili"]["video_codec_list"] == [
        "AVC",
        "AV1",
        "HEV",
    ]


def test_default_platform_values_come_from_engine_defaults():
    platforms, error = _build({})
    assert error == ""
    assert platforms["bilibili"]["video_quality"] == "_720P"
    assert platforms["bilibili"]["video_codec_list"] == ["AVC", "AV1", "HEV"]
    assert platforms["bilibili"]["block_pcdn"] is False
    assert platforms["douyin"]["video_quality"] == "auto"
    assert platforms["wechat_article"]["video_quality"] == "720"
    assert platforms["xiaoheihe"]["use_original_image"] is True
    assert platforms["hongguo"]["enable"] is True
    assert platforms["telegram"]["enable"] is False
    assert platforms["telegram"]["api_id"] == ""
    assert platforms["telegram"]["api_hash"] == ""
    assert platforms["telegram"]["allow_private"] is False
    assert platforms["wallpaper"]["enable"] is False
    assert platforms["wallpaper"]["steam_api_key"] == ""
    assert platforms["wallpaper"]["unpack_scene"] is True
    assert platforms["qzone"]["enable"] is False
    assert platforms["coolapk"]["enable"] is False
    assert platforms["lofter"]["enable"] is False
    assert platforms["youtube"]["enable"] is False


def test_form_selectors_use_display_names_and_accept_codes():
    platforms, error = _build(
        {
            PARSER_SECTION_KEY: {
                "disabled_platforms": ["B站", "小红书"],
                "no_proxy_platforms": ["油管", "抖音", "Telegram"],
            },
            COOKIE_SECTION_KEY: {
                "bilibili": " SESSDATA=abc ",
                "douyin": "   ",
            },
        }
    )
    assert error == ""
    assert platforms["bilibili"]["enable"] is False
    assert platforms["xiaohongshu"]["enable"] is False
    assert platforms["qzone"]["enable"] is True
    assert platforms["telegram"]["enable"] is True
    assert platforms["telegram"]["use_proxy"] is False
    assert platforms["youtube"]["use_proxy"] is False
    assert platforms["douyin"]["use_proxy"] is False
    assert "use_proxy" not in platforms["bilibili"]
    assert platforms["bilibili"]["cookies"] == "SESSDATA=abc"
    assert "cookies" not in platforms["douyin"]


def test_old_empty_disabled_list_preserves_existing_platforms_without_enabling_cnb():
    platforms, error = _build({PARSER_SECTION_KEY: {"disabled_platforms": []}})
    assert error == ""
    assert {key for key, item in platforms.items() if not item["enable"]} == {"cnb"}


def test_new_platform_options_are_explicit_and_validated():
    platforms, error = _build({
        "parser_platform_cnb": {"enable": True},
        "parser_platform_csdn": {"login_type": "app"},
        "parser_platform_cnblogs": {"user_agent": "Mozilla/5.0"},
        COOKIE_SECTION_KEY: {"cnblogs": "zzk-captcha=sample"},
    })
    assert not error
    assert platforms["cnb"]["enable"] is True
    assert platforms["csdn"]["login_type"] == "app"
    assert platforms["cnblogs"]["user_agent"] == "Mozilla/5.0"
    assert platforms["cnblogs"]["cookies"] == "zzk-captcha=sample"
    _, error = _build({"parser_platform_csdn": {"login_type": "unknown"}})
    assert "扫码登录方式" in error


def test_all_platform_advanced_fields_override_defaults():
    cfg = {
        "parser_platform_bilibili": {
            "video_quality": "_1080P_60",
            "video_codec_list": ["HEV", "AVC"],
            "block_pcdn": True,
        },
        "parser_platform_douyin": {"video_quality": "1080"},
        "parser_platform_xiaohongshu": {"video_codec_list": ["HEV"]},
        "parser_platform_xiaoheihe": {"use_original_image": False},
        "parser_platform_wechat_article": {"video_quality": "1080"},
        "parser_platform_telegram": {
            "allow_private": True,
            "respect_single_param": True,
            "api_id": "12345",
            "api_hash": "sample-hash",
        },
        "parser_platform_wallpaper": {
            "steam_api_key": "sample-key",
            "download_source": True,
            "unpack_scene": False,
        },
        "parser_platform_tiktok": {"video_codec_list": ["HEV"]},
    }
    platforms, error = _build(cfg)
    assert error == ""
    assert platforms["bilibili"]["video_quality"] == "_1080P_60"
    assert platforms["bilibili"]["video_codec_list"] == ["HEV", "AVC"]
    assert platforms["bilibili"]["block_pcdn"] is True
    assert platforms["douyin"]["video_quality"] == "1080"
    assert platforms["xiaohongshu"]["video_codec_list"] == ["HEV"]
    assert platforms["xiaoheihe"]["use_original_image"] is False
    assert platforms["wechat_article"]["video_quality"] == "1080"
    assert platforms["telegram"]["api_id"] == "12345"
    assert platforms["telegram"]["allow_private"] is True
    assert platforms["wallpaper"]["download_source"] is True
    assert platforms["wallpaper"]["unpack_scene"] is False
    assert platforms["tiktok"]["video_codec_list"] == ["HEV"]


def test_retired_metube_platform_names_are_ignored():
    cfg = {
        PARSER_SECTION_KEY: {
            "disabled_platforms": ["B站", "油管(Metube)"],
            "no_proxy_platforms": ["油管（Metube）", "metube"],
        }
    }
    settings, error = build_parser_platform_settings(cfg)
    assert error == ""
    assert settings["bilibili"]["enable"] is False
    assert settings["bilibili"].get("use_proxy") is None
    assert "metube" not in settings


@pytest.mark.parametrize(
    ("cfg", "fragment"),
    [
        ([], "插件配置的格式不对"),
        ({PARSER_SECTION_KEY: []}, "“链接解析”分组的格式不对"),
        (
            {PARSER_SECTION_KEY: {"disabled_platforms": "B站"}},
            "“关闭的平台”必须是多选列表",
        ),
        (
            {PARSER_SECTION_KEY: {"no_proxy_platforms": ["bilibili", 3]}},
            "“不走代理的平台”里有无法识别的平台：3",
        ),
        (
            {PARSER_SECTION_KEY: {"disabled_platforms": ["不存在的平台"]}},
            "“关闭的平台”里有无法识别的平台：不存在的平台",
        ),
        (
            {PARSER_SECTION_KEY: {"no_proxy_platforms": ["不存在的平台"]}},
            "无法识别的平台：不存在的平台",
        ),
        ({COOKIE_SECTION_KEY: []}, "“平台 Cookie”分组的格式不对"),
        ({COOKIE_SECTION_KEY: {"bilibili": 123}}, "“B站 Cookie”必须是文本"),
        (
            {"parser_platform_wechat_article": []},
            "“微信公众号高级选项”分组的格式不对",
        ),
        (
            {"parser_platform_wechat_article": {"video_quality": "4k"}},
            "“微信公众号高级选项”里的“清晰度上限”填了“4k”",
        ),
        (
            {"parser_platform_bilibili": {"video_quality": "_999P"}},
            "“B站高级选项”里的“视频画质”填了“_999P”",
        ),
        (
            {"parser_platform_bilibili": {"video_quality": 1080}},
            "“B站高级选项”里的“视频画质”必须是文本",
        ),
        (
            {"parser_platform_bilibili": {"video_codec_list": "AVC"}},
            "“优先视频编码”必须是多选列表",
        ),
        (
            {"parser_platform_bilibili": {"video_codec_list": []}},
            "“优先视频编码”至少要选择一项",
        ),
        (
            {"parser_platform_bilibili": {"video_codec_list": ["VP9"]}},
            "“优先视频编码”里有不支持的取值：VP9",
        ),
        (
            {"parser_platform_bilibili": {"block_pcdn": "maybe"}},
            "“避开 PCDN/MCDN 节点”只能是开启或关闭",
        ),
        (
            {"parser_platform_xiaoheihe": {"use_original_image": "maybe"}},
            "“取原图”只能是开启或关闭",
        ),
        (
            {"parser_platform_telegram": {"allow_private": "maybe"}},
            "“允许解析私密群组和频道”只能是开启或关闭",
        ),
        (
            {"parser_platform_wallpaper": {"steam_api_key": []}},
            "“Steam Web API Key”必须是文本",
        ),
    ],
)
def test_invalid_form_values_return_readable_errors(cfg, fragment):
    platforms, error = _build(cfg)
    assert platforms == {}
    assert error
    assert fragment in error


def test_multiple_form_errors_are_joined():
    platforms, error = _build(
        {
            PARSER_SECTION_KEY: {"disabled_platforms": "B站"},
            COOKIE_SECTION_KEY: {"bilibili": 123},
            "parser_platform_bilibili": {"video_quality": "_999P"},
        }
    )
    assert platforms == {}
    assert "；“" in error or "；" in error
    for fragment in ("必须是多选列表", "B站 Cookie", "视频画质"):
        assert fragment in error


def test_blank_advanced_field_uses_default_but_false_is_kept():
    platforms, error = _build(
        {
            "parser_platform_bilibili": {"video_quality": "  "},
            "parser_platform_xiaoheihe": {"use_original_image": False},
            "parser_platform_telegram": {"allow_private": False},
        }
    )
    assert error == ""
    assert platforms["bilibili"]["video_quality"] == "_720P"
    assert platforms["xiaoheihe"]["use_original_image"] is False
    assert platforms["telegram"]["allow_private"] is False


def test_old_platform_settings_field_is_ignored():
    platforms, error = _build(
        {
            PARSER_SECTION_KEY: {
                "platform_settings": {
                    "bilibili": {"cookies": "old-cookie"},
                    "nope": {},
                }
            }
        }
    )
    assert error == ""
    assert "cookies" not in platforms["bilibili"]
    assert platforms["qzone"]["enable"] is False
    assert platforms["telegram"]["enable"] is False


def test_form_proxy_rules_match_engine_proxy_defaults():
    platforms, error = _build(
        {
            PARSER_SECTION_KEY: {
                "no_proxy_platforms": ["GitHub", "Steam"],
            }
        }
    )
    assert error == ""
    nodes = build_platform_nodes(platforms, proxy="http://127.0.0.1:7890")
    by_code = {node["__template_key"]: node for node in nodes}
    assert by_code["github"]["use_proxy"] is False
    assert by_code["steam"]["use_proxy"] is False
    assert by_code["bilibili"]["use_proxy"] is True
    assert by_code["youtube"]["use_proxy"] is True
    assert by_code["telegram"]["use_proxy"] is True


def test_schema_metadata_matches_form_specs():
    schema = json.loads((PLUGIN_ROOT / "schema.json").read_text(encoding="utf-8"))
    assert list(schema) == [
        "section_vision",
        PARSER_SECTION_KEY,
        COOKIE_SECTION_KEY,
        *[platform_section_key(code) for code in ADVANCED_SECTION_ORDER],
        "section_search",
        "section_media",
        "section_tasks",
        "section_cache",
        "section_security",
    ]
    assert COOKIE_SECTION_KEY not in schema["section_parser"]["fields"]

    parser_fields = schema[PARSER_SECTION_KEY]["fields"]
    labels = list(PLATFORM_LABEL_OPTIONS)
    assert len(labels) == 41
    for key in ("disabled_platforms", "no_proxy_platforms"):
        spec = parser_fields[key]
        assert spec["type"] == "multi_select"
        assert spec["options"] == (list(DISABLED_LABEL_OPTIONS) if key == "disabled_platforms" else labels)
        assert isinstance(spec["default"], list)
    assert parser_fields["disabled_platforms"]["default"] == list(
        DEFAULT_DISABLED_LABELS
    )
    assert parser_fields["no_proxy_platforms"]["default"] == []
    assert parser_fields["disabled_platforms"]["default"] == list(DEFAULT_DISABLED_LABELS)

    cookie_section = schema[COOKIE_SECTION_KEY]
    assert list(cookie_section["fields"]) == list(COOKIE_PLATFORMS)
    for code, field_name in COOKIE_FIELD_NAMES.items():
        spec = cookie_section["fields"][code]
        assert spec["type"] == "sensitive"
        assert spec["name"] == field_name
        assert spec["default"] == ""
        assert spec["hint"]

    type_by_kind = {
        "choice": "string",
        "multi": "multi_select",
        "switch": "switch",
        "integer": "integer",
        "text": "string",
    }
    for code in ADVANCED_SECTION_ORDER:
        section = schema[platform_section_key(code)]
        assert section["name"] == platform_section_title(code)
        specs = PLATFORM_FIELD_SPECS[code]
        assert list(section["fields"]) == [spec.key for spec in specs]
        for field in specs:
            spec = section["fields"][field.key]
            assert spec["name"] == field.label
            assert spec["type"] == type_by_kind[field.kind]
            assert spec["default"] == PLATFORM_DEFAULTS[code][field.key]
            assert spec["hint"]
            if field.options:
                assert spec["options"] == list(field.options)
            else:
                assert "options" not in spec, (code, field.key)
            assert spec.get("minimum") == field.minimum
            assert spec.get("maximum") == field.maximum

    for section in schema.values():
        for spec in section["fields"].values():
            assert spec["type"] != "json"


def test_form_selection_cookies_and_proxy_reach_running_parser(tmp_path, ffmpeg_tools):
    async def scenario():
        cfg = merge_config(
            make_base_config(ffmpeg_tools),
            {
                PARSER_SECTION_KEY: {
                    "disabled_platforms": ["B站", "QQ空间", "Telegram"],
                    "no_proxy_platforms": ["抖音"],
                    "proxy": "http://127.0.0.1:7890",
                },
                COOKIE_SECTION_KEY: {"douyin": "sessionid=test"},
                "parser_platform_douyin": {"video_quality": "1080"},
            },
        )
        ctx = FakePluginContext(tmp_path / "data")
        plugin = await start_plugin(ctx, cfg)
        try:
            assert plugin._parser_error == ""
            assert plugin._parser is not None
            platforms = plugin._parser.platforms()
            assert len(platforms) == 37
            assert {"bilibili", "qzone", "telegram"}.isdisjoint(platforms)
            assert {"coolapk", "lofter", "youtube", "wallpaper"} <= set(platforms)

            parser_config = plugin._parser._config
            assert parser_config.network.proxy == "http://127.0.0.1:7890"
            assert parser_config.parser.douyin.cookies == "sessionid=test"
            assert parser_config.parser.douyin.video_quality == "1080"
            assert parser_config.parser.douyin.use_proxy is False
            assert parser_config.parser.youtube.use_proxy is True
            assert parser_config.parser.bilibili.use_proxy is True
        finally:
            await plugin.terminate()

    asyncio.run(scenario())


def test_invalid_platform_form_only_disables_parse_link(tmp_path, ffmpeg_tools):
    async def scenario():
        cfg = merge_config(
            make_base_config(ffmpeg_tools),
            {
                PARSER_SECTION_KEY: {
                    "disabled_platforms": ["不存在的平台", "B站"],
                }
            },
        )
        ctx = FakePluginContext(tmp_path / "data")
        plugin = await start_plugin(ctx, cfg)
        try:
            assert plugin._parser is None
            assert plugin._parser_error.startswith("解析器配置有误：")
            assert "无法识别的平台：不存在的平台" in plugin._parser_error
            assert plugin._vision is not None
            assert plugin._tasks is not None
            assert callable(plugin._tool_video_understand)
            assert await plugin._tool_parse_link(
                None, url="https://example.test/1"
            ) == ("链接解析工具当前不可用：" + plugin._parser_error)
        finally:
            await plugin.terminate()

    asyncio.run(scenario())
