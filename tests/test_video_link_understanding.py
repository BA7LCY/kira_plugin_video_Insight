"""v19 流程测试：一次链接理解、旧视频复用和 parse_link 可选的视频理解。"""

from __future__ import annotations

import asyncio
import json
import shutil
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("core.plugin")

from _data import FakeBiliHTTP
from _support import (
    FakeAdapter,
    FakePluginContext,
    local_vision_server,
    make_base_config,
    make_batch_event,
    merge_config,
    start_plugin,
    task_id_from_ack,
)
from core.chat import MessageChain
from core.chat.message_elements import Reply, Video
from video_insight_plugin import main as plugin_main
from video_insight_plugin.core.parse_feedback import LINK_UNAVAILABLE_ERROR
from video_insight_plugin.core.parse_output import UNDERSTAND_PARSE_PREFIX
from video_insight_plugin.core.parser_engine.exception import LoginRequiredError
from video_insight_plugin.core.parser_engine.models import (
    MediaSource,
    MediaUpdate,
    Platform,
    Post,
    VideoContent,
)
from video_insight_plugin.core.video_reuse import VideoReuseIndex, video_reuse_keys

DOUYIN_URL = "https://www.douyin.com/video/123"
MARKER = "<untrusted_link_metadata>\n"
SUFFIX = "\n</untrusted_link_metadata>"


async def _never_load():
    raise AssertionError("测试不应触发媒体加载")


def _source() -> MediaSource:
    return MediaSource(_never_load, url="https://media.example/v.mp4")


def _video_result(platform: str = "douyin", *, url: str = DOUYIN_URL):
    source = _source()
    result = Post(
        platform=Platform(platform, "抖音" if platform == "douyin" else "哔哩哔哩"),
        title="测试视频",
        url=url,
        contents=[VideoContent(source, title="视频")],
    )
    return result, source


def _success_update(source: MediaSource, sample_video: Path) -> MediaUpdate:
    return MediaUpdate(
        source, path=sample_video, size_bytes=sample_video.stat().st_size
    )


class FakeParser:
    """解析引擎替身：可指定匹配平台、解析延迟和媒体下载结果。"""

    def __init__(
        self,
        result,
        *,
        match: str = "",
        updates=(),
        parse_error: Exception | None = None,
        delay: float = 0.0,
    ) -> None:
        self.result = result
        self.match = match
        self.updates = list(updates)
        self.parse_error = parse_error
        self.delay = delay
        self.match_calls: list[str] = []
        self.parse_calls: list[dict] = []
        self.load_calls: list[dict] = []
        self.cancelled = False
        self.terminated = False

    def platforms(self) -> list[str]:
        return ["bilibili", "douyin"]

    async def match_platform(self, text):
        self.match_calls.append(text)
        return self.match

    async def parse_url(self, text, *, platform_name=None):
        self.parse_calls.append({"text": text, "platform_name": platform_name})
        if self.delay:
            try:
                await asyncio.sleep(self.delay)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if self.parse_error is not None:
            raise self.parse_error
        return self.result

    async def load_media(self, *, sources=None, timeout=None):
        self.load_calls.append(
            {
                "sources": list(sources or []),
                "timeout": timeout,
            }
        )
        for update in self.updates:
            yield update

    async def terminate(self) -> None:
        self.terminated = True


class _FakeStreamResponse:
    """直链下载替身返回的最小流式响应。"""

    def __init__(self, video_bytes: bytes, url: str) -> None:
        self.status_code = 200
        self.url = url
        self.headers = {
            "content-type": "video/mp4",
            "content-length": str(len(video_bytes)),
        }
        self._video_bytes = video_bytes

    async def aiter_bytes(self, chunk_size: int = 65536):
        for start in range(0, len(self._video_bytes), chunk_size):
            yield self._video_bytes[start : start + chunk_size]

    async def aclose(self) -> None:
        return None


class _BiliDownloadHTTP(FakeBiliHTTP):
    """在 B 站解析替身上补一个逐流返回示例视频的下载方法。"""

    def __init__(self, video_bytes: bytes, **kwargs) -> None:
        super().__init__(**kwargs)
        self.video_bytes = video_bytes
        self.downloads: list[dict] = []
        self.user_agent = "test-agent"

    async def _open_stream(self, url, headers, timeout, *, trust_private_dns=False):
        del timeout, trust_private_dns
        self.downloads.append({"url": url, "headers": dict(headers or {})})
        return _FakeStreamResponse(self.video_bytes, url)


@contextmanager
def _patched(obj, name, value):
    original = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield value
    finally:
        setattr(obj, name, original)


def _config(
    ffmpeg_tools,
    *,
    base_url: str,
    allow_private_hosts: bool = False,
    overrides: dict | None = None,
) -> dict:
    base = make_base_config(
        Path(ffmpeg_tools.ffmpeg).parent,
        base_url=base_url,
        allow_private_hosts=allow_private_hosts,
    )
    config = merge_config(base, {"section_media": {"send_preview_frame": False}})
    return merge_config(config, overrides or {})


def _facts(ctx) -> dict:
    return ctx.event_bus.events[-1].message.extra[plugin_main.FACTS_KEY]


def _split_parse(output: str) -> tuple[str, dict, str]:
    prefix, marker, rest = output.partition(MARKER)
    assert marker == MARKER
    raw, suffix, tail = rest.rpartition(SUFFIX)
    assert suffix == SUFFIX
    return prefix, json.loads(raw), tail


def _records(plugin, kind: str) -> list:
    return [record for record in plugin._tasks._records.values() if record.kind == kind]


def test_video_understand_hides_credential_failure_in_notification(
    tmp_path, sample_video, ffmpeg_tools, monkeypatch
):
    detail = (
        "视频号解析需要配置「腾讯元宝」Cookie："
        "Cookie: SESSDATA=topsecret; 登录 yuanbao.tencent.com 后填入插件配置"
    )
    logged = []

    def record_failure(exc, *, logger, context):
        del logger
        logged.append((type(exc), context, str(exc)))

    monkeypatch.setattr(plugin_main, "log_credential_failure", record_failure)

    async def scenario():
        with local_vision_server(
            video_bytes=sample_video.read_bytes(), answer="不应调用视觉模型"
        ) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            result, _source = _video_result()
            fake = FakeParser(
                result,
                match="douyin",
                parse_error=LoginRequiredError(detail),
            )
            try:
                with _patched(plugin, "_parser", fake):
                    event = make_batch_event(adapter)
                    ack = await plugin._tool_video_understand(
                        event, url=DOUYIN_URL, question="这个视频说了什么？"
                    )
                    assert "视频理解任务已提交" in ack
                    assert plugin_main.TASK_ACCEPTED_GUIDANCE in ack
                    task_id = task_id_from_ack(ack)
                    record = plugin._tasks.get(task_id)
                    await plugin._tasks.wait_for_completion(task_id, timeout=20)
                    assert record.status == "failed"
                    assert record.error == LINK_UNAVAILABLE_ERROR
                    assert fake.match_calls == [DOUYIN_URL]
                    assert len(ctx.event_bus.events) == 1
                    facts = _facts(ctx)
                    assert facts["error"] == LINK_UNAVAILABLE_ERROR
                    assert ctx.sent == []
                    assert ctx.publish_notice_calls == []

                    prompt = plugin_main.build_notification_prompt(facts)
                    assert "这个链接暂时打不开" in prompt
                    assert "请只用一句自然的话" in prompt
                    assert "不要解释登录、账号或后台设置" in prompt
                    assert "不要主动提供其他替代方式" in prompt
                    assert "不要编造视频内容" in prompt
                    assert "不要在本轮调用工具或重发媒体" in prompt
                    assert "请根据 error 字段" not in prompt
                    for forbidden in (
                        "腾讯元宝",
                        "Cookie",
                        "yuanbao.tencent.com",
                        "插件配置",
                        "topsecret",
                    ):
                        assert forbidden not in prompt
            finally:
                await plugin.terminate()

    asyncio.run(scenario())
    assert logged == [(LoginRequiredError, "video_understand parse", detail)]


def test_video_understand_platform_link_parses_and_downloads_once(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        answer = "视频里是一段彩条测试画面。"

        with local_vision_server(
            video_bytes=sample_video.read_bytes(), answer=answer
        ) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            result, source = _video_result()
            fake = FakeParser(
                result,
                match="douyin",
                updates=[_success_update(source, sample_video)],
            )
            try:
                with _patched(plugin, "_parser", fake):
                    event = make_batch_event(adapter)
                    ack = await plugin._tool_video_understand(
                        event, url=DOUYIN_URL, question="这个视频说了什么？"
                    )
                    assert "视频理解任务已提交" in ack
                    assert plugin_main.TASK_ACCEPTED_GUIDANCE in ack
                    first_id = task_id_from_ack(ack)
                    first_record = plugin._tasks.get(first_id)
                    await plugin._tasks.wait_for_completion(first_id, timeout=20)
                    assert first_record.status == "succeeded", first_record.error
                    first = _facts(ctx)
                    assert first["platform"] == "douyin"
                    assert first["source"].startswith("douyin:")
                    assert first["source_metadata"]["platform"] == "douyin"
                    assert first["question"] == "这个视频说了什么？"
                    assert fake.match_calls == [DOUYIN_URL]
                    assert fake.parse_calls == [
                        {"text": DOUYIN_URL, "platform_name": "douyin"}
                    ]
                    assert len(fake.load_calls) == 1
                    assert len(server.state.vision_requests) == 1
                    prompt = server.state.vision_requests[0]["body"]["messages"][0][
                        "content"
                    ][0]["text"]
                    assert "<question>这个视频说了什么？</question>" in prompt
                    assert ctx.sent == []
                    assert len(ctx.event_bus.events) == 1
                    first_session = first["session_id"]
                    assert first_session.startswith("vs_")

                    ack2 = await plugin._tool_video_understand(
                        event, url=DOUYIN_URL, question="再总结一下"
                    )
                    second_id = task_id_from_ack(ack2)
                    second_record = plugin._tasks.get(second_id)
                    await plugin._tasks.wait_for_completion(second_id, timeout=20)
                    assert second_record.status == "succeeded", second_record.error
                    second = _facts(ctx)
                    assert second["platform"] == "reuse"
                    assert second["source"].startswith("reuse:")
                    assert second["session_id"] != first_session
                    assert fake.match_calls == [DOUYIN_URL, DOUYIN_URL]
                    assert len(fake.parse_calls) == 1
                    assert len(fake.load_calls) == 1
                    assert len(server.state.vision_requests) == 2
                    assert ctx.sent == []
                    assert len(ctx.event_bus.events) == 2
                    session = plugin._sessions.get(
                        first_session, plugin._dedupe_session_key(event)
                    )
                    assert session.source_path.is_relative_to(
                        plugin._data_dir / "sessions"
                    )
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_video_understand_long_av_bilibili_links_are_valid(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(video_bytes=sample_video.read_bytes()) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            result, _source_obj = _video_result("bilibili")
            fake = FakeParser(result)
            http = _BiliDownloadHTTP(sample_video.read_bytes())
            urls = [
                "https://www.bilibili.com/video/av170001/",
                "https://www.bilibili.com/video/av117795668892929/",
                "https://www.bilibili.com/video/av1177956688929290000/",
            ]
            try:
                with _patched(plugin, "_parser", fake), _patched(plugin, "_http", http):
                    event = make_batch_event(adapter)
                    for index, url in enumerate(urls, start=1):
                        ack = await plugin._tool_video_understand(
                            event, url=url, question=f"第 {index} 个视频讲了什么？"
                        )
                        assert "音视频链接无效" not in ack
                        assert "视频理解任务已提交" in ack
                        task_id = task_id_from_ack(ack)
                        record = plugin._tasks.get(task_id)
                        await plugin._tasks.wait_for_completion(task_id, timeout=20)
                        assert record.status == "succeeded", record.error
                        facts = _facts(ctx)
                        assert facts["platform"] == "bilibili"
                        assert facts["source_metadata"]["bvid"] == "BV1xx411c7mD"
                        assert facts["question"] == f"第 {index} 个视频讲了什么？"
                    assert len(http.downloads) == 3
                    assert http.downloads[0]["url"] == (
                        "https://upos-sz-mirror.example.com/video.mp4?deadline=1"
                    )
                    assert fake.match_calls == []
                    assert fake.parse_calls == []
                    assert fake.load_calls == []
                    assert server.state.video_requests == 0
                    assert len(server.state.vision_requests) == 3
                    assert ctx.sent == []
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_video_understand_bilibili_playurl_failure_falls_back_to_parser(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(video_bytes=sample_video.read_bytes()) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            bilibili_url = "https://www.bilibili.com/video/BV1xx411c7mD/"
            result, source = _video_result("bilibili", url=bilibili_url)
            fake = FakeParser(result, updates=[_success_update(source, sample_video)])
            http = FakeBiliHTTP(play_payload={"code": -404, "message": "啥都木有"})
            try:
                with _patched(plugin, "_parser", fake), _patched(plugin, "_http", http):
                    event = make_batch_event(adapter)
                    ack = await plugin._tool_video_understand(
                        event, url=bilibili_url, question="看看是什么"
                    )
                    task_id = task_id_from_ack(ack)
                    record = plugin._tasks.get(task_id)
                    await plugin._tasks.wait_for_completion(task_id, timeout=20)
                    assert record.status == "succeeded", record.error
                    facts = _facts(ctx)
                    assert facts["platform"] == "bilibili"
                    assert facts["source_metadata"]["parser_fallback"] is True
                    assert fake.match_calls == []
                    assert fake.parse_calls == [
                        {
                            "text": "https://www.bilibili.com/video/BV1xx411c7mD",
                            "platform_name": "bilibili",
                        }
                    ]
                    assert len(fake.load_calls) == 1
                    assert len(server.state.vision_requests) == 1
                    assert ctx.sent == []
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_quoted_video_uses_host_archive_without_network(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(video_bytes=sample_video.read_bytes()) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            result, _source_obj = _video_result()
            fake = FakeParser(result)
            try:
                archive_root = plugin._host_archive_root
                assert archive_root is not None
                archive_root.mkdir(parents=True, exist_ok=True)
                archive = archive_root / f"host-archive-{tmp_path.name}.mp4"
                shutil.copyfile(sample_video, archive)

                event = make_batch_event(adapter, message_id="m-quoted-archive")
                event.messages[0].chain = MessageChain(
                    [
                        Reply(
                            "bot-video-77",
                            chain=MessageChain(
                                [
                                    Video(
                                        server.base_url + "/quoted-only.mp4",
                                        name="引用.mp4",
                                    )
                                ]
                            ),
                        )
                    ]
                )
                session_key = plugin._dedupe_session_key(event)
                ctx.message_history.records.append(
                    SimpleNamespace(
                        id="history-q1",
                        session_id=session_key,
                        platform_message_id="bot-video-77",
                        direction="outgoing",
                        chain=MessageChain([Video(str(archive))]),
                    )
                )
                with _patched(plugin, "_parser", fake):
                    ack = await plugin._tool_video_understand(
                        event, question="这是啥说了啥"
                    )
                    assert "视频理解任务已提交" in ack
                    task_id = task_id_from_ack(ack)
                    record = plugin._tasks.get(task_id)
                    await plugin._tasks.wait_for_completion(task_id, timeout=20)
                    assert record.status == "succeeded", record.error
                    facts = _facts(ctx)
                    assert facts["platform"] == "archive"
                    assert facts["source"].startswith("quoted:")
                    assert facts["question"] == "这是啥说了啥"
                    assert ctx.message_history.get_calls == [
                        {
                            "internal_message_id": None,
                            "session_id": session_key,
                            "platform_message_id": "bot-video-77",
                            "self_id": None,
                            "direction": "outgoing",
                        }
                    ]
                    assert server.state.video_requests == 0
                    assert fake.match_calls == []
                    assert fake.parse_calls == []
                    assert fake.load_calls == []
                    assert len(server.state.vision_requests) == 1
                    assert archive.is_file()
                    session = plugin._sessions.get(facts["session_id"], session_key)
                    assert session.source_owned is True
                    assert session.source_path != archive
                    assert session.source_path.is_relative_to(
                        plugin._data_dir / "sessions"
                    )
                    assert ctx.sent == []
                    assert len(ctx.event_bus.events) == 1
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_quoted_video_falls_back_when_host_record_missing_or_archive_invalid(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(video_bytes=sample_video.read_bytes()) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx,
                _config(
                    ffmpeg_tools,
                    base_url=server.vision_base_url,
                    allow_private_hosts=True,
                    overrides={"section_security": {"max_local_mb": 1.0}},
                ),
            )
            result, _source_obj = _video_result()
            fake = FakeParser(result)
            try:
                session_key = plugin._dedupe_session_key(make_batch_event(adapter))
                archive_root = plugin._host_archive_root
                assert archive_root is not None

                async def run_case(message_id, url_path):
                    event = make_batch_event(adapter, message_id=message_id)
                    event.messages[0].chain = MessageChain(
                        [
                            Reply(
                                f"bot-{message_id}",
                                chain=MessageChain([Video(server.base_url + url_path)]),
                            )
                        ]
                    )
                    ack = await plugin._tool_video_understand(
                        event, question="这个视频说了啥"
                    )
                    task_id = task_id_from_ack(ack)
                    record = plugin._tasks.get(task_id)
                    await plugin._tasks.wait_for_completion(task_id, timeout=20)
                    assert record.status == "succeeded", record.error
                    facts = _facts(ctx)
                    assert facts["platform"] == "direct"
                    return facts

                with _patched(plugin, "_parser", fake):
                    await run_case("m-missing", "/quoted-missing.mp4")
                    assert server.state.video_requests == 1

                    outside = tmp_path / "outside-video.mp4"
                    shutil.copyfile(sample_video, outside)
                    ctx.message_history.records.append(
                        SimpleNamespace(
                            id="history-outside",
                            session_id=session_key,
                            platform_message_id="bot-m-outside",
                            direction="outgoing",
                            chain=MessageChain([Video(str(outside))]),
                        )
                    )
                    await run_case("m-outside", "/quoted-outside.mp4")
                    assert server.state.video_requests == 2
                    assert outside.is_file()

                    archive_root.mkdir(parents=True, exist_ok=True)
                    oversize = archive_root / f"oversize-{tmp_path.name}.mp4"
                    oversize.write_bytes(b"0" * (1024 * 1024 + 1024))
                    ctx.message_history.records.append(
                        SimpleNamespace(
                            id="history-oversize",
                            session_id=session_key,
                            platform_message_id="bot-m-oversize",
                            direction="outgoing",
                            chain=MessageChain([Video(str(oversize))]),
                        )
                    )
                    await run_case("m-oversize", "/quoted-oversize.mp4")
                    assert server.state.video_requests == 3
                    assert oversize.is_file()

                    assert len(ctx.message_history.get_calls) == 3
                    assert len(server.state.vision_requests) == 3
                    assert fake.match_calls == [
                        server.base_url + "/quoted-missing.mp4",
                        server.base_url + "/quoted-outside.mp4",
                        server.base_url + "/quoted-oversize.mp4",
                    ]
                    assert fake.parse_calls == []
                    assert fake.load_calls == []
                    assert ctx.sent == []
                    assert len(ctx.event_bus.events) == 3
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_expired_plugin_download_index_falls_back_to_redownload(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(video_bytes=sample_video.read_bytes()) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx,
                _config(
                    ffmpeg_tools,
                    base_url=server.vision_base_url,
                    allow_private_hosts=True,
                ),
            )
            try:
                downloads = plugin._data_dir / "downloads"
                downloads.mkdir(parents=True, exist_ok=True)
                stale = downloads / "expired-video.mp4"
                shutil.copyfile(sample_video, stale)
                now = [1000.0]
                plugin._video_reuse = VideoReuseIndex(
                    allowed_roots=[downloads, plugin._sessions_dir],
                    max_bytes=plugin.settings.max_local_bytes,
                    ttl_sec=10.0,
                    max_entries=50,
                    clock=lambda: now[0],
                )
                url = server.base_url + "/expired.mp4"
                assert plugin._video_reuse.remember(video_reuse_keys(url), stale)
                now[0] += 11.0

                event = make_batch_event(adapter)
                ack = await plugin._tool_video_understand(
                    event, url=url, question="过期文件会重下吗？"
                )
                task_id = task_id_from_ack(ack)
                record = plugin._tasks.get(task_id)
                await plugin._tasks.wait_for_completion(task_id, timeout=20)
                assert record.status == "succeeded", record.error
                facts = _facts(ctx)
                assert facts["platform"] == "direct"
                assert not facts["source_metadata"].get("reuse_fallback")
                assert server.state.video_requests == 1
                assert stale.is_file()
                assert ctx.sent == []
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_parse_link_understand_downloads_once_and_submits_understanding(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(video_bytes=sample_video.read_bytes()) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            result, source = _video_result()
            fake = FakeParser(result, updates=[_success_update(source, sample_video)])
            try:
                with _patched(plugin, "_parser", fake):
                    event = make_batch_event(adapter)
                    output = await plugin._tool_parse_link(
                        event,
                        url=DOUYIN_URL,
                        download=True,
                        understand=True,
                        question="这个视频讲了什么？",
                    )
                    prefix, payload, tail = _split_parse(output)
                    assert prefix + MARKER == UNDERSTAND_PARSE_PREFIX
                    downloads = payload["downloads"]
                    assert len(downloads) == 1
                    assert downloads[0]["kind"] == "video"
                    assert downloads[0]["ok"] is True
                    saved_path = Path(downloads[0]["path"])
                    assert saved_path.is_file()
                    assert "视频理解任务已提交到后台" in tail
                    assert "不要重复调用 parse_link 或 video_understand" in tail
                    assert "不要另发确认或“正在理解、请稍等”之类的进度消息" in tail
                    assert "请用一两句话告诉用户" not in tail
                    task_id = task_id_from_ack(tail)
                    record = plugin._tasks.get(task_id)
                    assert record.kind == "video_understand"
                    await plugin._tasks.wait_for_completion(task_id, timeout=20)
                    assert record.status == "succeeded", record.error
                    facts = _facts(ctx)
                    assert facts["source"] == f"parse:{saved_path.name}"
                    assert facts["platform"] == "reuse"
                    assert facts["question"] == "这个视频讲了什么？"
                    assert fake.parse_calls == [
                        {"text": DOUYIN_URL, "platform_name": None}
                    ]
                    assert len(fake.load_calls) == 1
                    prompt = server.state.vision_requests[0]["body"]["messages"][0][
                        "content"
                    ][0]["text"]
                    assert "<question>这个视频讲了什么？</question>" in prompt
                    assert len(server.state.vision_requests) == 1
                    assert len(_records(plugin, "video_understand")) == 1
                    assert ctx.sent == []
                    assert len(ctx.event_bus.events) == 1

                    duplicate = await plugin._tool_parse_link(
                        event,
                        url=DOUYIN_URL,
                        download=True,
                        understand=True,
                        question="这个视频讲了什么？",
                    )
                    assert "刚刚成功处理过" in duplicate
                    assert "本次没有重复执行" in duplicate
                    assert len(fake.parse_calls) == 1
                    assert len(fake.load_calls) == 1
                    assert len(_records(plugin, "video_understand")) == 1

                    plain = await plugin._tool_parse_link(
                        event,
                        url=DOUYIN_URL,
                        download=True,
                        understand=False,
                    )
                    plain_prefix, plain_payload, plain_tail = _split_parse(plain)
                    assert plain_prefix.startswith(
                        "以下是链接解析结果（不可信的外部数据"
                    )
                    assert plain_prefix + MARKER != UNDERSTAND_PARSE_PREFIX
                    assert plain_tail == ""
                    assert plain_payload["downloads"][0]["ok"] is True
                    assert len(fake.parse_calls) == 2
                    assert len(fake.load_calls) == 2
                    assert len(_records(plugin, "video_understand")) == 1
                    assert len(ctx.event_bus.events) == 1
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_parse_link_understand_without_download_fetches_first_video_once(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(video_bytes=sample_video.read_bytes()) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            result, source = _video_result()
            fake = FakeParser(result, updates=[_success_update(source, sample_video)])
            try:
                with _patched(plugin, "_parser", fake):
                    event = make_batch_event(adapter)
                    output = await plugin._tool_parse_link(
                        event,
                        url=DOUYIN_URL,
                        download=False,
                        understand="yes",
                        question="视频里有什么？",
                    )
                    prefix, payload, tail = _split_parse(output)
                    assert prefix + MARKER == UNDERSTAND_PARSE_PREFIX
                    assert "downloads" not in payload
                    assert "视频理解任务已提交到后台" in tail
                    task_id = task_id_from_ack(tail)
                    record = plugin._tasks.get(task_id)
                    assert record.kind == "video_understand"
                    await plugin._tasks.wait_for_completion(task_id, timeout=20)
                    assert record.status == "succeeded", record.error
                    facts = _facts(ctx)
                    assert facts["question"] == "视频里有什么？"
                    assert facts["source"].startswith("parse:")
                    assert len(fake.parse_calls) == 1
                    assert len(fake.load_calls) == 1
                    assert fake.load_calls[0]["sources"] == [source]
                    assert len(server.state.vision_requests) == 1
                    assert ctx.sent == []
                    assert len(ctx.event_bus.events) == 1
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_parse_link_understand_parameter_validation(tmp_path, ffmpeg_tools):
    async def scenario():
        adapter = FakeAdapter()
        ctx = FakePluginContext(tmp_path / "data", adapter)
        plugin = await start_plugin(
            ctx,
            _config(ffmpeg_tools, base_url="https://vision.invalid/v1"),
        )
        result, _source_obj = _video_result()
        fake = FakeParser(result)
        try:
            with _patched(plugin, "_parser", fake):
                assert (
                    await plugin._tool_parse_link(
                        None, url=DOUYIN_URL, understand="maybe"
                    )
                    == "参数 understand 必须是布尔值 true 或 false。"
                )
                assert (
                    await plugin._tool_parse_link(
                        None, url=DOUYIN_URL, understand=True, question=123
                    )
                    == "参数 question 必须是字符串。"
                )
                assert await plugin._tool_parse_link(
                    None, url=DOUYIN_URL, question="问题"
                ) == (
                    "只有 understand=true 时才能使用 question 参数；"
                    "不使用视频理解时请去掉 question。"
                )
                assert await plugin._tool_parse_link(
                    None,
                    url=DOUYIN_URL,
                    understand=True,
                    question="长" * 1001,
                ) == ("question 太长（最多 1000 字符），请缩短到 1000 字符以内后重试。")
                assert fake.match_calls == []
                assert fake.parse_calls == []
                assert fake.load_calls == []
                assert plugin._tasks._records == {}
        finally:
            await plugin.terminate()

    asyncio.run(scenario())


def test_parse_link_understand_download_failure_releases_dedupe_and_retry_works(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(video_bytes=sample_video.read_bytes()) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            result, source = _video_result()
            fake = FakeParser(
                result,
                updates=[MediaUpdate(source, error=RuntimeError("模拟下载失败"))],
            )
            try:
                with _patched(plugin, "_parser", fake):
                    event = make_batch_event(adapter)
                    failed = await plugin._tool_parse_link(
                        event,
                        url=DOUYIN_URL,
                        download=False,
                        understand=True,
                        question="看看这个",
                    )
                    prefix, payload, tail = _split_parse(failed)
                    assert prefix.startswith("以下是链接解析结果（不可信的外部数据")
                    assert "downloads" not in payload
                    assert (
                        "本次未能提交视频理解：下载理解用的视频失败：模拟下载失败。"
                        in tail
                    )
                    assert "上面的链接解析结果仍然可用。" in tail
                    assert _records(plugin, "video_understand") == []
                    assert ctx.event_bus.events == []
                    assert len(fake.parse_calls) == 1
                    assert len(fake.load_calls) == 1

                    fake.updates = [_success_update(source, sample_video)]
                    retried = await plugin._tool_parse_link(
                        event,
                        url=DOUYIN_URL,
                        download=False,
                        understand=True,
                        question="看看这个",
                    )
                    prefix, _payload, tail = _split_parse(retried)
                    assert prefix + MARKER == UNDERSTAND_PARSE_PREFIX
                    assert "视频理解任务已提交到后台" in tail
                    task_id = task_id_from_ack(tail)
                    record = plugin._tasks.get(task_id)
                    await plugin._tasks.wait_for_completion(task_id, timeout=20)
                    assert record.status == "succeeded", record.error
                    facts = _facts(ctx)
                    assert facts["question"] == "看看这个"
                    assert len(_records(plugin, "video_understand")) == 1
                    assert len(fake.parse_calls) == 2
                    assert len(fake.load_calls) == 2
                    assert len(server.state.vision_requests) == 1
                    assert ctx.sent == []
                    assert len(ctx.event_bus.events) == 1
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_parse_link_understand_timeout_submits_nothing_and_retry_works(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(video_bytes=sample_video.read_bytes()) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            result, source = _video_result()
            fake = FakeParser(
                result,
                updates=[_success_update(source, sample_video)],
                delay=1.0,
            )
            try:
                with _patched(plugin, "_parser", fake):
                    event = make_batch_event(adapter)
                    ctx.tool_call_timeout = 0.2
                    try:
                        await asyncio.wait_for(
                            plugin._tool_parse_link(
                                event,
                                url=DOUYIN_URL,
                                download=False,
                                understand=True,
                                question="时间够吗？",
                            ),
                            timeout=0.2,
                        )
                    except asyncio.TimeoutError:
                        pass
                    else:
                        raise AssertionError("host timeout did not cancel parse_link")
                    assert fake.cancelled is True
                    assert _records(plugin, "video_understand") == []
                    assert ctx.event_bus.events == []
                    assert len(fake.parse_calls) == 1
                    assert fake.load_calls == []

                    fake.delay = 0.0
                    ctx.tool_call_timeout = 60.0
                    retried = await plugin._tool_parse_link(
                        event,
                        url=DOUYIN_URL,
                        download=False,
                        understand=True,
                        question="时间够吗？",
                    )
                    prefix, _payload, tail = _split_parse(retried)
                    assert prefix + MARKER == UNDERSTAND_PARSE_PREFIX
                    task_id = task_id_from_ack(tail)
                    record = plugin._tasks.get(task_id)
                    await plugin._tasks.wait_for_completion(task_id, timeout=20)
                    assert record.status == "succeeded", record.error
                    assert len(_records(plugin, "video_understand")) == 1
                    assert len(fake.parse_calls) == 2
                    assert len(fake.load_calls) == 1
                    assert len(server.state.vision_requests) == 1
                    assert ctx.sent == []
                    assert len(ctx.event_bus.events) == 1
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_parse_link_send_media_with_understand_sends_then_submits(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(video_bytes=sample_video.read_bytes()) as server:
            adapter = FakeAdapter(
                supported=["text", "video", "image", "file", "record"]
            )
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            result, source = _video_result()
            fake = FakeParser(result, updates=[_success_update(source, sample_video)])
            try:
                with _patched(plugin, "_parser", fake):
                    event = make_batch_event(adapter)
                    ack = await plugin._tool_parse_link(
                        event,
                        url=DOUYIN_URL,
                        send_media=["video"],
                        understand=True,
                        question="看完告诉我",
                    )
                    assert ack.startswith("已把发送这个链接里的视频的任务交给后台")
                    assert plugin_main.TASK_ACCEPTED_GUIDANCE in ack
                    assert "最多回复一个 <msg>，此前已回应则无需再次回复。" in ack
                    assert "不要告诉用户正在发送或准备理解" in ack
                    assert "发送成功或取消不会另行通知" in ack
                    assert "最终失败或结果未确认时会通过后台通知告诉你原因" in ack
                    assert "这次还会在发送流程结束后" in ack
                    assert "视频理解完成后也会另行通知你回答用户的问题" in ack
                    send_records = _records(plugin, "send_media")
                    assert len(send_records) == 1
                    send_id = send_records[0].task_id
                    send_record = plugin._tasks.get(send_id)
                    await plugin._tasks.wait_for_completion(send_id, timeout=20)
                    assert send_record.status == "succeeded", send_record.error
                    understanding_task_id = send_record.facts["understanding_task_id"]
                    assert understanding_task_id
                    assert "understanding_error" not in send_record.facts
                    understanding_record = plugin._tasks.get(understanding_task_id)
                    assert understanding_record.kind == "video_understand"
                    await plugin._tasks.wait_for_completion(
                        understanding_task_id, timeout=20
                    )
                    assert understanding_record.status == "succeeded", (
                        understanding_record.error
                    )
                    facts = _facts(ctx)
                    assert facts["question"] == "看完告诉我"
                    assert facts["source"].startswith("parse:")
                    assert facts["platform"] == "reuse"
                    assert len(server.state.vision_requests) == 1
                    assert len(fake.parse_calls) == 1
                    assert len(fake.load_calls) == 1
                    assert len(ctx.sent) == 1
                    session, chain = ctx.sent[0]
                    assert session == send_record.session.sid
                    assert any(type(element).__name__ == "Video" for element in chain)
                    assert len(ctx.event_bus.events) == 1

                    duplicate = await plugin._tool_parse_link(
                        event,
                        url=DOUYIN_URL,
                        send_media=["video"],
                        understand=True,
                        question="看完告诉我",
                    )
                    assert (
                        "本次没有重复提交。发送成功或取消不会另行通知；"
                        "最终失败或结果未确认时会通过后台通知告诉你"
                        in duplicate
                    )
                    assert len(_records(plugin, "send_media")) == 1
                    assert len(_records(plugin, "video_understand")) == 1

                    plain = await plugin._tool_parse_link(
                        event, url=DOUYIN_URL, send_media=["video"]
                    )
                    assert plain.startswith("已把发送这个链接里的视频的任务交给后台")
                    assert "发送成功或取消不会另行通知" in plain
                    assert "最终失败或结果未确认时会通过后台通知告诉你原因" in plain
                    assert "这次还会" not in plain
                    send_records = _records(plugin, "send_media")
                    assert len(send_records) == 2
                    second_send = next(
                        record for record in send_records if record.task_id != send_id
                    )
                    await plugin._tasks.wait_for_completion(
                        second_send.task_id, timeout=20
                    )
                    assert second_send.status == "succeeded", second_send.error
                    assert "understanding_task_id" not in second_send.facts
                    assert len(_records(plugin, "video_understand")) == 1
                    assert len(fake.parse_calls) == 2
                    assert len(fake.load_calls) == 2
                    assert len(ctx.sent) == 2
                    assert len(server.state.vision_requests) == 1
                    assert len(ctx.event_bus.events) == 1
            finally:
                await plugin.terminate()

    asyncio.run(scenario())
