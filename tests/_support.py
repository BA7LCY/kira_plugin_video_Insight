"""Fakes and helpers shared by the Video Insight test suite."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import re
import shutil
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

pytest.importorskip("core.plugin")

import httpx
from core.adapter.adapter_info import AdapterInfo
from core.adapter.capabilities import IMCapability
from core.chat import (
    Group,
    KiraIMMessage,
    KiraMessageBatchEvent,
    MessageChain,
    Session,
    User,
)
from core.chat.message_elements import Image, Text

from _data import FakeBiliHTTP, bilibili_play_payload, bilibili_view_payload

FFMPEG_PLACEHOLDER = "ffmpeg"
TASK_ID_RE = re.compile(r"task_id：([A-Za-z0-9_]+)")


class _FakeIMCapability:
    def __init__(self, supported: list[str]) -> None:
        self._metadata = SimpleNamespace(supported_elements=list(supported))

    async def get_message_metadata(self):
        return self._metadata


class FakeMessageHistory:
    """记录 QQ 直发路径对宿主发出历史的调用，也可按条件返回伪造历史。"""

    def __init__(self) -> None:
        self.outgoing: list[dict] = []
        self.finished: list[dict] = []
        self.records: list = []
        self.get_calls: list[dict] = []
        self.fail_record = False
        self.fail_finish = False
        self.fail_get = False

    async def record_outgoing(
        self,
        session_id,
        chain,
        *,
        platform,
        self_id,
        llm_message_id=None,
        sender_name=None,
    ):
        if self.fail_record:
            raise RuntimeError("record failed (test)")
        record_id = f"history-{len(self.outgoing) + 1}"
        self.outgoing.append(
            {
                "record_id": record_id,
                "session_id": session_id,
                "chain": chain,
                "platform": platform,
                "self_id": self_id,
                "llm_message_id": llm_message_id,
                "sender_name": sender_name,
            }
        )
        return record_id

    async def finish_outgoing(
        self,
        record_id,
        *,
        status,
        platform_message_id=None,
        error_type=None,
    ):
        if self.fail_finish:
            raise RuntimeError("finish failed (test)")
        self.finished.append(
            {
                "record_id": record_id,
                "status": status,
                "platform_message_id": platform_message_id,
                "error_type": error_type,
            }
        )

    async def get_message(
        self,
        internal_message_id=None,
        *,
        session_id=None,
        platform_message_id=None,
        self_id=None,
        direction=None,
    ):
        """按宿主 MessageHistoryService.get_message 的过滤方式返回预设记录。"""
        self.get_calls.append(
            {
                "internal_message_id": internal_message_id,
                "session_id": session_id,
                "platform_message_id": platform_message_id,
                "self_id": self_id,
                "direction": direction,
            }
        )
        if self.fail_get:
            raise RuntimeError("get_message failed (test)")
        for record in self.records:
            if (
                internal_message_id is not None
                and getattr(record, "id", None) != internal_message_id
            ):
                continue
            if (
                session_id is not None
                and getattr(record, "session_id", None) != session_id
            ):
                continue
            if platform_message_id is not None and str(
                getattr(record, "platform_message_id", "")
            ) != str(platform_message_id):
                continue
            if self_id is not None and getattr(record, "self_id", None) != self_id:
                continue
            if (
                direction is not None
                and getattr(record, "direction", None) != direction
            ):
                continue
            return record
        return None


class FakeQQClient:
    """QQ OneBot 协议端替身，记录 send_action 调用并返回预设响应。"""

    def __init__(
        self,
        responses=None,
        error=None,
        *,
        started: asyncio.Event | None = None,
        gate: asyncio.Event | None = None,
    ) -> None:
        self.calls: list[dict] = []
        self.responses = (
            list(responses)
            if responses is not None
            else [{"status": "ok", "retcode": 0, "data": {"message_id": "qq-1"}}]
        )
        self.error = error
        self.started = started
        self.gate = gate

    async def send_action(self, action, params, timeout=10.0):
        self.calls.append({"action": action, "params": params, "timeout": timeout})
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        if not self.responses:
            return {"status": "failed", "retcode": -1, "message": "no queued response"}
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class FakeAdapter:
    """Adapter double exposing AdapterInfo and an IMCapability-shaped object."""

    def __init__(
        self,
        *,
        name: str = "test",
        supported: list[str] | None = None,
        self_id: str = "10001",
        platform: str = "Fake",
        client=None,
    ) -> None:
        self.info = AdapterInfo(
            enabled=True,
            adapter_id="fake",
            name=name,
            platform=platform,
            description="fake adapter for tests",
            config={"self_id": self_id},
        )
        self.config = self.info.config
        self.supported = ["text", "image"] if supported is None else list(supported)
        self.client = client

    def get_capability(self, capability_type):
        if capability_type is IMCapability:
            return _FakeIMCapability(self.supported)
        raise ValueError("capability not available")

    def get_client(self):
        return self.client


class _FakeEventBus:
    def __init__(self, ctx: "FakePluginContext") -> None:
        self.ctx = ctx
        self.events: list = []
        self.fail = False

    async def publish(self, event) -> None:
        if self.fail:
            self.ctx.log.append(("publish_failed", event))
            raise RuntimeError("publish failed (test)")
        self.events.append(event)
        self.ctx.log.append(("publish", event))


class FakePluginContext:
    """Minimal Kira PluginContext substitute with observable side effects."""

    def __init__(self, data_dir: Path | str, adapter: FakeAdapter | None = None) -> None:
        self._data_dir = Path(data_dir).resolve()
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self.adapter = adapter
        self.event_bus = _FakeEventBus(self)
        self.adapter_mgr = SimpleNamespace(
            get_adapter=self._find_adapter, get_adapters=self._list_adapters
        )
        self.sent: list[tuple] = []
        self.log: list[tuple] = []
        self.publish_notice_calls: list[tuple] = []
        self.tool_call_timeout: float | None = 60.0
        self.config = SimpleNamespace(get_config=self._get_config)
        self.message_history = FakeMessageHistory()

    def _get_config(self, key: str, default=None):
        if key == "bot_config.agent.tool_call_timeout":
            return self.tool_call_timeout
        return default

    def _find_adapter(self, name: str):
        adapter = self.adapter
        if adapter is None:
            return None
        return adapter if adapter.info.name == name else None

    def _list_adapters(self):
        adapter = self.adapter
        if adapter is None:
            return {}
        return {adapter.info.name: adapter}

    def get_plugin_data_dir(self) -> Path:
        return self._data_dir

    async def send_message_chain(self, session, chain, bot=None):
        del bot
        self.sent.append((session, chain))
        self.log.append(("send", chain))
        return SimpleNamespace(
            ok=True,
            is_notice=False,
            message_id=f"fake-{len(self.sent)}",
            err="",
            history_id=None,
        )

    async def publish_notice(self, *args, **kwargs):
        self.publish_notice_calls.append((args, kwargs))
        raise AssertionError("publish_notice must not be used by Video Insight")


def make_batch_event(
    adapter: FakeAdapter,
    *,
    session_id: str = "20001",
    session_type: str = "gm",
    session_title: str = "测试群",
    self_id: str = "10001",
    message_id: str = "m-1",
    extra: dict | None = None,
    supported: list[str] | None = None,
) -> KiraMessageBatchEvent:
    """Build a group or direct-message batch event used as a tool argument."""
    now = int(time.time())
    session = Session(
        adapter_name=adapter.info.name,
        session_type=session_type,
        session_id=session_id,
        session_title=session_title,
    )
    group = (
        Group(group_id=session_id, group_name=session_title)
        if session_type == "gm"
        else None
    )
    message = KiraIMMessage(
        message_id=message_id,
        self_id=self_id,
        chain=MessageChain([Text("请帮我看看这个视频")]),
        timestamp=now,
        sender=User(user_id="90001", nickname="测试用户"),
        session=session,
        group=group,
        extra=extra,
    )
    return KiraMessageBatchEvent(
        supported_elements=list(supported if supported is not None else ["text", "image"]),
        timestamp=now,
        adapter=adapter.info,
        session=session,
        messages=[message],
        extra=extra,
    )


def make_base_config(
    ffmpeg_path: str | Path,
    *,
    base_url: str = "https://vision.invalid/v1",
    model: str = "fake-vision",
    allow_private_hosts: bool = False,
) -> dict:
    """Configuration that matches schema.json for an offline unit-test plugin."""
    return {
        "section_vision": {
            "base_url": base_url,
            "api_key": "",
            "model": model,
            "max_tokens": 512,
            "timeout_sec": 30.0,
            "verify_ssl": True,
        },
        "section_parser": {
            "disabled_platforms": ["QQ空间", "油管(Metube)"],
            "no_proxy_platforms": [],
            "proxy": "",
            "max_duration_sec": 900.0,
            "max_comments": 3,
            "qq_video_send_timeout_sec": 180,
            "ttl_hours": 72,
            "dedupe_window_sec": 300,
        },
        "section_media": {
            "max_size_mb": 13.0,
            "compress_max_mb": 8.0,
            "oversize_action": "compress",
            "max_duration_sec": 60.0,
            "compress_crf": 35,
            "compress_preset": "ultrafast",
            "compress_timeout_sec": 30.0,
            "ffmpeg_path": str(ffmpeg_path),
            "cache_max_mb": 64.0,
            "send_preview_frame": True,
            "preview_max_width": 320,
        },
        "section_tasks": {
            "max_parallel_global": 2,
            "max_parallel_per_session": 1,
            "queue_timeout_sec": 5.0,
            "task_timeout_sec": 30.0,
            "task_keep_minutes": 30,
            "max_result_chars": 8000,
        },
        "section_security": {
            "allowed_video_dirs": [],
            "max_download_mb": 100.0,
            "max_local_mb": 1024.0,
            "request_timeout_sec": 10.0,
            "download_timeout_sec": 60.0,
            "max_redirects": 3,
            "allow_private_hosts": allow_private_hosts,
        },
    }


def merge_config(base: dict, overrides: dict) -> dict:
    result = copy.deepcopy(base)
    for section_name, values in overrides.items():
        if isinstance(values, dict) and isinstance(result.get(section_name), dict):
            result[section_name].update(copy.deepcopy(values))
        else:
            result[section_name] = copy.deepcopy(values)
    return result


async def start_plugin(ctx: FakePluginContext, config: dict):
    """Instantiate and initialize the real plugin without KiraAI's manager."""
    from video_insight_plugin import main as plugin_main

    plugin = plugin_main.VideoInsightPlugin(ctx, config)
    await plugin.initialize()
    return plugin


def seed_local_video(ctx: FakePluginContext, source: Path, name: str = "sample.mp4") -> Path:
    videos_dir = ctx.get_plugin_data_dir() / "videos"
    videos_dir.mkdir(parents=True, exist_ok=True)
    destination = videos_dir / name
    shutil.copyfile(source, destination)
    return destination


def task_id_from_ack(text: str) -> str:
    match = TASK_ID_RE.search(text)
    if not match:
        raise AssertionError(f"task id not found in ack: {text!r}")
    return match.group(1)


async def wait_for_status(record, status: str, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while record.status != status:
        if record.status in {"succeeded", "failed", "cancelled"}:
            raise AssertionError(
                f"task ended as {record.status!r} ({record.error!r}) while waiting for {status!r}"
            )
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(
                f"task stayed {record.status!r} for more than {timeout} seconds"
            )
        await asyncio.sleep(0.005)


def task_ack(record) -> dict:
    return {
        "task_id": record.task_id,
        "sid": record.session.sid,
    }


@contextmanager
def local_vision_server(
    *,
    video_bytes: bytes = b"",
    video_content_type: str = "video/mp4",
    audio_bytes: bytes = b"",
    audio_content_type: str = "audio/mpeg",
    answer: str = "这是测试视频：画面为彩条测试图和移动图形，没有人物。",
    delay_sec: float = 0.0,
):
    """Run a tiny local OpenAI-compatible server plus fake .mp4/.mp3 media routes."""
    state = SimpleNamespace(
        vision_requests=[],
        get_requests=[],
        video_requests=0,
        video_bytes=video_bytes,
        video_content_type=video_content_type,
        audio_requests=0,
        audio_bytes=audio_bytes,
        audio_content_type=audio_content_type,
        answer=answer,
        delay_sec=delay_sec,
    )

    class Handler(BaseHTTPRequestHandler):
        server_version = "FakeVision/1.0"
        sys_version = ""

        def log_message(self, format, *args):
            return

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_GET(self):
            path = urlsplit(self.path).path
            state.get_requests.append(path)
            if path.endswith(".mp4"):
                state.video_requests += 1
                self._send(200, state.video_bytes, state.video_content_type)
            elif path.endswith(".mp3"):
                state.audio_requests += 1
                self._send(200, state.audio_bytes, state.audio_content_type)
            else:
                self._send(404, b'{"error":"not found"}', "application/json")

        def do_POST(self):
            path = urlsplit(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                self._send(400, b'{"error":"invalid json"}', "application/json")
                return
            state.vision_requests.append(
                {
                    "path": path,
                    "headers": {key.lower(): value for key, value in self.headers.items()},
                    "body": body,
                    "raw_bytes": len(raw),
                }
            )
            if state.delay_sec:
                time.sleep(state.delay_sec)
            if path.endswith("/responses"):
                response = {
                    "id": "resp_test",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": state.answer}
                            ],
                        }
                    ],
                }
            elif path.endswith("/chat/completions"):
                response = {
                    "id": "chatcmpl_test",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": state.answer},
                            "finish_reason": "stop",
                        }
                    ],
                }
            else:
                self._send(404, b'{"error":"unknown endpoint"}', "application/json")
                return
            self._send(
                200,
                json.dumps(response, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.state = state
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield SimpleNamespace(
            base_url=base_url,
            state=state,
            vision_base_url=base_url + "/v1",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def decode_video_data_uri(video_data_uri: str) -> bytes:
    assert video_data_uri.startswith("data:video/"), video_data_uri[:40]
    prefix, encoded = video_data_uri.split(",", 1)
    assert prefix.startswith("data:video/") and prefix.endswith(";base64")
    return base64.b64decode(encoded)


def decode_audio_data_uri(audio_data_uri: str) -> bytes:
    assert audio_data_uri.startswith("data:audio/"), audio_data_uri[:40]
    prefix, encoded = audio_data_uri.split(",", 1)
    assert prefix.startswith("data:audio/") and prefix.endswith(";base64")
    return base64.b64decode(encoded)
