"""音乐控制台的私有接口、凭证保存、歌单管理与试听。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import AsyncMock, Mock, call

import asyncio
import json
import re
import tomllib

import pytest

from maibot_music_test_target import music_console, plugin as plugin_module
from maibot_music_test_target.console_audio import ConsoleAudio
from maibot_music_test_target.music_models import MusicAPIResponseError, SongInfo
from maibot_music_test_target.playlist_store import PlaylistError, PlaylistStore
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig


@pytest.fixture
def plugin() -> MusicPlugin:
    music = MusicPlugin()
    music._plugin_config_instance = MusicPluginConfig.model_validate({
        "music": {"platform_priority": ["qq", "163"]},
        "netease": {"MUSIC_U": "private-netease"},
        "qq": {"uin": "92345678", "qqmusic_key": "private-qq"},
        "bilibili": {"sessdata": "private-bili", "bili_jct": "private-csrf"},
        "napcat": {"http_token": "private-napcat"},
    })
    music._ctx = SimpleNamespace(
        send=SimpleNamespace(text=AsyncMock(), custom=AsyncMock()),
        llm=SimpleNamespace(generate=AsyncMock()), logger=Mock(),
    )
    music._api = SimpleNamespace(
        search=AsyncMock(), get_bilibili_denied_ids=AsyncMock(return_value=set()),
        refresh_status=Mock(return_value=None),
    )
    music._send_song = AsyncMock()
    return music


def test_console_exposes_private_bindings_and_confirms_destructive_actions(plugin: MusicPlugin) -> None:
    declaration = Path(__file__).parents[1] / "webui.json"
    page, = json.loads(declaration.read_text(encoding="utf-8"))["pages"]
    assert not page.get("uploads")
    queries = page["queries"]
    assert set(queries) == {"status", "settings", "playlists", "tracks", "audio"}
    assert set(page["actions"]) == {
        "save_credentials", "save_settings", "create_playlist", "add_track", "remove_track",
        "delete_collection", "clear_session", "preview", "listen", "stop",
    }
    for name in ("save_credentials", "save_settings", "remove_track", "delete_collection", "clear_session"):
        assert page["actions"][name]["confirmation"].strip()
    for name in ("add_track", "listen"):
        assert not {"url", "path", "song", "session_id", "song_id", "media_id"} & page["actions"][name]["parameters"].keys()
    action = page["actions"]["save_credentials"]
    params = action["parameters"]
    assert {name: arg["type"] for name, arg in params.items()} == {
        "platform": "string", "mode": "string", "revision": "string", "fields": "object",
    }
    assert all(arg["required"] for arg in params.values())
    assert set(params["platform"]["choices"]) == {"163", "qq", "kugou", "bilibili"}
    assert set(params["mode"]["choices"]) == {"replace", "supplement"}
    settings = page["actions"]["save_settings"]["parameters"]
    assert {name: arg["type"] for name, arg in settings.items()} == {"revision": "string", "fields": "object"}
    assert all(arg["required"] for arg in settings.values())
    properties = settings["fields"]["properties"]
    assert set(properties) == set(plugin.config.music.model_dump()) | {
        "netease_auto_refresh", "qq_auto_refresh", "kugou_auto_refresh", "bilibili_auto_refresh", "bilibili_output_mode",
    }
    assert not any(field.get("required") for field in properties.values())
    assert set(properties["platform_priority"]["items"]["choices"]) == {"163", "qq", "kugou", "bilibili"}
    assert set(properties["play_mode"]["choices"]) == {"card", "voice", "file"}
    assert set(properties["bilibili_output_mode"]["choices"]) == {"inherit", "voice", "video", "file"}
    assert set(properties["artist_aliases"]["items"]["properties"]) == {"name", "aliases"}
    components = {entry["name"]: entry["metadata"] for entry in plugin.get_components() if entry["type"] == "API"}
    for name, binding in {**queries, **page["actions"]}.items():
        assert binding["api"] == f"music_console_{name}"
        metadata = components[binding["api"]]
        assert metadata["public"] is False
        assert metadata["version"] == binding.get("version", "1")
        assert metadata["handler_name"] == binding["api"]


@pytest.fixture
def login_config(plugin: MusicPlugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config.toml"
    monkeypatch.setattr(plugin_module, "_CONFIG_PATH", path)
    path.write_text(
        f'[plugin]\nconfig_version = "{plugin.config.plugin.config_version}"\n'
        '[qq]\nuin = "92345678"\nqqmusic_key = "private-login"\nauto_refresh = false\n',
        encoding="utf-8",
    )
    plugin.set_plugin_config(tomllib.loads(path.read_text(encoding="utf-8")))
    monkeypatch.setattr(plugin, "_start_media_services", AsyncMock())
    return path


@pytest.mark.asyncio
async def test_supplement_waits_for_reload_and_rejects_stale_revision(
    plugin: MusicPlugin, login_config: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    revision = (await plugin.music_console_status())["revision"]
    assert len(revision) == 32
    fields = {"refresh_key": "private-key", "refresh_token": "private-token"}
    written = asyncio.Event()
    loop = asyncio.get_running_loop()
    save = plugin_module.save_credentials

    def notify_after_write(*args: Any) -> Dict[str, Any]:
        result = save(*args)
        loop.call_soon_threadsafe(written.set)
        return result

    monkeypatch.setattr(plugin_module, "save_credentials", notify_after_write)
    task = asyncio.create_task(plugin.music_console_save_credentials("qq", "supplement", fields, revision))
    try:
        await asyncio.wait_for(written.wait(), timeout=2)
        assert not task.done() and not plugin.config.qq.refresh_key
        source = await asyncio.to_thread(login_config.read_text, encoding="utf-8")
        data = tomllib.loads(source)
        plugin.set_plugin_config(data)
        await plugin.on_config_update("self", data, plugin.config.plugin.config_version)
        result = await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert result["saved"] and "已保存并加载" in result["message"]
    assert plugin.config.qq.qqmusic_key == "private-login"
    assert plugin.config.qq.refresh_key == fields["refresh_key"]
    assert plugin.config.qq.refresh_token == fields["refresh_token"]
    plugin._start_media_services.assert_awaited_once_with(reload=True)
    status = await plugin.music_console_status()
    assert status["revision"] != revision
    stale = await plugin.music_console_save_credentials("qq", "supplement", {"openid": "private-id"}, revision)
    assert not stale["saved"] and "刷新" in stale["message"]
    assert await asyncio.to_thread(login_config.read_text, encoding="utf-8") == source
    assert "private-" not in str((result, status, stale)) and "92345678" not in str((result, status, stale))


@pytest.mark.asyncio
async def test_saved_credentials_are_not_reported_as_applied_without_reload(
    plugin: MusicPlugin, login_config: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plugin_module, "_CONFIG_APPLY_WAIT_SECONDS", 0.01)
    revision = (await plugin.music_console_status())["revision"]
    result = await plugin.music_console_save_credentials("qq", "supplement", {"openid": "private-id"}, revision)
    assert result["saved"] and "尚未确认热更新" in result["message"] and "private-" not in str(result)
    assert not plugin.config.qq.openid
    source = await asyncio.to_thread(login_config.read_text, encoding="utf-8")
    assert tomllib.loads(source)["qq"]["openid"] == "private-id"
    conflict = await plugin.music_console_save_credentials("qq", "supplement", {"openid": "private-new"}, revision)
    assert not conflict["saved"] and "刷新" in conflict["message"] and "private-" not in str(conflict)
    assert await asyncio.to_thread(login_config.read_text, encoding="utf-8") == source


@pytest.mark.asyncio
async def test_invalid_and_unchanged_credentials_do_not_trigger_reload(plugin: MusicPlugin, login_config: Path) -> None:
    revision = (await plugin.music_console_status())["revision"]
    source = await asyncio.to_thread(login_config.read_bytes)
    invalid = await plugin.music_console_save_credentials("qq", "supplement", {"refresh_key": "private-key"}, revision)
    assert not invalid["saved"] and "refresh_token" in invalid["message"]
    assert await asyncio.to_thread(login_config.read_bytes) == source
    same = await plugin.music_console_save_credentials(
        "qq", "replace", {"uin": "92345678", "qqmusic_key": "private-login"}, revision,
    )
    assert same["saved"] and "无需更新" in same["message"]
    assert await asyncio.to_thread(login_config.read_bytes) == source
    assert "private-" not in str((invalid, same)) and "92345678" not in str((invalid, same))
    plugin._start_media_services.assert_not_awaited()


@pytest.mark.asyncio
async def test_status_distinguishes_missing_fields_without_starting_clients(plugin: MusicPlugin) -> None:
    plugin._api = None
    plugin.config.netease.auto_refresh = False
    response = await plugin.music_console_status()
    assert plugin._api is None
    assert response["priority"] == ["qq", "163"]
    rows = {item["id"]: item for item in response["platforms"]}
    assert {key: (item["state"], item["configured"]) for key, item in rows.items()} == {
        "163": ("disabled", True), "qq": ("incomplete", True),
        "kugou": ("unconfigured", False), "bilibili": ("incomplete", True),
    }
    assert {key: item["auto_refresh"] for key, item in rows.items()} == {
        "163": False, "qq": True, "kugou": True, "bilibili": True,
    }
    assert "refresh_key" in rows["qq"]["message"] and "refresh_token" in rows["qq"]["message"]
    assert {key: row["renewal_fields"] for key, row in rows.items()} == {
        "163": [], "qq": ["refresh_key", "refresh_token"], "kugou": [], "bilibili": ["bili_jct", "ac_time_value"],
    }
    assert "ac_time_value" in rows["bilibili"]["message"] and "bili_jct" not in rows["bilibili"]["message"]
    assert all(item["last_checked_at"] is None and item["next_check_at"] is None for item in rows.values())
    assert "private-" not in str(response) and "92345678" not in str(response)


@pytest.mark.asyncio
async def test_status_only_exposes_public_summary_of_active_workers(plugin: MusicPlugin) -> None:
    plugin.config.qq.refresh_key = "private-key"
    plugin.config.qq.refresh_token = "private-token"
    plugin._api.refresh_status.side_effect = [
        None, {
            "state": "retry", "message": "稍后重试", "last_checked_at": 200.0, "last_refreshed_at": 100.0,
            "next_check_at": 3800.0, "raw": "private-response",
        },
    ]
    response = await plugin.music_console_status()
    rows = {item["id"]: item for item in response["platforms"]}
    assert rows["163"]["state"] == "stopped" and rows["163"]["configured"]
    assert rows["qq"] == {
        "id": "qq", "name": "QQ音乐", "configured": True, "state": "retry", "message": "稍后重试",
        "auto_refresh": True, "renewal_fields": ["refresh_key", "refresh_token"],
        "last_checked_at": 200.0, "last_refreshed_at": 100.0, "next_check_at": 3800.0,
    }
    assert "private-" not in str(response) and "92345678" not in str(response)
    assert plugin._api.refresh_status.call_args_list == [call("163"), call("qq")]


@pytest.mark.asyncio
async def test_preview_preserves_priority_ranking_and_chat_choices(plugin: MusicPlugin) -> None:
    plugin.config.music.preferred_artists = ["乙"]
    plugin.config.music.llm_select_song = True
    plugin._pending_choices["群聊"] = (Mock(), 1.0)
    pending = plugin._pending_choices.copy()
    plugin._api.search.side_effect = [[], [
        SongInfo("001", "春风", "甲", "专辑", "163", media_id="private-media", album_id="private-album"),
        SongInfo("002", "春风", "乙", "现场", "163"),
    ]]
    result = await plugin.music_console_preview("  春风  ")
    assert plugin._api.search.await_args_list == [call("春风", "qq", limit=5), call("春风", "163", limit=5)]
    references = [item.pop("ref") for item in result["items"]]
    assert len(set(references)) == 2 and all(re.fullmatch(r"[0-9a-f]{32}", ref) for ref in references)
    assert result == {"items": [
        {"title": "春风", "artists": "乙", "album": "现场", "platform": "163", "mode": "card"},
        {"title": "春风", "artists": "甲", "album": "专辑", "platform": "163", "mode": "card"},
    ], "error": ""}
    assert plugin._pending_choices == pending
    plugin.ctx.llm.generate.assert_not_awaited()
    plugin.ctx.send.text.assert_not_awaited()
    plugin.ctx.send.custom.assert_not_awaited()
    plugin._send_song.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [False, True])
async def test_auto_preview_uses_guest_bilibili_or_continues_past_blocked_sources(
    plugin: MusicPlugin, denied: bool,
) -> None:
    plugin._plugin_config_instance = MusicPluginConfig.model_validate({
        "music": {"platform_priority": ["kugou", "bilibili", "163"]},
    })
    video = SongInfo("av1", "春风", "", "", "bilibili")
    song = SongInfo("001", "春风", "甲", "", "163")
    plugin._api.search.side_effect = [[video], [song]]
    plugin._api.get_bilibili_denied_ids.return_value = {"av1"} if denied else set()

    result = await plugin.music_console_preview("春风")
    assert [item["platform"] for item in result["items"]] == ["163" if denied else "bilibili"]
    expected = [call("春风", "bilibili", limit=5)]
    if denied:
        expected.append(call("春风", "163", limit=5))
    assert plugin._api.search.await_args_list == expected
    plugin._api.get_bilibili_denied_ids.assert_awaited_once_with([video])
    plugin._send_song.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "play_mode", "override", "expected"), [
    ("qq", "voice", "inherit", "voice"),
    ("qq", "file", "inherit", "file"),
    ("bilibili", "file", "inherit", "file"),
    ("bilibili", "card", "file", "file"),
    ("bilibili", "file", "video", "video"),
    ("kugou", "voice", "inherit", "original_page"),
    ("bilibili", "card", "inherit", "original_page"),
    ("bilibili", "card", "video", "video"),
    ("bilibili", "card", "voice", "voice"),
])
async def test_preview_explicit_platform_predicts_delivery_without_sending(
    plugin: MusicPlugin, platform: str, play_mode: str, override: str, expected: str,
) -> None:
    plugin.config.music.play_mode = play_mode
    plugin.config.bilibili.output_mode = override
    plugin._api.search.return_value = [SongInfo("123", "音乐", "作者", "", platform)]
    result = await plugin.music_console_preview("音乐", platform)
    plugin._api.search.assert_awaited_once_with("音乐", platform, limit=5)
    assert result["items"][0]["mode"] == expected
    plugin._send_song.assert_not_awaited()
    plugin.ctx.send.custom.assert_not_awaited()
    plugin.ctx.send.text.assert_not_awaited()
    assert not plugin._pending_choices


@pytest.mark.asyncio
async def test_preview_search_limits_and_empty_priority(plugin: MusicPlugin) -> None:
    plugin.config.music.platform_priority = []
    assert "优先级" in (await plugin.music_console_preview("歌曲"))["error"]
    plugin.config.music.search_limit = 0
    assert "正数" in (await plugin.music_console_preview("歌曲", "163"))["error"]
    plugin._api.search.assert_not_awaited()
    plugin.config.music.search_limit = 100
    plugin._api.search.return_value = [SongInfo(str(i), "歌曲", "歌手", "", "163") for i in range(22)]
    assert len((await plugin.music_console_preview("歌曲", "163"))["items"]) == 20
    plugin._api.search.assert_awaited_once_with("歌曲", "163", limit=20)


@pytest.mark.asyncio
async def test_preview_timeout_cancels_search_and_hides_platform_details(
    plugin: MusicPlugin, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert 0 < plugin_module._CONSOLE_PREVIEW_SECONDS < 10
    monkeypatch.setattr(plugin_module, "_CONSOLE_PREVIEW_SECONDS", 0.01)
    cancelled = asyncio.Event()

    async def slow_search(*args: object, **kwargs: object) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    plugin._api.search.side_effect = slow_search
    result = await asyncio.wait_for(plugin.music_console_preview("歌曲"), 1)
    assert not result["items"] and "超时" in result["error"] and cancelled.is_set()
    plugin._api.search.side_effect = MusicAPIResponseError("private-error", response_detail="private-ticket")
    result = await plugin.music_console_preview("歌曲", "qq")
    assert not result["items"] and result["error"] and "private-" not in str(result)
    plugin.ctx.send.text.assert_not_awaited()
    assert not plugin._pending_choices


@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "platform"), [
    ("  ", "auto"), ("歌" * 101, "qq"), (None, "auto"), ("https://music.163.com/song?id=123", "auto"),
    ("歌曲", "unsupported"), ("歌曲", []),
])
async def test_preview_rejects_invalid_inputs_before_search(plugin: MusicPlugin, query: Any, platform: Any) -> None:
    response = await plugin.music_console_preview(query, platform)
    assert response["items"] == [] and response["error"]
    plugin._api.search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "page"), [("歌" * 101, 1), (None, 1), ("", 0), ("", True), ("", 1_000_001)])
async def test_playlist_queries_reject_invalid_pagination(plugin: MusicPlugin, query: Any, page: int) -> None:
    with pytest.raises(ValueError, match="搜索词或页码"):
        await plugin.music_console_playlists(query, page)
    with pytest.raises(ValueError, match="搜索词或页码"):
        await plugin.music_console_tracks(1, query, page)


@pytest.mark.asyncio
async def test_playlist_queries_validate_identifiers_and_use_current_store(
    plugin: MusicPlugin, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for invalid in (0, True, "1", 2**53):
        with pytest.raises(ValueError, match="歌单编号"):
            await plugin.music_console_tracks(invalid)
    with pytest.raises(PlaylistError, match="尚未初始化"):
        await plugin.music_console_playlists()
    with pytest.raises(PlaylistError, match="尚未初始化"):
        await plugin.music_console_tracks(1)

    store = Mock()
    plugin._playlist = SimpleNamespace(store=store)
    playlists, tracks = AsyncMock(return_value={"items": []}), AsyncMock(return_value={"items": []})
    monkeypatch.setattr(plugin_module, "list_playlists", playlists)
    monkeypatch.setattr(plugin_module, "list_tracks", tracks)
    assert await plugin.music_console_playlists("  音乐社 ", 2) == playlists.return_value
    assert await plugin.music_console_tracks(12, "  甲 ", 3) == tracks.return_value
    playlists.assert_awaited_once_with(plugin.ctx, store, "音乐社", 2)
    tracks.assert_awaited_once_with(plugin.ctx, store, 12, "甲", 3)


@pytest.fixture
def library(plugin: MusicPlugin, tmp_path: Path) -> PlaylistStore:
    store = PlaylistStore(tmp_path / "playlists.sqlite3")
    store.initialize()
    plugin._playlist = SimpleNamespace(store=store)
    plugin._ctx.paths = SimpleNamespace(data_dir=tmp_path, runtime_dir=tmp_path / "runtime")
    plugin._ctx.chat = SimpleNamespace(get_all_streams=AsyncMock(return_value=[
        {"session_id": "private-session", "chat_type": "group", "group_name": "音乐社"},
    ]))
    plugin._api.search.return_value = [
        SongInfo("song123", "春风", "甲", "现场", "qq", media_id="private-media"),
    ]
    plugin._api.close = AsyncMock()
    return store


@pytest.mark.asyncio
async def test_console_rejects_ambiguous_destinations_and_expired_searches(
    plugin: MusicPlugin, library: PlaylistStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Mock(return_value=1.0)
    monkeypatch.setattr(music_console, "time", SimpleNamespace(monotonic=clock))
    identifier = (await plugin.music_console_create_playlist("通勤"))["id"]
    ref = (await plugin.music_console_preview("春风", "qq"))["items"][0]["ref"]
    assert (await plugin.music_console_add_track(ref, collection_id=identifier, playlist_id=1))["error"]
    clock.return_value += 901
    assert "过期" in (await plugin.music_console_add_track(ref, collection_id=identifier))["error"]
    assert "过期" in (await plugin.music_console_listen(ref=ref))["error"]
    assert not (await plugin.music_console_tracks(identifier, kind="collection"))["items"]
    assert not await asyncio.to_thread(library.nonempty_playlists)


@pytest.mark.asyncio
async def test_console_manages_collections_independently_of_chat(plugin: MusicPlugin, library: PlaylistStore) -> None:
    created = await plugin.music_console_create_playlist("通勤")
    identifier = created["id"]
    assert created["name"] == "通勤" and created["kind"] == "collection"
    playlists = await plugin.music_console_playlists(kind="collection")
    assert playlists["items"][0]["id"] == identifier and playlists["items"][0]["count"] == 0
    preview = await plugin.music_console_preview("春风", "qq")
    ref = preview["items"][0]["ref"]
    assert (await plugin.music_console_add_track("0" * 32, collection_id=identifier))["error"]
    added = await plugin.music_console_add_track(ref, collection_id=identifier)
    assert added["number"] == 1 and added["added"]
    assert not (await plugin.music_console_add_track(ref, collection_id=identifier))["added"]
    tracks = await plugin.music_console_tracks(identifier, kind="collection")
    assert tracks["count"] == 1 and tracks["items"][0]["title"] == "春风"
    assert "private-" not in str((created, preview, added, tracks))
    assert (await plugin.music_console_delete_collection(identifier, 0, 0))["error"]
    assert not (await plugin.music_console_remove_track("collection", identifier, added["number"])).get("error")
    empty = await plugin.music_console_tracks(identifier, kind="collection")
    assert empty["count"] == 0 and empty["items"] == []
    assert not (await plugin.music_console_delete_collection(identifier, 0, empty["last_number"])).get("error")
    assert not (await plugin.music_console_playlists(kind="collection"))["items"]
    assert not await asyncio.to_thread(library.nonempty_playlists)
    plugin.ctx.chat.get_all_streams.assert_not_awaited()
    plugin._api.search.assert_awaited_once()
    plugin._send_song.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", ["group", "private"])
async def test_console_manages_live_sessions_as_administrator(
    plugin: MusicPlugin, library: PlaylistStore, chat_type: str,
) -> None:
    stream = plugin.ctx.chat.get_all_streams.return_value[0]
    stream.update(chat_type=chat_type, user_nickname="小麦")
    destination, = (await plugin.music_console_playlists(kind="destinations"))["items"]
    assert destination["kind"] == chat_type and destination["count"] == 0
    ref = (await plugin.music_console_preview("春风", "qq"))["items"][0]["ref"]
    added = await plugin.music_console_add_track(ref, target=destination["target"])
    identifier = added["id"]
    assert added["added"] and added["number"] == 1
    assert "private-" not in str((destination, added))
    assert (await asyncio.to_thread(library.get, "private-session", 1)).song.media_id == "private-media"
    assert not (await plugin.music_console_add_track(ref, playlist_id=identifier))["added"]
    original = await plugin.music_console_tracks(identifier)
    await asyncio.to_thread(library.add, "private-session", "chat-owner", SongInfo("2", "夏天", "乙", "", "163"))
    assert (await plugin.music_console_clear_session(identifier, original["count"], original["last_number"]))["error"]
    assert not (await plugin.music_console_remove_track("session", identifier, 2)).get("error")
    current = await plugin.music_console_tracks(identifier)
    assert [song["number"] for song in current["items"]] == [1]
    assert not (await plugin.music_console_clear_session(identifier, current["count"], current["last_number"])).get("error")
    assert not (await plugin.music_console_playlists())["items"]
    plugin.ctx.send.text.assert_not_awaited()
    plugin.ctx.send.custom.assert_not_awaited()


@pytest.mark.asyncio
async def test_console_listens_only_to_resolved_songs_and_does_not_send(
    plugin: MusicPlugin, library: PlaylistStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket = "a" * 32
    start = AsyncMock(return_value={"ticket": ticket})
    read = AsyncMock(return_value={"pending": True})
    stop = AsyncMock()
    monkeypatch.setattr(ConsoleAudio, "start", start)
    monkeypatch.setattr(ConsoleAudio, "read", read)
    monkeypatch.setattr(ConsoleAudio, "stop", stop)
    ref = (await plugin.music_console_preview("春风", "qq"))["items"][0]["ref"]
    destination, = (await plugin.music_console_playlists(kind="destinations"))["items"]
    added = await plugin.music_console_add_track(ref, target=destination["target"])
    track = {"kind": "session", "playlist_id": added["id"], "number": added["number"]}
    assert (await plugin.music_console_listen(ref="0" * 32))["error"]
    assert (await plugin.music_console_listen(ref=ref, **track))["error"]
    start.assert_not_awaited()
    assert await plugin.music_console_listen(ref=ref) == {"ticket": ticket}
    assert plugin._console_audio._runtime_dir == plugin.ctx.paths.runtime_dir
    assert await plugin.music_console_audio(ticket, 0) == read.return_value
    read.assert_awaited_once_with(ticket, 0)
    await plugin.music_console_stop(ticket)
    stop.assert_awaited_once_with(ticket)
    assert await plugin.music_console_listen(**track) == {"ticket": ticket}
    stored = await asyncio.to_thread(library.get, "private-session", added["number"])
    assert start.await_args_list == [call(plugin._api, stored.song)] * 2
    plugin.ctx.chat.get_all_streams.return_value = []
    assert (await plugin.music_console_listen(**track))["error"]
    assert start.await_count == 2
    await plugin._dispose_media_services()
    assert (await plugin.music_console_audio(ticket, 0))["error"]
    assert (await plugin.music_console_listen(ref=ref))["error"]
    plugin._send_song.assert_not_awaited()
    plugin.ctx.send.text.assert_not_awaited()
    plugin.ctx.send.custom.assert_not_awaited()
