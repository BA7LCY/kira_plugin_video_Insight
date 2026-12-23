"""视频追问会话、时间段与 Gemini 上传复用的流程测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("core.plugin")

from _support import (
    FakeAdapter,
    FakePluginContext,
    local_vision_server,
    make_base_config,
    make_batch_event,
    seed_local_video,
    start_plugin,
    task_id_from_ack,
)
from video_insight_plugin import main as plugin_main
from video_insight_plugin.core.media import probe_media
from video_insight_plugin.core.vision import VisionResult

FILE_URI = "https://generativelanguage.googleapis.com/v1beta/files/uploaded-1"


def _config(ffmpeg_tools, *, base_url: str, allow_private_hosts: bool = False):
    return make_base_config(
        Path(ffmpeg_tools.ffmpeg).parent,
        base_url=base_url,
        allow_private_hosts=allow_private_hosts,
    )


def _facts(ctx) -> dict:
    event = ctx.event_bus.events[-1]
    return event.message.extra[plugin_main.FACTS_KEY]


class _FakeGeminiVision:
    def __init__(self):
        self.active_protocol = "gemini_native"
        self.calls: list[dict] = []
        self.deleted: list[tuple[str, str]] = []

    def check_config(self):
        return None

    async def analyze_file(
        self,
        video_path,
        question="",
        *,
        file_uri="",
        file_name="",
        context="",
        media_kind="video",
    ):
        self.calls.append(
            {
                "path": Path(video_path),
                "question": question,
                "file_uri": file_uri,
                "file_name": file_name,
                "context": context,
                "media_kind": media_kind,
            }
        )
        if file_uri:
            return VisionResult(
                text="后续追问回答",
                truncated=False,
                finish_reason="STOP",
                endpoint_kind="gemini_files",
                model="gemini-test",
                file_name=file_name,
                file_uri=file_uri,
            )
        return VisionResult(
            text="首次分析回答",
            truncated=False,
            finish_reason="STOP",
            endpoint_kind="gemini_files",
            model="gemini-test",
            file_name="files/" + FILE_URI.rsplit("/", 1)[-1],
            file_uri=FILE_URI,
        )

    async def delete_gemini_file(self, file_name="", file_uri=""):
        self.deleted.append((file_name, file_uri))

    async def aclose(self):
        return None


def test_time_range_analysis_uses_selected_clip_and_prompt_context(
    tmp_path, sample_video, ffmpeg_tools
):
    answer = "这段测试视频里是彩条测试图。"

    async def scenario():
        with local_vision_server(
            video_bytes=sample_video.read_bytes(), answer=answer
        ) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            try:
                local_video = seed_local_video(ctx, sample_video)
                event = make_batch_event(adapter)
                ack = await plugin._tool_video_understand(
                    event,
                    local_path=str(local_video),
                    question="看到什么？",
                    segments=[[0.4, 1.2]],
                )
                task_id = task_id_from_ack(ack)
                record = plugin._tasks.get(task_id)
                assert record is not None
                await plugin._tasks.wait_for_completion(task_id, timeout=20)
                assert record.status == "succeeded", record.error
                facts = _facts(ctx)
                assert facts["time_segments"] == [{"start_sec": 0.4, "end_sec": 1.2}]
                assert "第 1 段：0.4–1.2 秒" in facts["time_segments_text"]
                assert 0.5 <= facts["duration_sec"] <= 1.2
                assert facts["session_id"].startswith("vs_")
                request = server.state.vision_requests[0]
                text = request["body"]["messages"][0]["content"][0]["text"]
                assert "<video_context>" in text
                assert "第 1 段：0.4–1.2 秒" in text
                assert "<question>看到什么？</question>" in text
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_url_follow_up_reuses_cached_source_without_redownload(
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
                event = make_batch_event(adapter)
                ack = await plugin._tool_video_understand(
                    event,
                    url=server.base_url + "/sample.mp4",
                    question="第一次提问",
                )
                task_id = task_id_from_ack(ack)
                await plugin._tasks.wait_for_completion(task_id, timeout=20)
                first = _facts(ctx)
                session_id = first["session_id"]
                assert session_id.startswith("vs_")
                assert server.state.video_requests == 1
                session = plugin._sessions.get(
                    session_id, plugin._dedupe_session_key(event)
                )
                assert session.source_owned is True
                assert session.source_path.is_file()
                assert session.source_path.is_relative_to(plugin._data_dir / "sessions")

                ack2 = await plugin._tool_video_understand(
                    event, session_id=session_id, question="第二次提问"
                )
                task_id2 = task_id_from_ack(ack2)
                record = plugin._tasks.get(task_id2)
                await plugin._tasks.wait_for_completion(task_id2, timeout=20)
                assert record.status == "succeeded", record.error
                second = _facts(ctx)
                assert server.state.video_requests == 1
                assert len(server.state.vision_requests) == 2
                assert second["session_id"] == session_id
                assert second["session_reused"] is True
                assert second["session_upload_reused"] is False
                assert second["source"] == f"session:{session_id}"
                text = server.state.vision_requests[1]["body"]["messages"][0][
                    "content"
                ][0]["text"]
                assert "第二次提问" in text
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_follow_up_reuses_previous_time_range_or_uses_new_range(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        with local_vision_server(video_bytes=sample_video.read_bytes()) as server:
            adapter = FakeAdapter()
            ctx = FakePluginContext(tmp_path / "data", adapter)
            plugin = await start_plugin(
                ctx, _config(ffmpeg_tools, base_url=server.vision_base_url)
            )
            try:
                local_video = seed_local_video(ctx, sample_video)
                event = make_batch_event(adapter)
                ack = await plugin._tool_video_understand(
                    event,
                    local_path=str(local_video),
                    question="先看前面一段",
                    start_sec=0.2,
                    end_sec=1.0,
                )
                await plugin._tasks.wait_for_completion(
                    task_id_from_ack(ack), timeout=20
                )
                first = _facts(ctx)
                session_id = first["session_id"]
                assert session_id.startswith("vs_")
                assert first["time_segments"] == [{"start_sec": 0.2, "end_sec": 1.0}]

                ack2 = await plugin._tool_video_understand(
                    event, session_id=session_id, question="这一段再看一次"
                )
                assert ack2.startswith("视频理解任务已提交（task_id：")
                record2 = plugin._tasks.get(task_id_from_ack(ack2))
                assert record2 is not None
                await plugin._tasks.wait_for_completion(record2.task_id, timeout=20)
                assert record2.status == "succeeded", record2.error
                second = _facts(ctx)
                assert second["session_id"] == session_id
                assert second["session_reused"] is True
                assert second["time_segments"] == first["time_segments"]
                second_text = server.state.vision_requests[1]["body"]["messages"][0][
                    "content"
                ][0]["text"]
                assert "第 1 段：0.2–1 秒" in second_text
                assert "同一视频的后续追问" in second_text

                ack3 = await plugin._tool_video_understand(
                    event,
                    session_id=session_id,
                    question="换到后半段",
                    start_sec=1.0,
                    end_sec=0,
                )
                record3 = plugin._tasks.get(task_id_from_ack(ack3))
                assert record3 is not None
                await plugin._tasks.wait_for_completion(record3.task_id, timeout=20)
                assert record3.status == "succeeded", record3.error
                third = _facts(ctx)
                assert third["session_id"] == session_id
                assert third["session_reused"] is True
                assert third["time_segments"][0]["start_sec"] == 1.0
                assert third["time_segments"][0]["end_sec"] > 1.5
                assert third["time_segments"] != first["time_segments"]
                assert third["time_segments_text"] != first["time_segments_text"]
                assert len(server.state.vision_requests) == 3
                third_text = server.state.vision_requests[2]["body"]["messages"][0][
                    "content"
                ][0]["text"]
                assert "第 1 段：1–" in third_text
                assert "第 1 段：0.2–" not in third_text
                assert len(ctx.event_bus.events) == 3
            finally:
                await plugin.terminate()

    asyncio.run(scenario())


def test_native_follow_up_reuses_uploaded_gemini_file(
    tmp_path, sample_video, ffmpeg_tools
):
    async def scenario():
        adapter = FakeAdapter()
        ctx = FakePluginContext(tmp_path / "data", adapter)
        plugin = await start_plugin(
            ctx, _config(ffmpeg_tools, base_url="https://vision.invalid/v1")
        )
        fake = _FakeGeminiVision()
        plugin._vision = fake
        try:
            local_video = seed_local_video(ctx, sample_video)
            event = make_batch_event(adapter)
            ack = await plugin._tool_video_understand(
                event, local_path=str(local_video), question="先看一次"
            )
            await plugin._tasks.wait_for_completion(task_id_from_ack(ack), timeout=20)
            first = _facts(ctx)
            session_id = first["session_id"]
            assert session_id.startswith("vs_")
            prepared_probe = await probe_media(ffmpeg_tools, fake.calls[0]["path"])
            assert prepared_probe.has_audio is True
            assert fake.calls[0]["file_uri"] == ""
            assert fake.calls[0]["file_name"] == ""
            assert first["session_upload_reused"] is False

            ack2 = await plugin._tool_video_understand(
                event, session_id=session_id, question="继续追问"
            )
            await plugin._tasks.wait_for_completion(task_id_from_ack(ack2), timeout=20)
            second = _facts(ctx)
            assert len(fake.calls) == 2
            assert fake.calls[1]["file_uri"] == FILE_URI
            assert fake.calls[1]["file_name"] == "files/uploaded-1"
            follow_up_probe = await probe_media(ffmpeg_tools, fake.calls[1]["path"])
            assert follow_up_probe.has_audio is True
            assert second["session_id"] == session_id
            assert second["session_upload_reused"] is True
            assert fake.deleted == []
        finally:
            await plugin.terminate()

    asyncio.run(scenario())


def test_session_validation_and_prompt_guidance(tmp_path, sample_video, ffmpeg_tools):
    async def scenario():
        adapter = FakeAdapter()
        ctx = FakePluginContext(tmp_path / "data", adapter)
        plugin = await start_plugin(
            ctx, _config(ffmpeg_tools, base_url="https://vision.invalid/v1")
        )
        try:
            local_video = seed_local_video(ctx, sample_video)
            event = make_batch_event(adapter)
            assert await plugin._tool_video_understand(event) == (
                "请提供视频或音频链接 url、允许读取目录内的本地视频或音频路径 "
                "local_path，或上次结果里的 session_id。"
            )
            assert (
                await plugin._tool_video_understand(
                    event,
                    url="https://example.com/v.mp4",
                    session_id="vs_other",
                )
            ) == "请只提供 url、local_path 或 session_id 中的一个，不能同时提供。"
            assert (
                await plugin._tool_video_understand(event, session_id="vs_missing")
            ) == "媒体会话不存在或已过期，请重新提交视频或音频获取新的 session_id。"
            assert (
                await plugin._tool_video_understand(
                    event, url="https://example.com/v.mp4", segments=[[0, 1]] * 6
                )
            ).startswith("时间段参数有误：最多 5 段")
            assert (
                await plugin._tool_video_understand(
                    event,
                    url="https://example.com/v.mp4",
                    segments=[[0, 301]],
                )
            ).startswith(
                "时间段参数有误：segments 第 1 段时长 301 秒超过单段上限 300 秒"
            )

            session_key = plugin._dedupe_session_key(event)
            session_id = plugin._sessions.new_id()
            session = plugin._sessions.build(
                session_id,
                session_key=session_key,
                source_path=local_video,
                source_owned=False,
                source_duration_sec=2.0,
            )
            plugin._sessions.register(session)
            other_event = make_batch_event(adapter, session_id="20002")
            assert (
                await plugin._tool_video_understand(other_event, session_id=session_id)
            ) == "这个 session_id 不属于当前聊天，不能在这里使用。"
            session.expires_at = 0.0
            assert (
                await plugin._tool_video_understand(event, session_id=session_id)
            ) == "媒体会话不存在或已过期，请重新提交视频或音频获取新的 session_id。"
            assert plugin._tasks._records == {}
        finally:
            await plugin.terminate()

    asyncio.run(scenario())

    prompt = plugin_main.build_notification_prompt(
        {
            "task_id": "vi_abc",
            "status": "succeeded",
            "question": "视频里有什么？",
            "session_id": "vs_abc",
            "time_segments_text": "第 1 段：0.4–1.2 秒",
        }
    )
    assert "本次结果包含 session_id：vs_abc" in prompt
    assert "video_understand(session_id=这个值)" in prompt
    assert "第 1 段：0.4–1.2 秒" in prompt
    assert "不要在本轮调用工具" in prompt
