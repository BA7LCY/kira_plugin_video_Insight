"""通过 KiraAI 宿主加载真实插件，验证解析页面、接口、鉴权与引擎接线。"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("core.plugin")

from core.plugin import PluginManager, registry
from core.plugin import manager as manager_module
from core.plugin.handlers import event_handler_reg
from core.tag import tag_registry
from fastapi import FastAPI, HTTPException
from starlette.testclient import TestClient

PLUGIN_ID = "video-insight"
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
AUTH_TOKEN = "parser-view-test-token"
AUTH = {"Authorization": f"Bearer {AUTH_TOKEN}"}
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


def _api(path: str) -> str:
    return f"/api/plugin/{PLUGIN_ID}/{path.lstrip('/')}"


def _copy_plugin(destination: Path) -> None:
    """只复制运行插件需要的文件，避免把工作区里的临时目录带进测试。"""
    destination.mkdir(parents=True)
    for name in (
        "manifest.json",
        "main.py",
        "schema.json",
        "icon.png",
        "requirements.txt",
    ):
        shutil.copy2(PLUGIN_ROOT / name, destination / name)
    for name in ("core", "views"):
        shutil.copytree(
            PLUGIN_ROOT / name,
            destination / name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )


@pytest.fixture
def host(tmp_path, monkeypatch):
    for name in (
        "_plugin_classes",
        "_plugin_components",
        "_plugin_load_errors",
        "_plugin_manifests",
        "_plugin_module_dirs",
        "_plugin_module_paths",
        "_plugin_schemas",
        "_plugin_infos",
        "_module_to_plugin",
    ):
        monkeypatch.setattr(registry, name, {})
    monkeypatch.setattr(manager_module, "PLUGIN_CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(manager_module, "PLUGIN_STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(event_handler_reg, "_handlers", {})
    monkeypatch.setattr(tag_registry, "_tags", [])
    monkeypatch.setattr(tag_registry, "_root_tags", [])

    plugin_copy = tmp_path / PLUGIN_ID
    _copy_plugin(plugin_copy)
    data_dir = tmp_path / "plugin_data"
    data_dir.mkdir()
    context = SimpleNamespace(
        tool_mgr=Mock(),
        get_plugin_data_dir=lambda: data_dir,
        config={},
    )
    manager = PluginManager(context)
    context.plugin_mgr = manager

    from webui import utils
    from webui.routes import auth

    def verify(token, app_state):
        assert app_state.plugin_manager is manager
        if token != AUTH_TOKEN:
            raise HTTPException(status_code=401)
        return {"sub": "test-user"}

    monkeypatch.setattr(auth, "verify_session_token", verify)
    monkeypatch.setattr(utils, "verify_session_token", verify)

    app = FastAPI()
    manager.set_web_app(app)

    saved_path = list(sys.path)
    before_plugin_modules = {
        name for name in sys.modules if name == "plugins" or name.startswith("plugins.")
    }
    loaded_id = None
    try:
        loaded_id = asyncio.run(
            manager.load_plugin_from_dir(plugin_copy, auto_install=False)
        )
        assert loaded_id == PLUGIN_ID, manager.get_plugin_load_errors()
        assert not manager.get_plugin_load_errors()
        instance = manager.get_plugin_inst(PLUGIN_ID)
        assert instance is not None
        with TestClient(app) as client:
            yield SimpleNamespace(
                manager=manager,
                instance=instance,
                client=client,
                data_dir=data_dir,
                tmp_path=tmp_path,
            )
    finally:
        if loaded_id is not None:
            asyncio.run(manager.terminate(PLUGIN_ID))
        manager._cleanup_plugin_modules(PLUGIN_ID)
        sys.path[:] = saved_path
        for name in list(sys.modules):
            if (
                name == "plugins" or name.startswith("plugins.")
            ) and name not in before_plugin_modules:
                sys.modules.pop(name, None)


def _wait_for_result(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    url = _api("result")
    while True:
        response = client.get(url, params={"id": job_id}, headers=AUTH)
        assert response.status_code == 200, response.text
        payload = response.json()
        if payload["status"] in {"done", "failed"}:
            return payload
        if time.monotonic() > deadline:
            raise AssertionError(f"parse job did not finish: {payload}")
        time.sleep(0.05)


def test_host_loads_parser_page_assets_and_requires_auth(host):
    client = host.client
    page_url = f"/page/plugin/{PLUGIN_ID}/parser/"

    assert client.get(page_url).status_code == 401
    assert client.get(_api("platforms")).status_code == 401
    assert client.get(page_url, follow_redirects=False).headers.get("location") is None

    redirect = client.get(
        f"/page/plugin/{PLUGIN_ID}/parser",
        headers=AUTH,
        follow_redirects=False,
    )
    assert redirect.status_code == 307
    assert redirect.headers["location"] == page_url

    page = client.get(page_url, headers=AUTH)
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    body = page.text
    assert "./style.css" in body
    assert "./bridge-shim.js" in body
    assert "/plugin-bridge.js" in body
    assert "./app.js" in body

    for relative in (
        "style.css",
        "app.js",
        "api.js",
        "platforms.js",
        "verification.js",
        "bridge-shim.js",
        "ui.js",
        "icons.js",
        "samples.js",
        "i18n/zh-CN.json",
        "i18n/en-US.json",
        "logos/bilibili.png",
        "logos/shipinhao.png",
        "logos/wechat_article.png",
        "logos/qzone.png",
    ):
        asset = client.get(f"{page_url}{relative}", headers=AUTH)
        assert asset.status_code == 200, relative
        assert asset.content, relative

    shim = client.get(f"{page_url}bridge-shim.js", headers=AUTH).text
    assert "AstrBotPluginView" in shim
    assert "/api/plugin/" in shim
    api_js = client.get(f"{page_url}api.js", headers=AUTH).text
    assert "candidate_id" in api_js
    assert "search/thumbnail" in api_js


def test_host_platform_catalog_toggles_cookies_and_persistence(host):
    client = host.client

    response = client.get(
        _api("platforms"),
        params={"include_disabled": "1"},
        headers=AUTH,
    )
    assert response.status_code == 200
    catalog = {item["name"]: item for item in response.json()}
    assert {"bilibili", "qzone", "telegram", "wallpaper", "hongguo", "github"} <= set(catalog)
    assert catalog["bilibili"]["display_name"] == "B站"
    assert catalog["bilibili"]["enabled"] is True
    assert catalog["bilibili"]["can_login"] is True
    assert catalog["bilibili"]["can_check_login"] is True
    assert catalog["bilibili"]["supports_search"] is True
    assert catalog["bilibili"]["can_configure"] is True
    assert catalog["bilibili"]["can_configure_cookies"] is True
    assert catalog["bilibili"]["credential_status"] == "missing"
    assert catalog["qzone"]["enabled"] is False
    assert catalog["telegram"]["enabled"] is False
    assert catalog["wallpaper"]["enabled"] is False
    assert catalog["github"]["can_configure_cookies"] is False

    enabled_response = client.get(_api("platforms"), headers=AUTH)
    assert enabled_response.status_code == 200
    enabled_names = {item["name"] for item in enabled_response.json()}
    assert "bilibili" in enabled_names
    assert "qzone" not in enabled_names
    assert "telegram" not in enabled_names
    assert "wallpaper" not in enabled_names

    store_path = host.data_dir / "webui" / "platforms.json"
    assert not store_path.exists()
    assert catalog["csdn"]["login_types"] == ["wechat", "app"]
    mode = client.post(
        _api("platforms/config"),
        json={"platform": "csdn", "login_type": "app"},
        headers=AUTH,
    )
    assert mode.status_code == 200
    assert mode.json()["login_type"] == "app"
    stored = json.loads(store_path.read_text(encoding="utf-8"))
    assert stored["login_types"]["csdn"] == "app"

    enabled = client.post(
        _api("platforms/config"),
        json={"platform": "qzone", "enabled": True},
        headers=AUTH,
    )
    assert enabled.status_code == 200, enabled.text
    enabled_payload = enabled.json()
    assert enabled_payload["name"] == "qzone"
    assert enabled_payload["enabled"] is True
    stored = json.loads(store_path.read_text(encoding="utf-8"))
    assert stored["enabled"]["qzone"] is True
    parser = host.instance._parser
    assert parser is not None
    assert "qzone" in {item.name for item in parser.enabled_platforms()}

    saved = client.post(
        _api("platforms/config"),
        json={"platform": "bilibili", "cookies": "SESSDATA=abc; bili_jct=def"},
        headers=AUTH,
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["credential_status"] == "unverified"
    stored = json.loads(store_path.read_text(encoding="utf-8"))
    assert stored["cookies"]["bilibili"] == "SESSDATA=abc; bili_jct=def"

    refreshed = {
        item["name"]: item
        for item in client.get(
            _api("platforms"),
            params={"include_disabled": "1"},
            headers=AUTH,
        ).json()
    }
    assert refreshed["csdn"]["login_type"] == "app"
    assert refreshed["qzone"]["enabled"] is True
    assert refreshed["bilibili"]["credential_status"] == "unverified"

    disabled = client.post(
        _api("platforms/config"),
        json={"platform": "qzone", "enabled": False},
        headers=AUTH,
    )
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    stored = json.loads(store_path.read_text(encoding="utf-8"))
    assert stored["enabled"]["qzone"] is False
    assert stored["cookies"]["bilibili"] == "SESSDATA=abc; bili_jct=def"

    invalid_cookie = client.post(
        _api("platforms/config"),
        json={"platform": "bilibili", "cookies": "   "},
        headers=AUTH,
    )
    assert invalid_cookie.status_code == 400
    assert invalid_cookie.json() == {"detail": "invalidCookie"}

    unsupported_cookie = client.post(
        _api("platforms/config"),
        json={"platform": "github", "cookies": "token=1"},
        headers=AUTH,
    )
    assert unsupported_cookie.status_code == 400
    assert unsupported_cookie.json() == {"detail": "unsupported"}

    bad_toggle = client.post(
        _api("platforms/config"),
        json={"platform": "bilibili", "enabled": "yes"},
        headers=AUTH,
    )
    assert bad_toggle.status_code == 400
    assert bad_toggle.json() == {"detail": "invalidInput"}

    bad_json = client.post(
        _api("platforms/config"),
        content=b"{",
        headers={**AUTH, "Content-Type": "application/json"},
    )
    assert bad_json.status_code == 400
    assert bad_json.json() == {"detail": "invalidInput"}


def test_host_samples_check_login_and_login_sse(host, monkeypatch):
    client = host.client

    samples = client.get(_api("samples"), headers=AUTH)
    assert samples.status_code == 200
    groups = {item["name"]: item for item in samples.json()}
    assert "bilibili" in groups
    cases = {case["name"]: case for case in groups["bilibili"]["samples"]}
    assert cases["regular_video"]["desc"] == "普通视频"
    assert cases["regular_video"]["text"].startswith("https://www.bilibili.com/video/")
    assert "qzone" not in groups
    assert "telegram" not in groups
    assert "wallpaper" not in groups
    assert "hongguo" in groups

    check = client.post(
        _api("login/check"),
        json={"platform": "bilibili"},
        headers=AUTH,
    )
    assert check.status_code == 200
    assert check.json() == {"status": "missing"}

    unavailable = client.post(
        _api("login/check"),
        json={"platform": "not-a-platform"},
        headers=AUTH,
    )
    assert unavailable.status_code == 404
    assert unavailable.json() == {"detail": "loginUnavailable"}

    bad_login = client.get(
        _api("login"),
        params={"platform": "not-a-platform"},
        headers=AUTH,
    )
    assert bad_login.status_code == 404
    assert bad_login.json() == {"detail": "loginUnavailable"}

    from_login_package = host.instance.__class__.__module__.rsplit(".", 1)[0]
    models = importlib.import_module(f"{from_login_package}.core.parser_engine.models")
    qr_png = PNG_BYTES + b"qr"
    calls = []

    async def fake_login(platform_name):
        calls.append(platform_name)
        yield models.LoginEvent(
            status=models.LoginStatus.QR_READY,
            qr_code=qr_png,
        )
        yield models.LoginEvent(status=models.LoginStatus.SUCCESS)

    monkeypatch.setattr(host.instance._parser, "login", fake_login)
    stream = client.get(
        _api("login"),
        params={"platform": "bilibili"},
        headers=AUTH,
    )
    assert stream.status_code == 200
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert stream.headers["cache-control"] == "no-cache"
    assert stream.headers["x-accel-buffering"] == "no"
    lines = [line for line in stream.text.splitlines() if line.startswith("data:")]
    payloads = [json.loads(line.partition(":")[2]) for line in lines]
    assert payloads[0]["status"] == "qr_ready"
    assert base64.b64decode(payloads[0]["qr"]) == qr_png
    assert payloads[1] == {"status": "success"}
    assert calls == ["bilibili"]


def test_host_login_verification_requires_auth_and_a_live_stream(host):
    client = host.client
    path = _api("login/verification")
    body = {"id": "fake", "result": "test-only"}
    submit = AsyncMock(return_value={"success": True})
    controller = host.instance._parser_web
    controller._login_verifications["fake"] = SimpleNamespace(submit=submit, cancel=Mock())
    assert client.post(path, json=body).status_code == 401
    submit.assert_not_awaited()
    response = client.post(path, json=body, headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {"success": True}
    submit.assert_awaited_once_with("test-only")
    invalid = client.post(path, json={"id": "fake"}, headers=AUTH)
    assert invalid.status_code == 400
    assert invalid.json() == {"detail": "invalidVerification"}
    expired = client.post(path, json={"id": "stale"}, headers=AUTH)
    assert expired.status_code == 404
    assert expired.json() == {"detail": "verificationExpired"}


def test_host_search_access_errors_are_neutral_for_tools(host, monkeypatch):
    module_name = host.instance.__class__.__module__
    root = module_name.rsplit(".", 1)[0]
    errors = importlib.import_module(f"{root}.core.parser_engine.exception")
    parser = host.instance._parser
    logger = Mock()
    monkeypatch.setattr(importlib.import_module(module_name), "logger", logger)
    douyin = next(p for p in parser.searchable_platforms() if p.name == "douyin")
    monkeypatch.setattr(parser, "searchable_platforms", lambda: [douyin])
    for exception, code, expected in [
        (errors.LoginRequiredError, "loginRequired", "暂时无法搜索"),
        (errors.VerificationRequiredError, "verificationRequired", "搜索暂时受限"),
    ]:
        search = AsyncMock(side_effect=exception("Cookie: test-secret-value"))
        monkeypatch.setattr(parser, "search", search)
        response = host.client.post(
            _api("search"), json={"platform": "douyin", "keyword": "猫"}, headers=AUTH
        )
        assert response.status_code == 403
        assert response.json() == {"detail": code}
        for platform in ("douyin", ""):
            result = asyncio.run(
                host.instance._tool_search_media(
                    SimpleNamespace(sid="test:dm:1"), keyword="猫", platform=platform
                )
            )
            assert expected in result
            assert "没有发送" in result
            assert "test-secret-value" not in result and "Cookie" not in result
            assert "扫码" not in result
    assert "test-secret-value" not in str(logger.mock_calls)


def test_host_search_and_server_thumbnail_preview(host, monkeypatch):
    client = host.client
    parser = host.instance._parser
    assert parser is not None
    package = host.instance.__class__.__module__.rsplit(".", 1)[0]
    models = importlib.import_module(f"{package}.core.parser_engine.models")
    config = host.instance._parser_plugin_config
    assert config is not None

    search_calls = []

    async def unused_thumbnail_loader() -> Path:
        raise AssertionError("测试不应下载远程封面")

    cover_source = models.MediaSource.from_url(
        "https://i0.hdslb.com/test.jpg", unused_thumbnail_loader
    )

    async def fake_search(platform, keyword, *, page=1, count=10):
        search_calls.append((platform, keyword, page, count))
        return [
            models.Post(
                platform=models.Platform("bilibili", "B站"),
                source_id="BV1test",
                url="https://www.bilibili.com/video/BV1test",
                title="测试视频",
                summary="测试简介",
                author=models.Author(name="测试作者"),
                cover=models.ImageContent(source=cover_source),
            )
        ]

    monkeypatch.setattr(parser, "search", fake_search)
    response = client.post(
        _api("search"),
        json={"platform": "bilibili", "keyword": "测试"},
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["next_page"] == 2
    items = body["items"]
    assert search_calls == [("bilibili", "测试", 1, 18)]
    assert items[0]["title"] == "测试视频"
    assert items[0]["summary"] == "测试简介"
    assert items[0]["author"]["name"] == "测试作者"
    assert items[0]["author"]["avatar"] is None
    assert items[0]["cover"] == {
        "url": None,
        "path": None,
        "filename": None,
        "format": None,
        "size_bytes": None,
        "error": None,
    }
    assert items[0]["contents"] == []
    assert items[0]["text"] == ""
    assert "thumbnail" not in items[0]
    candidate_id = items[0]["candidate_id"]
    assert candidate_id

    thumbnail_path = config.temp_dir / "search-host-thumb.png"
    thumbnail_path.write_bytes(PNG_BYTES)
    thumbnail_calls = []

    async def fake_load_media(*, sources, timeout=None):
        selected = list(sources)
        thumbnail_calls.append((selected[0].url, timeout))
        yield models.MediaUpdate(
            source=selected[0],
            path=thumbnail_path,
            size_bytes=len(PNG_BYTES),
        )

    monkeypatch.setattr(parser, "load_media", fake_load_media)
    thumbnail = client.get(
        _api("search/thumbnail"),
        params={"id": candidate_id},
        headers=AUTH,
    )
    assert thumbnail.status_code == 200, thumbnail.text
    payload = thumbnail.json()
    assert thumbnail_calls == [("https://i0.hdslb.com/test.jpg", 5)]
    assert payload["status"] == "ready"
    assert payload["preview_status"] == "ready"
    assert payload["url"].startswith(f"/api/plugin/{PLUGIN_ID}/files/")

    image = client.get(payload["url"], headers=AUTH)
    assert image.status_code == 200
    assert image.headers["content-type"].startswith("image/png")
    assert image.content == PNG_BYTES

    assert client.get(payload["url"]).status_code == 401

    missing = client.get(
        _api("search/thumbnail"),
        params={"id": "missing"},
        headers=AUTH,
    )
    assert missing.status_code == 404
    assert missing.json() == {"detail": "expiredResult"}

    unsupported = client.post(
        _api("search"),
        json={"platform": "not-a-platform", "keyword": "x"},
        headers=AUTH,
    )
    assert unsupported.status_code == 400
    assert unsupported.json() == {"detail": "unsupported"}

    invalid = client.post(
        _api("search"),
        json={"platform": "bilibili", "keyword": " ", "page": 0},
        headers=AUTH,
    )
    assert invalid.status_code == 400
    assert invalid.json() == {"detail": "invalidInput"}


def test_host_parse_job_result_preview_and_download(host, monkeypatch):
    client = host.client
    parser = host.instance._parser
    config = host.instance._parser_plugin_config
    assert parser is not None and config is not None
    package = host.instance.__class__.__module__.rsplit(".", 1)[0]
    models = importlib.import_module(f"{package}.core.parser_engine.models")

    image_path = config.temp_dir / "parser-host-image.png"
    image_path.write_bytes(PNG_BYTES)
    result = models.Post(
        platform=models.Platform("bilibili", "B站"),
        source_id="BV1test",
        author=models.Author(name="测试作者"),
        title="离线解析结果",
        url="https://www.bilibili.com/video/BV1test",
        contents=[
            models.TextContent("页面里的正文"),
            models.ImageContent(
                source=models.MediaSource.from_path(image_path),
                alt="测试图片",
            ),
        ],
    )
    parse_calls = []

    async def fake_parse_url(text, *, platform_name=None):
        parse_calls.append((text, platform_name))
        return result

    monkeypatch.setattr(parser, "parse_url", fake_parse_url)
    created = client.post(
        _api("parse"),
        json={"text": " https://www.bilibili.com/video/BV1test "},
        headers=AUTH,
    )
    assert created.status_code == 200, created.text
    job_id = created.json()["id"]
    payload = _wait_for_result(client, job_id)
    assert parse_calls == [("https://www.bilibili.com/video/BV1test", None)]
    assert payload["status"] == "done"
    assert payload["error"] is None
    assert payload["result"]["title"] == "离线解析结果"
    assert payload["result"]["platform"]["name"] == "bilibili"
    assert payload["result"]["author"]["name"] == "测试作者"
    items = payload["result"]["items"]
    assert len(items) == 2
    media = payload["media"]
    assert len(media) == 2
    text_item = media[items[0]]
    assert text_item["kind"] == "text"
    assert text_item["status"] == "ready"
    assert text_item["text"] == "页面里的正文"
    image_item = media[items[1]]
    assert image_item["kind"] == "image"
    assert image_item["status"] == "ready"
    assert image_item["preview_status"] == "ready"
    assert image_item["name"] == "parser-host-image.png"
    assert image_item["size_bytes"] == len(PNG_BYTES)
    assert image_item["url"].startswith(f"/api/plugin/{PLUGIN_ID}/files/")

    preview = client.get(image_item["url"], headers=AUTH)
    assert preview.status_code == 200
    assert preview.headers["content-type"].startswith("image/png")
    assert preview.content == PNG_BYTES

    download = client.get(
        _api("media/download"),
        params={"id": job_id, "item": items[1]},
        headers=AUTH,
    )
    assert download.status_code == 200
    assert download.content == PNG_BYTES
    assert "parser-host-image.png" in download.headers.get("content-disposition", "")

    missing_item = client.get(
        _api("media/download"),
        params={"id": job_id, "item": 9},
        headers=AUTH,
    )
    assert missing_item.status_code == 404
    assert missing_item.json() == {"detail": "expiredResult"}

    missing_job = client.get(_api("result"), params={"id": "missing"}, headers=AUTH)
    assert missing_job.status_code == 404
    assert missing_job.json() == {"detail": "expiredResult"}

    invalid = client.post(_api("parse"), json={"text": "  "}, headers=AUTH)
    assert invalid.status_code == 400
    assert invalid.json() == {"detail": "invalidInput"}

    invalid_platform = client.post(
        _api("parse"),
        json={"text": "https://example.com/a", "platform": "qzone"},
        headers=AUTH,
    )
    assert invalid_platform.status_code == 400
    assert invalid_platform.json() == {"detail": "unsupported"}
