"""会话歌单的编号、权限、翻页和命令。"""

from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from maibot_sdk.context import PluginContext
from pathlib import Path
from time import thread_time
from types import SimpleNamespace
from typing import Any, Dict, Tuple
from unittest.mock import AsyncMock

import pytest
import re

from maibot_music_test_target import playlist as playlist_module
from maibot_music_test_target.music_models import MusicAPIResponseError, SongInfo
from maibot_music_test_target.playlist import PLAYLIST_COMMAND_PATTERN, PlaylistCommand, PlaylistFeature, parse_playlist_command
from maibot_music_test_target.playlist_store import PlaylistError, PlaylistStore
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig


def song(number: int) -> SongInfo:
    return SongInfo(str(number), f"作品{number}", "示例歌手", "示例专辑", "163", artist_names=("示例歌手",))


@pytest.fixture
def store(tmp_path: Path) -> PlaylistStore:
    result = PlaylistStore(tmp_path / "playlists.sqlite3")
    result.initialize()
    return result


@pytest.fixture
def delivery() -> SimpleNamespace:
    return SimpleNamespace(
        text=AsyncMock(return_value=True), file=AsyncMock(return_value=True),
        search=AsyncMock(return_value=[song(101), song(102)]),
        resolve=AsyncMock(return_value=song(103)), play=AsyncMock(return_value=True),
    )


@pytest.fixture
def feature(store: PlaylistStore, delivery: SimpleNamespace) -> PlaylistFeature:
    async def recording_id(track: SongInfo) -> str:
        return track.song_id

    return PlaylistFeature(
        store, send_text=delivery.text, send_file=delivery.file,
        search=delivery.search, resolve_link=delivery.resolve, recording_id=recording_id, play=delivery.play,
    )


@pytest.fixture
def playlist_plugin(feature: PlaylistFeature) -> MusicPlugin:
    plugin = MusicPlugin()
    plugin._playlist = feature
    plugin._plugin_config_instance = MusicPluginConfig()
    plugin._ctx = PluginContext("github.pan-ice.music")
    return plugin


async def invoke(
    feature: PlaylistFeature, action: str, argument: str = "", *,
    user: str = "member", stream: str = "group", reply: str = "",
) -> Tuple[bool, str]:
    return await feature.handle(
        PlaylistCommand(action, argument, reply), stream_id=stream, user_id=user, prefix="/", relayed_by_plugin=False,
    )


async def invoke_qq_playlist(
    plugin: MusicPlugin, action: str, *, user_id: str = "10002", group_id: str = "20001", stream_id: str = "group",
    metadata: Dict[str, str] | None = None, is_local_operator: bool = False,
) -> Tuple[bool, str, bool]:
    text = f"/歌单 {action}"
    return await plugin.handle_playlist_command(
        stream_id, text=text, user_id=user_id, group_id=group_id, platform="qq", is_local_operator=is_local_operator,
        message={
            "raw_message": [{"type": "text", "data": text}],
            "message_info": {
                "user_info": {"user_id": user_id},
                "group_info": {"group_id": group_id} if group_id else None,
                "additional_config": {"napcat_message_type": "group" if group_id else "private", **(metadata or {})},
            },
        },
    )


def test_persistent_numbers_and_ownership(store: PlaylistStore) -> None:
    assert store.add("group", "member", song(1)) == (1, True)
    assert store.add("group", "other", song(1)) == (1, False)
    assert store.add("group", "member", song(2)) == (2, True)
    assert store.add("private", "other", song(99)) == (1, True)
    with pytest.raises(PlaylistError, match="添加者"):
        store.remove("group", 1, "other")

    store.remove("group", 1, "member")
    store.remove("group", 2, "admin", is_group_manager=True)
    reopened = PlaylistStore(store.path)
    reopened.initialize()
    assert reopened.add("group", "member", song(1)) == (3, True)
    assert reopened.get("group", 3).song == song(1)
    assert reopened.get("private", 1).song == song(99)
    with pytest.raises(PlaylistError, match="没有 #1"):
        reopened.get("group", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(("metadata", "provider", "role"), [
    ({}, "maibot-team.napcat-adapter", "owner"),
    ({"client_type": "snowluma"}, "maibot-team.snowluma-adapter", "admin"),
    ({"client_type": "napcat"}, "maibot-team.snowluma-adapter", "admin"),
    ({"client_type": "onebot_v11"}, "maibot-team.snowluma-adapter", "admin"),
])
async def test_group_managers_can_remove_tracks_in_their_group(
    playlist_plugin: MusicPlugin, store: PlaylistStore, metadata: Dict[str, str], provider: str, role: str,
) -> None:
    store.add("group", "10001", song(1))
    store.add("another-group", "10001", song(2))
    call_host = AsyncMock(return_value={"success": True, "result": {"group_id": 20001, "user_id": 10002, "role": role}})
    playlist_plugin.ctx.call_host_method = call_host

    assert await invoke_qq_playlist(playlist_plugin, "移除 1", metadata=metadata) == (
        True, "已移除 #1，其他曲目的编号不变。", True,
    )
    call_host.assert_awaited_once_with("cap.call", payload={
        "capability": "api.call", "args": {
            "api_name": f"{provider}.adapter.napcat.group.get_group_member_info", "version": "1",
            "args": {"group_id": "20001", "user_id": "10002", "no_cache": True},
        },
    }, timeout_ms=None)
    with pytest.raises(PlaylistError, match="没有 #1"):
        store.get("group", 1)
    assert store.get("another-group", 1).song == song(2)
    assert store.add("group", "10002", song(3)) == (2, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("canonical", "role", "allowed"), [
    ("10002", "member", False), ("merged-user", "admin", True),
])
async def test_mapped_group_permission_uses_real_qq_number(
    playlist_plugin: MusicPlugin, store: PlaylistStore, canonical: str, role: str, allowed: bool,
) -> None:
    store.add("group", canonical, song(1))
    metadata = {"identity_original_user_id": "10003", "identity_canonical_user_id": canonical}
    member = {"group_id": 20001, "user_id": 10003, "role": role}
    call_host = AsyncMock(return_value={"success": True, "result": member})
    playlist_plugin.ctx.call_host_method = call_host
    result = await invoke_qq_playlist(playlist_plugin, "移除 1", user_id=canonical, metadata=metadata)
    assert result[0] is allowed
    assert call_host.await_args.kwargs["payload"]["args"]["args"] == {
        "group_id": "20001", "user_id": "10003", "no_cache": True,
    }
    assert store.snapshot("group").total == (0 if allowed else 1)


@pytest.mark.asyncio
async def test_merged_group_senders_do_not_share_confirmation_or_ownership(
    playlist_plugin: MusicPlugin, store: PlaylistStore,
) -> None:
    first = {"identity_original_user_id": "10003", "identity_canonical_user_id": "10002"}
    second = {**first, "identity_original_user_id": "10004"}
    member = {"group_id": 20001, "user_id": 10004, "role": "member"}
    call_host = AsyncMock(return_value={"success": True, "result": member})
    playlist_plugin.ctx.call_host_method = call_host
    assert (await invoke_qq_playlist(playlist_plugin, "添加 晴天", metadata=first))[0]
    assert not (await invoke_qq_playlist(playlist_plugin, "确认", metadata=second))[0]
    assert (await invoke_qq_playlist(playlist_plugin, "确认", metadata=first))[0]
    assert not (await invoke_qq_playlist(playlist_plugin, "移除 1", metadata=second))[0]
    assert (await invoke_qq_playlist(playlist_plugin, "移除 1", metadata=first))[0]
    assert call_host.await_count == 1
    store.add("group", "10001", song(2))
    member.update(user_id=10003, role="owner")
    assert (await invoke_qq_playlist(playlist_plugin, "清空", metadata=first))[0]
    assert not (await invoke_qq_playlist(playlist_plugin, "确认清空", metadata=second))[0]
    assert call_host.await_count == 2 and store.snapshot("group").total == 1
    assert (await invoke_qq_playlist(playlist_plugin, "确认清空", metadata=first))[0]
    assert call_host.await_count == 3 and store.snapshot("group").total == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [
    {"identity_original_user_id": "10003"}, {"identity_canonical_user_id": "10002"},
    {"identity_original_user_id": "10003", "identity_canonical_user_id": "10004"},
    {"identity_original_user_id": "unknown", "identity_canonical_user_id": "10002"},
    {"platform_io_target_group_id": "20002"},
])
async def test_invalid_mapping_cannot_claim_group_ownership_or_role(
    playlist_plugin: MusicPlugin, store: PlaylistStore, metadata: Dict[str, str], delivery: SimpleNamespace,
) -> None:
    store.add("group", "10002", song(1))
    playlist_plugin.ctx.call_host_method = AsyncMock()
    for action in ("移除 1", "清空"):
        success, detail, _ = await invoke_qq_playlist(playlist_plugin, action, metadata=metadata)
        assert not success and "发送人" in detail
        delivery.text.assert_awaited_once_with(detail, "group")
        delivery.text.reset_mock()
    playlist_plugin.ctx.call_host_method.assert_not_awaited()
    assert store.snapshot("group").total == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("result", "message"), [
    ({"group_id": 20001, "user_id": 10002, "role": "member"}, "只有这首歌的添加者或本群群主、管理员"),
    ({"group_id": 20002, "user_id": 10002, "role": "owner"}, "未能核验"),
    ({"group_id": 20001, "user_id": 10003, "role": "admin"}, "未能核验"),
    (None, "未能核验"),
])
async def test_group_manager_permission_requires_a_verified_role_for_the_sender(
    playlist_plugin: MusicPlugin, store: PlaylistStore, result: Dict[str, Any] | None, message: str,
) -> None:
    store.add("group", "10001", song(1))
    playlist_plugin.ctx.call_host_method = AsyncMock(return_value={"success": True, "result": result})
    success, text, consumed = await invoke_qq_playlist(playlist_plugin, "移除 1", metadata={"role": "owner"})
    assert not success and consumed and message in text
    assert store.get("group", 1).song == song(1)


@pytest.mark.asyncio
@pytest.mark.parametrize(("group_id", "metadata"), [
    ("", {"napcat_message_type": "private"}),
    ("20001", {"napcat_message_type": "private"}),
    ("20001", {"relayed_by_plugin": "some.plugin"}),
    ("20001", {"client_type": "snowluma", "source_client_type": "other"}),
    ("20001", {"client_type": "unknown"}),
])
async def test_private_and_relayed_messages_cannot_use_group_manager_permission(
    playlist_plugin: MusicPlugin, store: PlaylistStore, group_id: str, metadata: Dict[str, str],
) -> None:
    store.add("group", "10001", song(1))
    call_host = AsyncMock()
    playlist_plugin.ctx.call_host_method = call_host
    assert not (await invoke_qq_playlist(playlist_plugin, "移除 1", group_id=group_id, metadata=metadata))[0]
    call_host.assert_not_awaited()
    assert store.get("group", 1).song == song(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["移除 1", "清空"])
async def test_local_operator_flag_does_not_grant_group_management(
    playlist_plugin: MusicPlugin, store: PlaylistStore, action: str,
) -> None:
    store.add("group", "10001", song(1))
    member = {"group_id": 20001, "user_id": 10002, "role": "member"}
    playlist_plugin.ctx.call_host_method = AsyncMock(return_value={"success": True, "result": member})

    success, text, consumed = await invoke_qq_playlist(playlist_plugin, action, is_local_operator=True)
    assert not success and consumed and "群主" in text
    assert store.get("group", 1).song == song(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["移除 1", "清空", "确认清空"])
async def test_relayed_message_cannot_remove_or_clear_tracks(
    playlist_plugin: MusicPlugin, store: PlaylistStore, action: str,
) -> None:
    store.add("group", "10002", song(1))
    member = {"group_id": 20001, "user_id": 10002, "role": "owner"}
    call_host = AsyncMock(return_value={"success": True, "result": member})
    playlist_plugin.ctx.call_host_method = call_host
    if action == "确认清空":
        assert (await invoke_qq_playlist(playlist_plugin, "清空"))[0]
        call_host.reset_mock()
    success, _, consumed = await invoke_qq_playlist(
        playlist_plugin, action, metadata={"relayed_by_plugin": "some.plugin"},
    )
    assert not success and consumed
    call_host.assert_not_awaited()
    assert store.get("group", 1).song == song(1)


@pytest.mark.asyncio
async def test_group_member_lookup_failure_does_not_prevent_the_adder_from_removing(
    playlist_plugin: MusicPlugin, store: PlaylistStore,
) -> None:
    store.add("group", "10001", song(1))
    call_host = AsyncMock(side_effect=TimeoutError())
    playlist_plugin.ctx.call_host_method = call_host
    success, text, consumed = await invoke_qq_playlist(playlist_plugin, "移除 1")
    assert not success and consumed and "未能核验" in text
    assert store.get("group", 1).song == song(1)

    call_host.reset_mock()
    assert (await invoke_qq_playlist(playlist_plugin, "移除 1", user_id="10001"))[0]
    call_host.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["owner", "admin"])
async def test_clear_requires_a_separate_confirmation_in_the_same_user_and_group(
    playlist_plugin: MusicPlugin, store: PlaylistStore, role: str,
) -> None:
    store.add("group", "10001", song(1))
    store.add("group", "10001", song(2))
    store.add("another-group", "10001", song(3))
    call_host = AsyncMock(return_value={"success": True, "result": {"group_id": 20001, "user_id": 10002, "role": role}})
    playlist_plugin.ctx.call_host_method = call_host

    success, text, _ = await invoke_qq_playlist(playlist_plugin, "清空")
    assert success and "2 首" in text and "/歌单 确认清空" in text
    assert not (await invoke_qq_playlist(playlist_plugin, "确认"))[0]
    assert not (await invoke_qq_playlist(playlist_plugin, "确认清空", user_id="10003"))[0]
    assert not (await invoke_qq_playlist(playlist_plugin, "确认清空", group_id="20002", stream_id="another-group"))[0]
    assert store.snapshot("group").total == 2
    assert (await invoke_qq_playlist(playlist_plugin, "确认清空"))[0]
    assert not (await invoke_qq_playlist(playlist_plugin, "确认清空"))[0]
    assert call_host.await_count == 2
    assert store.snapshot("group").total == 0
    assert store.get("another-group", 1).song == song(3)
    assert store.add("group", "10001", song(1)) == (3, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "reason"), [
    ("expired", "已过期"), ("changed", "内容已变化"), ("revoked", "只能由本群群主或管理员"),
])
async def test_clear_rejects_outdated_requests_and_rechecks_permissions(
    playlist_plugin: MusicPlugin, store: PlaylistStore, monkeypatch: pytest.MonkeyPatch, state: str, reason: str,
) -> None:
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(playlist_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    store.add("group", "10001", song(1))
    member = {"group_id": 20001, "user_id": 10002, "role": "owner"}
    playlist_plugin.ctx.call_host_method = AsyncMock(return_value={"success": True, "result": member})
    assert (await invoke_qq_playlist(playlist_plugin, "清空"))[0]
    if state == "expired":
        clock.now = 61
    elif state == "changed":
        store.remove("group", 1, "10001")
        store.add("group", "10001", song(2))
    else:
        member["role"] = "member"
    success, text, _ = await invoke_qq_playlist(playlist_plugin, "确认清空")
    assert not success and reason in text
    assert store.snapshot("group").total == 1


@pytest.mark.asyncio
async def test_clear_private_playlist_does_not_grant_permissions_in_group(
    playlist_plugin: MusicPlugin, store: PlaylistStore,
) -> None:
    store.add("group", "10002", song(1))
    store.add("private", "10002", song(2))
    call_host = AsyncMock(return_value={"success": True, "result": {"group_id": 20001, "user_id": 10002, "role": "member"}})
    playlist_plugin.ctx.call_host_method = call_host
    assert not (await invoke_qq_playlist(playlist_plugin, "清空"))[0]
    for action in ("清空", "确认清空"):
        assert (await invoke_qq_playlist(playlist_plugin, action, group_id="", stream_id="private"))[0]
    assert call_host.await_count == 1
    assert store.snapshot("private").total == 0
    assert store.get("group", 1).song == song(1)


@pytest.mark.asyncio
async def test_clear_with_an_undelivered_prompt_cannot_be_confirmed(
    playlist_plugin: MusicPlugin, store: PlaylistStore, delivery: SimpleNamespace,
) -> None:
    store.add("private", "10002", song(1))
    delivery.text.return_value = False
    assert not (await invoke_qq_playlist(playlist_plugin, "清空", group_id="", stream_id="private"))[0]
    delivery.text.return_value = True
    assert not (await invoke_qq_playlist(playlist_plugin, "确认清空", group_id="", stream_id="private"))[0]
    assert store.get("private", 1).song == song(1)


@pytest.mark.asyncio
async def test_new_session_has_an_empty_playlist(feature: PlaylistFeature, delivery: SimpleNamespace) -> None:
    assert "/歌单 创建" not in (await invoke(feature, ""))[1]
    success, text = await invoke(feature, "列表")
    assert success and "当前歌单是空的" in text
    assert await invoke(feature, "搜索", "示例歌手") == (True, "歌单中没有匹配的曲目。")
    assert await invoke(feature, "播放", "1") == (False, "当前歌单没有 #1。")
    assert await invoke(feature, "移除", "1") == (False, "当前歌单没有 #1。")
    delivery.play.assert_not_awaited()
    assert await invoke(feature, "导出") == (True, "已导出歌单.txt")
    content, stream = delivery.file.await_args.args
    assert stream == "group" and content.decode("utf-8") == "当前歌单是空的。\n"


def test_concurrent_adds_are_unique(store: PlaylistStore) -> None:
    with ThreadPoolExecutor(max_workers=4) as pool:
        admissions = list(pool.map(lambda number: store.add("group", "member", song(number)), [1, 2, 1, 3, 2]))
    assert sorted(number for number, added in admissions if added) == [1, 2, 3]
    assert sum(not added for _, added in admissions) == 2


@pytest.mark.asyncio
async def test_pagination_after_deletion_and_timeout(
    feature: PlaylistFeature, store: PlaylistStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(playlist_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    for number in range(1, 13):
        store.add("group", "member", song(number))

    first = (await invoke(feature, "列表"))[1]
    assert "#1  " in first and "#10  " in first and "#11  " not in first
    assert (await invoke(feature, "移除", "2"))[0]
    assert (await invoke(feature, "移除", "10"))[0]
    clock.now = 1
    assert "#1  " in (await invoke(feature, "列表", user="other"))[1]
    second = (await invoke(feature, "列表"))[1]
    assert "#11  " in second and "#12  " in second and "#1  " not in second
    assert "已到最后一页" in (await invoke(feature, "下一页"))[1]
    clock.now = 302
    assert "#1  " in (await invoke(feature, "列表"))[1]
    assert "#1  " in (await invoke(feature, "列表", "1"))[1]


@pytest.mark.asyncio
async def test_search_confirmation_is_bound_to_sender_and_session(
    feature: PlaylistFeature, store: PlaylistStore, delivery: SimpleNamespace,
) -> None:
    delivery.search.return_value = [song(number) for number in range(101, 106)]
    success, text = await invoke(feature, "添加", "示例歌手")
    assert success
    delivery.search.assert_awaited_once_with("示例歌手")
    assert [line.partition(". ")[0] for line in text.splitlines()[1:]] == ["1", "2", "3", "4", "5"]
    assert not (await invoke(feature, "确认", user="other"))[0]
    assert not (await invoke(feature, "确认", stream="private"))[0]
    for invalid in ("0", "6", "ABCDEF-2"):
        assert not (await invoke(feature, "确认", invalid))[0]
    assert (await invoke(feature, "确认", "2"))[0]
    assert not (await invoke(feature, "确认", "2"))[0]
    assert store.get("group", 1).song == song(102)


@pytest.mark.asyncio
async def test_confirmation_without_number_adds_first_result_of_latest_search(
    feature: PlaylistFeature, store: PlaylistStore, delivery: SimpleNamespace,
) -> None:
    delivery.search.side_effect = [[song(101)], [], [song(102)], [song(103), song(104)]]
    assert (await invoke(feature, "添加", "第一次搜索"))[0]
    assert not (await invoke(feature, "添加", "没有结果的搜索"))[0]
    assert not (await invoke(feature, "确认"))[0]
    assert (await invoke(feature, "添加", "第三次搜索"))[0]
    assert (await invoke(feature, "添加", "最新搜索"))[0]
    assert (await invoke(feature, "确认"))[0]
    assert store.get("group", 1).song == song(103)
    assert not (await invoke(feature, "确认"))[0]


@pytest.mark.asyncio
async def test_search_confirmation_expires(
    feature: PlaylistFeature, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(playlist_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    assert (await invoke(feature, "添加", "示例歌手"))[0]
    clock.now = 301
    assert not (await invoke(feature, "确认"))[0]


@pytest.mark.asyncio
async def test_exact_reference_and_share_url(
    feature: PlaylistFeature, store: PlaylistStore, delivery: SimpleNamespace,
) -> None:
    store.remember("group", "receipt-id", song(11))
    assert not (await invoke(feature, "添加", stream="private", reply="receipt-id"))[0]
    assert (await invoke(feature, "添加", reply="receipt-id"))[0]
    assert store.get("group", 1).song == song(11)

    share_url = "https://music.163.com/song?id=103"
    assert (await invoke(feature, "添加", "示例歌手"))[0]
    assert (await invoke(feature, "添加", f"分享一首歌 {share_url}"))[0]
    delivery.resolve.assert_awaited_once_with(share_url)
    assert store.get("group", 2).song == song(103)
    assert not (await invoke(feature, "确认"))[0]
    delivery.play.assert_not_awaited()


@pytest.mark.parametrize("text", [
    "/歌单", "#歌单 添加 歌名", "@歌单 搜索 作品", "[回复原消息]/歌单",
    "@机器人 /歌单", "@小 麦 Bot   #歌单 搜索 多词歌名", "@小 麦\r\n  !歌单 添加",
    "[回复了机器人: [图片]\n第二行] @小 麦 /歌单 添加",
    "[回复预览] @旧昵称\n内容结束] @小 麦 /歌单 添加",
    "[回复预览] @旧昵称 结束]\n @小 麦 /歌单 添加",
    "[回复原消息] @小 麦 /歌单 添加 [现场版] @歌手",
])
def test_playlist_command_pattern_accepts_rendered_commands(text: str) -> None:
    assert re.fullmatch(PLAYLIST_COMMAND_PATTERN, text)


@pytest.mark.parametrize("text", [
    "聊天里提到 /歌单", "歌单", "//歌单", "/歌单外", "[回复 /歌单 添加]", "@机器人/歌单",
    "@机器人\n普通消息 /歌单", "[回复预览] @机器人 /歌单外",
])
def test_playlist_command_pattern_rejects_non_commands(text: str) -> None:
    assert not re.match(PLAYLIST_COMMAND_PATTERN, text)


def test_playlist_command_pattern_rejects_long_messages_without_excessive_backtracking() -> None:
    pattern = re.compile(PLAYLIST_COMMAND_PATTERN)
    messages = ("@机器人" + " " * 5000 + "/歌单外", "[回复" + "] @昵称" * 3000 + " /歌单外")
    started = thread_time()
    for text in messages:
        assert not pattern.match(text)
    assert thread_time() - started < 0.1


def test_quoted_text_cannot_execute_a_command() -> None:
    reply = {"type": "reply", "data": {"target_message_id": "receipt-id", "target_message_content": "/歌单 移除 1"}}
    rendered = "[回复了机器人: /歌单 移除 1] /歌单 添加"
    assert re.match(PLAYLIST_COMMAND_PATTERN, rendered)
    assert parse_playlist_command("/", {"raw_message": [reply]}, rendered) is None
    command = parse_playlist_command("/", {"raw_message": [reply, {"type": "text", "data": "/歌单 添加"}]}, rendered)
    assert command == PlaylistCommand("添加", "", "receipt-id")


@pytest.mark.asyncio
async def test_play_and_export_use_the_same_number(
    feature: PlaylistFeature, store: PlaylistStore, delivery: SimpleNamespace,
) -> None:
    store.add("group", "member", song(11))
    store.add("group", "member", song(12))
    assert (await invoke(feature, "移除", "1"))[0]
    store.add("group", "member", SongInfo("BV1xx411c7mD:2", "视频\n标题", "示例作者", "", "bilibili"))
    assert (await invoke(feature, "播放", "2"))[0]
    delivery.play.assert_awaited_once_with(song(12), "group")
    assert await invoke(feature, "导出") == (True, "已导出歌单.txt")
    content, stream = delivery.file.await_args.args
    assert stream == "group"
    assert content.decode("utf-8") == (
        "2｜作品12 - 示例歌手｜网易云音乐｜https://music.163.com/song?id=12\n"
        "3｜视频 标题 - 示例作者｜B站｜https://www.bilibili.com/video/BV1xx411c7mD/?p=2\n"
    )


@pytest.mark.asyncio
async def test_send_receipt_and_file_share_use_existing_adapter(
    feature: PlaylistFeature, store: PlaylistStore,
) -> None:
    plugin = MusicPlugin()
    plugin._playlist = feature
    plugin._ctx = PluginContext("github.pan-ice.music")
    call_host = AsyncMock(side_effect=[{"success": True, "sent": True, "message_id": "qq-id"}, {"success": True}])
    plugin._ctx.call_host_method = call_host
    assert await plugin._send_song_segment(song(10), "group", "voiceurl", {"url": "https://example.test/song"})
    assert call_host.await_args_list[0].kwargs["payload"]["args"]["return_details"] is True
    assert store.referenced_song("group", "qq-id") == song(10)
    assert store.referenced_song("private", "qq-id") is None

    content = store.export("group")
    assert await plugin._playlist_file(content, "group")
    request = call_host.await_args_list[1].kwargs["payload"]
    payload = request["args"]["content"]
    assert request["args"]["message_type"] == "file" and request["args"]["stream_id"] == "group"
    assert payload["name"] == "歌单.txt"
    assert b64decode(payload["url"].removeprefix("base64://")) == content


@pytest.mark.asyncio
async def test_add_share_link_is_not_intercepted_by_auto_play(
    feature: PlaylistFeature, store: PlaylistStore, delivery: SimpleNamespace,
) -> None:
    plugin = MusicPlugin()
    plugin._playlist = feature
    plugin._plugin_config_instance = MusicPluginConfig()
    plugin.config.music.auto_parse_url = True
    plugin._send_song = AsyncMock(return_value=True)
    text = "/歌单 添加 https://music.163.com/song?id=103"
    message = {"session_id": "group", "processed_plain_text": text, "raw_message": [{"type": "text", "data": text}]}
    assert await plugin._parse_incoming_music(message) == {"action": "continue"}
    success, _, consumed = await plugin.handle_playlist_command("group", text=text, message=message, user_id="member")
    assert success and consumed
    assert store.get("group", 1).song == song(103)
    plugin._send_song.assert_not_awaited()
    delivery.play.assert_not_awaited()


@pytest.mark.asyncio
async def test_qq_link_can_be_saved_and_exported_when_song_detail_times_out(
    playlist_plugin: MusicPlugin, feature: PlaylistFeature, store: PlaylistStore, delivery: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    song_id = "0039MnYb0qxYhV"
    url = f"https://y.qq.com/n/ryqq/songDetail/{song_id}"
    detail = AsyncMock(side_effect=MusicAPIResponseError("QQ音乐歌曲详情查询超时"))
    monkeypatch.setattr(playlist_plugin, "_get_api", lambda: SimpleNamespace(get_qq_song_detail=detail))
    monkeypatch.setattr(feature, "_resolve_link", playlist_plugin._playlist_song_from_link)

    success, text, consumed = await invoke_qq_playlist(playlist_plugin, f"添加 {url}")
    assert success and consumed and song_id in text
    detail.assert_awaited_once_with(song_id)
    assert store.get("group", 1).song == SongInfo(song_id, "", "", "", "qq")
    assert url in store.export("group").decode("utf-8")
    assert song_id in caplog.text and "查询超时" in caplog.text
    delivery.play.assert_not_awaited()


@pytest.mark.asyncio
async def test_qq_playlist_link_uses_only_matching_song_detail(
    playlist_plugin: MusicPlugin, monkeypatch: pytest.MonkeyPatch,
) -> None:
    song = SongInfo("0039MnYb0qxYhV", "作品", "示例歌手", "专辑", "qq", media_id="media")
    detail = AsyncMock(side_effect=[song, SongInfo("other", "另一首", "", "", "qq"), RuntimeError("内部错误")])
    monkeypatch.setattr(playlist_plugin, "_get_api", lambda: SimpleNamespace(get_qq_song_detail=detail))
    url = f"https://y.qq.com/n/ryqq/songDetail/{song.song_id}"
    assert await playlist_plugin._playlist_song_from_link(url) == song
    assert await playlist_plugin._playlist_song_from_link(url) == SongInfo(song.song_id, "", "", "", "qq")
    with pytest.raises(RuntimeError, match="内部错误"):
        await playlist_plugin._playlist_song_from_link(url)
