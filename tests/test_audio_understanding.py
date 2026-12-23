"""Offline tests for audio understanding through video_understand and vision clients."""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

pytest.importorskip("core.plugin")

from _support import (
    FakeAdapter,
    FakePluginContext,
    local_vision_server,
    make_base_config,
    make_batch_event,
    merge_config,
    seed_local_video,
    start_plugin,
    task_id_from_ack,
)
from video_insight_plugin import main as plugin_main
from video_insight_plugin.core import media as media_module
from video_insight_plugin.core.errors import InsightError
from video_insight_plugin.core.media import MediaProcessor
from video_insight_plugin.core.parser_engine.models import (
    AudioContent,
    MediaSource,
    MediaUpdate,
    ParseResult,
    Platform,
    VideoContent,
)
from video_insight_plugin.core.settings import load_settings
from video_insight_plugin.core.vision import VisionClient

DOUYIN_URL = "https://www.douyin.com/video/audio-1"
API_KEY = "secret-audio-test-key"
FILE_URI = "https://generativelanguage.googleapis.com/v1beta/files/audio123"
UPLOAD_URL = "https://upload.example.test/session/audio-upl-1"


async def _never_load():
    raise AssertionError("测试不应触发媒体加载")


def _config(
    ffmpeg_tools,
    *,
    base_url: str = "https://vision.invalid/v1",
    allow_private_hosts: bool = False,
    overrides: dict | None = None,
) -> dict:
    config = make_base_config(
        Path(ffmpeg_tools.ffmpeg).parent,
        base_url=base_url,
        allow_private_hosts=allow_private_hosts,
    )
    return merge_config(config, overrides or {})


@contextmanager
def _patched(obj, name, value):
    original = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, original)


def _facts(ctx) -> dict:
    event = ctx.event_bus.events[-1]
    return event.message.extra[plugin_main.FACTS_KEY]


def _audio_result(platform: str = "douyin"):
    source = MediaSource(_never_load, url="https://media.example/audio.mp3")
    content = AudioContent(source, title="测试音频", artists="测试作者", format="mp3")
    result = ParseResult(
        platform=Platform(platform, "抖音"),
        title="测试音频",
        url=DOUYIN_URL,
        contents=[content],
    )
    return result, source


def _video_result(platform: str = "douyin"):
    source = MediaSource(_never_load, url="https://media.example/video.mp4")
    content = VideoContent(source, title="测试视频", format="mp4")
    result = ParseResult(
        platform=Platform(platform, "抖音"),
        title="测试视频",
        url=DOUYIN_URL,
        contents=[content],
    )
    return result, source


def _media_update(source: MediaSource, path: Path) -> MediaUpdate:
    return MediaUpdate(source, path=path, size_bytes=path.stat().st_size)


class _FakeParser:
    def __init__(self, result, *, match: str = "", updates=()):
        self.result = result
        self.match = match
        self.updates = list(updates)
        self.match_calls: list[str] = []
        self.parse_calls: list[dict] = []
        self.load_calls: list[dict] = []

    async def match_platform(self, text):
        self.match_calls.append(text)
        return self.match

    async def parse_url(self, text, *, platform_name=None):
        self.parse_calls.append({"text": text, "platform_name": platform_name})
        return self.result

    async def load_media(self, result, *, sources=None, timeout=None):
        self.load_calls.append(
            {
                "result": result,
                "sources": list(sources or []),
                "timeout": timeout,
            }
        )
        for update in self.updates:
            yield update

    async def terminate(self) -> None:
        return None


def _input_audio_part(content) -> dict:
    assert isinstance(content, list), content
    parts = [
        part
        for part in content
        if isinstance(part, dict) and part.get("type") == "input_audio"
    ]
    assert len(parts) == 1, content
    assert all(part.get("type") != "image_url" for part in content), content
    return parts[0]["input_audio"]


def _chat_text_part(content) -> str:
    assert isinstance(content, list), content
    parts = [
        part
        for part in content
        if isinstance(part, dict) and part.get("type") == "text"
    ]
    assert len(parts) == 1, content
    return parts[0]["text"]


def _find_audio_parts(value) -> list[dict]:
    found: list[dict] = []
    if isinstance(value, dict):
        if value.get("type") == "input_audio":
            found.append(value)
        for nested in value.values():
            found.extend(_find_audio_parts(nested))
    elif isinstance(value, list):
        for nested in value:
            found.extend(_find_audio_parts(nested))
    return found


def _media_settings(**overrides):
    section = {
        "max_size_mb": 13.0,
        "compress_max_mb": 8.0,
        "oversize_action": "compress",
        "max_duration_sec": 60.0,
        "audio_max_duration_sec": 2700.0,
        "compress_crf": 35,
        "compress_preset": "ultrafast",
        "compress_timeout_sec": 60.0,
        "ffmpeg_path": "",
        "cache_max_mb": 64.0,
        "send_preview_frame": True,
        "preview_max_width": 320,
    }
    section.update(overrides)
    return load_settings({"section_media": section})


def test_local_audio_flow_is_async_uses_input_audio_and_skips_preview(
    tmp_path, sample_audio, ffmpeg_tools
):
    answer = "音频里是持续的测试提示音。"
    question = "这段音频说了什么？"

    async def scenario():
        with local_vision_server(
            audio_bytes=sample_audio.read_bytes(), answer=answer, delay_sec=0.4
        ) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            try:
                local_audio = seed_local_video(ctx, sample_audio, name="voice.mp3")
                event = make_batch_event(adapter)
                ack = await plugin._tool_video_understand(
                    event, local_path=str(local_audio), question=question
                )
                assert "视频理解任务已提交（task_id：" in ack
                assert "请求已受理，无需重复调用。请按当前人设自然接话，" in ack
                assert "不汇报执行过程，不使用固定话术，不承诺结果。" in ack
                assert "最多回复一个 <msg>，此前已回应则无需再次回复。" in ack
                assert "任务已受理，无需重复提交，也不要再次调用工具。" not in ack
                assert "只输出一个 <msg>" not in ack
                assert "请稍等" not in ack
                task_id = task_id_from_ack(ack)
                record = plugin._tasks.get(task_id)
                assert record is not None
                assert record.status in {"queued", "running"}
                await plugin._tasks.wait_for_completion(task_id, timeout=20)
                assert record.status == "succeeded", record.error

                assert ctx.sent == []
                assert ctx.publish_notice_calls == []
                assert len(ctx.event_bus.events) == 1
                completion = ctx.event_bus.events[0]
                chain_text = completion.message.chain.message_list[0].text
                assert "音频理解已完成" in chain_text
                assert "请只根据本轮注入的音频理解结果回答用户的原问题" in chain_text
                assert "不要重发音频或预览图" in chain_text
                assert answer not in chain_text

                facts = _facts(ctx)
                assert facts["task_id"] == task_id
                assert facts["status"] == "succeeded"
                assert facts["media_kind"] == "audio"
                assert facts["question"] == question
                assert facts["analysis"] == answer
                assert facts["platform"] == "local"
                assert facts["processing"] == "as_is"
                assert facts["preview_frame_sent"] is False
                assert facts["source_metadata"] == {"filename": "voice.mp3"}

                requests = server.state.vision_requests
                assert len(requests) == 1
                request = requests[0]
                assert request["path"] == "/v1/chat/completions"
                content = request["body"]["messages"][0]["content"]
                prompt = _chat_text_part(content)
                assert "音频" in prompt
                assert f"<question>{question}</question>" in prompt
                audio_part = _input_audio_part(content)
                assert audio_part["format"] == "mp3"
                decoded = base64.b64decode(audio_part["data"])
                assert len(decoded) == facts["final_size_bytes"]
                assert len(decoded) > 100
                assert (
                    list((ctx.get_plugin_data_dir() / "previews").glob("*.jpg")) == []
                )
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_audio_time_range_and_follow_up_reuse_session(
    tmp_path, sample_audio, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(
            audio_bytes=sample_audio.read_bytes(), answer="音频回答。"
        ) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            try:
                local_audio = seed_local_video(ctx, sample_audio, name="clip.mp3")
                event = make_batch_event(adapter)
                ack = await plugin._tool_video_understand(
                    event,
                    local_path=str(local_audio),
                    question="听到什么？",
                    segments=[[0.3, 0.9]],
                )
                task_id = task_id_from_ack(ack)
                record = plugin._tasks.get(task_id)
                await plugin._tasks.wait_for_completion(task_id, timeout=20)
                assert record.status == "succeeded", record.error
                first = _facts(ctx)
                assert first["media_kind"] == "audio"
                assert first["time_segments"] == [{"start_sec": 0.3, "end_sec": 0.9}]
                assert "第 1 段：0.3–0.9 秒" in first["time_segments_text"]
                session_id = first["session_id"]
                assert session_id.startswith("vs_")

                first_prompt = _chat_text_part(
                    server.state.vision_requests[0]["body"]["messages"][0]["content"]
                )
                assert "本次音频是按所选时间段裁剪后按顺序拼接的片段。" in first_prompt
                assert "片段之间可能不连续" in first_prompt

                ack2 = await plugin._tool_video_understand(
                    event, session_id=session_id, question="再总结一次"
                )
                assert ack2.startswith("视频理解任务已提交（task_id：")
                task_id2 = task_id_from_ack(ack2)
                record2 = plugin._tasks.get(task_id2)
                await plugin._tasks.wait_for_completion(task_id2, timeout=20)
                assert record2.status == "succeeded", record2.error
                second = _facts(ctx)
                assert second["media_kind"] == "audio"
                assert second["session_reused"] is True
                assert second["session_id"] == session_id
                assert len(server.state.vision_requests) == 2
                for request in server.state.vision_requests:
                    content = request["body"]["messages"][0]["content"]
                    assert _input_audio_part(content)["format"] == "mp3"
                second_prompt = _chat_text_part(
                    server.state.vision_requests[1]["body"]["messages"][0]["content"]
                )
                assert "这是同一音频的后续追问，复用该音频的已有会话。" in second_prompt
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_direct_audio_url_is_downloaded_and_understood(
    tmp_path, sample_audio, ffmpeg_tools
):
    answer = "直链音频的回答。"

    async def scenario():
        with local_vision_server(
            audio_bytes=sample_audio.read_bytes(), answer=answer
        ) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx,
                _config(
                    ffmpeg_tools,
                    base_url=server.vision_base_url,
                    allow_private_hosts=True,
                    overrides={"section_security": {"max_download_mb": 100.0}},
                ),
            )
            try:
                event = make_batch_event(adapter)
                ack = await plugin._tool_video_understand(
                    event, url=server.base_url + "/clip.mp3", question="说了什么？"
                )
                task_id = task_id_from_ack(ack)
                record = plugin._tasks.get(task_id)
                await plugin._tasks.wait_for_completion(task_id, timeout=20)
                assert record.status == "succeeded", record.error
                facts = _facts(ctx)
                assert facts["media_kind"] == "audio"
                assert facts["platform"] == "direct"
                assert facts["analysis"] == answer
                assert server.state.audio_requests == 1
                assert ctx.sent == []
                content = server.state.vision_requests[0]["body"]["messages"][0][
                    "content"
                ]
                assert _input_audio_part(content)["format"] == "mp3"
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_parser_audio_fallback_downloads_only_audio_when_no_video(
    tmp_path, sample_audio, ffmpeg_tools
):
    answer = "解析器音频的回答。"

    async def scenario():
        with local_vision_server(
            audio_bytes=sample_audio.read_bytes(), answer=answer
        ) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            result, audio_source = _audio_result()
            fake = _FakeParser(
                result,
                match="douyin",
                updates=[_media_update(audio_source, sample_audio)],
            )
            try:
                with _patched(plugin, "_parser", fake):
                    event = make_batch_event(adapter)
                    ack = await plugin._tool_video_understand(
                        event, url=DOUYIN_URL, question="这个音频说了什么？"
                    )
                    task_id = task_id_from_ack(ack)
                    record = plugin._tasks.get(task_id)
                    await plugin._tasks.wait_for_completion(task_id, timeout=20)
                    assert record.status == "succeeded", record.error
                    facts = _facts(ctx)
                    assert facts["media_kind"] == "audio"
                    assert facts["platform"] == "douyin"
                    assert facts["analysis"] == answer
                    assert fake.match_calls == [DOUYIN_URL]
                    assert fake.parse_calls == [
                        {"text": DOUYIN_URL, "platform_name": "douyin"}
                    ]
                    assert len(fake.load_calls) == 1
                    content = server.state.vision_requests[0]["body"]["messages"][0][
                        "content"
                    ]
                    assert _input_audio_part(content)["format"] == "mp3"
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_parser_prefers_video_over_audio_when_both_exist(
    tmp_path, sample_video, sample_audio, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(
            video_bytes=sample_video.read_bytes(), answer="优先视频的回答。"
        ) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            _, video_source = _video_result()
            audio_result, audio_source = _audio_result()
            result = audio_result
            result.contents.append(
                VideoContent(video_source, title="测试视频", format="mp4")
            )
            fake = _FakeParser(
                result,
                match="douyin",
                updates=[
                    _media_update(audio_source, sample_audio),
                    _media_update(video_source, sample_video),
                ],
            )
            try:
                with _patched(plugin, "_parser", fake):
                    event = make_batch_event(adapter)
                    ack = await plugin._tool_video_understand(
                        event, url=DOUYIN_URL, question="这是什么？"
                    )
                    task_id = task_id_from_ack(ack)
                    record = plugin._tasks.get(task_id)
                    await plugin._tasks.wait_for_completion(task_id, timeout=20)
                    assert record.status == "succeeded", record.error
                    facts = _facts(ctx)
                    assert facts["media_kind"] == "video"
                    assert facts["platform"] == "douyin"
                    assert len(fake.load_calls) == 1
                    content = server.state.vision_requests[0]["body"]["messages"][0][
                        "content"
                    ]
                    assert any(
                        isinstance(part, dict) and part.get("type") == "image_url"
                        for part in content
                    ), content
                    assert all(
                        isinstance(part, dict) and part.get("type") != "input_audio"
                        for part in content
                    ), content
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_parser_without_video_or_audio_fails_readably(tmp_path, ffmpeg_tools):
    async def scenario():
        with local_vision_server(answer="不应调用") as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            result = ParseResult(
                platform=Platform("douyin", "抖音"),
                title="没有媒体",
                url=DOUYIN_URL,
                contents=[],
            )
            fake = _FakeParser(result, match="douyin")
            try:
                with _patched(plugin, "_parser", fake):
                    event = make_batch_event(adapter)
                    ack = await plugin._tool_video_understand(
                        event, url=DOUYIN_URL, question="这是什么？"
                    )
                    task_id = task_id_from_ack(ack)
                    record = plugin._tasks.get(task_id)
                    await plugin._tasks.wait_for_completion(task_id, timeout=20)
                    assert record.status == "failed"
                    assert "解析结果里没有视频或音频，无法进行理解。" in (
                        record.error or ""
                    )
                    assert server.state.vision_requests == []
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_audio_native_inline_uses_inline_data_with_audio_mime():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "POST"
        assert request.url.path == "/v1beta/models/gemini-test:generateContent"
        assert request.headers["x-goog-api-key"] == API_KEY
        body = json.loads(request.content)
        parts = body["contents"][0]["parts"]
        prompt = parts[0]["text"]
        assert "音频" in prompt
        assert "<question>这段音频说了什么？</question>" in prompt
        assert "不要描述并不存在的画面" in prompt
        part = parts[1]
        assert part["inline_data"]["mime_type"] == "audio/mpeg"
        assert base64.b64decode(part["inline_data"]["data"]) == b"audio-bytes"
        assert "file_data" not in part
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": "原生音频摘要。"}]},
                        "finishReason": "STOP",
                    }
                ]
            },
        )

    async def scenario():
        client = VisionClient(
            base_url="",
            api_key=API_KEY,
            model="gemini-test",
            protocol="gemini_native",
            transport=httpx.MockTransport(handler),
        )
        try:
            data_uri = (
                "data:audio/mpeg;base64," + base64.b64encode(b"audio-bytes").decode()
            )
            result = await client.analyze(
                data_uri, "这段音频说了什么？", media_kind="audio"
            )
            assert result.text == "原生音频摘要。"
            assert result.endpoint_kind == "gemini_inline"
            assert result.file_uri == ""
        finally:
            await client.aclose()

    asyncio.run(scenario())
    assert len(requests) == 1


def test_audio_native_files_api_upload_uses_audio_mime(
    tmp_path, sample_audio, monkeypatch
):
    data = sample_audio.read_bytes()
    path = tmp_path / "long-audio.mp3"
    path.write_bytes(data)
    monkeypatch.setattr(media_module, "max_data_uri_payload_bytes", lambda: 4)
    records = []

    def handler(request: httpx.Request) -> httpx.Response:
        records.append(request)
        path_text = request.url.path
        if request.method == "POST" and path_text == "/upload/v1beta/files":
            assert request.headers["x-goog-api-key"] == API_KEY
            assert request.headers["x-goog-upload-protocol"] == "resumable"
            assert request.headers["x-goog-upload-header-content-length"] == str(
                len(data)
            )
            assert request.headers["x-goog-upload-header-content-type"] == "audio/mpeg"
            assert json.loads(request.content) == {"file": {"display_name": path.name}}
            return httpx.Response(
                200, headers={"x-goog-upload-url": UPLOAD_URL}, content=b""
            )
        if request.method == "POST" and str(request.url) == UPLOAD_URL:
            assert request.headers["x-goog-upload-command"] == "upload, finalize"
            assert request.content == data
            return httpx.Response(
                200,
                headers={"x-goog-upload-status": "final"},
                json={
                    "file": {
                        "name": "files/audio123",
                        "uri": FILE_URI,
                        "state": "ACTIVE",
                    }
                },
            )
        if (
            request.method == "POST"
            and path_text == "/v1beta/models/gemini-test:generateContent"
        ):
            body = json.loads(request.content)
            prompt = body["contents"][0]["parts"][0]["text"]
            assert "音频" in prompt
            assert body["contents"][0]["parts"][1]["file_data"] == {
                "mime_type": "audio/mpeg",
                "file_uri": FILE_URI,
            }
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "文件音频摘要。"}]},
                            "finishReason": "STOP",
                        }
                    ]
                },
            )
        raise AssertionError(request.method + " " + str(request.url))

    async def scenario():
        client = VisionClient(
            base_url="",
            api_key=API_KEY,
            model="gemini-test",
            protocol="gemini_native",
            timeout_sec=5.0,
            file_poll_interval=0.0,
            transport=httpx.MockTransport(handler),
        )
        try:
            result = await client.analyze_file(
                path, "这段录音讲了什么？", media_kind="audio"
            )
            assert result.text == "文件音频摘要。"
            assert result.endpoint_kind == "gemini_files"
            assert result.file_name == "files/audio123"
            assert result.file_uri == FILE_URI
        finally:
            await client.aclose()

    asyncio.run(scenario())
    assert (
        sum(
            request.method == "POST" and request.url.path == "/upload/v1beta/files"
            for request in records
        )
        == 1
    )
    assert not any(request.method == "DELETE" for request in records)


def test_audio_openai_compat_chat_and_responses_use_input_audio():
    bodies: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path_text = request.url.path
        body = json.loads(request.content)
        bodies.append((path_text, body))
        if path_text == "/v1/chat/completions":
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl_test",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "兼容音频回答。",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                },
            )
        if path_text == "/v1/responses":
            return httpx.Response(
                200,
                json={
                    "id": "resp_test",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": "响应接口音频回答。"}
                            ],
                        }
                    ],
                },
            )
        raise AssertionError(path_text)

    async def scenario():
        data_uri = "data:audio/mpeg;base64," + base64.b64encode(b"audio-bytes").decode()
        chat = VisionClient(
            base_url="https://vision.example.com/v1",
            model="gpt-test",
            api_key="test-key",
            transport=httpx.MockTransport(handler),
        )
        responses = VisionClient(
            base_url="https://vision.example.com/v1/responses",
            model="gpt-test",
            api_key="test-key",
            transport=httpx.MockTransport(handler),
        )
        try:
            first = await chat.analyze(
                data_uri, "这段音频说了什么？", media_kind="audio"
            )
            second = await responses.analyze(
                data_uri, "这段音频说了什么？", media_kind="audio"
            )
            assert first.text == "兼容音频回答。"
            assert first.endpoint_kind == "chat_completions"
            assert second.text == "响应接口音频回答。"
            assert second.endpoint_kind == "responses"
        finally:
            await chat.aclose()
            await responses.aclose()

    asyncio.run(scenario())
    assert [path for path, _body in bodies] == [
        "/v1/chat/completions",
        "/v1/responses",
    ]
    for _path, body in bodies:
        parts = _find_audio_parts(body)
        assert len(parts) == 1, body
        audio = parts[0]["input_audio"]
        assert audio["format"] == "mp3"
        assert base64.b64decode(audio["data"]) == b"audio-bytes"
        text = json.dumps(body, ensure_ascii=False)
        assert "音频" in text
        assert "<question>这段音频说了什么？</question>" in text


def test_audio_prepare_as_is_trims_and_rejects(tmp_path, sample_audio, ffmpeg_tools):
    async def scenario():
        as_is = await MediaProcessor(_media_settings(), ffmpeg_tools).prepare(
            sample_audio, tmp_path / "as-is", media_kind="audio"
        )
        assert as_is.processing == "as_is"
        assert as_is.path == sample_audio
        assert as_is.trimmed is False

        trimming = MediaProcessor(
            _media_settings(
                audio_max_duration_sec=1.0,
                oversize_action="truncate",
                compress_timeout_sec=60.0,
            ),
            ffmpeg_tools,
        )
        trimmed = await trimming.prepare(
            sample_audio, tmp_path / "trim", media_kind="audio"
        )
        assert trimmed.processing == "truncated"
        assert trimmed.trimmed is True
        assert trimmed.path.suffix == ".mp3"
        assert 0.5 <= trimmed.duration_sec <= 1.3
        assert trimmed.source_duration_sec >= 1.8
        assert 0 < trimmed.final_size_bytes <= trimming.effective_max_bytes

        rejecting = MediaProcessor(
            _media_settings(audio_max_duration_sec=1.0, oversize_action="reject"),
            ffmpeg_tools,
        )
        with pytest.raises(InsightError, match="拒绝处理超限"):
            await rejecting.prepare(
                sample_audio, tmp_path / "reject", media_kind="audio"
            )

    asyncio.run(scenario())


def test_audio_native_and_compat_compression_targets_differ(
    tmp_path, sample_audio, ffmpeg_tools, monkeypatch
):
    captured: list[float] = []

    async def fake_compress_audio(source, output, **kwargs):
        captured.append(kwargs["max_mb"])
        shutil.copyfile(source, output)
        return output

    monkeypatch.setattr(media_module, "compress_audio", fake_compress_audio)
    settings = _media_settings(
        audio_max_duration_sec=0.5,
        compress_max_mb=8.0,
        oversize_action="compress",
    )
    limit_bytes = 100 * 1024 * 1024

    async def scenario():
        native = MediaProcessor(settings, ffmpeg_tools)
        await native.prepare(
            sample_audio,
            tmp_path / "native",
            max_bytes=limit_bytes,
            media_kind="audio",
            compress_to_limit=True,
        )
        compat = MediaProcessor(settings, ffmpeg_tools)
        await compat.prepare(
            sample_audio,
            tmp_path / "compat",
            max_bytes=limit_bytes,
            media_kind="audio",
        )

    asyncio.run(scenario())
    assert captured == [pytest.approx(100.0), pytest.approx(8.0)]
