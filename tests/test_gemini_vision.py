"""Offline tests for Gemini native and Files API vision requests."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import httpx
import pytest
from video_insight_plugin.core import media as media_module
from video_insight_plugin.core import vision as vision_module
from video_insight_plugin.core.errors import InsightError
from video_insight_plugin.core.media import probe_media
from video_insight_plugin.core.vision import VisionClient
from video_insight_plugin.core.vision_protocols import (
    DEFAULT_GEMINI_BASE_URL,
    effective_protocol,
    gemini_file_url,
    gemini_model_endpoint,
    gemini_upload_base_url,
    normalize_gemini_base_url,
)

API_KEY = "secret-gemini-test-key"
FILE_URI = "https://generativelanguage.googleapis.com/v1beta/files/abc123"
UPLOAD_URL = "https://upload.example.test/session/upl-1"


def run(coro):
    return asyncio.run(coro)


class _CaptureLogger:
    """Collect debug messages from VisionClient."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def debug(self, message: str, *args) -> None:
        self.messages.append(message % args if args else str(message))


def _generation_answer(text: str = "摘要") -> dict:
    return {
        "candidates": [
            {
                "content": {"parts": [{"text": text}]},
                "finishReason": "STOP",
            }
        ]
    }


def test_core_vision_protocol_helpers():
    assert effective_protocol("auto", "", "gemini-3-pro") == "gemini_native"
    assert effective_protocol("auto", "", "gpt-4o") == "openai_compat"
    assert (
        effective_protocol(
            "auto", "https://generativelanguage.googleapis.com/v1beta", "m"
        )
        == "gemini_native"
    )
    assert (
        effective_protocol(
            "auto",
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "m",
        )
        == "openai_compat"
    )
    assert (
        effective_protocol("auto", "https://proxy.example.com/v1beta", "gemini-3")
        == "openai_compat"
    )
    assert (
        effective_protocol("gemini_native", "https://proxy.example.com", "m")
        == "gemini_native"
    )
    assert effective_protocol("openai_compat", "", "gemini-3") == "openai_compat"

    assert normalize_gemini_base_url("") == DEFAULT_GEMINI_BASE_URL
    assert (
        normalize_gemini_base_url(
            "https://generativelanguage.googleapis.com/v1beta/openai"
        )
        == DEFAULT_GEMINI_BASE_URL
    )
    assert (
        normalize_gemini_base_url("https://generativelanguage.googleapis.com/v1")
        == DEFAULT_GEMINI_BASE_URL
    )
    assert normalize_gemini_base_url("https://gemini.example.test") == (
        "https://gemini.example.test/v1beta"
    )
    assert gemini_model_endpoint("", "models/gemini-3") == (
        DEFAULT_GEMINI_BASE_URL + "/models/gemini-3:generateContent"
    )
    assert gemini_upload_base_url("") == (
        "https://generativelanguage.googleapis.com/upload/v1beta"
    )
    assert gemini_file_url("", "files/abc123") == FILE_URI


def test_native_configuration_checks():
    assert (
        VisionClient(
            base_url="", model="gemini-3", protocol="gemini_native"
        ).check_config()
        is None
    )
    assert (
        VisionClient(base_url="", model="", protocol="gemini_native")
        .check_config()
        .startswith("未配置视觉模型名称")
    )
    assert (
        "base_url 无效"
        in VisionClient(
            base_url="ftp://gemini.example.test", model="m", protocol="gemini_native"
        ).check_config()
    )


def test_native_inline_analyze_uses_x_goog_api_key_and_inline_data():
    requests = []
    capture = _CaptureLogger()

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "POST"
        assert request.url.path == "/v1beta/models/gemini-test:generateContent"
        assert request.headers["x-goog-api-key"] == API_KEY
        assert "authorization" not in request.headers
        body = json.loads(request.content)
        parts = body["contents"][0]["parts"]
        assert parts[1]["inline_data"]["mime_type"] == "video/mp4"
        assert (
            parts[1]["inline_data"]["data"] == base64.b64encode(b"video-bytes").decode()
        )
        assert "file_data" not in parts[1]
        assert body["generationConfig"]["maxOutputTokens"] == 2048
        return httpx.Response(200, json=_generation_answer("这是摘要。"))

    async def scenario():
        client = VisionClient(
            base_url="",
            api_key=API_KEY,
            model="gemini-test",
            protocol="gemini_native",
            logger=capture,
            transport=httpx.MockTransport(handler),
        )
        try:
            data_uri = (
                "data:video/mp4;base64," + base64.b64encode(b"video-bytes").decode()
            )
            result = await client.analyze(data_uri, "视频讲了什么？")
            assert result.text == "这是摘要。"
            assert result.endpoint_kind == "gemini_inline"
            assert result.finish_reason == "STOP"
            assert result.file_uri == ""
        finally:
            await client.aclose()

    run(scenario())
    assert len(requests) == 1
    assert capture.messages
    assert all(API_KEY not in message for message in capture.messages)


def test_gemini_files_upload_poll_generate_and_explicit_delete(tmp_path, monkeypatch):
    data = b"0123456789-video"
    path = tmp_path / "long-video.mp4"
    path.write_bytes(data)
    monkeypatch.setattr(media_module, "max_data_uri_payload_bytes", lambda: 4)
    records = []

    def handler(request: httpx.Request) -> httpx.Response:
        records.append(request)
        path_text = request.url.path
        if request.method == "POST" and path_text == "/upload/v1beta/files":
            assert request.headers["x-goog-api-key"] == API_KEY
            assert request.headers["x-goog-upload-protocol"] == "resumable"
            assert request.headers["x-goog-upload-command"] == "start"
            assert request.headers["x-goog-upload-header-content-length"] == str(
                len(data)
            )
            assert request.headers["x-goog-upload-header-content-type"] == "video/mp4"
            assert json.loads(request.content) == {"file": {"display_name": path.name}}
            return httpx.Response(
                200, headers={"x-goog-upload-url": UPLOAD_URL}, content=b""
            )
        if request.method == "POST" and str(request.url) == UPLOAD_URL:
            assert request.headers["x-goog-upload-command"] == "upload, finalize"
            assert request.headers["x-goog-upload-offset"] == "0"
            assert request.headers["content-length"] == str(len(data))
            assert request.content == data
            return httpx.Response(
                200,
                headers={"x-goog-upload-status": "final"},
                json={
                    "file": {
                        "name": "files/abc123",
                        "uri": FILE_URI,
                        "state": "PROCESSING",
                    }
                },
            )
        if request.method == "GET" and path_text == "/v1beta/files/abc123":
            assert request.headers["x-goog-api-key"] == API_KEY
            return httpx.Response(
                200,
                json={"name": "files/abc123", "uri": FILE_URI, "state": "ACTIVE"},
            )
        if (
            request.method == "POST"
            and path_text == "/v1beta/models/gemini-test:generateContent"
        ):
            body = json.loads(request.content)
            part = body["contents"][0]["parts"][1]
            assert part["file_data"] == {"mime_type": "video/mp4", "file_uri": FILE_URI}
            assert "inline_data" not in part
            return httpx.Response(200, json=_generation_answer("文件摘要。"))
        if request.method == "DELETE" and path_text == "/v1beta/files/abc123":
            assert request.headers["x-goog-api-key"] == API_KEY
            return httpx.Response(200, json={})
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
            result = await client.analyze_file(path, "视频讲了什么？")
            assert result.text == "文件摘要。"
            assert result.endpoint_kind == "gemini_files"
            assert result.file_name == "files/abc123"
            assert result.file_uri == FILE_URI
            assert not any(req.method == "DELETE" for req in records)
            await client.delete_gemini_file(result.file_name, file_uri=result.file_uri)
        finally:
            await client.aclose()

    run(scenario())
    assert (
        sum(
            req.method == "POST" and req.url.path == "/upload/v1beta/files"
            for req in records
        )
        == 1
    )
    assert (
        sum(
            req.method == "GET" and req.url.path == "/v1beta/files/abc123"
            for req in records
        )
        == 1
    )
    assert (
        sum(
            req.method == "DELETE" and req.url.path == "/v1beta/files/abc123"
            for req in records
        )
        == 1
    )


def test_native_reuses_existing_file_without_upload(tmp_path):
    path = tmp_path / "cached.mp4"
    path.write_bytes(b"local-cache")
    records = []

    def handler(request: httpx.Request) -> httpx.Response:
        records.append(request)
        assert request.method == "POST"
        assert request.url.path == "/v1beta/models/gemini-test:generateContent"
        body = json.loads(request.content)
        assert body["contents"][0]["parts"][1]["file_data"]["file_uri"] == FILE_URI
        return httpx.Response(200, json=_generation_answer("追问摘要。"))

    async def scenario():
        client = VisionClient(
            base_url="",
            api_key=API_KEY,
            model="gemini-test",
            protocol="gemini_native",
            transport=httpx.MockTransport(handler),
        )
        try:
            result = await client.analyze_file(
                path, "继续问一句", file_uri=FILE_URI, file_name="files/abc123"
            )
            assert result.text == "追问摘要。"
            assert result.endpoint_kind == "gemini_files"
            assert result.file_uri == FILE_URI
        finally:
            await client.aclose()

    run(scenario())
    assert len(records) == 1


def test_gemini_files_upload_sends_video_with_audio(
    sample_video, ffmpeg_tools, tmp_path, monkeypatch
):
    data = sample_video.read_bytes()
    monkeypatch.setattr(media_module, "max_data_uri_payload_bytes", lambda: 4)
    uploaded = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path_text = request.url.path
        if request.method == "POST" and path_text == "/upload/v1beta/files":
            return httpx.Response(
                200, headers={"x-goog-upload-url": UPLOAD_URL}, content=b""
            )
        if request.method == "POST" and str(request.url) == UPLOAD_URL:
            uploaded["bytes"] = request.content
            return httpx.Response(
                200,
                headers={"x-goog-upload-status": "final"},
                json={
                    "file": {
                        "name": "files/abc123",
                        "uri": FILE_URI,
                        "state": "ACTIVE",
                    }
                },
            )
        if request.method == "POST" and path_text == (
            "/v1beta/models/gemini-test:generateContent"
        ):
            return httpx.Response(200, json=_generation_answer("视频里有声音。"))
        raise AssertionError(request.method + " " + str(request.url))

    async def scenario():
        client = VisionClient(
            base_url="",
            api_key=API_KEY,
            model="gemini-test",
            protocol="gemini_native",
            transport=httpx.MockTransport(handler),
        )
        try:
            result = await client.analyze_file(sample_video, "视频里有声音吗？")
            assert result.endpoint_kind == "gemini_files"
            assert result.text == "视频里有声音。"
        finally:
            await client.aclose()

    run(scenario())
    assert uploaded["bytes"] == data
    received = tmp_path / "uploaded.mp4"
    received.write_bytes(uploaded["bytes"])
    probe = run(probe_media(ffmpeg_tools, received))
    assert probe.has_video is True
    assert probe.has_audio is True


def test_gemini_uploaded_file_is_deleted_when_generation_fails(tmp_path, monkeypatch):
    data = b"0123456789-video"
    path = tmp_path / "failure.mp4"
    path.write_bytes(data)
    monkeypatch.setattr(media_module, "max_data_uri_payload_bytes", lambda: 4)
    records = []

    def handler(request: httpx.Request) -> httpx.Response:
        records.append(request)
        path_text = request.url.path
        if request.method == "POST" and path_text == "/upload/v1beta/files":
            return httpx.Response(
                200, headers={"x-goog-upload-url": UPLOAD_URL}, content=b""
            )
        if request.method == "POST" and str(request.url) == UPLOAD_URL:
            return httpx.Response(
                200,
                headers={"x-goog-upload-status": "final"},
                json={
                    "file": {"name": "files/abc123", "uri": FILE_URI, "state": "ACTIVE"}
                },
            )
        if (
            request.method == "POST"
            and path_text == "/v1beta/models/gemini-test:generateContent"
        ):
            return httpx.Response(
                401,
                json={"error": {"message": "bad key " + API_KEY}},
            )
        if request.method == "DELETE" and path_text == "/v1beta/files/abc123":
            return httpx.Response(200, json={})
        raise AssertionError(request.method + " " + str(request.url))

    async def scenario():
        client = VisionClient(
            base_url="",
            api_key=API_KEY,
            model="gemini-test",
            protocol="gemini_native",
            transport=httpx.MockTransport(handler),
        )
        try:
            try:
                await client.analyze_file(path, "问题")
            except InsightError as exc:
                return str(exc)
            raise AssertionError("expected an InsightError")
        finally:
            await client.aclose()

    message = run(scenario())
    assert "HTTP 401" in message
    assert "请检查 API Key" in message
    assert API_KEY not in message
    assert any(
        req.method == "DELETE" and req.url.path == "/v1beta/files/abc123"
        for req in records
    )


def test_gemini_files_upload_streams_in_multiple_chunks(tmp_path, monkeypatch):
    data = b"0123456789abcdef"
    path = tmp_path / "multi-video.mp4"
    path.write_bytes(data)
    monkeypatch.setattr(media_module, "max_data_uri_payload_bytes", lambda: 4)
    monkeypatch.setattr(vision_module, "_GEMINI_UPLOAD_CHUNK_SIZE", 5)
    monkeypatch.setattr(
        Path, "read_bytes", lambda self: pytest.fail("分块上传不应整文件读取")
    )
    uploads = []
    start_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal start_count
        path_text = request.url.path
        if request.method == "POST" and path_text == "/upload/v1beta/files":
            start_count += 1
            assert request.headers["x-goog-upload-command"] == "start"
            assert request.headers["x-goog-upload-header-content-length"] == str(
                len(data)
            )
            return httpx.Response(
                200, headers={"x-goog-upload-url": UPLOAD_URL}, content=b""
            )
        if request.method == "POST" and str(request.url) == UPLOAD_URL:
            offset = int(request.headers["x-goog-upload-offset"])
            chunk = request.content
            uploads.append(
                (
                    offset,
                    request.headers["x-goog-upload-command"],
                    chunk,
                    request.headers["content-length"],
                )
            )
            assert request.headers["content-type"] == "video/mp4"
            if offset + len(chunk) < len(data):
                return httpx.Response(
                    308, headers={"x-goog-upload-status": "active"}, content=b""
                )
            return httpx.Response(
                200,
                headers={"x-goog-upload-status": "final"},
                json={
                    "file": {
                        "name": "files/abc123",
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
            assert body["contents"][0]["parts"][1]["file_data"] == {
                "mime_type": "video/mp4",
                "file_uri": FILE_URI,
            }
            return httpx.Response(200, json=_generation_answer("多块摘要。"))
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
            return await client.analyze_file(path, "视频讲了什么？")
        finally:
            await client.aclose()

    result = run(scenario())
    assert result.text == "多块摘要。"
    assert result.endpoint_kind == "gemini_files"
    assert start_count == 1
    assert [item[0] for item in uploads] == [0, 5, 10, 15]
    assert [item[1] for item in uploads] == [
        "upload",
        "upload",
        "upload",
        "upload, finalize",
    ]
    assert [len(item[2]) for item in uploads] == [5, 5, 5, 1]
    assert [item[3] for item in uploads] == ["5", "5", "5", "1"]
    assert b"".join(item[2] for item in uploads) == data


@pytest.mark.parametrize(
    "upload_status,expected",
    [
        (None, "Gemini 文件上传未返回上传状态"),
        ("paused", "Gemini 文件上传状态异常：paused"),
    ],
)
def test_gemini_upload_rejects_missing_or_unknown_status(
    tmp_path, monkeypatch, upload_status, expected
):
    data = b"0123456789"
    path = tmp_path / "video.mp4"
    path.write_bytes(data)
    monkeypatch.setattr(media_module, "max_data_uri_payload_bytes", lambda: 4)
    records = []

    def handler(request: httpx.Request) -> httpx.Response:
        records.append(request)
        path_text = request.url.path
        if request.method == "POST" and path_text == "/upload/v1beta/files":
            return httpx.Response(
                200, headers={"x-goog-upload-url": UPLOAD_URL}, content=b""
            )
        if request.method == "POST" and str(request.url) == UPLOAD_URL:
            headers = (
                {} if upload_status is None else {"x-goog-upload-status": upload_status}
            )
            return httpx.Response(200, headers=headers, content=b"")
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
            with pytest.raises(InsightError, match=expected) as excinfo:
                await client.analyze_file(path, "问题")
            return str(excinfo.value)
        finally:
            await client.aclose()

    message = run(scenario())
    assert expected in message
    assert not any(
        req.method == "POST"
        and req.url.path == "/v1beta/models/gemini-test:generateContent"
        for req in records
    )
    assert not any(req.method == "DELETE" for req in records)


@pytest.mark.parametrize(
    "mode,expected,upload_count",
    [
        ("early_final", "Gemini 文件上传过早结束：仍有内容未发送", 1),
        ("active_at_end", "Gemini 文件已发送完但上传状态仍为 active", 4),
    ],
)
def test_gemini_upload_rejects_inconsistent_chunk_statuses(
    tmp_path, monkeypatch, mode, expected, upload_count
):
    data = b"0123456789abcdef"
    path = tmp_path / "video.mp4"
    path.write_bytes(data)
    monkeypatch.setattr(media_module, "max_data_uri_payload_bytes", lambda: 4)
    monkeypatch.setattr(vision_module, "_GEMINI_UPLOAD_CHUNK_SIZE", 5)
    uploads = []

    def handler(request: httpx.Request) -> httpx.Response:
        path_text = request.url.path
        if request.method == "POST" and path_text == "/upload/v1beta/files":
            return httpx.Response(
                200, headers={"x-goog-upload-url": UPLOAD_URL}, content=b""
            )
        if request.method == "POST" and str(request.url) == UPLOAD_URL:
            uploads.append(request.headers["x-goog-upload-offset"])
            status = "final" if mode == "early_final" else "active"
            return httpx.Response(
                200, headers={"x-goog-upload-status": status}, content=b""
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
            with pytest.raises(InsightError, match=expected) as excinfo:
                await client.analyze_file(path, "问题")
            return str(excinfo.value)
        finally:
            await client.aclose()

    message = run(scenario())
    assert expected in message
    assert len(uploads) == upload_count


def test_gemini_upload_deletes_file_when_processing_fails(tmp_path, monkeypatch):
    data = b"0123456789"
    path = tmp_path / "video.mp4"
    path.write_bytes(data)
    monkeypatch.setattr(media_module, "max_data_uri_payload_bytes", lambda: 4)
    deleted = []

    def handler(request: httpx.Request) -> httpx.Response:
        path_text = request.url.path
        if request.method == "POST" and path_text == "/upload/v1beta/files":
            return httpx.Response(
                200, headers={"x-goog-upload-url": UPLOAD_URL}, content=b""
            )
        if request.method == "POST" and str(request.url) == UPLOAD_URL:
            return httpx.Response(
                200,
                headers={"x-goog-upload-status": "final"},
                json={
                    "file": {
                        "name": "files/abc123",
                        "uri": FILE_URI,
                        "state": "FAILED",
                    }
                },
            )
        if request.method == "DELETE" and path_text == "/v1beta/files/abc123":
            deleted.append(request)
            return httpx.Response(200, json={})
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
            with pytest.raises(InsightError, match="Gemini 文件处理失败") as excinfo:
                await client.analyze_file(path, "问题")
            return str(excinfo.value)
        finally:
            await client.aclose()

    message = run(scenario())
    assert "Gemini 文件处理失败" in message
    assert len(deleted) == 1
