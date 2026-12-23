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


def test_default_and_empty_config_enable_34_platforms():
    for cfg in ({}, {PARSER_SECTION_KEY: {}}):
        settings = load_settings(cfg)
        assert settings.parser_platform_settings_error == ""
        platforms = settings.parser_platform_settings
        assert list(platforms) == list(PLATFORM_DEFAULTS)
        assert len(platforms) == 36
        disabled = {code for code, item in platforms.items() if not item["enable"]}
        assert disabled == {"qzone", "metube"}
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
    assert platforms["zhihu"]["card_text_limit"] == 2000
    assert platforms["allcpp"]["text_max_length"] == 100
    assert platforms["pixiv"]["max_page"] == 0
    assert platforms["metube"]["enable"] is False
    assert platforms["metube"]["metube_url"] == "http://127.0.0.1:8081"
    assert platforms["metube"]["wait_timeout"] == 600
    assert platforms["qzone"]["enable"] is False
    assert platforms["qzone"]["send_blue_links"] is False
    assert platforms["youtube"]["enable"] is True


def test_form_selectors_use_display_names_and_accept_codes():
    platforms, error = _build(
        {
            PARSER_SECTION_KEY: {
                "disabled_platforms": ["B站", "小红书"],
                "no_proxy_platforms": ["油管", "抖音"],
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
    assert platforms["metube"]["enable"] is True
    assert platforms["youtube"]["use_proxy"] is False
    assert platforms["douyin"]["use_proxy"] is False
    assert "use_proxy" not in platforms["bilibili"]
    assert platforms["bilibili"]["cookies"] == "SESSDATA=abc"
    assert "cookies" not in platforms["douyin"]


def test_explicit_empty_disabled_list_enables_every_platform():
    platforms, error = _build({PARSER_SECTION_KEY: {"disabled_platforms": []}})
    assert error == ""
    assert all(item["enable"] for item in platforms.values())


def test_all_platform_advanced_fields_override_defaults():
    cfg = {
        "parser_platform_bilibili": {
            "video_quality": "_1080P_60",
            "video_codec_list": ["HEV", "AVC"],
            "block_pcdn": True,
        },
        "parser_platform_douyin": {"video_quality": "1080"},
        "parser_platform_xiaohongshu": {"video_codec_list": ["HEV"]},
        "parser_platform_xiaoheihe": {
            "show_body_text": False,
            "use_original_image": False,
            "mixed_layout": False,
            "video_send_mode": "none",
        },
        "parser_platform_zhihu": {"card_text_limit": 0},
        "parser_platform_wechat_article": {"show_cover": False, "video_quality": "1080"},
        "parser_platform_qzone": {"send_blue_links": True},
        "parser_platform_allcpp": {
            "show_work_content": True,
            "text_max_length": 0,
        },
        "parser_platform_pixiv": {"max_page": 0},
        "parser_platform_metube": {
            "metube_url": "https://metube.example.test/base/",
            "video_quality": "best",
            "video_codec": "av1",
            "video_format": "ios",
            "wait_timeout": 60,
            "delete_after_fetch": False,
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
    assert platforms["xiaoheihe"]["show_body_text"] is False
    assert platforms["xiaoheihe"]["use_original_image"] is False
    assert platforms["xiaoheihe"]["mixed_layout"] is False
    assert platforms["xiaoheihe"]["video_send_mode"] == "none"
    assert platforms["zhihu"]["card_text_limit"] == 0
    assert platforms["wechat_article"]["show_cover"] is False
    assert platforms["wechat_article"]["video_quality"] == "1080"
    assert platforms["qzone"]["send_blue_links"] is True
    assert platforms["allcpp"]["show_work_content"] is True
    assert platforms["allcpp"]["text_max_length"] == 0
    assert platforms["pixiv"]["max_page"] == 0
    assert platforms["metube"]["metube_url"] == "https://metube.example.test/base/"
    assert platforms["metube"]["video_quality"] == "best"
    assert platforms["metube"]["video_codec"] == "av1"
    assert platforms["metube"]["video_format"] == "ios"
    assert platforms["metube"]["wait_timeout"] == 60
    assert platforms["metube"]["delete_after_fetch"] is False
    assert platforms["tiktok"]["video_codec_list"] == ["HEV"]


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
            {PARSER_SECTION_KEY: {"no_proxy_platforms": ["油管（Metube）"]}},
            "无法识别的平台：油管（Metube）",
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
            {"parser_platform_xiaoheihe": {"video_send_mode": "wrong"}},
            "“视频保留方式”填了“wrong”",
        ),
        (
            {"parser_platform_zhihu": {"card_text_limit": -1}},
            "“正文最大字数”填了 -1，超出范围",
        ),
        (
            {"parser_platform_zhihu": {"card_text_limit": "abc"}},
            "“正文最大字数”必须是整数",
        ),
        (
            {"parser_platform_zhihu": {"card_text_limit": True}},
            "“正文最大字数”必须是整数",
        ),
        (
            {"parser_platform_allcpp": {"text_max_length": -5}},
            "“图文正文最大字数”填了 -5，超出范围",
        ),
        (
            {"parser_platform_pixiv": {"max_page": -1}},
            "“漫画最多解析页数”填了 -1，超出范围",
        ),
        (
            {"parser_platform_metube": {"wait_timeout": 59}},
            "“最长等待秒数”填了 59，超出范围",
        ),
        (
            {"parser_platform_metube": {"wait_timeout": 3601}},
            "“最长等待秒数”填了 3601，超出范围",
        ),
        (
            {"parser_platform_metube": {"metube_url": "ftp://example.test"}},
            "“MeTube 服务地址”必须是以 http:// 或 https:// 开头并包含主机名的地址",
        ),
        (
            {"parser_platform_metube": {"delete_after_fetch": "maybe"}},
            "“取回后删除 MeTube 记录”只能是开启或关闭",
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


def test_blank_advanced_field_uses_default_but_zero_and_false_are_kept():
    platforms, error = _build(
        {
            "parser_platform_bilibili": {"video_quality": "  "},
            "parser_platform_zhihu": {"card_text_limit": 0},
            "parser_platform_qzone": {"send_blue_links": False},
            "parser_platform_metube": {"delete_after_fetch": False},
        }
    )
    assert error == ""
    assert platforms["bilibili"]["video_quality"] == "_720P"
    assert platforms["zhihu"]["card_text_limit"] == 0
    assert platforms["qzone"]["send_blue_links"] is False
    assert platforms["metube"]["delete_after_fetch"] is False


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
    assert platforms["metube"]["enable"] is False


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
    assert by_code["metube"]["use_proxy"] is True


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
    assert len(labels) == 36
    for key in ("disabled_platforms", "no_proxy_platforms"):
        spec = parser_fields[key]
        assert spec["type"] == "multi_select"
        assert spec["options"] == labels
        assert isinstance(spec["default"], list)
    assert parser_fields["disabled_platforms"]["default"] == list(
        DEFAULT_DISABLED_LABELS
    )
    assert parser_fields["no_proxy_platforms"]["default"] == []
    assert parser_fields["disabled_platforms"]["default"] == ["QQ空间", "油管(Metube)"]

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
                    "disabled_platforms": ["B站", "QQ空间", "油管(Metube)"],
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
            assert len(platforms) == 33
            assert {"bilibili", "qzone", "metube"}.isdisjoint(platforms)
            assert "youtube" in platforms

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
