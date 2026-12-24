"""用临时插件配置验证基础设置与原配置页的双向同步。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import AsyncMock, Mock

import asyncio
import tomllib

import pytest

from maibot_music_test_target import plugin as plugin_module
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "config.toml"
    monkeypatch.setattr(plugin_module, "_CONFIG_PATH", config)
    config.write_text(
        f"""[plugin]
config_version = "{MusicPluginConfig().plugin.config_version}"
[music]
platform_priority = ["qq"]
search_limit = 6
future_option = "private-unknown"
[[music.artist_aliases]]
name = "乙"
aliases = ["Bee"]
[netease]
MUSIC_U = "private-music"
[qq]
uin = "92345678"
qqmusic_key = "private-qq"  # 保留凭证注释
auto_refresh = false
[napcat]
http_token = "private-napcat"
[future]
field = "private-future"
""", encoding="utf-8",
    )
    return config


@pytest.fixture
def plugin(path: Path, monkeypatch: pytest.MonkeyPatch) -> MusicPlugin:
    music = MusicPlugin()
    music._ctx = SimpleNamespace(logger=Mock())
    music.set_plugin_config(tomllib.loads(path.read_text(encoding="utf-8")))
    monkeypatch.setattr(music, "_start_media_services", AsyncMock())
    return music


async def _reload(plugin: MusicPlugin, path: Path) -> Dict[str, Any]:
    data = tomllib.loads(await asyncio.to_thread(path.read_text, encoding="utf-8"))
    plugin.set_plugin_config(data)
    await plugin.on_config_update("self", data, plugin.config.plugin.config_version)
    return data


@pytest.mark.asyncio
@pytest.mark.parametrize(("version", "limit"), [("1.4.5", 11), ("v1.4.6", 23), ("1.5.0-snapshot.42", 23)])
async def test_console_reports_host_file_limit_separately_from_editable_settings(
    plugin: MusicPlugin, monkeypatch: pytest.MonkeyPatch, version: str, limit: int,
) -> None:
    monkeypatch.setenv("MAIBOT_HOST_VERSION", version)
    snapshot = await plugin.music_console_settings()
    assert snapshot["host_attachment_limit_mib"] == limit
    assert "host_attachment_limit_mib" not in snapshot["fields"]


@pytest.mark.asyncio
async def test_settings_only_expose_editable_values_and_follow_external_updates(plugin: MusicPlugin, path: Path) -> None:
    snapshot = await plugin.music_console_settings()
    assert set(snapshot) == {"revision", "fields", "available_platforms", "host_attachment_limit_mib"}
    assert snapshot["revision"] == (await plugin.music_console_status())["revision"]
    assert snapshot["available_platforms"] == ["163", "qq", "kugou", "bilibili"]
    assert snapshot["fields"] == {
        **plugin.config.music.model_dump(), "bilibili_output_mode": "inherit", "netease_auto_refresh": True,
        "qq_auto_refresh": False, "kugou_auto_refresh": True, "bilibili_auto_refresh": True,
    }
    assert "private-" not in str(snapshot) and "92345678" not in str(snapshot)
    edited = (await asyncio.to_thread(path.read_text, encoding="utf-8")).replace("search_limit = 6", "search_limit = 8")
    await asyncio.to_thread(path.write_text, edited + '[bilibili]\nsessdata = "private-bili"\n', encoding="utf-8")
    await _reload(plugin, path)
    latest = await plugin.music_console_settings()
    assert latest["fields"]["search_limit"] == 8 and latest["revision"] != snapshot["revision"]
    assert latest["available_platforms"] == snapshot["available_platforms"]
    before = await asyncio.to_thread(path.read_bytes)
    stale = await plugin.music_console_save_settings(fields={"search_limit": 9}, revision=snapshot["revision"])
    assert not stale["saved"] and not stale["applied"] and stale["message"]
    assert "private-" not in str((latest, stale)) and await asyncio.to_thread(path.read_bytes) == before


@pytest.mark.asyncio
async def test_settings_save_round_trip_through_host_reload(
    plugin: MusicPlugin, path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = await plugin.music_console_settings()
    fields = {
        "platform_priority": ["bilibili", "163", "kugou", "qq"], "command_prefix": "#", "auto_parse_url": False,
        "auto_parse_bilibili_url": True, "auto_parse_card": False, "search_sort_strategy": "original_album",
        "preferred_artists": ["甲", "乙, 丙"], "fuzzy_artist_matching": False,
        "artist_aliases": [{"name": "甲", "aliases": ["A", "A, B"]}, {"name": "乙", "aliases": ["Bee"]}],
        "auto_select_first": True, "llm_select_song": True, "play_mode": "voice", "voice_source": "remote",
        "cache_storage_dir": r"D:\共享 缓存", "cache_napcat_dir": "/app/music", "cache_max_size_mb": 128,
        "cache_expire_hours": 6, "cache_cleanup_interval_hours": 2, "cache_max_file_size_mb": 32,
        "cache_download_timeout_seconds": 17, "bilibili_output_mode": "video", "netease_auto_refresh": False,
        "qq_auto_refresh": True, "kugou_auto_refresh": False, "bilibili_auto_refresh": False,
    }
    written = asyncio.Event()
    loop = asyncio.get_running_loop()
    replace = Path.replace

    def notify_after_replace(source: Path, target: Path) -> Path:
        result = replace(source, target)
        if target == path:
            loop.call_soon_threadsafe(written.set)
        return result

    monkeypatch.setattr(Path, "replace", notify_after_replace)
    save = asyncio.create_task(plugin.music_console_save_settings(fields=fields, revision=snapshot["revision"]))
    try:
        await asyncio.wait_for(written.wait(), timeout=2)
        assert not save.done() and plugin.config.music.command_prefix == "/"
        data = await _reload(plugin, path)
        result = await save
    finally:
        if not save.done():
            save.cancel()
            await asyncio.gather(save, return_exceptions=True)
    assert result["saved"] and result["applied"] and result["message"]
    current = await plugin.music_console_settings()
    assert current["fields"] == {**snapshot["fields"], **fields}
    assert result["revision"] == current["revision"] != snapshot["revision"]
    assert (await plugin.music_console_status())["priority"] == fields["platform_priority"]
    assert "private-" not in str((result, current)) and "92345678" not in str((result, current))
    assert data["music"]["search_limit"] == 6 and data["music"]["future_option"] == "private-unknown"
    assert data["future"]["field"] == "private-future" and data["napcat"]["http_token"] == "private-napcat"
    assert data["netease"]["MUSIC_U"] == "private-music"
    assert 'qqmusic_key = "private-qq"  # 保留凭证注释' in await asyncio.to_thread(path.read_text, encoding="utf-8")
    plugin._start_media_services.assert_awaited_once_with(reload=True)


@pytest.mark.asyncio
async def test_clearing_lists_requires_reload_before_another_write(
    plugin: MusicPlugin, path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plugin_module, "_CONFIG_APPLY_WAIT_SECONDS", 0.01)
    snapshot = await plugin.music_console_settings()
    fields = {"artist_aliases": [], "platform_priority": []}
    result = await plugin.music_console_save_settings(fields=fields, revision=snapshot["revision"])
    assert result["saved"] and not result["applied"] and result["message"]
    assert await plugin.music_console_settings() == snapshot
    before = await asyncio.to_thread(path.read_bytes)
    conflict = await plugin.music_console_save_settings(fields={"search_limit": 7}, revision=snapshot["revision"])
    assert not conflict["saved"] and not conflict["applied"] and conflict["message"]
    assert await asyncio.to_thread(path.read_bytes) == before and "private-" not in str((result, conflict))
    await _reload(plugin, path)
    assert (await plugin.music_console_settings())["fields"] == {**snapshot["fields"], **fields}


@pytest.mark.asyncio
async def test_template_alias_comment_and_new_settings_survive_credential_save(
    plugin: MusicPlugin, path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plugin_module, "_CONFIG_APPLY_WAIT_SECONDS", 0.01)
    template = Path(__file__).parents[1] / "config.example.toml"
    await asyncio.to_thread(path.write_bytes, await asyncio.to_thread(template.read_bytes))
    await _reload(plugin, path)
    revision = (await plugin.music_console_status())["revision"]
    aliases = [{"name": "甲", "aliases": ["A, B", "甲歌手"]}]
    result = await plugin.music_console_save_settings({"artist_aliases": aliases, "qq_auto_refresh": False}, revision)
    assert result["saved"]
    data = await _reload(plugin, path)
    assert data["music"]["artist_aliases"] == aliases and not data["qq"]["auto_refresh"]
    login = {"uin": "12345", "qqmusic_key": "private-login"}
    stale = await plugin.music_console_save_credentials("qq", "replace", login, revision)
    assert not stale["saved"]
    updated = await plugin.music_console_settings()
    saved = await plugin.music_console_save_credentials("qq", "replace", login, updated["revision"])
    assert saved["saved"]
    data = await _reload(plugin, path)
    assert data["qq"]["qqmusic_key"] == login["qqmusic_key"]
    assert data["music"]["artist_aliases"] == aliases and not data["qq"]["auto_refresh"]
    source = await asyncio.to_thread(path.read_text, encoding="utf-8")
    assert "# 示例：" in next(line for line in source.splitlines() if line.startswith("artist_aliases"))
    assert (await plugin.music_console_settings())["available_platforms"] == ["163", "qq", "kugou", "bilibili"]


@pytest.mark.asyncio
async def test_guest_platform_order_survives_credential_changes(
    plugin: MusicPlugin, path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plugin_module, "_CONFIG_APPLY_WAIT_SECONDS", 0.01)
    template = Path(__file__).parents[1] / "config.example.toml"
    await asyncio.to_thread(path.write_bytes, await asyncio.to_thread(template.read_bytes))
    await _reload(plugin, path)
    snapshot = await plugin.music_console_settings()
    assert snapshot["available_platforms"] == ["163", "qq", "kugou", "bilibili"]
    assert snapshot["fields"]["platform_priority"] == []
    order = ["kugou", "bilibili", "qq", "163"]
    saved = await plugin.music_console_save_settings({"platform_priority": order}, snapshot["revision"])
    assert saved["saved"]
    data = await _reload(plugin, path)
    assert data["music"]["platform_priority"] == order
    status = await plugin.music_console_status()
    assert status["priority"] == order and not any(item["configured"] for item in status["platforms"])
    login = await plugin.music_console_save_credentials("163", "replace", {"MUSIC_U": "private-login"}, status["revision"])
    assert login["saved"]
    data = await _reload(plugin, path)
    assert data["netease"]["MUSIC_U"] == "private-login"
    assert (await plugin.music_console_settings())["fields"]["platform_priority"] == order


@pytest.mark.asyncio
async def test_unchanged_settings_do_not_write_or_reload(plugin: MusicPlugin, path: Path) -> None:
    snapshot = await plugin.music_console_settings()
    before = await asyncio.to_thread(path.read_bytes)
    result = await plugin.music_console_save_settings(fields=snapshot["fields"], revision=snapshot["revision"])
    assert result["saved"] and result["applied"] and "private-" not in str(result)
    assert await asyncio.to_thread(path.read_bytes) == before
    plugin._start_media_services.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {"http_token": "private-input"}, {"qq": {"qqmusic_key": "private-input"}},
    {"qqmusic_key": "private-input", "search_limit": 9}, {"enabled": False}, {"config_version": "1"},
    {"search_limit": True}, {"search_limit": "6"}, {"search_limit": 0}, {"cache_max_size_mb": -1},
    {"cache_storage_dir": "  "}, {"cache_napcat_dir": ""}, {"command_prefix": "  "}, {"command_prefix": "//"},
    {"play_mode": "private-input"}, {"bilibili_output_mode": "card"}, {"auto_select_first": 1},
    {"qq_auto_refresh": "true"}, {"preferred_artists": "甲"}, {"preferred_artists": ["甲", 123]},
    {"platform_priority": ["qq", "qq"]}, {"platform_priority": ["unknown"]},
    {"artist_aliases": [{"name": "甲", "aliases": []}]},
    {"artist_aliases": [{"name": "甲", "aliases": ["A"], "extra": "private-input"}]},
    {"artist_aliases": [{"name": "甲", "aliases": ["A"]}, {"name": "乙", "aliases": ["a"]}]},
])
async def test_invalid_settings_do_not_modify_config_or_leak_values(
    plugin: MusicPlugin, path: Path, fields: Dict[str, Any],
) -> None:
    snapshot = await plugin.music_console_settings()
    before = await asyncio.to_thread(path.read_bytes)
    result = await plugin.music_console_save_settings(fields=fields, revision=snapshot["revision"])
    assert not result["saved"] and not result["applied"] and result["message"]
    assert "private-" not in str(result) and str(path) not in str(result)
    assert await asyncio.to_thread(path.read_bytes) == before
    assert await plugin.music_console_settings() == snapshot
    plugin._start_media_services.assert_not_awaited()
