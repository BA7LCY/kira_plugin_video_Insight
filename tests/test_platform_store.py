"""平台覆盖存储测试：持久化、叠加、非法内容和写入失败。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from video_insight_plugin.core.platform_store import (
    PlatformOverrideStore,
    PlatformStoreError,
)


def _logger():
    return SimpleNamespace(warning=Mock(), info=Mock())


def _store(tmp_path, logger=None):
    return PlatformOverrideStore(
        tmp_path / "webui" / "platforms.json",
        logger=logger or _logger(),
    )


def _base_settings():
    return {
        "bilibili": {
            "enable": True,
            "cookies": "old",
            "video_quality": "_720P",
        },
        "qzone": {"enable": False, "cookies": ""},
        "telegram": {"enable": False},
        "douyin": {"enable": True, "video_quality": "auto"},
        "github": {"enable": True},
    }


@pytest.mark.parametrize("platform", ["csdn", "cnblogs", "cnb"])
def test_login_overrides_preserve_platform_options(tmp_path, platform):
    store = _store(tmp_path)
    store.load()
    store.set_enabled(platform, True)
    store.set_cookies(platform, "sample=value")
    reloaded = _store(tmp_path)
    reloaded.load()
    base = {platform: {"enable": False, "use_proxy": False}}
    assert reloaded.apply(base)[platform] == {
        "enable": True, "use_proxy": False, "cookies": "sample=value"
    }
    assert not base[platform]["enable"]


def test_login_choice_survives_restart_and_save_failure(tmp_path, monkeypatch):
    from video_insight_plugin.core.parser_engine.config import PluginConfig, build_parser_config

    store = _store(tmp_path)
    config = PluginConfig(
        data_dir=tmp_path, parser=build_parser_config({}),
        on_login_type_changed=store.set_login_type,
    )
    assert config.parser.csdn.login_type == "wechat"
    config.set_login_type("csdn", "app")
    store.set_enabled("csdn", True)
    store.set_cookies("csdn", "test=mock")
    reloaded = _store(tmp_path)
    reloaded.load()
    base = {"csdn": {"enable": False, "login_type": "wechat"}}
    expected = {"enable": True, "login_type": "app", "cookies": "test=mock"}
    assert reloaded.apply(base)["csdn"] == expected
    with pytest.raises(PlatformStoreError):
        store.set_login_type("csdn", "invalid")
    monkeypatch.setattr(store, "_write", Mock(side_effect=PlatformStoreError("写入失败")))
    with pytest.raises(PlatformStoreError):
        config.set_login_type("csdn", "wechat")
    assert config.parser.csdn.login_type == "app"
    assert store.apply(base)["csdn"] == expected


def test_store_persists_enabled_flags_and_cookies(tmp_path):
    logger = _logger()
    store = _store(tmp_path, logger)
    store.load()
    assert not logger.warning.called

    store.set_enabled("qzone", True)
    store.set_cookies("bilibili", "SESSDATA=abc")
    store.set_enabled("douyin", False)

    assert store.path.is_file()
    data = json.loads(store.path.read_text(encoding="utf-8"))
    assert data == {
        "version": 1,
        "enabled": {"qzone": True, "douyin": False},
        "cookies": {"bilibili": "SESSDATA=abc"},
    }
    assert [item.name for item in store.path.parent.iterdir()] == ["platforms.json"]

    reloaded = _store(tmp_path, logger)
    reloaded.load()
    base = _base_settings()
    merged = reloaded.apply(base)
    assert merged["qzone"]["enable"] is True
    assert merged["douyin"]["enable"] is False
    assert merged["bilibili"]["cookies"] == "SESSDATA=abc"
    assert merged["bilibili"]["video_quality"] == "_720P"
    assert merged["telegram"]["enable"] is False
    assert merged["github"] == {"enable": True}

    assert base["qzone"]["enable"] is False
    assert base["bilibili"]["cookies"] == "old"
    assert merged["bilibili"] is not base["bilibili"]


def test_store_setters_reject_invalid_values_and_leave_no_file(tmp_path):
    store = _store(tmp_path)
    store.load()

    with pytest.raises(PlatformStoreError):
        store.set_enabled("unknown-platform", True)
    with pytest.raises(PlatformStoreError):
        store.set_enabled("qzone", 1)
    with pytest.raises(PlatformStoreError):
        store.set_cookies("github", "token=1")
    with pytest.raises(PlatformStoreError):
        store.set_cookies("bilibili", "   ")
    with pytest.raises(PlatformStoreError):
        store.set_cookies("bilibili", "x" * 65537)
    with pytest.raises(PlatformStoreError):
        store.set_cookies("bilibili", "SESSDATA=abc\x00tail")
    assert not store.path.exists()


def test_store_load_ignores_corrupt_files_and_invalid_entries(tmp_path):
    path = tmp_path / "webui" / "platforms.json"
    path.parent.mkdir(parents=True)
    base = _base_settings()

    for raw in ("{", "[]", '{"enabled": [], "cookies": {}}'):
        logger = _logger()
        path.write_text(raw, encoding="utf-8")
        store = PlatformOverrideStore(path, logger=logger)
        store.load()
        assert logger.warning.called
        assert store.apply(base) == base

    mixed = {
        "version": 1,
        "enabled": {"qzone": True, "telegram": "yes", "unknown": True},
        "cookies": {
            "bilibili": "SESSDATA=ok",
            "douyin": "",
            "github": "token=bad",
        },
    }
    path.write_text(json.dumps(mixed), encoding="utf-8")
    logger = _logger()
    store = PlatformOverrideStore(path, logger=logger)
    store.load()
    assert logger.warning.call_count == 4
    merged = store.apply(base)
    assert merged["qzone"]["enable"] is True
    assert merged["telegram"]["enable"] is False
    assert merged["douyin"]["enable"] is True
    assert merged["bilibili"]["cookies"] == "SESSDATA=ok"
    assert merged["github"] == {"enable": True}


def test_store_cookie_is_only_applied_to_supported_platforms(tmp_path):
    path = tmp_path / "webui" / "platforms.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "enabled": {},
                "cookies": {
                    "bilibili": "SESSDATA=ok",
                    "github": "token=ignored",
                },
            }
        ),
        encoding="utf-8",
    )
    store = PlatformOverrideStore(path, logger=_logger())
    store.load()
    base = {
        "bilibili": {"enable": True, "cookies": "old"},
        "github": {"enable": True, "cookies": "base"},
    }
    merged = store.apply(base)
    assert merged["bilibili"]["cookies"] == "SESSDATA=ok"
    assert merged["github"]["cookies"] == "base"


def test_store_write_failure_keeps_previous_state_and_cleans_temp(tmp_path):
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    store = PlatformOverrideStore(
        blocked / "platforms.json",
        logger=_logger(),
    )
    with pytest.raises(PlatformStoreError) as captured:
        store.set_enabled("qzone", True)
    assert "无法保存平台设置" in str(captured.value)
    base = _base_settings()
    assert store.apply(base) == base

    working = _store(tmp_path)
    working.set_enabled("qzone", True)
    original = working.path.read_bytes()
    working.path.write_text("changed", encoding="utf-8")
    with pytest.raises(PlatformStoreError):
        working.set_cookies("github", "token=1")
    assert working.path.read_text(encoding="utf-8") == "changed"
    assert not list(working.path.parent.glob("*.tmp"))
    assert original != working.path.read_bytes()
