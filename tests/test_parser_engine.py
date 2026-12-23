"""Tests for the ported parser engine: registration, routing and configuration."""

from __future__ import annotations

import asyncio

import pytest

from video_insight_plugin.core.parser_engine.config import (
    ParserConfigError,
    PluginConfig,
    build_parser_config,
    build_platform_nodes,
)
from video_insight_plugin.core.parser_engine.exception import UnsupportedLinkError
from video_insight_plugin.core.parser_engine.models import MediaSource
from video_insight_plugin.core.parser_engine.parsers.base import BaseParser
from video_insight_plugin.core.parser_engine.platform_defaults import PLATFORM_DEFAULTS
from video_insight_plugin.core.parser_engine.service import ParserService


def test_platform_defaults_keep_optional_integrations_disabled():
    assert len(PLATFORM_DEFAULTS) == 38
    disabled = {
        name
        for name, defaults in PLATFORM_DEFAULTS.items()
        if not defaults.get("enable", True)
    }
    # 上游 v2.4.2 新增的酷安和老福特默认关闭，QQ空间与 Metube 也保持关闭。
    assert disabled == {"coolapk", "lofter", "qzone", "metube"}
    assert PLATFORM_DEFAULTS["bilibili"]["video_codec_list"] == ["AVC", "AV1", "HEV"]
    assert PLATFORM_DEFAULTS["bilibili"]["video_quality"] == "_720P"
    assert PLATFORM_DEFAULTS["bilibili"]["block_pcdn"] is False
    assert PLATFORM_DEFAULTS["douyin"]["video_quality"] == "auto"
    assert PLATFORM_DEFAULTS["wechat_article"]["video_quality"] == "720"
    assert PLATFORM_DEFAULTS["steam"]["use_proxy"] is True


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"nope": {}}, "不存在的平台代码"),
        ({"bilibili": {"not_a_field": True}}, "不支持配置项"),
        ({"bilibili": {"enable": "yes"}}, "类型不对"),
        ({"bilibili": {"video_codec_list": "AVC"}}, "类型不对"),
        ({"bilibili": []}, "设置格式不对"),
    ],
)
def test_build_platform_nodes_rejects_invalid_overrides(overrides, fragment):
    with pytest.raises(ParserConfigError, match=fragment):
        build_platform_nodes(overrides)


def test_build_platform_nodes_rejects_non_object_settings_and_names_bad_platform():
    with pytest.raises(ParserConfigError, match="平台设置格式不对"):
        build_platform_nodes(["bilibili"])

    with pytest.raises(ParserConfigError) as excinfo:
        build_platform_nodes({"bilibili": {"unknown_field": 1}})

    assert "bilibili" in str(excinfo.value)
    assert "unknown_field" in str(excinfo.value)


def test_build_platform_nodes_applies_overrides_and_proxy_defaults():
    nodes = build_platform_nodes(
        {
            "bilibili": {"enable": False, "use_proxy": False},
            "douyin": {
                "video_quality": "1080p",
                "video_codec_list": ["AVC", "HEV"],
            },
        },
        proxy="http://127.0.0.1:7890",
    )
    by_name = {node["__template_key"]: node for node in nodes}

    assert len(nodes) == 38
    assert by_name["bilibili"]["enable"] is False
    assert by_name["bilibili"]["use_proxy"] is False
    assert by_name["douyin"]["video_quality"] == "1080p"
    assert by_name["douyin"]["video_codec_list"] == ["AVC", "HEV"]
    assert by_name["douyin"]["use_proxy"] is True
    assert all(
        node["use_proxy"] is True for name, node in by_name.items() if name != "bilibili"
    )

    plain = {node["__template_key"]: node for node in build_platform_nodes({})}
    assert plain["github"]["use_proxy"] is False
    assert plain["steam"]["use_proxy"] is True
    assert plain["youtube"]["use_proxy"] is True
    assert plain["x"]["use_proxy"] is True
    assert plain["bilibili"]["enable"] is True


def test_parser_config_and_plugin_config_keep_cookies_in_memory(tmp_path):
    parser_config = build_parser_config({"bilibili": {"cookies": "a=b"}})

    assert "bilibili" in parser_config.enabled_platforms()
    item = parser_config.bilibili
    assert item.name == "bilibili"
    assert item.cookies == "a=b"
    with pytest.raises(AttributeError):
        _ = item.not_a_real_field

    disabled = build_parser_config({"bilibili": {"enable": False}})
    assert "bilibili" not in disabled.enabled_platforms()
    assert "douyin" in disabled.enabled_platforms()

    plugin_config = PluginConfig(data_dir=tmp_path / "parser", parser=parser_config)
    assert plugin_config.data_dir.is_dir()
    assert plugin_config.temp_dir.is_dir()
    assert plugin_config.cookie_dir.is_dir()
    assert plugin_config.get_cookies("bilibili") == "a=b"
    assert plugin_config.set_cookies("bilibili", "c=d", expected="wrong") is False
    assert plugin_config.get_cookies("bilibili") == "a=b"
    assert plugin_config.set_cookies("bilibili", "c=d", expected="a=b") is True
    assert plugin_config.get_cookies("bilibili") == "c=d"
    plugin_config.save_config()


def test_parser_service_registers_all_enabled_platforms_and_routes(tmp_path):
    async def scenario():
        service = ParserService(
            PluginConfig(data_dir=tmp_path / "parser", parser=build_parser_config({}))
        )
        await service.initialize()
        expected = {
            name
            for name, defaults in PLATFORM_DEFAULTS.items()
            if defaults.get("enable", True)
        }
        try:
            classes = list(BaseParser.get_all_subclass())
            registered_names = {cls.platform.name for cls in classes}

            assert registered_names == set(PLATFORM_DEFAULTS)
            assert len(classes) == 38
            assert len(expected) == 34
            assert {"coolapk", "lofter", "qzone", "metube"}.isdisjoint(expected)
            assert service._init_errors == {}
            assert service.platforms() == sorted(expected)
            assert set(service._classes) == expected
            assert {name for _keyword, _pattern, name in service._routes} == expected
            for name in expected:
                assert service._parsers[name]._key_patterns, name

            with pytest.raises(UnsupportedLinkError, match="平台未启用或不存在: qzone"):
                await service.parse_url(
                    "https://user.qzone.qq.com/123", platform_name="qzone"
                )
        finally:
            await service.terminate()

        assert service._initialized is False
        assert service._classes == {}
        assert service._parsers == {}
        assert service._routes == []
        assert service._init_errors == {}
        assert service.platforms() == []

    asyncio.run(scenario())

# 每个平台的一条代表性链接；默认关闭的 coolapk/lofter/qzone/metube 只在启用后参与分派测试。
DISPATCH_SAMPLES = {
    "acfun": "https://www.acfun.cn/v/ac39477926",
    "allcpp": "https://www.allcpp.cn/d/1749197.do",
    "bilibili": "https://www.bilibili.com/video/BV1uukYzeEHo",
    "cnblogs": "https://www.cnblogs.com/skywang12345/p/3311268.html",
    "coolapk": "https://www.coolapk.com/feed/71586575",
    "csdn": "https://blog.csdn.net/blogdevteam/article/details/126135357",
    "douban": "https://movie.douban.com/subject/1292052/",
    "douyin": "https://www.douyin.com/video/7521023890996514083",
    "fanqie": "https://fanqienovel.com/page/7638459797838236696",
    "gitee": "https://gitee.com/openharmony/docs",
    "github": "https://github.com/AstrBotDevs/AstrBot",
    "gitlab": "https://gitlab.com/gitlab-org/gitlab",
    "hupu": "https://bbs.hupu.com/644506852.html",
    "instagram": "https://www.instagram.com/p/BtOvDOfhvRr/?img_index=2",
    "kuaishou": "https://v.kuaishou.com/2yAnzeZ",
    "linuxdo": "https://linux.do/t/topic/3281768",
    "lofter": "https://luchenchena.lofter.com/post/1faf7c47_34cbb4c8e",
    "metube": "https://youtu.be/EKkzbbLYPuI",
    "miyoushe": "https://www.miyoushe.com/ys/article/80158562",
    "nga": "https://nga.178.com/read.php?tid=45263995&page=2",
    "pixiv": "https://www.pixiv.net/novel/show.php?id=29789175",
    "qqchannel": "https://pd.qq.com/g/r48eajexth/post/B_0498d869e7f90d001441152208621974300X60",
    "qzone": "https://mobile.qzone.qq.com/l?g=100&g_f=2000000034&res_uin=3150645611&appid=311&cellid=6b09cbbb7d94cf6a3e260700&source_g=84",
    "shipinhao": "https://weixin.qq.com/sph/AuCZlx1A3C",
    "steam": "https://store.steampowered.com/app/3998900/",
    "taptap": "https://www.taptap.cn/moment/538720011313743927",
    "tieba": "https://tieba.baidu.com/p/5288403187",
    "tiktok": "https://www.tiktok.com/@pokemonlife22/video/7059698374567611694",
    "toutiao": "https://m.toutiao.com/article/6863086363596554759/",
    "v2ex": "https://www.v2ex.com/t/1246997",
    "wechat_article": "https://mp.weixin.qq.com/s/rG9cRYqHIwTc7-bR2qCIEg",
    "weibo": "https://m.weibo.cn/detail/5234367615996775",
    "weishi": "https://video.weishi.qq.com/5D41bben",
    "x": "https://x.com/fortnitegame/status/1870484479980052921?s=46",
    "xiaoheihe": "https://www.xiaoheihe.cn/app/bbs/link/187550351",
    "xiaohongshu": "https://www.xiaohongshu.com/explore/69ca6c4f000000001a020ca9?xsec_token=CBYDbUYJ2XiyYP1PiUgexCZq9G2moOzzH3P_K7f6iBRPc%3D&xsec_source=app_share",
    "youtube": "https://www.youtube.com/watch?v=wH65b_4kTHA&list=RDwH65b_4kTHA&start_radio=1",
    "zhihu": "https://zhuanlan.zhihu.com/p/2042634867461051063?utm_source=share",
}


def test_parser_service_dispatches_every_default_platform(tmp_path):
    async def scenario():
        service = ParserService(
            PluginConfig(data_dir=tmp_path / "parser", parser=build_parser_config({}))
        )
        await service.initialize()
        try:
            expected = sorted(
                name
                for name, defaults in PLATFORM_DEFAULTS.items()
                if defaults.get("enable", True)
            )
            mismatches = []
            for name in expected:
                found = service._match_text(DISPATCH_SAMPLES[name])
                matched = found[2] if found else None
                if matched != name:
                    mismatches.append((name, matched))
            assert mismatches == []
        finally:
            await service.terminate()

    asyncio.run(scenario())


def test_disabled_platform_name_reports_disabled_platform(tmp_path):
    async def scenario():
        service = ParserService(
            PluginConfig(data_dir=tmp_path / "parser", parser=build_parser_config({}))
        )
        await service.initialize()
        try:
            assert (
                await service.disabled_platform_name(DISPATCH_SAMPLES["qzone"])
                == "QQ空间"
            )
            assert (
                await service.disabled_platform_name(DISPATCH_SAMPLES["coolapk"])
                == "酷安"
            )
            assert (
                await service.disabled_platform_name(DISPATCH_SAMPLES["lofter"])
                == "老福特"
            )
            assert await service.disabled_platform_name("没有链接") == ""
        finally:
            await service.terminate()

    asyncio.run(scenario())


def test_metube_takes_over_youtube_links_only_when_enabled(tmp_path):
    async def scenario():
        parser_config = build_parser_config(
            {
                "coolapk": {"enable": True},
                "lofter": {"enable": True},
                "qzone": {"enable": True},
                "metube": {"enable": True},
            }
        )
        service = ParserService(
            PluginConfig(data_dir=tmp_path / "parser", parser=parser_config)
        )
        await service.initialize()
        try:
            assert set(service.platforms()) == set(PLATFORM_DEFAULTS)
            # Metube 与 YouTube 共用关键词，只有注册在 YouTube 之后才会生效。
            for source in ("metube", "youtube"):
                found = service._match_text(DISPATCH_SAMPLES[source])
                assert found is not None, source
                assert found[2] == "metube", (source, found[2])

            for source in ("coolapk", "lofter", "qzone"):
                found = service._match_text(DISPATCH_SAMPLES[source])
                assert found is not None, source
                assert found[2] == source, (source, found[2])
        finally:
            await service.terminate()

    asyncio.run(scenario())


def test_load_media_accepts_float_timeout(tmp_path):
    """回归：load_media 直接使用上游的 asyncio.timeout(timeout)，同名参数不能遮住它。"""

    async def scenario():
        service = ParserService(
            PluginConfig(data_dir=tmp_path / "parser", parser=build_parser_config({}))
        )
        media_path = tmp_path / "media.bin"
        media_path.write_bytes(b"x")
        updates = []
        try:
            async for update in service.load_media(
                sources=[MediaSource.from_path(media_path)],
                timeout=5.0,
            ):
                updates.append(update)
        finally:
            await service.terminate()

        assert len(updates) == 1
        assert updates[0].error is None
        assert updates[0].path == media_path
        assert updates[0].size_bytes == 1

    asyncio.run(scenario())
