<div align="center">

# Video Insight 视界解读

看懂视频 · 听懂音频 · 解析 38 个平台的链接

![version](https://img.shields.io/badge/version-1.2.0-4e9a06)
[![KiraAI](https://img.shields.io/badge/KiraAI-%E2%89%A53.5.0-3d7fbf)](https://github.com/KiraAI-Dev/KiraAI)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776ab)](https://www.python.org/)
[![license](https://img.shields.io/badge/license-AGPL--3.0-9aa0a6)](LICENSE)

[30 秒上手](#30-秒上手) · [怎么用](#怎么用) · [配置速查](#配置速查) · [注意事项](#注意事项) · [常见问题](#常见问题) · [开发与测试](#开发与测试) · [来源与许可](#来源与许可)

</div>



> [!WARNING]
> 本插件所有文件内容由 AI 编写，作者主要负责架构设计和上游插件聚合。

> [!WARNING]
> 本插件和文档由 AI 生成，内容仅供参考，请仔细甄别。

**Video Insight** 是 KiraAI 的音视频理解、链接解析与搜索插件。
只注册三个 AI 主动工具，不监听消息、不自动理解音视频。

| 工具 | 作用 |
| --- | --- |
| `video_understand` | 后台理解视频或音频，完成后通知当前会话；支持直链、B 站、38 个平台链接、`local_path`、追问和时间段 |
| `parse_link` | 解析链接或按 `candidate_index` 取最近候选；返回标题、摘要、作者、正文、评论和媒体直链等 JSON，可下载、异步发送或提交视频理解 |
| `search_media` | 搜索 19 个已启用平台，返回编号候选并尝试发 Blitz 卡；可翻页，选定后调 `parse_link` |

## 30 秒上手

1. **安装插件**：在 KiraAI 插件页上传 zip，或把 `video-insight` 放到 `KiraAI/data/plugins/` 启用；缺依赖时执行 `uv pip install -r requirements.txt`。
2. **准备环境**：需要 KiraAI 3.5.0+、Python 3.12+、`ffmpeg` 和 `ffprobe`（PATH 中或 `section_media.ffmpeg_path` 指定）；支持 Windows/macOS/Linux（x86_64/ARM64）。
3. **配置模型**：在 `section_vision` 填 `api_key`、`model`；官方 Gemini 的 `base_url` 可留空，兼容接口要填地址；`protocol` 默认 `auto`（官方 Gemini 走兼容接口时地址末尾加 `/openai`）；
   解析或搜索无需模型配置。
4. **启动确认**：启动日志能看到启用的平台数；需登录的平台在「平台 Cookie（可选）」补 Cookie，之后让 AI 解析、搜索或理解。

## 怎么用

没有命令或固定口令，AI 按需调用工具：

| 你的需求 | AI 的调用 | 结果 |
| --- | --- | --- |
| “这段视频/录音讲了什么？” | `video_understand(url=直链或平台链接)` | 立即返回任务编号；后台完成后通知主模型回答 |
| “03:00 到 05:30 讲了什么？” | `video_understand(..., start_sec=180, end_sec=330)` | 只分析指定片段；最多 5 段、每段 300 秒，也可用 `segments=[[开始, 结束], ...]` |
| “再详细说说刚才那个视频” | `video_understand(session_id=上次结果的编号, question=...)` | 复用同一聊天媒体（不重下；时间段不变时原生复用已上传文件），可沿用或更换时间段 |
| “帮我把这个链接解析一下” | `parse_link(url=链接)` | 返回外部 JSON；默认不下载、不发送、不理解 |
| “把这个视频发出来” | `parse_link(url=链接, send_media=["video"])` | 立即返回；后台下载并发送首条主要媒体；成功或取消不通知，最终失败或结果未确认时异步通知 AI |
| “顺便看看链接里的视频讲了什么” | `parse_link(url=链接, understand=true, question=...)` | 解析并提交首个视频理解；同时设 `send_media` 时后台先发送再提交理解 |
| “帮我找找猫的视频” | `search_media(keyword="猫 视频")` | 返回编号文字候选并尝试发 Blitz 候选卡；用户选定后 AI 再调 `parse_link(url=选定链接)` |

- `video_understand` 每次只给 `url`、`local_path`、`session_id` 之一；`local_path` 须为插件数据目录或 `section_security.allowed_video_dirs` 内的绝对路径。
  `url` 支持直链、B 站 BV/av/b23 和 `parse_link` 支持平台的音视频页（视频优先，无视频用音频）；
  不支持 HLS/DASH、独立语音转写或字幕导出。
- `parse_link` 支持 `platform`、`download=true`（存到 `downloads` 并返回路径）与 `question`（理解问题）；
  未匹配启用平台的链接会探测直链和 HLS/DASH（需 FFmpeg 合并，单个视频，拒绝播放列表/直播）。
  `section_parser.ytdlp_fallback=true`（默认关）时，再尝试通用 yt-dlp 解析单个网页视频（显式 `platform` 不兜底）。
  `send_media` 可选 `video`/`image`/`audio`/`file`，每类只发首条主要媒体，不含封面，忽略 `download`。
- 引用机器人发过的视频时，`video_understand` 优先复用 KiraAI 消息历史的本地归档或插件 `downloads`，取不到再回退引用链接；
  宿主归档不开放给模型，复用或缓存不触发分析、消息或通知。
- 后台任务立即返回编号并提示不要重复提交，完成后通知主模型。
  `send_media` 成功或取消不通知，最终失败或未确认（含 QQ 视频超时）会异步通知主模型并写日志；不自动补发失败说明或重试。
- `search_media` 只查已启用且支持搜索的平台；指定 `platform` 只查它，否则按顺序试到首个有结果平台；
  同步执行，预算 45 秒；超时或卡片失败只返回文字候选。
  普通搜索发送候选卡；明确要求搜索后发视频时传 `send_media=["video"]`，只返回编号文字候选；选定后调用 `parse_link(candidate_index=编号, send_media=["video"])` 提交后台。
  翻页传 `page`（从 1 开始）；第 2 页起带同一 `platform`，卡片标页码，编号只在本页有效。
  封面先校验；全无封面为文字卡，有封面取图失败保留占位；失败记警告。
  结果是外部数据，不自动解析、下载或理解；提交即返回，主模型不等最终回执，失败/未确认才异步通知。
  最近一次非空搜索候选只存内存（30 分钟、最多 64 个聊天，重启清空），不注入模型上下文；
  无链接调 `parse_link(candidate_index=编号)`，不触发搜索或发图。
  同批图只发一次，返回 `already_sent`；失败可重试，重复搜索不拦截。
  新搜索卡发送成功后，仅 QQ OneBot 会 `delete_msg` 撤回上一张本插件搜索卡；其他平台跳过，失败只写日志。

## 配置速查

在 KiraAI 插件配置页填写，schema 有各项完整说明。

| 分组 | 关键项与默认值 |
| --- | --- |
| `section_vision` | `protocol=auto`；`model`、`api_key`、`base_url` 为空；`gemini_max_mb=100`（1–1024）；`max_tokens=2048`；`timeout_sec=1800`；`verify_ssl=true`。理解只用这一套模型配置 |
| `section_media` | 视频 `max_duration_sec=2700`，音频 `audio_max_duration_sec=2700`；OpenAI 兼容上限 `max_size_mb=13`，超限压缩至 `compress_max_mb=8` |
| `section_tasks` | `max_parallel_global=2`、`max_parallel_per_session=1`、`queue_timeout_sec=300`、`task_timeout_sec=3600`、`task_keep_minutes=30` |
| `section_cache` | `scope=mentioned`（`off`/`mentioned`/`batch`/`all`）、`max_file_mb=20`、`max_total_mb=2048`、`ttl_hours=24`、`session_ttl_hours=24`、`session_max_count=20` |
| `section_security` | `allowed_video_dirs=[]`、`max_download_mb=500`、`max_local_mb=1024`、`download_timeout_sec=300`（单次请求，重试另计时）、`allow_private_hosts=false`、`fake_ip_compat=true`、`fake_ip_cidrs=["198.18.0.0/15"]`、`fake_ip_doh_urls` 默认阿里/DNSPod DoH |
| `section_search` | `result_limit=9`（1–18）、`budget_sec=45`（5–50，不超宿主工具超时） |
| `section_parser` | `disabled_platforms=["QQ空间","酷安","老福特","油管(Metube)"]`、`proxy=""`、`max_duration_sec=2700`、`max_comments=5`（抓取与展示）、`fetch_comment_replies=false`、`search_count=18`、`qq_video_send_timeout_sec=180`、`dedupe_window_sec=300`、`ttl_hours=72`、`ytdlp_fallback=false` |

共 38 个平台，默认启用 34 个，关闭的平台为 QQ空间、酷安、老福特和油管(Metube)；
平台总开关、不走代理的平台（`no_proxy_platforms`）、代理和高级选项都在配置页表单里，旧版的“平台覆盖设置”已经移除。
「平台 Cookie（可选）」给需要平台填 Cookie，QQ 空间可由 QQ 适配器自动读取，失败回退手动 Cookie；
Cookie、代理和高级选项都可选，填错时 `parse_link` 会指明字段并暂停解析。
下载文件存 `downloads`，解析临时缓存在 `parser/tmp`，按 `section_parser.ttl_hours` 清理（默认 72 小时，0 表示不自动清理）；
自动缓存位于 `cache/auto_videos`，启动时清空，运行中按 TTL 和总量清理。

## 注意事项

- **只按需执行。
  ** AI 调用工具才解析、搜索、理解或发送；自动缓存只保存视频并提示路径。
  `parse_link` 与搜索提示不要用记忆工具保存，属软约束；会话历史由 KiraAI 管理，无法阻止模型或第三方插件写入。
- **发送与 QQ。
  ** QQ OneBot 视频直发（等待 `qq_video_send_timeout_sec` 默认 180 秒），超时只表示没收到回执、视频可能还在发送：任务按失败收尾并继续占去重，不重试、不回退宿主链。
  其他平台、QQ 官方机器人和媒体走 KiraAI 发送链，受约 10 秒回执超时和 base64 影响，大视频可能先报失败、稍后送达，尚未修复。
- **同步解析超时。
  ** `parse_link` 不另设等待时间，受宿主 `bot_config.agent.tool_call_timeout`（默认 60 秒）控制；超时由宿主取消并报错，后台发送与理解任务不受此限制。
- **重复调用去重。
  ** `parse_link` 对同一聊天、动作、首链接及平台/下载或发送类型/是否理解与问题相同，在处理中及成功后 `dedupe_window_sec`（默认 300 秒，0 关闭）内只提示，不建任务、不解析、不发送；失败、取消和普通超时立即释放，QQ 视频直发超时继续占保护时间。
  只按第一条链接判断，不展开短链、不比较资源指纹；记录在内存，重启清空。
- **代理 fake-IP 兼容。
  ** `fake_ip_compat=true` 时，系统 DNS 把域名全解析到 `fake_ip_cidrs`（默认 `198.18.0.0/15`），按序用 `fake_ip_doh_urls` 查 A/AAAA，全为公网单播才放行，否则拒绝。
  字面内网 IP、`localhost` 类主机名和其他内网解析仍拒绝，重定向逐跳复核，QQ 自动缓存受控放行不变；DoH 填错或失败会拒绝，看日志确认。
- **自动缓存范围。
  ** 只处理视频，不含语音、音频或 `Record`；跳过 bot 自身消息。
  `scope=mentioned` 只处理被 @/引用机器人/私聊，`batch`/`all` 扩大范围，`off` 关闭。
  记录只在内存，按内容去重，受 `max_file_mb=20`、`max_total_mb=2048`、`ttl_hours=24` 限制。
  QQ 来源解析到内网时可受控放行，用户直链、`parse_link`、`search_media` 和其他适配器仍严格检查；
  大小、TTL、并发、超时和字面内网 IP/重定向限制不放宽。
- **会话与文件。
  ** 追问只限同一聊天，`session_id` 只在内存，默认 24 小时、最多 20 个，重启失效；
  链接副本、自动缓存和 Gemini Files 上传在会话过期、淘汰、退出或上传失败时清理，清理失败只写日志。
  `local_path` 会话只引用原文件，原文件被移走或删除后追问会提示重新提交。
  复用旧视频依赖宿主归档或 `downloads` 仍在，取不到时回退解析/下载。
- **能力边界。
  ** 不发送解析结果信息卡，不提供模型组切换；平台管理、Cookie、扫码登录与预览在「万能解析」页；
  一次只用 `section_vision` 的一个模型。
  音频沿用同一工具，兼容接口需支持音频输入。
  搜索覆盖 19 个平台（默认启用 18 个，见 [PARSERS.md](PARSERS.md)），缺 Cookie、改版或登录态时返回提示或空结果；
  解析和封面仍校验内网与大小/时长，清晰度只用平台已有版本，不二压、不绕过限制。

### 大文件与反向代理

OpenAI 兼容接口把媒体放进一次 JSON 请求：超过阈值后分块读取并流式发送，不留 Base64 副本；
512 MB 原始媒体约 683 MB。
Gemini 原生超过内联阈值后走 Files API，每块最多 8 MiB，大小上限与压缩目标看 `section_vision.gemini_max_mb`。
Nginx 需放行请求体并延长超时：

```nginx
client_max_body_size 700m;
proxy_request_buffering off;
proxy_read_timeout 1800s;
proxy_send_timeout 1800s;
```

Cloudflare Free/Pro 默认上限约 100 MB，且可能更早超时；
可改用 DNS-only 子域名或调整套餐。
请求体过大通常返回 413，反代等待源站超时返回 524；
连接中断或超时查网络、代理和对应超时设置。

## 常见问题

- **发了链接或视频，机器人没反应？** 插件不会被动解析或自动理解，请让 AI 主动调用工具。
- **同一个链接再解析只收到提示？** 等 `section_parser.dedupe_window_sec`（默认 300 秒）过期，或设为 0 关闭。
- **搜索和评论能翻页吗？** `search_media` 翻页传 `page`（第 2 页起带同一平台）；解析页评论可继续加载，`parse_link` 只返回首批评论。

## 开发与测试

需要 Python 3.12+。
在运行 KiraAI 的环境装好 `requirements.txt`，在插件目录运行：

```bash
python -m pytest tests -q
```

测试全部离线：视觉模型、平台解析与搜索、B 站直链和下载都用本地假服务。
QQ 协议端/文件下载、QQ 旧搜索卡撤回、Gemini / Files API、Nginx / Cloudflare 等需部署后验证。
测试要求 PATH 中或 `section_media.ffmpeg_path` 下能找到 `ffmpeg` 和 `ffprobe`。

## 来源与许可

本项目按 **AGPL-3.0** 发布，许可证见 [LICENSE](LICENSE)，上游版本、作者、来源与使用范围见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

- [astrbot_plugin_parser](https://github.com/Zhalstar/astrbot_plugin_parser)（饰乐，AGPL-3.0）：解析与搜索参考；
- [astrbot_plugin_video_vision](https://github.com/JosephTian876/astrbot_plugin_video_vision)（JosephTian876，MIT）：视频直传、压缩与降级参考；
- [KiraAI_video_comprehension_plugin](https://github.com/znq19/KiraAI_video_comprehension_plugin)（znq19，AGPL-3.0）：异步任务、缓存、追问与 Gemini 原生参考；
- [Ghost-Downloader-3](https://github.com/XiaoYouChR/Ghost-Downloader-3)（GPL-3.0）：
  下载超时与重试参考。

外部程序 FFmpeg / ffprobe 由使用者自行安装。
分发本插件或其修改版时，请遵守 AGPL-3.0 的源码提供要求。
