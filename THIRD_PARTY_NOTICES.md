# 第三方来源与许可说明

Video Insight 视界解读（以下简称“本插件”）整体按 GNU Affero General Public License v3.0（AGPL-3.0）发布，完整文本见仓库根目录的 LICENSE 文件。

本插件是一个独立插件，与下列上游项目的作者没有隶属、合作或背书关系。下列项目及其著作权归各自作者所有。

## 1. astrbot_plugin_video_vision（MIT）

- 插件名：astrbot_plugin_video_vision（显示名：基米看得见视频）
- 版本：0.4.1
- 作者：JosephTian876
- 源码：https://github.com/JosephTian876/astrbot_plugin_video_vision
- 许可：MIT
- 使用范围：本插件的视频理解相关实现（core/media.py、core/vision.py 等）参考并改写了该项目的 OpenAI 兼容视频直传方式（把视频 data URI 放入 image_url 或 input_image）、超限处理、压缩缓存、FFmpeg 调用和错误降级等逻辑。

根据 MIT 许可，下列版权与许可声明随附于本插件：

~~~
MIT License

Copyright (c) 2026 JosephTian876

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
~~~

## 2. KiraAI_video_comprehension_plugin（AGPL-3.0）

- 插件 ID：video-comprehension（显示名：Video Comprehension 音视频理解）
- 版本：1.19.0
- 作者：znq19
- 源码：https://github.com/znq19/KiraAI_video_comprehension_plugin
- 许可：AGPL-3.0
- 使用范围：参考了该项目“提交理解任务后立即返回、后台完成后回传结果”的异步交互流程，以及会话并发限制、排队超时、任务超时和可读错误分类等设计；还参考了该项目的自动缓存范围与消息视频扫描、消息占位改写与提示注入、同视频追问会话和时间段分析的交互设计，以及 Gemini 原生与 Files API 调用的处理思路。相关代码按本插件结构重写并适配 KiraAI，没有打包该项目的完整源码。本插件整体同样按 AGPL-3.0 发布，完整 AGPL-3.0 文本见 LICENSE（与该项目的许可文本相同）。

## 3. astrbot_plugin_parser（AGPL-3.0）

- 插件名：astrbot_plugin_parser（显示名：万能解析）
- 版本：2.2.8，并同步 main 分支截至提交 034d25383e34dc089d57534959cc1ad3b1227d8d 的未发布更新；搜索编排与候选卡片渲染参考 v2.3.0 的主分支提交 ab0eae7703313225089892d4abf2f16fa29b0ad4
- 作者：饰乐
- 源码：https://github.com/Zhalstar/astrbot_plugin_parser
- 许可：AGPL-3.0
- 使用范围：解析引擎（core/parser_engine/ 下的源码，含 parsers/、downloaders/、models/、login/、utils/ 等）直接移植自该项目 v2.2.8，并同步了其 main 分支截至提交 034d25383e34dc089d57534959cc1ad3b1227d8d 的未发布解析改动（例如微信公众号文章内嵌视频和图片帖、视频号图文动态、快手实况照片、QQ空间评论、Steam 评论与开发者头像、yt-dlp 下载参数等），并做了目录结构与宿主适配，包括修改导入路径、用本插件配置对象替换 AstrBot 配置读取、通过 compat.py 接入日志、增加 platform_defaults.py 等。没有迁入该项目依赖 AstrBot 运行时的事件、渲染、发送和被动消息入口，只保留链接识别、平台分发、解析器、下载器与数据模型；搜索能力参考了 v2.3.0（ab0eae7703313225089892d4abf2f16fa29b0ad4）的 core/service.py 中 search_batch/search/search_thumbnail/load_search_thumbnail 编排思路、core/models/search.py 和 core/renderer/search_renderer.py 的候选卡片布局与绘制逻辑；本插件的 core/search_output.py 为本插件编写，core/search_renderer.py 由上游渲染器改写为注入配置与字体并适配独立插件结构，ParserService 补入了搜索分发与缩略图加载方法，另由本插件以 KiraAI 工具方式提供 parse_link 与 search_media。上游 web_controller.py 的页面接口、views/parser/ 前端（index.html、style.css、app.js、platform-management.js、samples.js、ui.js、icons.js、logos/ 和 i18n 词典）与扫码登录页面已按 KiraAI 的插件页面/接口机制移植到本插件的 core/parser_web.py 和 views/parser/，其中 bridge-shim.js 为本插件编写；上游的 owner 隔离、request/response 封装和 AstrBot 文件令牌服务未移植。上游的聊天命令、session_waiter 数字选择、候选卡片消息发送和被动消息入口未移植。解析引擎中的 asyncio.timeout、asyncio.timeout_at、enum.StrEnum、PEP 695 泛型和 type 别名、asyncio.TaskGroup 等直接沿用上游写法，运行环境要求 Python 3.12+；后期移除了仅为 Python 3.10 保留的 compat.timeout、compat.timeout_at 和 compat.StrEnum 兼容分支，并把移植时为了兼容 Python 3.10 改写的泛型声明、Unpack 类型参数、datetime.UTC、type 别名和 TaskGroup 任务管理恢复为上游原样。compat.py 现在只保留日志代理与 set_logger_sink，供 KiraAI 宿主接入日志。同时将 parsers/__init__.py 中 MeTubeParser 的导入顺序调整到 YouTubeParser 之后，以符合“启用 MeTube 后接管 YouTube 链接”的设计。此外，在本插件的 parsers/qzone/parser.py 里，启用 send_blue_links 时会把上游原本只用于发送消息的外链摘要同时写入 result.extra["blue_links"]，以便 parse_link 返回（默认关闭时不写入）；platform_defaults.py 的平台默认值、显示名与 Cookie 平台清单和 parser_form.py 的表单规格转换均参考了该项目的 _conf_schema.json，其中 parser_form.py 为本插件新增。其余无法直接照抄 AstrBot 的宿主适配只有：少部分 QZone 代码的 context 参数不引用 AstrBot 的 Context/CQHttp 类型而改用 Any；utils/media_files.py 不导入 AstrBot 的 media_utils，改为在本文件内用相同用途的图片/音频文件头嗅探判断 MIME。另外，上游仅用于消息去重、QQ 表情点赞仲裁和搜索选单的 utils/debounce.py、utils/arbiter.py、utils/selection.py 没有迁入，本插件的 parse_link 不涉及这些被动消息与搜索功能。移植后的完整源码随本插件按 AGPL-3.0 发布，完整文本见 LICENSE。

## 4. kira_plugin_aiimg（GPL-3.0）

- 插件 ID：kira_plugin_aiimg（显示名：AI Image）
- 版本：1.2.0
- 作者：BA7LCY
- 源码：https://github.com/BA7LCY/kira_plugin_aiimg
- 许可：GPL-3.0
- 使用范围：参考了它的完成回传交互模式：先通过会话发送预览媒体，再用 is_notice=False 的普通消息事件触发主模型，并在 on_llm_request 中注入结果事实、在 on_tool_call 中拦截完成轮的工具调用。主插件中的这部分按 KiraAI 插件接口编写，没有打包该项目的源码文件。该上游项目的许可为 GPL-3.0，GPL-3.0 许可文本见 https://www.gnu.org/licenses/gpl-3.0.txt 。

## 5. Ghost-Downloader-3（GPL-3.0）

- 项目名：Ghost-Downloader-3
- 版本：4.6.6，参考源码提交 a04038f0fec974dedb45f062d2b90e1c3dce1f2e
- 作者：XiaoYouChR
- 源码：https://github.com/XiaoYouChR/Ghost-Downloader-3
- 许可：GPL-3.0（https://www.gnu.org/licenses/gpl-3.0.txt）
- 使用范围：仅作为下载超时、重试、范围请求、错误分类和 B 站回退等设计参考；没有复制其源码，没有打包其程序，也不把它作为运行时依赖。本插件整体按 AGPL-3.0 发布。

## 6. 运行时依赖与外部程序

- 主要 Python 依赖（均不打包源码，由 pip 从 PyPI 安装；版本范围见 requirements.txt）：aiohttp（Apache-2.0 AND MIT）、aiofiles（Apache-2.0）、apilmoji（PyPI 元数据未声明 license，具体以项目说明为准）、beautifulsoup4（MIT）、bilibili-api-python（GPL-3.0-or-later）、curl_cffi（MIT）、gallery-dl（GPL-2.0-only）、httpx（BSD-3-Clause）、json5（Apache-2.0）、msgspec（BSD-3-Clause）、Pillow（MIT-CMU）、qrcode（BSD）、tqdm（MPL-2.0 AND MIT）、xhshow（MIT）、yarl（Apache-2.0）、yt-dlp（Unlicense）。以上许可依据各包发布元数据，具体以各项目为准。
- FFmpeg / ffprobe：本插件在运行时调用它们做探测、压缩和抽帧；由使用者自行安装，本插件不打包其程序或源码。具体许可取决于安装的 FFmpeg 构建（常见为 LGPL-2.1+ 或 GPL-2.0+）。项目地址：https://ffmpeg.org/

## 本项目

Copyright (c) 2026 Video Insight contributors

本插件整体按 AGPL-3.0 发布，完整文本见 LICENSE。
