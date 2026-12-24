"""控制台歌单读写、会话隔离和删除确认。"""

from maibot_sdk.context import PluginContext
from pathlib import Path
from typing import Any, Dict
from unittest.mock import AsyncMock, Mock

import asyncio
import sqlite3

import pytest

from maibot_music_test_target.console_playlists import (
    add_to_playlist,
    clear_session_playlist,
    create_collection,
    delete_collection,
    get_console_song,
    list_collection_tracks,
    list_collections,
    list_destinations,
    list_playlists,
    list_tracks,
    remove_collection_track,
    remove_session_track,
)
from maibot_music_test_target.music_models import SongInfo
from maibot_music_test_target.playlist_store import PLAYLIST_PAGE_SIZE, PlaylistError, PlaylistPermissionError, PlaylistStore


@pytest.fixture
def store(tmp_path: Path) -> PlaylistStore:
    result = PlaylistStore(tmp_path / "playlists.sqlite3")
    result.initialize()
    return result


def context(*streams: Dict[str, Any]) -> PluginContext:
    ctx = PluginContext("github.pan-ice.music")
    ctx.call_host_method = AsyncMock(return_value={"success": True, "streams": list(streams)})
    return ctx


def song(number: int) -> SongInfo:
    return SongInfo(str(number), f"作品 {number}", "歌手 Alice", "专辑", "163", media_id="private-media-id")


@pytest.mark.asyncio
async def test_only_nonempty_playlists_in_live_sessions_are_visible(store: PlaylistStore) -> None:
    ctx = context(
        {"session_id": "group-a", "chat_type": "group", "group_name": "音乐社", "group_id": "hidden-id"},
        {"session_id": "dm", "chat_type": "private", "user_cardname": " 小麦 ", "user_nickname": "别名"},
        {"session_id": "empty", "chat_type": "group", "group_name": "已清空"},
        {"session_id": "unused", "chat_type": "private", "user_nickname": "未收藏"},
    )
    for session in ("group-a", "dm", "missing", "empty"):
        store.add(session, "hidden-owner", song(1))
    store.add("group-a", "hidden-owner", song(2))
    store.clear("empty", store.snapshot("empty"))
    result = await list_playlists(ctx, store)
    assert result == {
        "items": [
            {"id": 1, "name": "音乐社", "kind": "group", "count": 2},
            {"id": 2, "name": "小麦的私聊", "kind": "private", "count": 1},
        ],
        "total": 2, "page": 1, "pages": 1, "error": "",
    }
    ctx.call_host_method.assert_awaited_once_with(
        "cap.call", payload={"capability": "chat.get_all_streams", "args": {"platform": "all_platforms"}},
        timeout_ms=None,
    )
    assert (await list_playlists(ctx, store, "小麦"))["items"] == result["items"][1:]
    assert (await list_playlists(ctx, store, "group-a"))["items"] == []
    assert (await list_playlists(ctx, store, "别名"))["items"] == []


@pytest.mark.asyncio
async def test_playlist_names_and_search_pagination(store: PlaylistStore) -> None:
    streams = []
    for number in range(PLAYLIST_PAGE_SIZE + 1):
        session_id = f"private-{number}"
        store.add(session_id, "hidden-owner", song(1))
        streams.append({"session_id": session_id, "chat_type": "private", "user_nickname": f"Alex {number}"})
    store.add("unnamed", "hidden-owner", song(1))
    ctx = context(*streams, {"session_id": "unnamed", "chat_type": "group", "group_name": None})
    result = await list_playlists(ctx, store, "ＡＬＥＸ", page=999)
    assert result["page"] == result["pages"] == 2 and result["total"] == PLAYLIST_PAGE_SIZE + 1
    assert result["items"] == [
        {"id": PLAYLIST_PAGE_SIZE + 1, "name": f"Alex {PLAYLIST_PAGE_SIZE}的私聊", "kind": "private", "count": 1},
    ]
    assert (await list_playlists(ctx, store, "未命名"))["items"][0]["name"] == f"未命名群聊 #{PLAYLIST_PAGE_SIZE + 2}"
    assert await list_playlists(ctx, store, "不存在", page=3) == {
        "items": [], "page": 1, "pages": 1, "total": 0, "error": "",
    }


@pytest.mark.asyncio
async def test_tracks_use_fixed_numbers_search_and_current_session_only(store: PlaylistStore) -> None:
    ctx = context(
        {"session_id": "first", "chat_type": "group", "group_name": "同名"},
        {"session_id": "second", "chat_type": "group", "group_name": "同名"},
    )
    for number in range(1, PLAYLIST_PAGE_SIZE + 3):
        store.add("first", "hidden-owner", song(number))
    store.remove("first", 1, "hidden-owner")
    store.add("second", "another-owner", SongInfo("qqSong", "", "", "", "qq"))
    result = await list_tracks(ctx, store, 1, "网易云  ALICE", page=999)
    last = PLAYLIST_PAGE_SIZE + 2
    assert result == {
        "items": [{"number": last, "title": f"作品 {last}", "artists": "歌手 Alice", "album": "专辑", "platform": "163"}],
        "total": PLAYLIST_PAGE_SIZE + 1, "page": 2, "pages": 2, "error": "",
        "count": PLAYLIST_PAGE_SIZE + 1, "last_number": last,
    }
    assert (await list_tracks(ctx, store, 1))["items"][0]["number"] == 2
    assert (await list_tracks(ctx, store, 1, "QQ音乐", page=999)) == {
        "items": [], "total": 0, "page": 1, "pages": 1, "error": "",
        "count": PLAYLIST_PAGE_SIZE + 1, "last_number": last,
    }
    assert (await list_tracks(ctx, store, 2))["items"] == [
        {"number": 1, "title": "qqSong", "artists": "", "album": "", "platform": "qq"},
    ]
    assert store.snapshot("first").total == PLAYLIST_PAGE_SIZE + 1


@pytest.mark.asyncio
async def test_inaccessible_playlist_is_indistinguishable_from_unknown_id(
    store: PlaylistStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store.add("old-session", "hidden-owner", song(1))
    ctx = context({"session_id": "old-session", "chat_type": "group", "group_name": "音乐社"})
    entry, = (await list_playlists(ctx, store))["items"]
    ctx.call_host_method.return_value = {"success": True, "streams": [
        {"session_id": "new-session", "chat_type": "group", "group_name": "音乐社"},
    ]}
    page = Mock()
    monkeypatch.setattr(store, "page", page)
    result = await list_tracks(ctx, store, entry["id"])
    assert result["error"] and result["items"] == []
    assert result == await list_tracks(ctx, store, 999)
    assert result == await list_tracks(ctx, store, 2**63)
    page.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rpc", "error_response", "database"])
async def test_playlist_read_errors_do_not_expose_details(
    store: PlaylistStore, monkeypatch: pytest.MonkeyPatch, failure: str, caplog: pytest.LogCaptureFixture,
) -> None:
    ctx = context({"session_id": "secret-id", "chat_type": "group", "group_name": "音乐社"})
    store.add("secret-id", "hidden-owner", song(1))
    if failure == "rpc":
        ctx.call_host_method.side_effect = TimeoutError("secret-id")
    elif failure == "error_response":
        ctx.call_host_method.return_value = {"success": False, "error": "secret-id"}
    else:
        monkeypatch.setattr(store, "nonempty_playlists", Mock(side_effect=sqlite3.OperationalError("secret-id")))
    for result in (await list_playlists(ctx, store), await list_tracks(ctx, store, 1)):
        assert result["error"] and result["total"] == 0 and not result["items"]
        assert "secret-id" not in str(result) and "secret-id" not in caplog.text


@pytest.mark.asyncio
async def test_playlist_query_preserves_cancellation(store: PlaylistStore) -> None:
    ctx = context()
    ctx.call_host_method.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await list_playlists(ctx, store)


@pytest.mark.asyncio
async def test_collection_lifecycle_never_touches_sessions(store: PlaylistStore) -> None:
    ctx = context()
    store.add("secret-session", "user", song(99))
    entry = await create_collection(store, " 晚安 Mix ")
    assert entry == {"id": 1, "name": "晚安 Mix", "kind": "collection", "count": 0}
    assert (await list_collections(store, "ｍｉｘ"))["items"] == [entry]
    assert (await list_collection_tracks(store, 1))["count"] == 0
    with pytest.raises(PlaylistError, match="同名"):
        await create_collection(store, "晚安   ＭＩＸ")

    writes = await asyncio.gather(*(add_to_playlist(ctx, store, song(1), collection_id=1) for _ in range(5)))
    assert sum(item["added"] for item in writes) == 1 and all(item["number"] == 1 for item in writes)
    for i in range(2, PLAYLIST_PAGE_SIZE + 2):
        await add_to_playlist(ctx, store, song(i), collection_id=1)
    page = await list_collection_tracks(store, 1, "网易云 ＡＬＩＣＥ", page=999)
    assert page["page"] == 2 and page["last_number"] == page["count"] == page["total"] == PLAYLIST_PAGE_SIZE + 1
    assert "private-media-id" not in str(page)
    reopened = PlaylistStore(store.path)
    reopened.initialize()
    assert await get_console_song(ctx, reopened, "collection", 1, 1) == song(1)
    await remove_collection_track(reopened, 1, 1)
    with pytest.raises(PlaylistError, match="没有"):
        await get_console_song(ctx, store, "collection", 1, 1)
    restored = await add_to_playlist(ctx, store, song(1), collection_id=1)
    assert restored["added"] and restored["number"] == page["last_number"] + 1
    with pytest.raises(PlaylistError, match="变化"):
        await delete_collection(store, 1, page["count"], page["last_number"])
    filtered = await list_collection_tracks(store, 1, "作品 5")
    assert filtered["total"] == 1 and filtered["count"] == page["count"]
    await delete_collection(store, 1, filtered["count"], filtered["last_number"])
    assert (await list_collections(store))["items"] == []
    assert (await list_collection_tracks(store, 1))["error"]
    with pytest.raises(PlaylistError):
        await add_to_playlist(ctx, store, song(102), collection_id=1)
    with pytest.raises(PlaylistError):
        await get_console_song(ctx, store, "collection", 1, 2)
    new = await create_collection(store, "晚安 Mix")
    assert new["id"] > 1
    await delete_collection(store, new["id"], 0, 0)
    assert store.get("secret-session", 1).song == song(99)
    ctx.call_host_method.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", "  ", "a\nb", "a\0b", "歌" * 61, None])
async def test_invalid_collection_name(store: PlaylistStore, name: Any) -> None:
    with pytest.raises(PlaylistError, match="歌单名"):
        await create_collection(store, name)
    assert not store.collections()


@pytest.mark.asyncio
async def test_collection_names_are_paginated_in_creation_order(store: PlaylistStore) -> None:
    first = await create_collection(store, "首张歌单")
    for i in range(PLAYLIST_PAGE_SIZE):
        await create_collection(store, f"新歌单 {i}")
    assert (await list_collections(store, "歌单", 999))["items"] == [first]
    assert (await list_collections(store, "新歌单"))["total"] == PLAYLIST_PAGE_SIZE


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", ["group", "private"])
async def test_new_session_and_webui_administration(store: PlaylistStore, chat_type: str) -> None:
    streams = [
        {"session_id": key, "chat_type": chat_type, "group_name": "晨曲", "user_nickname": "晨曲"}
        for key in ("secret-id", "secret-another")
    ]
    ctx = context(*streams, {"session_id": "other", "chat_type": "unsupported"})
    choices = await list_destinations(ctx, store, "晨")
    first, second = choices["items"]
    assert first["name"].startswith("晨曲（" if chat_type == "group" else "晨曲的私聊（")
    assert first["name"] != second["name"]
    assert first["target"] != second["target"] and len(first["target"]) == 64
    assert first["count"] == 0 and "secret-" not in str(choices)
    ctx.call_host_method.return_value["streams"].reverse()
    result = await add_to_playlist(ctx, store, song(1), target=first["target"])
    assert result == {"id": 1, "number": 1, "added": True, "name": first["name"], "kind": chat_type}
    assert store.get("secret-id", 1).song == song(1) and not store.snapshot("secret-another").total
    assert await get_console_song(ctx, store, "session", 1, 1) == song(1)
    assert (await list_destinations(ctx, store))["items"][1]["count"] == 1
    assert not (await add_to_playlist(ctx, store, song(1), playlist_id=1))["added"]
    for user in ("", "user", "webui"):
        with pytest.raises(PlaylistPermissionError):
            store.remove("secret-id", 1, user)
    store.add("secret-id", "user", song(2))
    await remove_session_track(ctx, store, 1, 2)
    page = await list_tracks(ctx, store, 1, "不存在")
    assert page["count"] == 1 and page["total"] == 0 and page["last_number"] == 1
    await remove_session_track(ctx, store, 1, 1)
    assert (await list_playlists(ctx, store))["items"] == []
    assert (await add_to_playlist(ctx, store, song(3), target=first["target"]))["number"] == 3
    with pytest.raises(PlaylistError, match="变化"):
        await clear_session_playlist(ctx, store, 1, page["count"], page["last_number"])
    assert await clear_session_playlist(ctx, store, 1, 1, 3) == 1
    assert store.add("secret-id", "user", song(4)) == (4, True)


@pytest.mark.asyncio
async def test_duplicate_group_names_use_only_masked_suffixes(store: PlaylistStore) -> None:
    ctx = context(
        {"session_id": "first", "chat_type": "group", "group_name": "同名", "group_id": "23456789"},
        {"session_id": "second", "chat_type": "group", "group_name": "同名", "group_id": "22334455"},
    )
    first, second = (await list_destinations(ctx, store))["items"]
    assert first["name"] == "同名（尾号 6789）" and second["name"] == "同名（尾号 4455）"
    await add_to_playlist(ctx, store, song(1), target=second["target"])
    entry, = (await list_playlists(ctx, store))["items"]
    assert entry["name"] == second["name"] and store.snapshot("second").total == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", ["group", "private"])
async def test_same_target_on_two_bot_accounts_shows_masked_bot_in_both_lists(
    store: PlaylistStore, chat_type: str,
) -> None:
    common = {
        "chat_type": chat_type, "platform": "qq", "group_name": "乐队", "user_nickname": "乐队",
        "group_id" if chat_type == "group" else "user_id": "11222233",
    }
    ctx = context(
        {**common, "session_id": "secret-first", "account_id": "12345678"},
        {**common, "session_id": "secret-second", "account_id": "87654321"},
    )
    choices = (await list_destinations(ctx, store))["items"]
    first, second = choices
    assert "机器人" in first["name"] and "5678" in first["name"] and "4321" in second["name"]
    assert all(value not in str(choices) for value in ("secret-", "11222233", "12345678", "87654321"))
    ctx.call_host_method.return_value["streams"].reverse()
    for i, item in enumerate(choices, 1):
        entry = await add_to_playlist(ctx, store, song(i), target=item["target"])
        assert entry["name"] == item["name"]
    visible = (await list_playlists(ctx, store))["items"]
    assert [item["name"] for item in visible] == [first["name"], second["name"]]
    assert (await list_playlists(ctx, store, "4321"))["items"] == [visible[1]]
    assert await clear_session_playlist(ctx, store, visible[1]["id"], 1, 1) == 1
    assert store.get("secret-first", 1).song == song(1) and not store.snapshot("secret-second").total


@pytest.mark.asyncio
async def test_distinct_platforms_and_literal_labels_do_not_collide(store: PlaylistStore) -> None:
    common = {"chat_type": "group", "group_name": "乐队", "account_id": "12345678", "group_id": "11222233"}
    first = {**common, "session_id": "first", "platform": "qq"}
    second = {**common, "session_id": "second", "platform": "telegram"}
    choices = (await list_destinations(context(first, second), store))["items"]
    assert [item["name"] for item in choices] == ["乐队（qq）", "乐队（telegram）"]

    second["platform"] = "qq"
    choices = (await list_destinations(context(first, second), store))["items"]
    literal = {**common, "session_id": "third", "group_name": choices[0]["name"]}
    items = (await list_destinations(context(first, second, literal), store))["items"]
    assert len({item["name"] for item in items}) == 3


@pytest.mark.asyncio
async def test_identical_masked_tails_use_stable_labels_without_disclosing_scope(store: PlaylistStore) -> None:
    common = {"chat_type": "group", "group_name": "同名", "platform": "qq", "account_id": "12345678"}
    ctx = context(
        {**common, "session_id": "hidden-first", "group_id": "12342233", "scope": "hidden-scope-1"},
        {**common, "session_id": "hidden-second", "group_id": "56782233", "scope": "hidden-scope-1"},
        {**common, "session_id": "hidden-third", "group_id": "56782233", "scope": "hidden-scope-2"},
    )
    choices = (await list_destinations(ctx, store))["items"]
    names = [item["name"] for item in choices]
    assert len(set(names)) == 3
    assert all(name.startswith("同名") for name in names)
    assert all(value not in str(names) for value in ("hidden-", "12342233", "56782233", "12345678"))
    ctx.call_host_method.return_value["streams"].reverse()
    assert (await list_destinations(ctx, store))["items"] == choices[::-1]
    for item in choices:
        await add_to_playlist(ctx, store, song(1), target=item["target"])
    assert [item["name"] for item in (await list_playlists(ctx, store))["items"]] == names


@pytest.mark.asyncio
async def test_revoked_session_cannot_be_read_or_modified(store: PlaylistStore) -> None:
    ctx = context({"session_id": "old-session", "chat_type": "group", "group_name": "同名"})
    store.add("old-session", "user", song(1))
    choice, = (await list_destinations(ctx, store))["items"]
    ctx.call_host_method.return_value["streams"] = [{"session_id": "new-session", "chat_type": "group", "group_name": "同名"}]
    with pytest.raises(PlaylistError, match="会话"):
        await add_to_playlist(ctx, store, song(2), target=choice["target"])
    with pytest.raises(PlaylistError, match="会话"):
        await add_to_playlist(ctx, store, song(2), playlist_id=1)
    with pytest.raises(PlaylistError, match="会话"):
        await get_console_song(ctx, store, "session", 1, 1)
    with pytest.raises(PlaylistError, match="会话"):
        await remove_session_track(ctx, store, 1, 1)
    with pytest.raises(PlaylistError, match="会话"):
        await clear_session_playlist(ctx, store, 1, 1, 1)
    assert store.nonempty_playlists() == [(1, "old-session", 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    {}, {"target": "raw-session-id"}, {"collection_id": 1, "playlist_id": 1},
    {"collection_id": 1, "target": "secret"}, {"playlist_id": True}, {"collection_id": -1},
])
async def test_rejects_ambiguous_or_invalid_targets(store: PlaylistStore, args: Dict[str, Any]) -> None:
    ctx = context({"session_id": "raw-session-id", "chat_type": "group", "group_name": "示例"})
    await create_collection(store, "示例")
    store.add("raw-session-id", "user", song(1))
    with pytest.raises(PlaylistError):
        await add_to_playlist(ctx, store, song(2), **args)
    assert store.collections() == [(1, "示例", 0)]
    assert store.snapshot("raw-session-id").total == 1
