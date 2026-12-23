"""随解析引擎内置的各平台默认值。

由 astrbot_plugin_parser v2.4.2（commit 74b7265）的 `_conf_schema.json`
`parsers_template.templates` 生成（AGPL-3.0），只保留 schema 默认值；界面说明
和选项列表放在本插件的 `schema.json`。上游模板里没有的值故意不收录。

与上游默认不同，本插件的 Metube 保持关闭：它的链接规则和 YouTube 重叠，
而且依赖外部 MeTube 服务。QQ空间、酷安和老福特按上游默认关闭。其余平台
默认启用，让主动调用的 parse_link 开箱即覆盖 30 多个平台。用户在 KiraAI
配置页面通过普通表单开关平台、填写 Cookie 和高级项，由
`core/parser_form.py` 转成 `build_platform_nodes()` 使用的映射。
"""

from __future__ import annotations

from typing import Any

PLATFORM_DEFAULTS: dict[str, dict[str, Any]] = {
    "bilibili": {
        "enable": True,
        "use_proxy": False,
        "cookies": "",
        "video_codec_list": [
            "AVC",
            "AV1",
            "HEV"
        ],
        "video_quality": "_720P",
        "block_pcdn": False
    },
    "douyin": {
        "enable": True,
        "use_proxy": False,
        "cookies": "",
        "video_quality": "auto"
    },
    "kuaishou": {
        "enable": True,
        "use_proxy": False,
        "cookies": ""
    },
    "xiaohongshu": {
        "enable": True,
        "use_proxy": False,
        "cookies": "",
        "video_codec_list": [
            "AVC",
            "HEV"
        ]
    },
    "xiaoheihe": {
        "enable": True,
        "use_proxy": False,
        "cookies": "",
        "use_original_image": True
    },
    "weibo": {
        "enable": True,
        "use_proxy": False,
        "cookies": ""
    },
    "zhihu": {
        "enable": True,
        "use_proxy": False,
        "cookies": ""
    },
    "qzone": {
        "enable": False,
        "use_proxy": False,
        "cookies": ""
    },
    "shipinhao": {
        "enable": True,
        "use_proxy": False,
        "cookies": ""
    },
    "wechat_article": {
        "enable": True,
        "use_proxy": False,
        "video_quality": "720"
    },
    "qqchannel": {
        "enable": True,
        "use_proxy": False
    },
    "weishi": {
        "enable": True,
        "use_proxy": False
    },
    "tieba": {
        "enable": True,
        "use_proxy": False,
        "cookies": ""
    },
    "fanqie": {
        "enable": True,
        "use_proxy": False,
        "cookies": ""
    },
    "toutiao": {
        "enable": True,
        "use_proxy": False
    },
    "douban": {
        "enable": True,
        "use_proxy": False
    },
    "acfun": {
        "enable": True,
        "use_proxy": False,
        "cookies": ""
    },
    "allcpp": {
        "enable": True,
        "use_proxy": False,
        "cookies": ""
    },
    "pixiv": {
        "enable": True,
        "use_proxy": True,
        "cookies": ""
    },
    "nga": {
        "enable": True,
        "use_proxy": False,
        "cookies": ""
    },
    "taptap": {
        "enable": True,
        "use_proxy": False
    },
    "coolapk": {
        "enable": False,
        "use_proxy": False
    },
    "miyoushe": {
        "enable": True,
        "use_proxy": False
    },
    "hupu": {
        "enable": True,
        "use_proxy": False
    },
    "csdn": {
        "enable": True,
        "use_proxy": False
    },
    "cnblogs": {
        "enable": True,
        "use_proxy": False
    },
    "lofter": {
        "enable": False,
        "use_proxy": False
    },
    "linuxdo": {
        "enable": True,
        "use_proxy": False,
        "cookies": ""
    },
    "github": {
        "enable": True,
        "use_proxy": False
    },
    "gitee": {
        "enable": True,
        "use_proxy": False
    },
    "gitlab": {
        "enable": True,
        "use_proxy": False
    },
    "tiktok": {
        "enable": True,
        "use_proxy": True,
        "cookies": "",
        "video_codec_list": [
            "AVC",
            "HEV"
        ]
    },
    "instagram": {
        "enable": True,
        "use_proxy": True,
        "cookies": ""
    },
    "x": {
        "enable": True,
        "use_proxy": True
    },
    "youtube": {
        "enable": True,
        "use_proxy": True,
        "cookies": ""
    },
    "metube": {
        "enable": False,
        "use_proxy": False,
        "metube_url": "http://127.0.0.1:8081",
        "video_quality": "720",
        "video_codec": "h264",
        "video_format": "mp4",
        "wait_timeout": 600,
        "delete_after_fetch": True
    },
    "v2ex": {
        "enable": True,
        "use_proxy": True
    },
    "steam": {
        "enable": True,
        "use_proxy": True
    }
}

PLATFORM_DISPLAY_NAMES: dict[str, str] = {
    "acfun": "A站",
    "allcpp": "CPP",
    "bilibili": "B站",
    "cnblogs": "博客园",
    "coolapk": "酷安",
    "csdn": "CSDN",
    "douban": "豆瓣",
    "douyin": "抖音",
    "fanqie": "番茄小说",
    "gitee": "Gitee",
    "github": "GitHub",
    "gitlab": "GitLab",
    "hupu": "虎扑",
    "instagram": "Instagram",
    "kuaishou": "快手",
    "linuxdo": "Linux DO",
    "lofter": "老福特",
    "metube": "油管(Metube)",
    "miyoushe": "米游社",
    "nga": "NGA",
    "pixiv": "Pixiv",
    "qqchannel": "腾讯频道",
    "qzone": "QQ空间",
    "shipinhao": "微信视频号",
    "steam": "Steam",
    "taptap": "TapTap",
    "tieba": "贴吧",
    "tiktok": "TikTok",
    "toutiao": "今日头条",
    "v2ex": "V2EX",
    "wechat_article": "微信公众号",
    "weibo": "微博",
    "weishi": "微视",
    "x": "X",
    "xiaoheihe": "小黑盒",
    "xiaohongshu": "小红书",
    "youtube": "油管",
    "zhihu": "知乎"
}

# 解析器真正读取 cookies 的平台（上游模板含 cookies 字段）。
COOKIE_PLATFORMS: tuple[str, ...] = (
    "bilibili",
    "douyin",
    "kuaishou",
    "xiaohongshu",
    "xiaoheihe",
    "weibo",
    "zhihu",
    "qzone",
    "shipinhao",
    "tieba",
    "fanqie",
    "acfun",
    "allcpp",
    "pixiv",
    "nga",
    "linuxdo",
    "tiktok",
    "instagram",
    "youtube",
)

# 内置默认关闭的平台，对应配置页面里“关闭的平台”的初始勾选。
DEFAULT_DISABLED_PLATFORMS: tuple[str, ...] = tuple(
    code for code, values in PLATFORM_DEFAULTS.items() if not values.get("enable", True)
)

__all__ = [
    "COOKIE_PLATFORMS",
    "DEFAULT_DISABLED_PLATFORMS",
    "PLATFORM_DEFAULTS",
    "PLATFORM_DISPLAY_NAMES",
]
