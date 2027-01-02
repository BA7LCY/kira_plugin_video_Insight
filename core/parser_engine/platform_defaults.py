"""随解析引擎内置的各平台默认值。

由 astrbot_plugin_parser main（commit 77a85df）的 `_conf_schema.json`
`parsers_template.templates` 生成（AGPL-3.0），只保留 schema 默认值；界面说明
和选项列表放在本插件的 `schema.json`。上游模板里没有的值故意不收录。

保留原有 10 个默认启用平台，另外 31 个（含 CNB）默认关闭。本插件不再注册
MeTube，避免与 YouTube 的链接规则重叠以及外部服务依赖。用户在 KiraAI
配置页面通过普通表单开关平台、填写 Cookie 和高级项，由
`core/parser_form.py` 转成 `build_platform_nodes()` 使用的映射。
"""

from __future__ import annotations

from typing import Any

PLATFORM_DEFAULTS: dict[str, dict[str, Any]] = {
    "bilibili": {"enable": True, "use_proxy": False, "cookies": "", "video_codec_list": ["AVC", "AV1", "HEV"], "video_quality": "_720P", "block_pcdn": False},
    "douyin": {"enable": True, "use_proxy": False, "cookies": "", "video_quality": "auto"},
    "kuaishou": {"enable": True, "use_proxy": False, "cookies": ""},
    "xiaohongshu": {"enable": True, "use_proxy": False, "cookies": "", "video_codec_list": ["AVC", "HEV"]},
    "xiaoheihe": {"enable": True, "use_proxy": False, "cookies": "", "use_original_image": True},
    "weibo": {"enable": True, "use_proxy": False, "cookies": ""},
    "zhihu": {"enable": True, "use_proxy": False, "cookies": ""},
    "qzone": {"enable": False, "use_proxy": False, "cookies": ""},
    "shipinhao": {"enable": False, "use_proxy": False, "cookies": ""},
    "wechat_article": {"enable": True, "use_proxy": False, "video_quality": "720"},
    "qqchannel": {"enable": False, "use_proxy": False},
    "weishi": {"enable": False, "use_proxy": False},
    "tieba": {"enable": False, "use_proxy": False, "cookies": ""},
    "fanqie": {"enable": False, "use_proxy": False, "cookies": ""},
    "hongguo": {"enable": True, "use_proxy": False, "cookies": ""},
    "toutiao": {"enable": False, "use_proxy": False},
    "douban": {"enable": False, "use_proxy": False},
    "acfun": {"enable": False, "use_proxy": False, "cookies": ""},
    "allcpp": {"enable": False, "use_proxy": False, "cookies": ""},
    "pixiv": {"enable": False, "use_proxy": True, "cookies": ""},
    "nga": {"enable": False, "use_proxy": False, "cookies": ""},
    "taptap": {"enable": False, "use_proxy": False},
    "coolapk": {"enable": False, "use_proxy": False},
    "miyoushe": {"enable": False, "use_proxy": False},
    "hupu": {"enable": False, "use_proxy": False},
    "csdn": {"enable": False, "use_proxy": False, "cookies": "", "login_type": "wechat"},
    "cnblogs": {"enable": False, "use_proxy": False, "cookies": "", "user_agent": ""},
    "lofter": {"enable": False, "use_proxy": False},
    "linuxdo": {"enable": False, "use_proxy": False, "cookies": "", "user_agent": ""},
    "github": {"enable": True, "use_proxy": True},
    "gitee": {"enable": False, "use_proxy": False},
    "gitlab": {"enable": False, "use_proxy": False},
    "cnb": {"enable": False, "use_proxy": False, "cookies": ""},
    "tiktok": {"enable": False, "use_proxy": True, "cookies": "", "video_codec_list": ["AVC", "HEV"]},
    "instagram": {"enable": False, "use_proxy": True, "cookies": ""},
    "x": {"enable": False, "use_proxy": True},
    "youtube": {"enable": False, "use_proxy": True, "cookies": ""},
    "v2ex": {"enable": False, "use_proxy": True},
    "steam": {"enable": False, "use_proxy": True},
    "telegram": {"enable": False, "use_proxy": True, "api_id": "", "api_hash": "", "cookies": "", "allow_private": False, "respect_single_param": False},
    "wallpaper": {"enable": False, "use_proxy": True, "cookies": "", "steam_api_key": "", "download_source": False, "unpack_scene": True},
}


PLATFORM_DISPLAY_NAMES: dict[str, str] = {
    "acfun": "A站",
    "allcpp": "CPP",
    "bilibili": "B站",
    "cnb": "CNB",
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
    "hongguo": "红果",
    "instagram": "Instagram",
    "kuaishou": "快手",
    "linuxdo": "Linux DO",
    "lofter": "老福特",
    "miyoushe": "米游社",
    "nga": "NGA",
    "pixiv": "Pixiv",
    "qqchannel": "腾讯频道",
    "qzone": "QQ空间",
    "shipinhao": "微信视频号",
    "steam": "Steam",
    "taptap": "TapTap",
    "telegram": "Telegram",
    "tieba": "贴吧",
    "tiktok": "TikTok",
    "toutiao": "今日头条",
    "v2ex": "V2EX",
    "wallpaper": "Wallpaper",
    "wechat_article": "微信公众号",
    "weibo": "微博",
    "weishi": "微视",
    "x": "X",
    "xiaoheihe": "小黑盒",
    "xiaohongshu": "小红书",
    "youtube": "油管",
    "zhihu": "知乎"
}

LOGIN_TYPES = {"csdn": ("wechat", "app")}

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
    "hongguo",
    "telegram",
    "wallpaper",
    "csdn",
    "cnblogs",
    "cnb",
)

# 内置默认关闭的平台，对应配置页面里“关闭的平台”的初始勾选。
DEFAULT_DISABLED_PLATFORMS: tuple[str, ...] = tuple(
    code for code, values in PLATFORM_DEFAULTS.items() if not values.get("enable", True)
)

__all__ = [
    "COOKIE_PLATFORMS",
    "LOGIN_TYPES",
    "DEFAULT_DISABLED_PLATFORMS",
    "PLATFORM_DEFAULTS",
    "PLATFORM_DISPLAY_NAMES",
]
