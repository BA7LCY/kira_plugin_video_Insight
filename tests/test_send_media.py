"""Tests for parse_link media sending (pure selection helpers and async flow).

The integration tests run the real plugin against the observable context double.
A delayed parser double holds the background parse behind an asyncio.Event, so
the send tool can be shown to return before any parsing or sending happened.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("core.plugin")

from _support import (
    FakeAdapter,
    FakePluginContext,
    FakeQQClient,
    make_base_config,
    make_batch_event,
    merge_config,
    start_plugin,
)
from core.chat.message_elements import File, Image, Record, Video
from video_insight_plugin import main as plugin_main
from video_insight_plugin.core.dedupe import RecentCallDeduper
from video_insight_plugin.core.parse_feedback import (
    LINK_UNAVAILABLE_ERROR,
    SEND_LINK_UNAVAILABLE_GUIDANCE,
)
from video_insight_plugin.core.parse_media import select_send_media
from video_insight_plugin.core.parser_engine.exception import (
    LoginRequiredError,
    UnsupportedLinkError,
)
from video_insight_plugin.core.parser_engine.models import (
    AudioContent,
    FileContent,
    GalleryContent,
    ImageContent,
    LivePhotoContent,
    MediaSource,
    MediaUpdate,
    Platform,
    Post,
    PostReferenceContent,
    VideoContent,
)
from video_insight_plugin.core.send_media import (
    SEND_MEDIA_KINDS,
    describe_send_media,
    normalize_send_media,
    send_kind_for_media_kind,
)

URL = "https://www.douyin.com/video/123"
SUPPORTED = ["text", "video", "img", "record", "file"]
SEND_ERROR = (
    "参数 send_media 只能填 video、image、audio、file 中的一种或多种，"
    '例如 ["video"] 表示发送视频。'
)


class _RecordingLogger:
    """Collect plugin logs so silent outcomes can still be verified."""

    def __init__(self) -> None:
        self.entries: list[tuple[str, str]] = []

    def _record(self, level: str, message, *args) -> None:
        text = str(message)
        if args:
            try:
                text = text % args
            except (TypeError, ValueError):
                text = f"{text} {args!r}"
        self.entries.append((level, text))

    def __getattr__(self, level: str):
        def _method(message, *args, **kwargs):
            del kwargs
            self._record(level, message, *args)

        return _method


def _send_outcome_logs(logger: _RecordingLogger) -> list[tuple[str, str]]:
    return [
        (level, text)
        for level, text in logger.entries
        if text.startswith(
            (
                "Video Insight media send finished:",
                "Video Insight media send failed:",
            )
        )
    ]


def _send_facts(event) -> dict:
    extra = event.message.extra
    facts = extra[plugin_main.FACTS_KEY]
    assert extra[plugin_main.MARKER_KEY] == facts["task_id"]
    assert facts["kind"] == "send_media"
    return facts


async def _never_load():
    raise AssertionError("测试不应触发媒体加载")


def _source(label: str, *, filename: str = "") -> MediaSource:
    return MediaSource(
        _never_load, url=f"https://media.example/{label}", filename=filename
    )


def _result(contents, *, repost=None) -> Post:
    items = list(contents)
    if repost is not None:
        items.append(PostReferenceContent(repost, relation="repost"))
    return Post(
        Platform("test", "测试平台"),
        title="测试结果",
        url="https://example.test/post",
        contents=items,
    )


def _all_media_result():
    """Return a result with two candidates per kind and the first sources."""
    firsts = {kind: _source(f"{kind}-1") for kind in SEND_MEDIA_KINDS}
    firsts["file"] = _source("file-1", filename="文件一.txt")
    contents = [
        VideoContent(firsts["video"], title="视频一"),
        VideoContent(_source("video-2"), title="视频二"),
        ImageContent(firsts["image"], alt="图一"),
        ImageContent(_source("image-2"), alt="图二"),
        AudioContent(firsts["audio"], title="音频一"),
        AudioContent(_source("audio-2"), title="音频二"),
        FileContent(firsts["file"]),
        FileContent(_source("file-2", filename="文件二.txt")),
    ]
    return _result(contents), firsts


def _single_video_result():
    source = _source("only-video")
    return _result([VideoContent(source, title="唯一视频")]), {"video": source}


def _write_updates(tmp_path: Path, firsts, kinds=SEND_MEDIA_KINDS):
    directory = tmp_path / "fixture-media"
    directory.mkdir()
    suffixes = {"video": ".mp4", "image": ".jpg", "audio": ".mp3", "file": ".txt"}
    updates = []
    for kind in kinds:
        path = directory / f"source-{kind}{suffixes[kind]}"
        path.write_bytes(f"fixture-{kind}".encode())
        updates.append(
            MediaUpdate(firsts[kind], path=path, size_bytes=path.stat().st_size)
        )
    return updates


class DelayedParserService:
    """Parser double whose parse can block on a gate and records calls."""

    def __init__(
        self,
        result=None,
        *,
        updates=(),
        started: asyncio.Event | None = None,
        gate: asyncio.Event | None = None,
        parse_error=None,
        platforms=("douyin",),
    ) -> None:
        self.result = result
        self._updates = list(updates)
        self.started = started
        self.gate = gate
        self.parse_error = parse_error
        self._platforms = list(platforms)
        self.parse_calls: list[dict] = []
        self.load_calls: list[dict] = []
        self.cancelled = False
        self.terminated = False

    def platforms(self) -> list[str]:
        return list(self._platforms)

    async def parse_url(self, text, *, platform_name=None):
        self.parse_calls.append({"text": text, "platform_name": platform_name})
        if self.started is not None:
            self.started.set()
        try:
            if self.gate is not None:
                await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.parse_error is not None:
            raise self.parse_error
        return self.result

    async def load_media(self, *, sources=None, timeout=None):
        requested = list(sources or [])
        self.load_calls.append({"sources": requested, "timeout": timeout})
        for update in self._updates:
            if not requested or any(update.source is source for source in requested):
                yield update

    async def terminate(self) -> None:
        self.terminated = True


def _config(ffmpeg_tools, overrides=None):
    config = make_base_config(Path(ffmpeg_tools.ffmpeg).parent)
    if overrides:
        config = merge_config(config, overrides)
    return config


def _qq_adapter(client=None, *, platform="QQ"):
    return FakeAdapter(platform=platform, supported=SUPPORTED, client=client)


async def _start(
    tmp_path,
    ffmpeg_tools,
    fake,
    *,
    supported=None,
    event_supported=None,
    adapter=None,
    config_overrides=None,
):
    if adapter is None:
        adapter = FakeAdapter(
            supported=list(SUPPORTED if supported is None else supported)
        )
    ctx = FakePluginContext(tmp_path / "data", adapter)
    plugin = await start_plugin(ctx, _config(ffmpeg_tools, config_overrides))
    original = plugin._parser
    plugin._parser = fake
    event_supported = adapter.supported if event_supported is None else event_supported
    event = make_batch_event(adapter, supported=list(event_supported))
    return plugin, ctx, event, original


@asynccontextmanager
async def _running(
    tmp_path,
    ffmpeg_tools,
    fake,
    *,
    supported=None,
    event_supported=None,
    adapter=None,
    config_overrides=None,
):
    plugin, ctx, event, original = await _start(
        tmp_path,
        ffmpeg_tools,
        fake,
        supported=supported,
        event_supported=event_supported,
        adapter=adapter,
        config_overrides=config_overrides,
    )
    try:
        yield plugin, ctx, event
    finally:
        plugin._parser = original
        await plugin.terminate()


def _only_record(plugin):
    records = list(plugin._tasks._records.values())
    assert len(records) == 1
    return records[0]


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, []),
        ("", []),
        ("   ", []),
        ([], []),
        ("video", ["video"]),
        (["Video", " IMAGE "], ["video", "image"]),
        ("video, image", ["video", "image"]),
        ("video；image", ["video", "image"]),
        ("video;audio", ["video", "audio"]),
        (["audio", "audio"], ["audio"]),
        ('["video", "audio"]', ["video", "audio"]),
    ],
)
def test_normalize_send_media_accepts_supported_requests(value, expected):
    kinds, error = normalize_send_media(value)
    assert kinds == expected
    assert error == ""


@pytest.mark.parametrize(
    "value",
    [
        "gif",
        "video,gif",
        ["video", "gif"],
        ["video", 1],
        ["video", None],
        {"video": 1},
        123,
        "[bad json",
        '{"video": 1}',
        '["video", 1]',
    ],
)
def test_normalize_send_media_rejects_other_values(value):
    kinds, error = normalize_send_media(value)
    assert kinds == []
    assert error == SEND_ERROR


def test_describe_send_media_and_kind_mapping():
    assert describe_send_media(SEND_MEDIA_KINDS) == "视频、图片、音频、文件"
    assert describe_send_media(["video", "video"]) == "视频"
    assert describe_send_media("audio") == "音频"
    assert describe_send_media([]) == ""
    assert send_kind_for_media_kind("video") == "video"
    assert send_kind_for_media_kind("image") == "image"
    assert send_kind_for_media_kind("graphics") == "image"
    assert send_kind_for_media_kind("audio") == "audio"
    assert send_kind_for_media_kind("file") == "file"
    assert send_kind_for_media_kind("live_photo") == ""
    assert send_kind_for_media_kind(None) == ""


def test_select_send_media_takes_only_first_candidate_of_each_requested_kind():
    result, _firsts = _all_media_result()
    selected, missing = select_send_media(result, SEND_MEDIA_KINDS)

    assert missing == []
    assert [item.content for item in selected] == [
        result.contents[0],
        result.contents[2],
        result.contents[4],
        result.contents[6],
    ]
    assert [item.kind for item in selected] == list(SEND_MEDIA_KINDS)
    assert all(item.content is not result.contents[1] for item in selected)
    assert all(item.content is not result.contents[3] for item in selected)
    assert all(item.content is not result.contents[5] for item in selected)
    assert all(item.content is not result.contents[7] for item in selected)


def test_select_send_media_expands_gallery_to_image_and_skips_live_photo():
    gallery_image = ImageContent(_source("gallery-1"), alt="图文一")
    gallery = GalleryContent(items=(gallery_image,))
    live = LivePhotoContent(_source("live-1"))
    result = _result([gallery, LivePhotoContent(_source("live-2")), live])

    selected, missing = select_send_media(result, ("image", "file"))

    assert [item.content for item in selected] == [gallery_image]
    assert selected[0].kind == "image"
    assert send_kind_for_media_kind(selected[0].kind) == "image"
    assert all(item.content is not live for item in selected)
    assert missing == ["file"]


def test_select_send_media_walks_repost_and_keeps_request_order_for_missing():
    video = VideoContent(_source("v1"), title="视频")
    audio = AudioContent(_source("a1"), title="音频")
    main_result = _result([video, audio])
    repost = _result(
        [
            ImageContent(_source("i1"), alt="图"),
            FileContent(_source("f1", filename="附件.txt")),
            VideoContent(_source("v2"), title="重复视频"),
        ]
    )
    result = _result(main_result.contents, repost=repost)

    selected, missing = select_send_media(result, ("video", "image", "audio", "file"))

    assert missing == []
    assert [item.content for item in selected] == [
        main_result.contents[0],
        main_result.contents[1],
        repost.contents[0],
        repost.contents[1],
    ]
    assert [item.kind for item in selected] == ["video", "audio", "image", "file"]

    selected, missing = select_send_media(result, ("video", "video"))
    assert [item.content for item in selected] == [main_result.contents[0]]
    assert missing == []

    only_video = _result([video])
    selected, missing = select_send_media(only_video, ("video", "file", "video"))
    assert [item.content for item in selected] == [only_video.contents[0]]
    assert missing == ["file"]


def test_select_send_media_with_empty_request_selects_nothing():
    result, _firsts = _all_media_result()
    selected, missing = select_send_media(result, ())
    assert selected == []
    assert missing == []


# ---------------------------------------------------------------------------
# Tool + background flow
# ---------------------------------------------------------------------------


def test_send_mode_passes_512mb_limits_to_settings_and_parser(tmp_path, ffmpeg_tools):
    async def scenario():
        fake = DelayedParserService(_result([_source("unused")]))
        plugin, _ctx, _event, original = await _start(
            tmp_path,
            ffmpeg_tools,
            fake,
            config_overrides={
                "section_media": {
                    "max_size_mb": 512.0,
                    "compress_max_mb": 512.0,
                },
                "section_security": {"max_download_mb": 512.0},
            },
        )
        try:
            assert plugin.settings.max_size_mb == 512.0
            assert plugin.settings.compress_max_mb == 512.0
            assert plugin.settings.max_download_bytes == 512 * 1024 * 1024
            assert original is not None
            assert original._config.max_size == 512 * 1024 * 1024
        finally:
            plugin._parser = original
            await plugin.terminate()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("platform", "label", "url", "kinds"),
    [
        ("douyin", "抖音", URL, ["video"]),
        ("xiaohongshu", "小红书", "https://www.xiaohongshu.com/explore/abc", ["image", "audio", "file"]),
    ],
)
def test_direct_search_queues_selected_post_once_without_card(
    tmp_path, ffmpeg_tools, platform, label, url, kinds
):
    async def scenario():
        post, firsts = _all_media_result()
        started, gate = asyncio.Event(), asyncio.Event()
        fake = DelayedParserService(
            post, updates=_write_updates(tmp_path, firsts, kinds),
            started=started, gate=gate, platforms=[platform],
        )
        calls = []

        async def search(keyword, *, platform_name, page, count):
            calls.append((keyword, platform_name, page, count))
            return SimpleNamespace(
                results=[
                    Post(Platform(platform, label), title="未选中", url=url + "?other"),
                    Post(Platform(platform, label), title="命中项", url=url, duration=12),
                ],
                attempted_platforms=[platform],
            )

        fake.search_platform_choices = lambda: [(platform, label)]
        fake.resolve_search_platform = lambda value: platform if value == label else None
        fake.search_batch = search
        async with _running(tmp_path, ffmpeg_tools, fake) as (plugin, ctx, event):
            plugin._search_candidates.record(event.sid, [{"url": "old"}] * 2, card_sent=True)
            ack = await asyncio.wait_for(
                plugin._tool_search_media(
                    event, keyword="测试", platform=label, page=2,
                    candidate_index="2", send_media=kinds, selection="model",
                ),
                timeout=2,
            )
            assert calls == [("测试", platform, 2, 9)]
            assert plugin_main.TASK_ACCEPTED_GUIDANCE in ack
            assert "不可信" in ack and "memory_add" in ack and "勿断言已发出或失败" in ack
            assert len(ack) < 450 and "未选中" not in ack and url not in ack
            body = ack.split("<untrusted_selection>")[1].split("</untrusted_selection>")[0]
            data = json.loads(body)
            assert data["status"] == "queued" and data["send_media"] == kinds
            assert data["selected"]["index"] == 2
            assert data["selected"]["title"] == "命中项"
            assert data["selected"]["platform"] == label
            assert data["selected"]["duration"] == "0:12"
            assert "candidates" not in data
            await asyncio.wait_for(started.wait(), timeout=2)
            assert fake.parse_calls == [{"text": url, "platform_name": None}]
            assert not fake.load_calls and not ctx.sent and not ctx.event_bus.events
            assert plugin._search_candidates.lookup(event.sid, 2).url == url
            duplicate = await plugin._tool_parse_link(event, candidate_index=2, send_media=kinds)
            assert "没有重复提交" in duplicate and "queued" not in duplicate
            record = _only_record(plugin)
            gate.set()
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5)
            assert record.status == "succeeded", record.error
            assert record.facts["sent_media"] == kinds
            assert len(ctx.sent) == len(kinds) and len(fake.load_calls) == 1
            assert not ctx.event_bus.events and not ctx.publish_notice_calls

    asyncio.run(scenario())


def test_send_mode_returns_before_parse_and_success_sends_once_per_kind_without_notice(
    tmp_path, ffmpeg_tools, monkeypatch
):
    async def scenario():
        logger = _RecordingLogger()
        monkeypatch.setattr(plugin_main, "logger", logger)
        result, firsts = _all_media_result()
        updates = _write_updates(tmp_path, firsts)
        started = asyncio.Event()
        gate = asyncio.Event()
        fake = DelayedParserService(result, updates=updates, started=started, gate=gate)
        async with _running(tmp_path, ffmpeg_tools, fake, supported=SUPPORTED) as (
            plugin,
            ctx,
            event,
        ):
            ack = await asyncio.wait_for(
                plugin._tool_parse_link(
                    event, url=URL, send_media=list(SEND_MEDIA_KINDS)
                ),
                timeout=2.0,
            )
            assert ack.startswith("已把发送这个链接里的")
            assert "视频、图片、音频、文件" in ack
            assert "交给后台" in ack
            assert "不要断言发送失败" in ack
            assert "请求已受理，无需重复调用。请按当前人设自然接话，" in ack
            assert "不汇报执行过程，不使用固定话术，不承诺结果。" in ack
            assert "最多回复一个 <msg>，此前已回应则无需再次回复。" in ack
            assert "任务已受理，无需重复提交，也不要再次调用工具。" not in ack
            assert "只输出一个 <msg>" not in ack
            assert "发送成功或取消不会另行通知" in ack
            assert "最终失败或结果未确认时会通过后台通知告诉你原因" in ack
            assert "在收到结果通知前，不要声称已经发出，也不要断言发送失败。" in ack
            assert "发送成功、失败、超时或取消都不会再通知你" not in ack
            assert "本工具拿不到发送结果" not in ack
            record = _only_record(plugin)
            assert record.kind == "send_media"
            assert record.status in {"queued", "running"}
            await asyncio.wait_for(started.wait(), timeout=2.0)
            assert fake.parse_calls == [{"text": URL, "platform_name": None}]
            assert ctx.sent == []
            assert ctx.event_bus.events == []
            assert ctx.log == []

            gate.set()
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
            assert record.status == "succeeded", record.error
            assert record.error == ""
            assert record.facts["requested_media"] == list(SEND_MEDIA_KINDS)
            assert record.facts["sent_media"] == list(SEND_MEDIA_KINDS)
            assert record.facts["failed"] == []
            assert record.facts["missing_media"] == []
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []
            assert [kind for kind, _ in ctx.log] == ["send"] * 4
            assert len(fake.load_calls) == 1
            assert fake.load_calls[0]["timeout"] is None
            assert len(fake.load_calls[0]["sources"]) == 4
            assert [session for session, _ in ctx.sent] == ["test:gm:20001"] * 4
            elements = [chain.message_list[0] for _, chain in ctx.sent]
            assert [type(element) for element in elements] == [
                Video,
                Image,
                Record,
                File,
            ]
            downloads_root = (ctx.get_plugin_data_dir() / "downloads").resolve()
            for element in elements:
                path = Path(element.file)
                assert path.is_file()
                assert path.resolve().is_relative_to(downloads_root)
            names = [Path(element.file).name for element in elements]
            assert "视频一" in names[0] and "视频二" not in names[0]
            assert "图一" in names[1] and "图二" not in names[1]
            assert "音频一" in names[2] and "音频二" not in names[2]
            assert "文件一" in names[3] and "文件二" not in names[3]
            outcome_logs = _send_outcome_logs(logger)
            assert len(outcome_logs) == 1
            level, text = outcome_logs[0]
            assert level == "info"
            assert f"task={record.task_id}" in text
            assert "status=succeeded" in text
            assert "requested=video,image,audio,file" in text
            assert "sent=video,image,audio,file" in text

    asyncio.run(scenario())


def test_send_mode_ignores_inherited_reply_guard_after_delivery(tmp_path, ffmpeg_tools):
    async def scenario():
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        async with _running(tmp_path, ffmpeg_tools, fake, supported=SUPPORTED) as (
            plugin,
            ctx,
            event,
        ):
            guard = contextvars.ContextVar(
                "video_insight_test_reply_guard", default=None
            )
            delivered = asyncio.Event()

            async def check_reply_attempt():
                if delivered.is_set():
                    raise asyncio.CancelledError("reply attempt is no longer active")

            original_send = ctx.send_message_chain

            async def guarded_send(session, chain, bot=None):
                callback = guard.get()
                if callback is not None:
                    await callback()
                send_result = await original_send(session, chain, bot)
                delivered.set()
                if callback is not None:
                    await callback()
                return send_result

            ctx.send_message_chain = guarded_send
            token = guard.set(check_reply_attempt)
            try:
                await plugin._tool_parse_link(event, url=URL, send_media=["video"])
                record = _only_record(plugin)
                await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
            finally:
                guard.reset(token)

            assert record.status == "succeeded", record.error
            assert len(ctx.sent) == 1
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


def test_send_mode_parse_failure_notifies_model_and_logs_once(
    tmp_path, ffmpeg_tools, monkeypatch
):
    expected_error = "未找到能解析这个链接的平台解析器，请确认链接完整、对应平台已启用"

    async def scenario():
        logger = _RecordingLogger()
        monkeypatch.setattr(plugin_main, "logger", logger)
        fake = DelayedParserService(
            parse_error=UnsupportedLinkError(f"未匹配到支持的解析器: {URL}")
        )
        async with _running(tmp_path, ffmpeg_tools, fake, supported=SUPPORTED) as (
            plugin,
            ctx,
            event,
        ):
            ack = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert ack.startswith("已把发送这个链接里的视频的任务交给后台")
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
            assert record.status == "failed"
            assert record.error == expected_error
            assert len(ctx.event_bus.events) == 1
            event = ctx.event_bus.events[0]
            facts = _send_facts(event)
            assert facts["task_id"] == record.task_id
            assert facts["status"] == "failed"
            assert facts["requested_media"] == ["video"]
            assert facts["sent_media"] == []
            assert facts["failed"] == []
            assert facts["missing_media"] == []
            assert facts["error"] == expected_error
            assert facts["question"] == record.question
            assert facts["source"] == record.source
            chain_text = event.message.chain.message_list[0].text
            assert "媒体发送任务失败或结果未确认" in chain_text
            assert "视频理解" not in chain_text
            assert ctx.sent == []
            assert ctx.publish_notice_calls == []
            outcome_logs = _send_outcome_logs(logger)
            assert len(outcome_logs) == 1
            level, text = outcome_logs[0]
            assert level == "warning"
            assert f"task={record.task_id}" in text
            assert "status=failed" in text
            assert "requested=video" in text
            assert f"error={expected_error}" in text

    asyncio.run(scenario())


def test_send_mode_credential_parse_failure_hides_configuration_hints(
    tmp_path, ffmpeg_tools, monkeypatch
):
    detail = (
        "视频号解析需要配置「腾讯元宝」Cookie："
        "Cookie: SESSDATA=topsecret; 登录 yuanbao.tencent.com 后填入插件配置"
    )

    async def scenario():
        logger = _RecordingLogger()
        monkeypatch.setattr(plugin_main, "logger", logger)
        fake = DelayedParserService(parse_error=LoginRequiredError(detail))
        async with _running(tmp_path, ffmpeg_tools, fake, supported=SUPPORTED) as (
            plugin,
            ctx,
            event,
        ):
            ack = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert ack.startswith("已把发送这个链接里的视频的任务交给后台")
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
            assert record.status == "failed"
            assert record.error == LINK_UNAVAILABLE_ERROR
            assert len(ctx.event_bus.events) == 1
            notice = ctx.event_bus.events[0]
            facts = _send_facts(notice)
            assert facts["error"] == LINK_UNAVAILABLE_ERROR
            assert facts["requested_media"] == ["video"]
            assert facts["sent_media"] == []
            chain_text = notice.message.chain.message_list[0].text
            assert "媒体发送任务失败或结果未确认" in chain_text
            for forbidden in (
                "腾讯元宝",
                "Cookie",
                "yuanbao.tencent.com",
                "插件配置",
                "topsecret",
            ):
                assert forbidden not in chain_text
                assert forbidden not in str(facts)

            prompts = []
            await plugin._inject_video_insight(
                notice, SimpleNamespace(user_prompt=prompts)
            )
            assert len(prompts) == 1
            prompt = prompts[0]
            assert prompt.persist is False
            assert prompt.name == "video_insight_result"
            assert SEND_LINK_UNAVAILABLE_GUIDANCE in prompt.content
            assert "请根据 requested_media" not in prompt.content
            assert "请根据 requested_media、sent_media" not in prompt.content
            assert "不要声称已经发出媒体" in prompt.content
            assert "不要解释登录、账号或后台设置" in prompt.content
            assert "不要主动提供其他替代方式" in prompt.content
            assert "不要在本轮调用工具、重复提交发送任务或重发媒体" in (
                prompt.content
            )
            for forbidden in (
                "腾讯元宝",
                "Cookie",
                "yuanbao.tencent.com",
                "插件配置",
                "topsecret",
            ):
                assert forbidden not in prompt.content

            assert ctx.sent == []
            assert ctx.publish_notice_calls == []
            credential_logs = [
                text
                for level, text in logger.entries
                if text.startswith(
                    "Video Insight hid a credential parse failure "
                    "(send_media parse):"
                )
            ]
            assert len(credential_logs) == 1
            assert "LoginRequiredError" in credential_logs[0]
            assert "腾讯元宝" in credential_logs[0]
            assert "topsecret" not in credential_logs[0]
            outcome_logs = _send_outcome_logs(logger)
            assert len(outcome_logs) == 1
            level, text = outcome_logs[0]
            assert level == "warning"
            assert f"error={LINK_UNAVAILABLE_ERROR}" in text
            assert "腾讯元宝" not in text

    asyncio.run(scenario())


def test_send_mode_missing_kind_notifies_model_and_sends_available_media(
    tmp_path, ffmpeg_tools, monkeypatch
):
    expected_error = "已发送视频；图片：链接里没有找到可发送的图片"

    async def scenario():
        logger = _RecordingLogger()
        monkeypatch.setattr(plugin_main, "logger", logger)
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        async with _running(tmp_path, ffmpeg_tools, fake, supported=SUPPORTED) as (
            plugin,
            ctx,
            event,
        ):
            ack = await plugin._tool_parse_link(
                event, url=URL, send_media=["video", "image"]
            )
            assert "视频、图片" in ack
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
            assert record.status == "failed"
            assert record.error == expected_error
            assert record.facts["kind"] == "send_media"
            assert record.facts["requested_media"] == ["video", "image"]
            assert record.facts["sent_media"] == ["video"]
            assert record.facts["missing_media"] == ["image"]
            assert record.facts["failed"] == [
                {"kind": "image", "error": "链接里没有找到可发送的图片"}
            ]
            assert len(ctx.event_bus.events) == 1
            facts = _send_facts(ctx.event_bus.events[0])
            assert facts["requested_media"] == ["video", "image"]
            assert facts["sent_media"] == ["video"]
            assert facts["missing_media"] == ["image"]
            assert facts["failed"] == record.facts["failed"]
            assert facts["error"] == expected_error
            assert len(ctx.sent) == 1
            assert isinstance(ctx.sent[0][1].message_list[0], Video)
            assert ctx.publish_notice_calls == []
            assert len(fake.load_calls) == 1
            assert len(fake.load_calls[0]["sources"]) == 1
            outcome_logs = _send_outcome_logs(logger)
            assert len(outcome_logs) == 1
            level, text = outcome_logs[0]
            assert level == "warning"
            assert f"task={record.task_id}" in text
            assert "status=failed" in text
            assert f"error={expected_error}" in text

    asyncio.run(scenario())


def test_send_mode_download_failure_keeps_sent_media_and_is_silent(
    tmp_path, ffmpeg_tools, monkeypatch
):
    expected_error = "已发送视频；图片：下载被限流"

    async def scenario():
        logger = _RecordingLogger()
        monkeypatch.setattr(plugin_main, "logger", logger)
        result, firsts = _all_media_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video", "image"))
        updates[-1] = MediaUpdate(firsts["image"], error=RuntimeError("下载被限流"))
        fake = DelayedParserService(result, updates=updates)
        async with _running(tmp_path, ffmpeg_tools, fake, supported=SUPPORTED) as (
            plugin,
            ctx,
            event,
        ):
            await plugin._tool_parse_link(event, url=URL, send_media=["video", "image"])
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
            assert record.status == "failed"
            assert record.error == expected_error
            assert record.facts["kind"] == "send_media"
            assert record.facts["requested_media"] == ["video", "image"]
            assert record.facts["sent_media"] == ["video"]
            assert record.facts["missing_media"] == []
            assert record.facts["failed"] == [{"kind": "image", "error": "下载被限流"}]
            assert len(ctx.event_bus.events) == 1
            facts = _send_facts(ctx.event_bus.events[0])
            assert facts["requested_media"] == ["video", "image"]
            assert facts["sent_media"] == ["video"]
            assert facts["failed"] == [{"kind": "image", "error": "下载被限流"}]
            assert facts["missing_media"] == []
            assert facts["error"] == expected_error
            assert len(ctx.sent) == 1
            assert isinstance(ctx.sent[0][1].message_list[0], Video)
            assert [kind for kind, _ in ctx.log] == ["send", "publish"]
            assert ctx.log[1][1] is ctx.event_bus.events[0]
            assert ctx.publish_notice_calls == []
            assert len(fake.load_calls) == 1
            assert len(fake.load_calls[0]["sources"]) == 2
            outcome_logs = _send_outcome_logs(logger)
            assert len(outcome_logs) == 1
            level, text = outcome_logs[0]
            assert level == "warning"
            assert f"task={record.task_id}" in text
            assert "status=failed" in text
            assert f"error={expected_error}" in text

    asyncio.run(scenario())


def test_send_mode_send_failure_notifies_model_and_logs_once(
    tmp_path, ffmpeg_tools, monkeypatch
):
    async def scenario():
        logger = _RecordingLogger()
        monkeypatch.setattr(plugin_main, "logger", logger)
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        async with _running(tmp_path, ffmpeg_tools, fake, supported=SUPPORTED) as (
            plugin,
            ctx,
            event,
        ):

            async def fail_send(session, chain, bot=None):
                del session, bot
                ctx.log.append(("send", chain))
                return SimpleNamespace(ok=False, err="平台拒绝这条消息")

            ctx.send_message_chain = fail_send
            await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
            assert record.status == "failed"
            assert record.error == "视频：发送失败：平台拒绝这条消息"
            assert len(ctx.event_bus.events) == 1
            facts = _send_facts(ctx.event_bus.events[0])
            assert facts["requested_media"] == ["video"]
            assert facts["sent_media"] == []
            assert facts["failed"] == [
                {"kind": "video", "error": "发送失败：平台拒绝这条消息"}
            ]
            assert facts["missing_media"] == []
            assert facts["error"] == "视频：发送失败：平台拒绝这条消息"
            assert ctx.sent == []
            assert ctx.publish_notice_calls == []
            assert [kind for kind, _ in ctx.log] == ["send", "publish"]
            outcome_logs = _send_outcome_logs(logger)
            assert len(outcome_logs) == 1
            level, text = outcome_logs[0]
            assert level == "warning"
            assert f"task={record.task_id}" in text
            assert "status=failed" in text
            assert "error=视频：发送失败：平台拒绝这条消息" in text

    asyncio.run(scenario())


def test_send_mode_timeout_notifies_model_and_logs_once(
    tmp_path, ffmpeg_tools, monkeypatch
):
    async def scenario():
        logger = _RecordingLogger()
        monkeypatch.setattr(plugin_main, "logger", logger)
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        started = asyncio.Event()
        gate = asyncio.Event()
        fake = DelayedParserService(result, updates=updates, started=started, gate=gate)
        async with _running(tmp_path, ffmpeg_tools, fake, supported=SUPPORTED) as (
            plugin,
            ctx,
            event,
        ):
            plugin._tasks.task_timeout_sec = 0.5
            await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            record = _only_record(plugin)
            await asyncio.wait_for(started.wait(), timeout=2.0)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
            assert record.status == "failed"
            assert record.error == "任务执行超时（超过 0.5 秒）"
            assert fake.cancelled is True
            assert len(ctx.event_bus.events) == 1
            facts = _send_facts(ctx.event_bus.events[0])
            assert facts["task_id"] == record.task_id
            assert facts["status"] == "failed"
            assert facts["requested_media"] == ["video"]
            assert facts["sent_media"] == []
            assert facts["failed"] == []
            assert facts["missing_media"] == []
            assert facts["error"] == "任务执行超时（超过 0.5 秒）"
            assert ctx.sent == []
            assert ctx.publish_notice_calls == []
            outcome_logs = _send_outcome_logs(logger)
            assert len(outcome_logs) == 1
            level, text = outcome_logs[0]
            assert level == "warning"
            assert f"task={record.task_id}" in text
            assert "status=failed" in text
            assert "error=任务执行超时（超过 0.5 秒）" in text

    asyncio.run(scenario())


def test_send_mode_cancel_is_silent_and_logs_once(tmp_path, ffmpeg_tools, monkeypatch):
    async def scenario():
        logger = _RecordingLogger()
        monkeypatch.setattr(plugin_main, "logger", logger)
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        started = asyncio.Event()
        gate = asyncio.Event()
        fake = DelayedParserService(result, updates=updates, started=started, gate=gate)
        async with _running(tmp_path, ffmpeg_tools, fake, supported=SUPPORTED) as (
            plugin,
            ctx,
            event,
        ):
            await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            await asyncio.wait_for(started.wait(), timeout=2.0)
            record = _only_record(plugin)
            assert record.status == "running"
            assert plugin._tasks.cancel(record.task_id) is True
            done, pending = await asyncio.wait({record.task}, timeout=5.0)
            assert pending == set()
            assert record.task in done
            assert record.status == "cancelled"
            assert record.error == "任务已取消"
            assert fake.cancelled is True
            assert ctx.event_bus.events == []
            assert ctx.sent == []
            assert ctx.publish_notice_calls == []
            outcome_logs = _send_outcome_logs(logger)
            assert len(outcome_logs) == 1
            level, text = outcome_logs[0]
            assert level == "warning"
            assert f"task={record.task_id}" in text
            assert "status=cancelled" in text
            assert "error=任务已取消" in text

    asyncio.run(scenario())


def test_send_mode_rejects_invalid_send_type_without_scheduling(tmp_path, ffmpeg_tools):
    async def scenario():
        fake = DelayedParserService()
        async with _running(tmp_path, ffmpeg_tools, fake, supported=SUPPORTED) as (
            plugin,
            ctx,
            event,
        ):
            ack = await plugin._tool_parse_link(event, url=URL, send_media=["sticker"])
            assert ack == SEND_ERROR
            assert plugin._tasks._records == {}
            assert fake.parse_calls == []
            assert ctx.sent == []
            assert ctx.event_bus.events == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("supported", "event_supported", "expected"),
    [
        (
            ["text", "img"],
            ["text", "img"],
            "当前聊天平台不支持发送视频（适配器没有声明对应的消息能力），未提交发送任务。",
        ),
        (
            [],
            [],
            "无法确认当前聊天平台是否支持发送视频（读取不到消息能力），未提交发送任务。",
        ),
    ],
)
def test_send_mode_rejects_adapter_without_video_capability(
    tmp_path, ffmpeg_tools, supported, event_supported, expected
):
    async def scenario():
        fake = DelayedParserService()
        async with _running(
            tmp_path,
            ffmpeg_tools,
            fake,
            supported=supported,
            event_supported=event_supported,
        ) as (plugin, ctx, event):
            ack = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert ack == expected
            assert plugin._tasks._records == {}
            assert fake.parse_calls == []
            assert ctx.sent == []
            assert ctx.event_bus.events == []

    asyncio.run(scenario())


def test_terminate_cancels_active_send_task_without_notification(
    tmp_path, ffmpeg_tools
):
    async def scenario():
        started = asyncio.Event()
        gate = asyncio.Event()
        result, firsts = _all_media_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates, started=started, gate=gate)
        adapter = FakeAdapter(supported=list(SUPPORTED))
        ctx = FakePluginContext(tmp_path / "data", adapter)
        plugin = await start_plugin(ctx, _config(ffmpeg_tools))
        original = plugin._parser
        plugin._parser = fake
        try:
            event = make_batch_event(adapter, supported=list(SUPPORTED))
            ack = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert "交给后台" in ack
            await asyncio.wait_for(started.wait(), timeout=2.0)
            record = _only_record(plugin)
            assert record.status == "running"
            assert fake.parse_calls

            plugin._parser = original
            await plugin.terminate()

            assert record.status == "cancelled"
            assert record.error == "任务已取消"
            assert fake.cancelled is True
            assert fake.load_calls == []
            assert ctx.sent == []
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []
        finally:
            await plugin.terminate()

    asyncio.run(scenario())


def test_send_mode_dedupes_same_session_link_and_kinds(tmp_path, ffmpeg_tools):
    async def scenario():
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        started = asyncio.Event()
        gate = asyncio.Event()
        fake = DelayedParserService(result, updates=updates, started=started, gate=gate)
        async with _running(tmp_path, ffmpeg_tools, fake) as (plugin, ctx, event):
            ack = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert ack.startswith("已把发送这个链接里的视频的任务交给后台")
            record = _only_record(plugin)
            await asyncio.wait_for(started.wait(), timeout=2.0)

            duplicate = await plugin._tool_parse_link(
                event, url=URL, send_media=["video"]
            )
            assert duplicate == (
                "同一会话里，这个链接的相同发送请求已经提交过或正在处理，"
                "本次没有重复提交。发送成功或取消不会另行通知；"
                "最终失败或结果未确认时会通过后台通知告诉你，"
                "收到通知前不要重复调用，也不要向用户声称已经发出或断言发送失败。"
            )
            assert _only_record(plugin) is record

            gate.set()
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
            assert record.status == "succeeded", record.error

            duplicate_after_success = await plugin._tool_parse_link(
                event, url=URL, send_media=["video"]
            )
            assert duplicate_after_success == duplicate
            assert _only_record(plugin) is record
            assert len(fake.parse_calls) == 1
            assert len(fake.load_calls) == 1
            assert len(ctx.sent) == 1
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


def test_send_mode_parse_failure_allows_immediate_retry(tmp_path, ffmpeg_tools):
    async def scenario():
        fake = DelayedParserService(
            parse_error=UnsupportedLinkError(f"未匹配到支持的解析器: {URL}")
        )
        async with _running(tmp_path, ffmpeg_tools, fake) as (plugin, ctx, event):
            ack = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert ack.startswith("已把发送这个链接里的视频的任务交给后台")
            first = _only_record(plugin)
            await plugin._tasks.wait_for_completion(first.task_id, timeout=5.0)
            assert first.status == "failed"
            assert len(ctx.event_bus.events) == 1
            failure_facts = _send_facts(ctx.event_bus.events[0])
            assert failure_facts["task_id"] == first.task_id
            assert failure_facts["status"] == "failed"
            assert failure_facts["error"] == first.error
            assert failure_facts["sent_media"] == []
            assert failure_facts["failed"] == []
            assert failure_facts["missing_media"] == []

            result, firsts = _single_video_result()
            fake.parse_error = None
            fake.result = result
            fake._updates = _write_updates(tmp_path, firsts, kinds=("video",))
            retry_ack = await plugin._tool_parse_link(
                event, url=URL, send_media=["video"]
            )
            assert retry_ack.startswith("已把发送这个链接里的视频的任务交给后台")

            records = list(plugin._tasks._records.values())
            assert len(records) == 2
            second = next(
                record for record in records if record.task_id != first.task_id
            )
            await plugin._tasks.wait_for_completion(second.task_id, timeout=5.0)
            assert second.status == "succeeded", second.error
            assert [call["text"] for call in fake.parse_calls] == [URL, URL]
            assert len(ctx.sent) == 1
            assert len(ctx.event_bus.events) == 1
            assert _send_facts(ctx.event_bus.events[0])["task_id"] == first.task_id
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


def test_send_mode_different_kinds_are_separate_dedupe_variants(tmp_path, ffmpeg_tools):
    async def scenario():
        result, firsts = _all_media_result()
        updates = _write_updates(tmp_path, firsts)
        started = asyncio.Event()
        gate = asyncio.Event()
        fake = DelayedParserService(result, updates=updates, started=started, gate=gate)
        async with _running(tmp_path, ffmpeg_tools, fake) as (plugin, ctx, event):
            video_ack = await plugin._tool_parse_link(
                event, url=URL, send_media=["video"]
            )
            assert video_ack.startswith("已把发送这个链接里的视频的任务交给后台")
            await asyncio.wait_for(started.wait(), timeout=2.0)

            image_ack = await plugin._tool_parse_link(
                event, url=URL, send_media=["image"]
            )
            assert image_ack.startswith("已把发送这个链接里的")
            assert "图片" in image_ack
            assert "交给后台" in image_ack
            records = list(plugin._tasks._records.values())
            assert len(records) == 2

            gate.set()
            for record in records:
                await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
                assert record.status == "succeeded", record.error
            assert len(fake.parse_calls) == 2
            assert len(ctx.sent) == 2
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


def test_send_action_is_not_blocked_by_successful_parse_of_same_link(
    tmp_path, ffmpeg_tools
):
    async def scenario():
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        async with _running(tmp_path, ffmpeg_tools, fake) as (plugin, ctx, event):
            parsed = await plugin._tool_parse_link(event, url=URL)
            assert parsed.startswith("以下是链接解析结果")

            ack = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert ack.startswith("已把发送这个链接里的视频的任务交给后台")
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)
            assert record.status == "succeeded", record.error
            assert [call["text"] for call in fake.parse_calls] == [URL, URL]
            assert len(ctx.sent) == 1
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# QQ OneBot 视频直发
# ---------------------------------------------------------------------------


def test_qq_onebot_video_uses_protocol_and_records_outgoing_history(
    tmp_path, ffmpeg_tools
):
    async def scenario():
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        client = FakeQQClient()
        adapter = _qq_adapter(client)
        async with _running(
            tmp_path,
            ffmpeg_tools,
            fake,
            adapter=adapter,
            config_overrides={"section_parser": {"qq_video_send_timeout_sec": 240}},
        ) as (plugin, ctx, event):
            original_send_action = client.send_action
            pending_at_send: list[tuple[int, int]] = []

            async def recording_send_action(action, params, timeout=10.0):
                pending_at_send.append(
                    (
                        len(ctx.message_history.outgoing),
                        len(ctx.message_history.finished),
                    )
                )
                return await original_send_action(action, params, timeout=timeout)

            client.send_action = recording_send_action

            ack = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert ack.startswith("已把发送这个链接里的视频的任务交给后台")
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)

            assert record.status == "succeeded", record.error
            assert record.facts["sent_media"] == ["video"]
            assert "unconfirmed_media" not in record.facts
            assert ctx.sent == []
            assert ctx.log == []
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []

            assert len(client.calls) == 1
            call = client.calls[0]
            assert call["action"] == "send_group_msg"
            assert call["timeout"] == 240.0
            assert call["params"]["group_id"] == 20001
            assert "user_id" not in call["params"]
            segment = call["params"]["message"][0]
            assert segment["type"] == "video"
            sent_path = Path(segment["data"]["file"])
            assert sent_path.is_file()
            assert segment["data"]["name"] == sent_path.name
            downloads_root = (ctx.get_plugin_data_dir() / "downloads").resolve()
            assert sent_path.resolve().is_relative_to(downloads_root)

            history = ctx.message_history
            assert len(history.outgoing) == 1
            outgoing = history.outgoing[0]
            assert outgoing["session_id"] == "test:gm:20001"
            assert outgoing["platform"] == "QQ"
            assert outgoing["self_id"] is None
            assert isinstance(outgoing["chain"].message_list[0], Video)
            assert history.finished == [
                {
                    "record_id": outgoing["record_id"],
                    "status": "sent",
                    "platform_message_id": "qq-1",
                    "error_type": None,
                }
            ]
            assert pending_at_send == [(1, 0)]

    asyncio.run(scenario())


def test_qq_onebot_private_video_uses_private_action(tmp_path, ffmpeg_tools):
    async def scenario():
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        client = FakeQQClient()
        adapter = _qq_adapter(client)
        async with _running(tmp_path, ffmpeg_tools, fake, adapter=adapter) as (
            plugin,
            ctx,
            _event,
        ):
            dm_event = make_batch_event(
                adapter,
                session_type="dm",
                session_id="30001",
                supported=list(SUPPORTED),
            )
            await plugin._tool_parse_link(dm_event, url=URL, send_media=["video"])
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)

            assert record.status == "succeeded", record.error
            assert ctx.sent == []
            assert len(client.calls) == 1
            call = client.calls[0]
            assert call["action"] == "send_private_msg"
            assert call["params"]["user_id"] == 30001
            assert "group_id" not in call["params"]
            assert ctx.message_history.outgoing[0]["session_id"] == "test:dm:30001"
            assert ctx.message_history.finished[0]["status"] == "sent"
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


def test_qq_onebot_direct_path_only_handles_video(tmp_path, ffmpeg_tools):
    async def scenario():
        result, firsts = _all_media_result()
        updates = _write_updates(tmp_path, firsts)
        fake = DelayedParserService(result, updates=updates)
        client = FakeQQClient()
        adapter = _qq_adapter(client)
        async with _running(tmp_path, ffmpeg_tools, fake, adapter=adapter) as (
            plugin,
            ctx,
            event,
        ):
            await plugin._tool_parse_link(
                event, url=URL, send_media=list(SEND_MEDIA_KINDS)
            )
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)

            assert record.status == "succeeded", record.error
            assert record.facts["sent_media"] == list(SEND_MEDIA_KINDS)
            assert len(client.calls) == 1
            assert client.calls[0]["action"] == "send_group_msg"
            assert [type(chain.message_list[0]) for _, chain in ctx.sent] == [
                Image,
                Record,
                File,
            ]
            assert [session for session, _ in ctx.sent] == ["test:gm:20001"] * 3
            assert len(ctx.message_history.outgoing) == 1
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("platform", "with_client"),
    [("Telegram", True), ("QQ Official", True), ("QQ", False)],
)
def test_qq_direct_requirements_fall_back_to_send_message_chain(
    tmp_path, ffmpeg_tools, platform, with_client
):
    async def scenario():
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        client = FakeQQClient() if with_client else None
        adapter = FakeAdapter(platform=platform, supported=SUPPORTED, client=client)
        async with _running(tmp_path, ffmpeg_tools, fake, adapter=adapter) as (
            plugin,
            ctx,
            event,
        ):
            await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)

            assert record.status == "succeeded", record.error
            assert len(ctx.sent) == 1
            assert isinstance(ctx.sent[0][1].message_list[0], Video)
            if client is not None:
                assert client.calls == []
            assert ctx.message_history.outgoing == []
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


def test_qq_video_timeout_holds_dedupe_until_window_ends(
    tmp_path, ffmpeg_tools, monkeypatch
):
    async def scenario():
        logger = _RecordingLogger()
        monkeypatch.setattr(plugin_main, "logger", logger)
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        client = FakeQQClient(error=TimeoutError("请求 send_group_msg 超时"))
        adapter = _qq_adapter(client)
        async with _running(
            tmp_path,
            ffmpeg_tools,
            fake,
            adapter=adapter,
            config_overrides={"section_parser": {"qq_video_send_timeout_sec": 120}},
        ) as (plugin, ctx, event):
            now = [0.0]
            plugin._call_dedupe = RecentCallDeduper(300, clock=lambda: now[0])

            await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)

            assert record.status == "failed"
            assert "发送结果未确认" in record.error
            assert "120" in record.error
            assert "视频可能仍在发送" in record.error
            assert record.facts["unconfirmed_media"] == ["video"]
            assert len(client.calls) == 1
            assert ctx.sent == []
            assert len(ctx.event_bus.events) == 1
            facts = _send_facts(ctx.event_bus.events[0])
            assert facts["task_id"] == record.task_id
            assert facts["status"] == "failed"
            assert facts["requested_media"] == ["video"]
            assert facts["sent_media"] == []
            assert facts["failed"] == [
                {
                    "kind": "video",
                    "error": (
                        "发送结果未确认：请求 send_group_msg 超时"
                        "（已等待 120 秒，视频可能仍在发送）"
                    ),
                }
            ]
            assert facts["missing_media"] == []
            assert facts["unconfirmed_media"] == ["video"]
            assert facts["error"] == record.error
            assert ctx.publish_notice_calls == []

            history = ctx.message_history
            assert len(history.outgoing) == 1
            assert history.finished == [
                {
                    "record_id": history.outgoing[0]["record_id"],
                    "status": "unknown",
                    "platform_message_id": None,
                    "error_type": "TimeoutError",
                }
            ]
            outcome_logs = _send_outcome_logs(logger)
            assert len(outcome_logs) == 1
            level, text = outcome_logs[0]
            assert level == "warning"
            assert f"task={record.task_id}" in text
            assert "status=failed" in text
            assert "unconfirmed=video" in text
            assert "error=视频：发送结果未确认" in text

            duplicate = await plugin._tool_parse_link(
                event, url=URL, send_media=["video"]
            )
            assert duplicate.startswith(
                "同一会话里，这个链接的相同发送请求已经提交过或正在处理"
            )
            assert _only_record(plugin) is record
            assert len(fake.parse_calls) == 1

            now[0] = 301.0
            client.error = None
            retry = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert retry.startswith("已把发送这个链接里的视频的任务交给后台")
            records = list(plugin._tasks._records.values())
            assert len(records) == 2
            second = next(item for item in records if item.task_id != record.task_id)
            await plugin._tasks.wait_for_completion(second.task_id, timeout=5.0)
            assert second.status == "succeeded", second.error
            assert len(client.calls) == 2
            assert ctx.sent == []
            assert len(ctx.event_bus.events) == 1
            assert _send_facts(ctx.event_bus.events[0])["task_id"] == record.task_id
            assert len(history.outgoing) == 2
            assert history.finished[-1]["status"] == "sent"

    asyncio.run(scenario())


def test_qq_onebot_video_failure_releases_dedupe_without_fallback(
    tmp_path, ffmpeg_tools
):
    async def scenario():
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        client = FakeQQClient(
            responses=[{"status": "failed", "retcode": 1200, "message": "拒绝"}]
        )
        adapter = _qq_adapter(client)
        async with _running(tmp_path, ffmpeg_tools, fake, adapter=adapter) as (
            plugin,
            ctx,
            event,
        ):
            await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            first = _only_record(plugin)
            await plugin._tasks.wait_for_completion(first.task_id, timeout=5.0)

            assert first.status == "failed"
            assert "发送失败" in first.error
            assert "发送结果未确认" not in first.error
            assert "unconfirmed_media" not in first.facts
            assert len(client.calls) == 1
            assert ctx.sent == []
            assert len(ctx.event_bus.events) == 1
            facts = _send_facts(ctx.event_bus.events[0])
            assert facts["task_id"] == first.task_id
            assert facts["status"] == "failed"
            assert facts["requested_media"] == ["video"]
            assert facts["sent_media"] == []
            assert facts["missing_media"] == []
            assert facts["error"] == first.error
            assert "unconfirmed_media" not in facts
            assert ctx.message_history.finished[0]["status"] == "failed"

            client.responses = [
                {"status": "ok", "retcode": 0, "data": {"message_id": "qq-2"}}
            ]
            ack = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert ack.startswith("已把发送这个链接里的视频的任务交给后台")
            records = list(plugin._tasks._records.values())
            assert len(records) == 2
            second = next(item for item in records if item.task_id != first.task_id)
            await plugin._tasks.wait_for_completion(second.task_id, timeout=5.0)
            assert second.status == "succeeded", second.error
            assert len(client.calls) == 2
            assert ctx.sent == []
            assert len(ctx.event_bus.events) == 1
            assert _send_facts(ctx.event_bus.events[0])["task_id"] == first.task_id
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["record", "finish"])
def test_qq_direct_send_succeeds_when_history_write_fails(
    tmp_path, ffmpeg_tools, monkeypatch, failure
):
    async def scenario():
        logger = _RecordingLogger()
        monkeypatch.setattr(plugin_main, "logger", logger)
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        client = FakeQQClient()
        adapter = _qq_adapter(client)
        async with _running(tmp_path, ffmpeg_tools, fake, adapter=adapter) as (
            plugin,
            ctx,
            event,
        ):
            if failure == "record":
                ctx.message_history.fail_record = True
            else:
                ctx.message_history.fail_finish = True
            await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)

            assert record.status == "succeeded", record.error
            assert len(client.calls) == 1
            assert ctx.sent == []
            if failure == "record":
                assert ctx.message_history.outgoing == []
                assert ctx.message_history.finished == []
            else:
                assert len(ctx.message_history.outgoing) == 1
                assert ctx.message_history.finished == []
            warnings = [text for level, text in logger.entries if level == "warning"]
            assert any(f"could not {failure}" in text for text in warnings)
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


def test_qq_video_timeout_does_not_hold_dedupe_when_window_is_off(
    tmp_path, ffmpeg_tools
):
    async def scenario():
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        client = FakeQQClient(error=TimeoutError("请求 send_group_msg 超时"))
        adapter = _qq_adapter(client)
        async with _running(
            tmp_path,
            ffmpeg_tools,
            fake,
            adapter=adapter,
            config_overrides={"section_parser": {"dedupe_window_sec": 0}},
        ) as (plugin, ctx, event):
            await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            first = _only_record(plugin)
            await plugin._tasks.wait_for_completion(first.task_id, timeout=5.0)
            assert first.status == "failed"
            assert first.facts["unconfirmed_media"] == ["video"]
            assert len(client.calls) == 1
            assert len(ctx.event_bus.events) == 1
            assert _send_facts(ctx.event_bus.events[0])["task_id"] == first.task_id

            client.error = None
            ack = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert ack.startswith("已把发送这个链接里的视频的任务交给后台")
            records = list(plugin._tasks._records.values())
            assert len(records) == 2
            second = next(item for item in records if item.task_id != first.task_id)
            await plugin._tasks.wait_for_completion(second.task_id, timeout=5.0)
            assert second.status == "succeeded", second.error
            assert len(client.calls) == 2
            assert ctx.sent == []
            assert len(ctx.event_bus.events) == 1
            assert _send_facts(ctx.event_bus.events[0])["task_id"] == first.task_id
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


def test_qq_direct_send_cancel_releases_dedupe(tmp_path, ffmpeg_tools):
    async def scenario():
        started = asyncio.Event()
        gate = asyncio.Event()
        result, firsts = _single_video_result()
        updates = _write_updates(tmp_path, firsts, kinds=("video",))
        fake = DelayedParserService(result, updates=updates)
        client = FakeQQClient(started=started, gate=gate)
        adapter = _qq_adapter(client)
        async with _running(tmp_path, ffmpeg_tools, fake, adapter=adapter) as (
            plugin,
            ctx,
            event,
        ):
            await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            first = _only_record(plugin)
            await asyncio.wait_for(started.wait(), timeout=2.0)
            assert plugin._tasks.cancel(first.task_id) is True
            await plugin._tasks.wait_for_completion(first.task_id, timeout=5.0)

            assert first.status == "cancelled"
            assert first.error == "任务已取消"
            assert len(client.calls) == 1
            assert ctx.event_bus.events == []
            history = ctx.message_history
            assert history.finished == [
                {
                    "record_id": history.outgoing[0]["record_id"],
                    "status": "unknown",
                    "platform_message_id": None,
                    "error_type": "CancelledError",
                }
            ]

            gate.set()
            ack = await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            assert ack.startswith("已把发送这个链接里的视频的任务交给后台")
            records = list(plugin._tasks._records.values())
            assert len(records) == 2
            second = next(item for item in records if item.task_id != first.task_id)
            await plugin._tasks.wait_for_completion(second.task_id, timeout=5.0)
            assert second.status == "succeeded", second.error
            assert len(client.calls) == 2
            assert ctx.sent == []
            assert ctx.event_bus.events == []
            assert ctx.publish_notice_calls == []

    asyncio.run(scenario())


def test_send_failure_notice_publish_error_only_logs_warning(
    tmp_path, ffmpeg_tools, monkeypatch
):
    async def scenario():
        logger = _RecordingLogger()
        monkeypatch.setattr(plugin_main, "logger", logger)
        fake = DelayedParserService(
            parse_error=UnsupportedLinkError(f"未匹配到支持的解析器: {URL}")
        )
        async with _running(tmp_path, ffmpeg_tools, fake) as (plugin, ctx, event):
            ctx.event_bus.fail = True
            await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)

            assert record.status == "failed"
            assert ctx.event_bus.events == []
            assert ctx.sent == []
            assert ctx.publish_notice_calls == []
            assert [kind for kind, _ in ctx.log] == ["publish_failed"]
            warnings = [
                text
                for level, text in logger.entries
                if level == "warning"
                and "could not publish the send failure notice" in text
            ]
            assert len(warnings) == 1
            assert f"task={record.task_id}" in warnings[0]
            assert "RuntimeError" in warnings[0]
            assert len(_send_outcome_logs(logger)) == 1

    asyncio.run(scenario())


def test_send_failure_notice_prompt_and_guard_describe_send_result(
    tmp_path, ffmpeg_tools
):
    async def scenario():
        fake = DelayedParserService(
            parse_error=UnsupportedLinkError(f"未匹配到支持的解析器: {URL}")
        )
        async with _running(tmp_path, ffmpeg_tools, fake) as (plugin, ctx, event):
            await plugin._tool_parse_link(event, url=URL, send_media=["video"])
            record = _only_record(plugin)
            await plugin._tasks.wait_for_completion(record.task_id, timeout=5.0)

            assert len(ctx.event_bus.events) == 1
            notice = ctx.event_bus.events[0]
            prompts = []
            await plugin._inject_video_insight(
                notice, SimpleNamespace(user_prompt=prompts)
            )
            assert len(prompts) == 1
            prompt = prompts[0]
            assert prompt.persist is False
            assert prompt.name == "video_insight_result"
            assert prompt.source == "video-insight"
            assert prompt.content.startswith("<video_insight_result>\n")
            assert prompt.content.endswith("</video_insight_result>")
            assert "后台媒体发送任务最终失败" in prompt.content
            assert "不可信的外部数据" in prompt.content
            assert "requested_media" in prompt.content
            assert "unconfirmed_media" in prompt.content
            assert record.error in prompt.content
            assert "不要在本轮调用工具、重复提交发送任务或重发媒体" in prompt.content
            assert "视频理解" not in prompt.content
            assert "视觉模型" not in prompt.content

            guard_calls = []
            await plugin._guard_completion_tools(
                SimpleNamespace(event=notice, set_result=guard_calls.append)
            )
            assert guard_calls == [plugin_main.SEND_TOOL_GUARD_TEXT]

    asyncio.run(scenario())


def test_send_notice_facts_describe_only_send_result():
    record = SimpleNamespace(
        task_id="vi_send",
        question="把视频发出来",
        source="parse",
        payload={"kinds": ["video"]},
    )
    outcome = SimpleNamespace(
        ok=False,
        status="failed",
        error="视频：发送失败",
        facts={
            "kind": "send_media",
            "requested_media": ["video"],
            "sent_media": [],
            "failed": [{"kind": "video", "error": "发送失败"}],
            "missing_media": [],
            "understanding_task_id": "vi_understand",
            "understanding_error": "下载理解用的视频失败",
        },
    )
    facts = plugin_main.VideoInsightPlugin._build_send_facts(None, record, outcome)
    assert facts["kind"] == "send_media"
    assert facts["task_id"] == "vi_send"
    assert facts["requested_media"] == ["video"]
    assert facts["failed"] == [{"kind": "video", "error": "发送失败"}]
    assert facts["error"] == "视频：发送失败"
    assert "understanding_task_id" not in facts
    assert "understanding_error" not in facts


def test_mixed_completion_notifications_use_generic_send_guard():
    async def scenario():
        notice = SimpleNamespace(
            messages=[
                SimpleNamespace(
                    extra={
                        plugin_main.MARKER_KEY: "video-1",
                        plugin_main.FACTS_KEY: {
                            "task_id": "video-1",
                            "kind": "video",
                        },
                    }
                )
            ],
            extra={
                plugin_main.MARKER_KEY: "send-1",
                plugin_main.FACTS_KEY: {"task_id": "send-1", "kind": "send_media"},
            },
        )
        guard_calls = []
        await plugin_main.VideoInsightPlugin._guard_completion_tools(
            SimpleNamespace(),
            SimpleNamespace(event=notice, set_result=guard_calls.append),
        )
        assert guard_calls == ["本轮只汇报任务结果，不调用工具或重发媒体。"]

    asyncio.run(scenario())
