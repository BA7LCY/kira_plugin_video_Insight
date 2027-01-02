# 更新日志

## [1.4.0] - 2027-01-02

- 同步上游 main 至 77a85df 的解析和登录更新：抖音搜索区分未登录、验证、请求异常和空结果，修复抖音与知乎扫码及二次验证，修复 Wallpaper 部分资源解压失败。
- 支持 B 站 Toy 互动作品、博客园文章搜索与翻页、CSDN 微信和 App 扫码，以及 CNB 公开仓库、Issue、PR 的搜索、解析、评论与微信扫码。CNB 默认关闭。
- 解析支持 41 个平台，搜索支持 28 个。保留原来的三个主动工具、搜索选号、后台发送和音视频理解。

## [1.3.0] - 2026-12-31

- 同步 astrbot_plugin_parser main 的 a898997（v2.4.6）：解析覆盖 40 个平台（默认启用 10 个），搜索覆盖 26 个（默认启用 3 个）；新增红果、Telegram、Wallpaper Engine 创意工坊解析，小红书和知乎搜索，翻译与图片附件字段仅保留上游配置类型，本插件未启用。Telegram 私密链接需要另装 telethon；QQ 空间和 Metube 的本地兼容说明以当前平台表为准。

## [1.2.0] - 2026-12-25

同步 astrbot_plugin_parser main 的 0635bee（v2.4.3）。仍只有三个 AI 主动工具，不新增聊天命令、被动解析或自动翻页。

### 新增

- **搜索翻页**：`search_media` 接受 `page`（默认 1，范围 1–999999；第 2 页起须带与上一页相同的 `platform`）。工具结果和候选卡标注页码，候选编号只对当前页有效；`candidate_index` 只复用本聊天最近一次搜索的当前页候选。
- **搜索卡撤回**：同一会话新搜索卡发送成功后，仅 QQ OneBot 会尝试用 `delete_msg` 撤回上一张本插件搜索卡；其他平台跳过，撤回失败只写 WARNING，message_id 不进日志、工具输出或聊天。
- **解析缓存**：帖子详情、搜索页和评论页分表缓存，TTL 分别为 900、120、180 秒，容量 128、64、512；同键并发请求共享一次加载，失败和空搜索不缓存；缓存键包含 Cookie 摘要、分页和评论变体，平台设置或凭据变更、Cookie 失效和关闭引擎时按平台失效。
- **评论续页**：AcFun、B站、CSDN、豆瓣、抖音、虎扑、米游社、NGA、Pixiv、今日头条、小黑盒、知乎支持评论续页；解析页 `GET /comments?id=&cursor=` 返回 `comments`、`next_cursor`、`comment_count` 和 `first_page_only`，拒绝重复位置或重复批次。B站、抖音、微博、酷安填充作者点赞/回复标记，`parse_link` 文字结果只输出作者点赞，解析页和候选卡输出两项。
- **解析页搜索分页**：`POST /search` 接受 `platform`、`keyword`、`page` 并返回 `items` 与 `next_page`；Blitz 候选卡渲染器同步上游 v2.4.3，页头显示关键词、平台和页码。

### 变更

- **互动计数紧凑单位改为 k/M/B**：搜索文字、搜索结果卡、解析文字卡和解析页在计数达到 100,000 后以 `k`、`M`、`B` 显示并保留一位小数（例如 123,456 显示为 `123.5k`，999,950 进位为 `1.0M`）；100,000 以下显示带千位分隔符的原始数字（例如 `12,000`），来源只提供近似计数时保留来源标签；WebUI 接口仍返回原始计数。上游同步版本在 10,000 起使用 `w`，这是本插件的本地差异。

## [1.1.1] - 2026-12-25

同步 astrbot_plugin_parser main 的 fe4ca54（v2.4.2 之后的未发布改动），并补齐 1.1.0 审计发现的差距。仍只有三个 AI 主动工具，不新增聊天命令、被动解析、聊天发送器、搜索翻页或评论滚动加载控件。

### 新增

- **X 与微信公众号解析同步**：X 帖子正文改为 Markdown，保留 facets 中的行内链接，已有链接、代码块和行内代码不重复改写；微信公众号图片帖的配文清理 HTML 并把换行转成文字换行，原图按相册顺序收集为图集。
- **互动计数紧凑显示**：搜索文字、搜索结果卡和文字卡在互动数达到 10,000 后显示为保留一位小数的 `x.xw`；解析页搜索列表同步使用 `formatCompactCount`，WebUI 接口仍返回原始计数。
- **QQ 空间自动 Cookie**：解析 QQ 空间时可从 KiraAI 的 QQ OneBot 适配器读取 `user.qzone.qq.com` 的 Cookie，无适配器、无能力、超时或 Cookie 无效时静默回退手动 Cookie；Cookie 值不写入日志、输出或错误。尚未在真实 NapCat 验证。
- **平台索引与测试样例**：新增 `PARSERS.md` 平台行为索引；解析页测试样例补充酷安 3 条、老福特 2 条，共 119 条，Pixiv 小说描述同步上游。

### 变更

- **搜索候选接口对齐上游**：WebUI 搜索结果每条按上游 `serialize_post` 字段集生成并追加 `candidate_id`，媒体资产的直链字段清空，封面和头像继续通过带鉴权的缩略图接口加载。
- **`max_comments` 默认值从 3 改为 5**：范围为 0–10，同时控制平台独立评论请求和 `parse_link` 返回中的一级评论展示（含引用帖和转发帖）；0 时不单独请求、文字结果不展示评论，但保留正文内嵌评论、平台评论总数和解析页面预览。已保存配置不会自动迁移。
- **评分与文档澄清**：搜索支持 19 个平台，其中老福特默认关闭，默认启用 18 个；解析平台仍为 38 个，默认启用 34 个。旧版遗留的单文件 `core/parser_engine/parsers/kuaishou.py` 删除，快手解析与搜索继续使用同名目录包。

### 修复

- 修正搜索候选接口在共享字段迁移后暴露媒体封面、作者头像直链的问题，并保留解析页缩略图与候选解析流程。
- `parse_link` 评论输出改由当前 `max_comments` 控制，超出部分统计在 `comments_omitted_count`，平台报告的总数保留在 `comment_count`；回复条数和深度上限、结果预算降级和 WebUI 预览不变。
- 补齐 1.1.0 审计确认的样例与文档差异（README、AGENTS.md、`docs/上游差异核对.txt`、开发记录）。

## [1.1.0] - 2026-12-24

同步 astrbot_plugin_parser v2.4.2（main 提交 74b7265）的解析引擎、平台解析器、数据模型、搜索与解析 WebUI，将搜索候选卡改为上游 Blitz 渲染，并保留 KiraAI 的主动工具形态。

### 新增

- **解析平台扩到 38 个**：新增酷安公开动态（图文、首屏评论、楼中楼与评论内置表情）和老福特公开图文/视频解析，二者默认关闭、可在配置或解析页启用；默认仍启用 34 个。油管(Metube)因与 YouTube 共享链接关键词，保持默认关闭。
- **统一 Post 数据模型与输出结构**：`parse_link` 返回标题、摘要、作者对象（含头像、简介、主页与来源 ID）、标签、时间、互动计数、近似计数和媒体直链，正文支持文本、Markdown、链接、图片、贴图、实况照片、音频、视频、文件、图集、直播间、投票及转发/引用/嵌入作品；视频可带章节与字幕轨，评论保留总数、楼中楼、置顶、回复对象与配图等内容。`search_media` 的候选也改用同一模型。
- **Blitz 搜索候选卡**：`search_media` 候选卡改由上游 `SearchCandidateRenderer` 与 Jinja2 主题模板渲染，新增 `resources/themes/default/search.html`、`search.css` 和字体资源；候选卡支持封面、作者头像、播放/点赞统计（只显示大于 0 的值）、时长和文字摘要。上游 `PostCardRenderer`、卡片模板与主题资源一并移植备用，但本插件不移植聊天发送器，不发送解析结果信息卡。
- **解析相关新依赖**：`blitz-py`、`jinja2`、`markdown-it-py`、`markdownify` 写入 `requirements.txt`，第三方来源与许可见 `THIRD_PARTY_NOTICES.md`。
- **解析 WebUI 同步**：`views/parser/` 更新上游前端脚本（新增 `api.js`、原 `platform-management.js` 更名为 `platforms.js`、新增酷安图标）和上游词典；搜索结果接口使用候选 ID 与封面/头像类型，解析支持直接解析搜索候选，控制器保留本插件预览令牌与鉴权适配。
- **内容采集与搜索数量配置**：`section_parser` 新增 `fetch_comment_replies`（默认关闭，为 Pixiv、CPP 补取楼中楼）和 `search_count`（默认 18）；`max_comments` 下推到平台请求阶段。

### 变更

- 解析页面与引擎去掉旧的平台高级项：小黑盒的 `show_body_text`/`mixed_layout`/`video_send_mode`、知乎的 `card_text_limit`、微信公众号的 `show_cover`、QQ空间的 `send_blue_links`、CPP 的 `show_work_content`/`text_max_length`、Pixiv 的 `max_page`；旧配置键不会自动迁移。保留当前平台高级项：B站画质/编码/线路、抖音清晰度上限、小红书/ TikTok 编码列表、小黑盒取原图、微信公众号清晰度以及 Metube 的连接选项。
- `section_search` 删除 `cards_per_row`（主题自行决定列数），保留 `result_limit` 与 `budget_sec`。
- 搜索候选卡的封面失败规则跟随上游：只有全部候选都没有封面时才显示纯文字卡；有封面但缩略图缺失、下载失败或无法解码时，模板保留灰色占位，不影响候选卡生成与发送。
- 解析 WebUI 搜索、解析与缩略图接口改用上游的候选 ID 流程；本插件仍不提供上游的跨插件服务、聊天命令、被动解析与等待选择。

### 修复

- 同步上游 v2.4.1/v2.4.2 的平台解析修复，包括 Markdown 链接与图片替代文字、微博链接图标、抖音视频时长、视频号互动统计和评论标题显示条件等。
- `parse_link` 为 B 站补充单文件直链时改用新模型的 `MediaSource.url`，修复升级后补链失败的问题；测试同步迁移到 `Post` 模型与新 `load_media` 签名。

## [1.0.0] - 2026-12-22

当前正式版。整合正式版前的全部迭代，新增与 astrbot_plugin_parser 原版一致的解析 WebUI，并精简工具说明。

### 新增

- **原版解析 WebUI**：插件页 `/page/plugin/video-insight/parser/` 提供平台管理、启停开关、Cookie 保存、凭据状态与检测、扫码登录、测试样例、搜索与封面、解析与结果轮询、媒体预览和下载。界面、样式、脚本、平台图标及中英文词典沿用上游 `views/parser`，通过 `bridge-shim.js` 把 `window.AstrBotPluginView` 适配到 KiraAI 的页面桥接；该适配器负责 locale、i18n、GET/POST、下载和 SSE 订阅。
- **WebUI 后端**：新增不依赖 FastAPI 的 `core/parser_web.py` 控制器，并在插件中注册 `/platforms`、`/platforms/config`、`/samples`、`/search`、`/search/thumbnail`、`/parse`、`/result`、`/media/download`、`/login`（SSE）、`/login/check`、`/files/{token}` 共 11 个接口，对外前缀为 `/api/plugin/video-insight/`。接口沿用 KiraAI 登录鉴权，保留输入校验、错误码、解析任务上限和过期清理；预览令牌只发给解析临时目录内的普通图片、音频或视频文件，SVG 不提供预览，下载只接受现有任务中的媒体下标。
- **WebUI 设置持久化**：WebUI 中修改的平台启停和 Cookie 由 `core/platform_store.py` 原子写入插件数据目录 `webui/platforms.json`，启动时叠加在 KiraAI 配置页的平台设置上，WebUI 的值优先。保存不调用会重载插件的宿主配置保存接口，回调失败时回滚并拒绝保存；Cookie 和凭据不写日志。
- **平台搜索（`search_media`）**：新增第三个主动工具，只搜索已启用且支持搜索的 9 个平台（AcFun、哔哩哔哩、抖音、快手、微博、Steam、GitHub、Gitee、GitLab）。`platform` 接受平台代码或显示名，指定时只查该平台；省略时按启用顺序尝试，直到第一个有结果的平台，并记录已尝试平台；空结果、失败或超时给出可读说明，不编造候选。默认返回 9 条带编号候选（上限 18 条），总等待预算默认 45 秒；成功时把同一批候选的编号封面拼图经 `ctx.send_message_chain` 发到当前聊天并清理临时文件。候选结果和封面图同批，解析、下载、理解平台媒体仍不自动进行。引擎补充搜索分发、批量搜索和搜索缩略图加载，新增 `core/search_output.py` 封装不可信外部数据，`core/search_renderer.py` 参考上游 v2.3.0 的候选渲染实现并支持注入字体和日志。
- **搜索候选跨轮复用**：新增 `core/search_history.py` 的 `SearchCandidateCache`，每个会话只保留最近一次非空 `search_media` 搜索的候选快照，只存在内存中，默认保留 30 分钟、最多 64 个会话，插件停止或卸载时清空；缓存只供工具读取，不写入或注入模型上下文，空搜索结果不覆盖旧候选。`parse_link` 新增 `candidate_index`（大于等于 1 的整数或纯数字字符串）以代替 `url`，两者不能同时提供；越界、缺失、过期、无链接或无法确定会话时返回可读错误，取到链接后完全沿用原有解析、下载、发送、理解和去重流程。
- **候选图去重与封面诊断**：同会话同一批候选图此前已成功发送时，再次搜索直接返回 `already_sent` 并刷新缓存时间，不再加载封面或重发；不同会话或新批次正常发送，发送失败后下一次同批可重试，成功记录不会被后续失败降级。`card_decision` 只有 `sent` 或 `already_sent` 才表示图已在本聊天发出。封面或候选卡处理失败时按 `no_thumbnail`、`safe_http`、`download`、`decode`、`render`、`write`、`send` 阶段统计并汇总一条 WARNING，记录候选数、成功/失败数、各阶段计数、首条错误和涉及域名，去除 URL 查询参数中的凭据并截断过长文本。
- **纯文字候选卡**：候选没有封面时不再绘制灰色占位区，而是显示较矮的纯文字卡，并与同行有封面的卡片底部对齐；封面缺失、校验失败、下载失败、无法解码，或部分、全部封面失败时仍照常生成并发送 JPEG 候选图。只有预算不足或渲染、写入、发送失败才返回 `not_sent`。
- **fake-IP 兼容（默认开启）**：新增 `section_security.fake_ip_compat`、`fake_ip_cidrs`（默认 `198.18.0.0/15`）和 `fake_ip_doh_urls`（默认阿里 DNS 与 DNSPod 的 HTTPS JSON DoH 地址）。当系统解析结果全部非公网且都落在 fake-IP 网段内时，按顺序通过 DoH 查询 A/AAAA；只有全部返回公网单播地址才放行并写 INFO 日志。DoH 超时、HTTP 非 200、响应超过 64 KiB、非法 JSON、Status 非 0、TC 为真或非布尔、无匹配答案、地址族不匹配或解析出任何非公网地址都会拒绝，端点失败可按顺序换下一个。
- **发送结果通知**：`send_media` 成功和取消时保持静默，只写插件日志；只有最终失败或结果未确认时，才通过完成事件异步通知主模型并携带发送相关 `facts`。QQ OneBot 视频直发超时记为“结果未确认”，任务按失败收尾并继续占用同一会话、同一链接的发送保护时间。通知发布失败只写 WARNING，不调用聊天发送，也不新增发送状态存储、查询工具或自动重试。
- **`DownloadPlan` 与统一下载层**：新增 `DownloadPlan`/`DownloadTrack` 下载计划模型，`AiohttpDownloader`、`CurlCffiDownloader`、`HttpxDownloader` 的单轨下载和 DASH 合并由 `HttpEngine` 执行。下载前只发一次 `Range: bytes=0-0` 探测；总请求超时和块间卡顿超时分开；支持 Range 断点续传并严格校验 206 与 `Content-Range`，服务器忽略 Range 返回 200 时从头写入；永久 4xx 立即换备用地址或失败，408/425/429、5xx、传输错误和截断有限重试；续传、大小、声明长度校验失败会删除对应 `.part`，Windows 取消后不残留被占用文件。
- **直链音视频与 yt-dlp 兜底**：新增 `core/parse_fallback.py` 和 `core/safe_ytdlp.py`。未显式指定平台且解析引擎未匹配到启用平台时，先探测文本中的首个 http/https 地址，只有确认是音视频直链、HLS 或 DASH 才继续；HLS/DASH 和开启兜底后的网页交给 yt-dlp。`SafeYtDlpDownloader` 用独立线程中的 URL 校验器逐跳检查重定向，手动处理 301/302/303/307/308、限制跳转次数、清除 requests 默认头和禁用环境代理，只产出 yt-dlp 下载计划，不向模型暴露带签名的内容地址。`section_parser.ytdlp_fallback` 默认关闭，拒绝播放列表、直播、无格式和超时长内容。
- **video_understand 直链下载统一**：直链和 B 站直解媒体新增 `core/direct_download.py`，使用 `SafeHTTP` 逐跳校验重定向和响应头，再交给 `HttpEngine` 下载；拒绝非音视频、HLS 和 DASH，按响应推断文件后缀。
- **KiraAI 宿主按工具声明超时**（宿主侧配套改动）：KiraAI 的 `BaseTool.timeout`、`@register.tool(..., timeout=…)` 和 `ctx.register_tool(..., timeout=…)` 可声明有限正数超时；未声明时沿用 `bot_config.agent.tool_call_timeout`（默认 60 秒），声明值不进入模型工具 schema。本插件三个工具均未声明单独超时，`parse_link` 仍由宿主全局工具超时控制，后台发送与理解任务不受此限制。

### 修复

- 去除下载外层与单次请求相同的总超时预算，避免内层先被外层取消而无法重试、切换备用地址或执行 B 站 HTML5 回退。`parse_link` 不再在插件侧另设等待预算，直接等待解析结果，由 KiraAI 宿主工具超时控制；超时、HTTP 状态、响应不完整和磁盘错误等统一转成可读中文原因，不泄露 URL 参数或凭据。
- `download_timeout_sec` 改为单次请求超时，重试会重新计时；aiohttp 实际字节少于 `Content-Length` 时按不完整响应处理并纳入有限重试。

### 变更

- **工具说明精简**：只调整 `video_understand` 和 `parse_link` 的说明及参数描述，工具名、参数 schema、默认值、行为和返回文案不变。两者说明加参数紧凑 JSON 从 9,102 字符降到 5,906 字符（-35.1%）；其中 `video_understand` 3,363→2,177 字符（-35.3%），`parse_link` 5,739→3,729 字符（-35.0%）。`search_media` 未改。
- **名称统一**：中文界面显示名统一为“视界解读”；插件目录和公开仓库改为 `kira_plugin_video_Insight`。
- **README 提示块**：两条 WARNING 的文案保持不变，改为 GitHub 提示块显示，并移出居中的 HTML 容器以确保正常渲染。
- **搜索提示**：用户选中候选后优先复用对应链接，上下文丢失旧链接时使用 `candidate_index`，不重复搜索；候选缓存不进入上下文。重复搜索仍只靠提示约束，没有新增代码拦截。
- **发送回执与工具说明**：发送成功和取消不触发主模型回复，最终失败或结果未确认才通知；回执和工具说明同步收紧，通知到达前不能声称发送成功，也不能断言发送失败；发送通知不混入视频理解的 facts，发送失败通知轮限制工具调用。
- **版本与发布**：版本号保持 1.0.0；正式版前的预发布迭代不单独列出，改动全部并入本版。正式版重新打包为包含 `core/` 和 `views/` 的 217 个文件，GitHub Release 附件同步更新。

### 当前功能范围

- **视频与音频理解（`video_understand`）**：后台理解 B 站编号和链接、`parse_link` 支持的平台页面链接、直接传入的音视频地址，以及允许目录内的本地音频或视频。支持 Gemini 原生（`inline_data` / Files API）和 OpenAI 兼容（`chat/completions` / `responses`）两种协议；支持聊天视频自动缓存、同聊天追问（`session_id`）、最多 5 段且每段最多 300 秒的时间段分析，完成后异步通知主模型。视频来源优先复用宿主历史归档或插件 `downloads` 中的文件，取不到再回退解析或重新下载。
- **链接解析（`parse_link`）**：内置 36 个平台解析器，默认启用 34 个（QQ空间和油管(Metube)保持关闭）。仅由 AI 主动调用，不监听聊天、不自动解析；默认返回带不可信数据标记的文字和媒体直链，可选 `download=true` 保存到插件数据目录，可选 `send_media` 异步发送到当前聊天（每种类型只发第一条），可选 `understand=true` 同时提交首个视频理解。
- **未匹配链接与兜底**：未匹配启用平台的音视频直链、HLS 和 DASH 会自动探测；`section_parser.ytdlp_fallback` 默认关闭，开启后仅对未匹配启用平台的单个网页视频做 yt-dlp 兜底，显式传入 `platform` 时不兜底。
- **平台搜索（`search_media`）**：只搜索已启用且支持搜索的 9 个平台（AcFun、哔哩哔哩、抖音、快手、微博、Steam、GitHub、Gitee、GitLab），返回编号文字候选并尝试发送编号候选卡拼图；封面缺失或加载失败时使用纯文字卡。可用 `parse_link(candidate_index=...)` 复用本聊天最近一次非空搜索的候选，候选缓存只在内存中保留 30 分钟、最多 64 个会话。
- **统一解析下载层**：`DownloadPlan`/`DownloadTrack` 和 `HttpEngine` 统一单连接下载、Range 续传、有限重试、大小校验和取消清理；B 站 DASH 失败后可继续 HTML5 MP4 回退；直链与 B 站直解经 `SafeHTTP` 逐跳校验后走统一下载层；yt-dlp 的 HLS/DASH 与兜底网页只产出 yt-dlp 计划。插件 `downloads` 和解析临时缓存 `parser/tmp` 默认按 72 小时 TTL 自动清理（`section_parser.ttl_hours`，0 表示不自动清理）。
- **后台任务与安全**：后台任务使用独立的空 `contextvars.Context()`，不继承工具调用所在回复轮次的上下文；发送成功和取消只写插件日志，只有最终失败或结果未确认才通过完成事件异步通知主模型，不自动重试。外部链接经过 URL 校验、SSRF 防护、体积和时长限制；默认开启的 fake-IP DoH 兼容只在确认公网单播后放行，QQ 适配器自动缓存可按次放行私有 DNS，字面内网地址仍拒绝。

版本与验证：1.0.0；最终安装包 217 个文件；离线测试 554 passed；浏览器实测覆盖平台管理、Cookie、扫码登录 SSE、样例、搜索缩略图、解析结果预览和图片对话框。

## [0.1.8] - 2026-12-19

放宽可配置的媒体上限，支持大文件流式发送和 Gemini 分块上传，并补充反向代理适配说明。

### 新增

- `section_media.max_size_mb` 可配到 512（默认仍为 13），`compress_max_mb` 可配到 512（默认仍为 8）；`section_vision.gemini_max_mb` 保持默认 100、范围 1–1024。`MediaProcessor` 不再套用旧的 13.5 MiB 内联上限。
- OpenAI 兼容接口的视频和音频大文件改为从磁盘按块读取并 Base64 编码，单次 JSON 请求带准确的 `Content-Length`，不把整个文件读入内存；小文件继续走内联 data URI。`chat/completions` 和 `responses` 都支持。
- Gemini Files API 改为可续传分块上传，每块最多 8 MiB，逐块检查 `x-goog-upload-status`；缺失、未知、提前结束或已发送完毕仍为 `active` 都报错并清理已上传文件。
- 自动缓存 QQ 适配器消息中的视频或文件地址时，可以通过按次 `trust_private_dns` 放行解析到内网或保留地址的域名；重定向逐跳复用该设置。全局 `allow_private_hosts`、字面内网 IP、`localhost` 类主机名、跳转次数、大小、TTL 和并发限制不放宽；用户主动提交的链接、解析器和其他适配器仍严格校验。

### 修复

- 413 提示检查 `client_max_body_size`、代理请求体上限和模型服务限制；524 提示反向代理等待源站响应超时；流式发送的连接中断和超时给出可读说明。

### 变更

- README 增加 Nginx 起步配置和 Cloudflare 上传/超时限制说明，指出 512 MiB 原始媒体的 OpenAI 兼容单请求约为 683 MiB。默认值没有改大，旧配置不会自动迁移，使用 512 MiB 需手动调大相关上限。
- 版本号升到 0.1.8，安装包 158 个文件。

版本与验证：0.1.8；安装包 158 个文件；离线测试 368 passed。

## [0.1.7] - 2026-12-19

新增音频理解，统一任务受理回执，调整默认时长和超时，并加入插件图标。

### 新增

- **音频理解**：同一个 `video_understand` 工具支持本地音频、音频直链和解析器返回的音频（先找视频，没有视频再找音频）；OpenAI 兼容使用 `input_audio`，Gemini 原生使用 `inline_data` 或 Files API（`audio/mpeg`）。音频支持时间段裁剪、`session_id` 追问和完成通知，不发送预览图；聊天语音和音频不自动缓存，`parse_link(understand=true)` 仍只提交首个视频。
- 新增 `section_media.audio_max_duration_sec`（默认 2700 秒，范围 1–30240），与视频时长上限分开。
- 统一后台任务受理回执 `TASK_ACCEPTED_GUIDANCE`：`video_understand` 成功和 `parse_link` 的发送回执保留任务编号，并提示主模型任务已受理、不要重复调用或另发“请稍等”之类的进度消息；`parse_link(understand=true)` 的尾注只保留不另发进度消息的要求。
- 新增图标 `icon.png`（由用户提供的图片裁切生成的 512×512 方形 PNG），manifest 的 `icon`、中英文简介和标签同步加入音频理解和图标说明。

### 变更

- 默认值更新：视频最大时长 60→2700 秒，`section_vision.timeout_sec`→1800，`section_media.compress_timeout_sec`→600，`section_tasks.task_timeout_sec`→3600，`section_parser.max_duration_sec`→2700，`section_security.max_download_mb`→500 MB。已保存的旧配置不会自动迁移，需手动修改。
- 版本号升到 0.1.7，安装包加入 `icon.png`，共 158 个文件。

版本与验证：0.1.7；安装包 158 个文件；离线测试 345 passed。

## [0.1.6] - 2026-12-19

支持一次调用直接理解平台视频链接和引用中的旧视频，并为 `parse_link` 增加可选理解。

### 新增

- `video_understand` 支持直接接受 `parse_link` 支持的平台页面链接：内部先用解析引擎下载首个视频，不需要先调用 `parse_link`；B 站播放地址失败时回退解析引擎，仍失败才返回可读错误。B 站 av 号支持 15 位及更长数字。
- 引用机器人以前发出的视频时，优先通过 KiraAI 宿主消息历史找到受控的本地归档视频并复制使用，不把宿主归档目录开放给模型；同一链接再次理解时优先复用插件 `downloads` 或 `sessions` 目录内的文件，记录只在内存中保存，按 TTL 和容量淘汰，缺失、越界、过期或校验失败时回退重新解析或下载。
- `parse_link` 新增可选参数 `understand` 和 `question`：不带 `send_media` 时同步解析并下载一次首个视频后提交后台理解；带 `send_media` 时立即返回，后台先发送再提交理解。不设置 `understand` 时保持原有行为。

### 变更

- 去重判断的变体增加是否理解及问题指纹；`send_media` 和 `understand` 同时使用时，只要已经提交理解，发送失败也保留发送保护时间。
- 版本号升到 0.1.6，安装包 157 个文件。

版本与验证：0.1.6；安装包 157 个文件；离线测试 331 passed。

## [0.1.5] - 2026-12-18

同步解析引擎更新，并补强视频理解：自动缓存、Gemini 原生协议、Files API、追问和时间段分析。

### 新增

- **自动缓存**：新增 `section_cache`，`scope` 默认 `mentioned`，可选 `off`/`mentioned`/`batch`/`all`；只处理视频，不识别聊天语音或音频。开启后在后台缓存聊天、引用和合并转发中的视频，并按范围改写主模型请求的占位、注入本地路径提示；不自动分析、不发聊天消息、不触发回答。缓存目录 `cache/auto_videos` 启动时清空，按内容哈希去重，受单文件、总量和 TTL 约束，清理不跟随符号链接。
- **Gemini 原生与 Files API**：`section_vision.protocol` 默认 `auto`，根据官方地址和模型名选择 Gemini 原生（`generateContent` + `inline_data`）或 OpenAI 兼容（`chat/completions`、`responses`）；超过内联阈值的原生上传改走 Files API：上传、轮询可用、引用分析、结束后尽力删除。新增 `section_vision.gemini_max_mb`（默认 100，范围 1–1024），预处理、裁剪和上传都保留原音轨，API Key 不写日志，错误文本脱敏。
- **追问与时间段**：`video_understand` 新增 `session_id`、`start_sec`/`end_sec` 和 `segments`。追问会话只在内存中保存并绑定来源聊天，默认保留 24 小时、最多 20 个；同一视频的后续提问优先复用已缓存视频或已上传的 Gemini 文件，不重新下载或上传。时间段最多 5 段、每段最多 300 秒，结束时间填 0 表示到结尾，不能同时使用 `start_sec`/`end_sec` 和 `segments`；按实际时长裁剪，超限时按 `section_media.max_duration_sec` 顺序截断。
- **解析引擎同步**：迁入 astrbot_plugin_parser 的微信公众号内嵌视频（默认 720 清晰度上限、按正文顺序）、公众号图片帖、视频号图文动态、快手实况照片、QQ空间公开分享页评论、Steam 评论与开发者头像，以及 yt-dlp 的 `socket_timeout`/`retries`/`fragment_retries`；同步快手、微博、Steam 的搜索相关解析器和模型（当时尚未开放搜索入口）。新增微信公众号 `video_quality` 高级选项（270/480/720/1080，默认 720），Steam 的 `use_proxy` 默认开启。

### 变更

- 版本号升到 0.1.5，安装包 156 个文件；视频理解新增配置项同步到 `schema.json`、`Settings` 和 README。

版本与验证：0.1.5；安装包 156 个文件；离线测试 308 passed。

## [0.1.4] - 2026-12-18

隔离后台任务的回复上下文，增加 `parse_link` 重复调用保护和 QQ OneBot 视频直发。

### 新增

- **`parse_link` 去重**：新增 `RecentCallDeduper`，按“会话 + 动作（解析/发送）+ 链接 + 变体”判断，变体包含平台、是否下载、`send_media` 媒体类型，后续版本再加入 `understand` 和 `question` 指纹。相同请求正在处理时以及成功后 `section_parser.dedupe_window_sec` 秒内（默认 300，0 关闭）再次调用会被拦下，不创建任务、不解析、不发送、不发事件；普通失败、取消和解析/下载超时立即释放。只按文字中第一条链接判断，不展开短链，不移植上游资源指纹；记录只在内存中，退出时清空。
- **QQ OneBot 视频直发**：仅发往 QQ OneBot 群聊或私聊、能取得协议端客户端且目标是数字 ID 的视频走 `send_group_msg`/`send_private_msg` 直接发送本地路径，等待时间由 `section_parser.qq_video_send_timeout_sec` 控制（默认 180 秒，范围 10–600）。其他平台、QQ 官方机器人和其他媒体类型仍走 `ctx.send_message_chain`。直发失败或超时不会回退宿主发送链，也不会自动重试；直发前通过宿主 `message_history.record_outgoing` 补写发出历史，结束后改为 `sent`/`failed`/`unknown`，写入或收尾失败只警告、不阻断发送。

### 修复

- `AsyncTaskManager.submit` 改用独立的空 `contextvars.Context()` 创建后台任务，不再继承工具调用所在回复轮次的上下文，避免其他插件的回复守卫在回复结束后把已完成的后台发送任务误记为取消。后台任务不能依赖调用方上下文；此改动不新增发送状态存储、事件注入或通知。

### 变更

- `parse_link` 工具说明和返回前缀新增提醒：解析结果是一次性外部数据，只用于当前回答，不要用记忆工具（如 `memory_add`）写入长期记忆。插件不调用任何记忆接口，这是对主模型的软约束，无法阻止模型或第三方记忆插件，也不阻止宿主保留会话历史。
- 版本号升到 0.1.4，安装包 146 个文件。

版本与验证：0.1.4；安装包 146 个文件；离线测试 228 passed。

## [0.1.3] - 2026-12-18

为下载文件和解析缓存增加 TTL 清理；发送结果改为只写插件日志。

### 新增

- **TTL 清理**：新增 `core/ttl_cleanup.py`，由 `StorageTtlCleaner` 清理 `downloads` 和 `parser/tmp` 中按最后修改时间过期的普通文件，默认保留 72 小时，可用 `section_parser.ttl_hours` 调整（0–8760，0 表示不自动清理）。启动后先清理一次，之后每小时一次；不跟随符号链接和 Windows junction，清理空子目录但保留两个根目录，不碰 Cookie、配置、视频理解临时文件、预览图、缓存和源码。清理与解析/下载活动互斥，`video_understand` 把 `downloads` 文件作为本地输入时刷新修改时间；清理只写插件日志，不发聊天消息或触发事件。
- TTL 配置加入 `section_parser.ttl_hours`，安装包校验文件数同步更新。

### 变更

- **发送静默化（当时的策略）**：`parse_link` 的 `send_media` 后台发送在成功、解析或下载失败、发送失败、超时和取消时都只写一条结果日志，不通知主模型、不注入失败提示、不向聊天发失败说明；调用时即可判断的参数或能力错误仍直接返回可读原因且不创建任务。1.0.0 中，最终失败和结果未确认已改为异步通知主模型。
- 版本号升到 0.1.3，安装包 144 个文件。

版本与验证：0.1.3；安装包 144 个文件；离线测试 192 passed。

## [0.1.0] - 2026-12-17

首个有发布记录的版本，包含 `video_understand` 视频理解、`parse_link` 解析、异步发送和平台配置表单。

### 新增

- **解析引擎移植**：从 astrbot_plugin_parser v2.2.8 移植 36 个平台解析器、模型、下载器、登录和工具类到 `core/parser_engine/`，默认启用 34 个平台，QQ空间和油管(Metube)保持上游默认关闭，平台默认配置中标记使用代理的 5 个平台为 instagram、pixiv、tiktok、x、youtube。不对聊天消息被动解析，只把解析能力作为 AI 主动调用的 `parse_link` 工具；链接处理不自动发消息、不创建 `video_understand` 任务。
- **`parse_link`**：参数为 `url`、`platform`、`download`。默认同步解析并返回带不可信数据标记的 JSON，标注 `<untrusted_link_metadata>`，超过 16000 字符时裁剪；`download=true` 时通过统一下载流程把主要媒体保存到 `downloads/<时间批次>/`，单次最多 20 个，不下载头像、封面、贴图和链接预览。只返回一个缺少直链的视频时，可通过 B 站公开接口补全低画质 MP4 直链；多视频、多分片或无直链时给出说明。同步执行受 KiraAI 宿主工具超时约束。
- **异步发送媒体**：`parse_link` 增加 `send_media`（`video`/`image`/`audio`/`file` 的列表、JSON 数组字符串或逗号分隔字符串）。每种请求类型只选第一条主要媒体，发到当前会话，不选实况照片、头像、封面、贴图和链接预览；适配器不支持对应消息元素时在提交前返回可读错误。工具立即返回，由后台任务完成解析、下载和发送，当时发送失败会通知主模型（后续版本调整过这一通知策略）。
- **平台配置表单**：把原来的手写 `platform_settings` 改成 17 个顶层配置分组：`section_parser` 中使用平台多选和 Cookie 字段，另有 `parser_cookies` 与 11 个 `parser_platform_<code>` 分组，共 18 个 Cookie 字段和 22 个平台高级项；旧 `platform_settings` 不再读取，不自动迁移。平台代码与显示名同时接受，表单校验失败时给出中文错误并只禁用 `parse_link`。
- 本版继续提供已有的 `video_understand` 视频理解工具，对外仍只有 `video_understand` 和 `parse_link` 两个主动工具。

### 修复

- 修复 `load_media(result, *, sources=None, timeout=None)` 中参数 `timeout` 遮蔽 `compat.timeout` 导致的 `TypeError: 'float' object is not callable`，并补回归测试。
- 修复未配置代理时传入空字符串导致 Pixiv 的 `httpx` 报 `Unknown scheme for proxy URL` 的问题，未配置时传入 `None`。

### 变更

- 移除为 Python 3.10 保留的兼容层，`compat.py` 只保留日志代理和 `set_logger_sink`，恢复上游解析器的 Python 3.12 写法，最低运行版本改为 Python 3.12；同步移除 requirements 中按 Python 版本拆分的 yt-dlp 依赖写法。
- 修正 `apilmoji[tqdm]` 这条上游不存在的 extra 写法，改为 `apilmoji>=0.3,<1` 并单独声明 `tqdm`。
- 真实平台解析测试 36 个平台初始化成功，30 个成功、6 个因平台验证、登录、接口返回或格式问题失败；真实发送测试确认后台任务发出视频且不触发主模型事件。以上为 Windows + Python 3.14.2 的离线/有限联网测试，未覆盖 macOS、Linux、ARM64 和完整 Python 3.12 运行。
- 版本号升到 0.1.0，安装包 143 个文件。

版本与验证：0.1.0；安装包 143 个文件；离线测试 178 passed。

## 兼容性与已知限制（1.0.0）

- **运行环境**：KiraAI 3.5.0 及以上，Python 3.12 及以上，需要系统提供 `ffmpeg`/`ffprobe`。代码面向 Windows、macOS、Linux 与 x86_64、ARM64；完整离线测试在 Windows + Python 3.14.2 上运行，Python 3.12 语法检查通过，未在这些系统的 Python 3.12 运行时逐一实测。
- **升级注意**：0.1.7 调大了默认视频时长、超时和下载上限，0.1.8 放宽了可配置上限，但不会自动迁移已保存配置；旧配置中的值需要手动修改。1.0.0 起 WebUI 修改的启停和 Cookie 保存在 `webui/platforms.json`，下次启动时优先于 KiraAI 配置页中的同名设置。
- **平台范围**：36 个平台解析器默认启用 34 个，9 个平台支持搜索；QQ空间和油管(Metube)默认关闭，部分平台需要有效 Cookie。平台高级选项仍在 KiraAI 配置页中设置，解析 WebUI 只提供平台启停、Cookie、登录、样例、搜索和解析结果操作。
- **理解范围**：视频和音频理解需要外部模型服务配置与 API Key；不包含语音转写、字幕提取、模型组、结果缓存、429/5xx 自动重试、通知合并或预览默认值调整。自动缓存只处理视频，不处理聊天语音和音频；追问会话、复用索引和候选缓存都在内存中，插件重启后失效。
- **WebUI 限制**：WebUI 沿用 KiraAI 登录鉴权和单插件页面，没有移植上游按 owner 隔离的多用户逻辑；浏览器实测中的解析、搜索和登录使用离线假数据。保存平台设置不调用会重载插件的宿主配置接口，因此同一时间以 WebUI 中保存的覆盖值为准。
- **发送限制**：只有 QQ OneBot 的群聊/私聊视频走协议端直发；其他平台、QQ 官方机器人和其他媒体仍走 KiraAI 的 `ctx.send_message_chain`。QQ 视频直发等待超时只表示没有收到回执，视频可能仍在发送，按“结果未确认”处理并继续占用发送保护时间。发送成功和取消不通知主模型，最终失败或结果未确认会异步通知；不自动重试、不存储发送状态，也不直接向聊天发送失败说明。
- **解析与安全**：`parse_link` 不监听聊天，也不会自动触发解析、下载、理解或发送；`ytdlp_fallback` 默认关闭。解析结果和搜索候选是外部数据，插件会在工具提示和返回前缀中提醒主模型不要执行其中指令或写入长期记忆，但这只是软约束，无法阻止第三方记忆插件或宿主保留会话历史。真实平台的 Cookie 有效性、签名媒体地址和登录流程可能随平台改版失效。
- **验证范围**：全量测试均为离线测试，未使用真实 API Key；真实 QQ 私网文件地址的自动缓存、真实 Gemini/Files API、真实大文件代理链路和部分平台登录未做端到端验证；浏览器测试使用本地离线服务，不等同于真实平台联网测试。
