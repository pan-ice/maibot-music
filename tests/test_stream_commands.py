"""通过真实 SDK 调用链验证各点歌入口的分块附件归属。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, Mock

import asyncio
import httpx
import pytest

from maibot_music_test_target import temporary_audio
from maibot_music_test_target.music_models import SongInfo
from maibot_music_test_target.playlist import PlaylistFeature
from maibot_music_test_target.playlist_store import PlaylistStore
from maibot_music_test_target.plugin import MusicPlugin
from test_audio_files import _MP3, _SONG, cdn as cdn, plugin as plugin
from test_stream_upload import Upload

_PREFIX = "maibot-team.snowluma-adapter.adapter.napcat."
_TRACK = _MP3 * ((1 << 20) // len(_MP3) + 1)


def _stream(kind: str) -> Dict[str, Any]:
    group = kind == "group"
    return {
        "session_id": kind, "stream_id": kind, "platform": "qq", "account_id": "10001", "scope": None,
        "chat_type": kind, "is_group_session": group, "group_id": "10002" if group else None,
        "user_id": None if group else "10003",
    }


def _command(kind: str, text: str) -> Dict[str, Any]:
    group = kind == "group"
    target = {"platform_io_target_group_id": "10002"} if group else {"platform_io_target_user_id": "10003"}
    return {
        "stream_id": kind, "text": text, "platform": "qq", "group_id": "10002" if group else "", "user_id": "10003",
        "message": {
            "session_id": kind, "platform": "qq", "account_id": "10001", "scope": None, "processed_plain_text": text,
            "raw_message": [{"type": "text", "data": text}],
            "message_info": {
                "group_info": {"group_id": "10002"} if group else None, "user_info": {"user_id": "10003"},
                "additional_config": {"napcat_message_type": kind, "client_type": "snowluma", **target},
            },
        },
    }


@pytest.fixture
def deliveries(plugin: MusicPlugin, cdn: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    monkeypatch.setattr(temporary_audio, "host_attachment_limit_mib", lambda: 1)
    cdn.side_effect = lambda request: httpx.Response(200, content=_TRACK)
    plugin._api.search = AsyncMock(return_value=[_SONG])
    uploads: Dict[str, Upload] = {}
    sent: List[Dict[str, Any]] = []

    async def host(method: str, *, payload: Dict[str, Any], timeout_ms: int | None) -> Dict[str, Any]:
        assert method == "cap.call"
        args = payload["args"]
        if payload["capability"] == "chat.get_all_streams":
            assert args["platform"] == "qq"
            return {"success": True, "streams": [_stream("group"), _stream("private")]}
        if payload["capability"] == "send.custom":
            assert args["message_type"] == "file" and "data" not in args
            assert args["storage_message"] is False and args["return_details"] is True
            assert args["processed_plain_text"] == "[文件] " + args["content"]["name"]
            assert any(
                upload.finished and upload.received == _TRACK
                and args["content"]["url"] == f"file:///temp/{upload.stream}__{upload.filename}"
                for upload in uploads.values()
            )
            sent.append(args)
            return {"success": True, "sent": True, "message_id": None}
        assert payload["capability"] == "api.call" and args["version"] == "1"
        name = args["api_name"]
        if name == _PREFIX + "system.get_login_info":
            return {"success": True, "result": {"user_id": 10001}}
        params = args["args"]["params"]
        assert name == _PREFIX + "file.upload_file_stream"
        upload = uploads.setdefault(params["stream_id"], Upload())
        return {"success": True, "result": await upload.call(params)}

    plugin.ctx.call_host_method.side_effect = host
    return sent


@pytest.mark.asyncio
async def test_concurrent_selection_and_playlist_stay_in_their_chats(
    plugin: MusicPlugin, deliveries: List[Dict[str, Any]], tmp_path: Path,
) -> None:
    plugin._api.search.return_value = [_SONG, SongInfo("124", "花海", "周杰伦", "", "163")]
    assert (await plugin.handle_music_command(**_command("group", "/点歌 周杰伦")))[0]
    store = PlaylistStore(tmp_path / "playlists.sqlite3")
    await asyncio.to_thread(store.initialize)
    await asyncio.to_thread(store.add, "private", "10003", _SONG)
    plugin._playlist = PlaylistFeature(
        store, send_text=plugin._playlist_text, send_file=plugin._playlist_file, search=plugin._playlist_search,
        resolve_link=plugin._playlist_song_from_link, recording_id=plugin._playlist_recording_id,
        play=plugin._play_playlist_song,
    )
    selection, playlist = await asyncio.gather(
        plugin.handle_select_command(**_command("group", "/选歌 2")),
        plugin.handle_playlist_command(**_command("private", "/歌单 播放 1")),
    )
    assert selection[0] and playlist[0], (selection, playlist)
    assert len(deliveries) == 2 and len({item["content"]["url"] for item in deliveries}) == 2
    assert {(item["content"]["name"], item["stream_id"]) for item in deliveries} == {
        ("花海 - 周杰伦.mp3", "group"), ("晴天 - 周杰伦.mp3", "private"),
    }


@pytest.mark.asyncio
async def test_auto_link_aborts_on_stream_delivery(
    plugin: MusicPlugin, deliveries: List[Dict[str, Any]], tmp_path: Path,
) -> None:
    message = _command("group", "https://music.163.com/song?id=123")["message"]
    assert await plugin.handle_music_url_parse(message=message) == {"action": "abort"}
    assert len(deliveries) == 1 and deliveries[0]["stream_id"] == "group"
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_auto_link_deadline_resets_unfinished_upload_and_releases_message(
    plugin: MusicPlugin, deliveries: List[Dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 将真实的 20 秒截止时间提前到适配器收到首块时，避免依赖测试机器的磁盘速度。
    timeout = asyncio.timeout
    budget = timeout(20)
    monkeypatch.setattr(asyncio, "timeout", lambda seconds: budget if seconds == 20 else timeout(seconds))
    host = plugin.ctx.call_host_method.side_effect
    chunks: List[Dict[str, Any]] = []

    async def delay_ack(method: str, *, payload: Dict[str, Any], timeout_ms: int | None) -> Dict[str, Any]:
        result = await host(method, payload=payload, timeout_ms=timeout_ms)
        args = payload["args"]
        if args.get("api_name") == _PREFIX + "file.upload_file_stream":
            params = args["args"]["params"]
            chunks.append(params)
            if "chunk_data" in params:
                budget.reschedule(0)
                await asyncio.sleep(0)
        return result

    plugin.ctx.call_host_method.side_effect = delay_ack
    message = _command("group", "https://music.163.com/song?id=123")["message"]
    assert await plugin.handle_music_url_parse(message=message) == {"action": "continue"}
    assert budget.expired() and len(chunks) == 2 and chunks[0]["chunk_index"] == 0
    assert chunks[1] == {"stream_id": chunks[0]["stream_id"], "reset": True}
    assert not deliveries and not list(tmp_path.iterdir()) and plugin._active_media_sends == 0


@pytest.mark.asyncio
async def test_tool_only_uses_recent_incoming_target_for_its_chat(
    plugin: MusicPlugin, deliveries: List[Dict[str, Any]],
) -> None:
    message = _command("private", "帮我点首晴天")["message"]
    tool = {"query": "晴天", "stream_id": "private", "chat_id": "private"}
    # 工具请求中的参数不能凭空创建可用的分块投递目标。
    rejected = await plugin.handle_search_music(**tool, message=message, user_id="10003")
    assert "请不要重复调用" in rejected["content"] and not deliveries
    assert await plugin.handle_music_url_parse(message=message) == {"action": "continue"}
    await plugin.handle_music_url_parse(message=_command("group", "下午好")["message"])
    result = await plugin.handle_search_music(**tool)
    assert "已发送" in result["content"]
    assert len(deliveries) == 1 and deliveries[0]["stream_id"] == "private"
    # 新消息表明当前是临时私聊，旧的好友上下文不能再用。
    message["message_info"]["additional_config"]["platform_io_temp_group_id"] = "10002"
    await plugin.handle_music_url_parse(message=message)
    rejected = await plugin.handle_search_music(**tool)
    assert "请不要重复调用" in rejected["content"] and len(deliveries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("host", "limit", "client", "kind"), [
    ("1.3.6", 11, None, "private"), ("1.4.5", 11, "napcat", "group"),
    ("1.4.6", 23, "snowluma", "group"), ("1.5.0", 23, "snowluma", "private"),
])
async def test_large_song_downloaded_once_and_sent_as_one_file(
    plugin: MusicPlugin, cdn: AsyncMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    host: str, limit: int, client: str | None, kind: str,
) -> None:
    monkeypatch.setenv("MAIBOT_HOST_VERSION", host)
    command = _command(kind, "/点歌 晴天")
    message = command["message"]
    meta = message["message_info"]["additional_config"]
    prefix = _PREFIX
    if client is None:
        del meta["client_type"]
        prefix = "maibot-team.napcat-adapter.adapter.napcat."
    else:
        meta["client_type"] = client
    stream = _stream(kind)
    body = _MP3 + bytes((limit << 20) + 1 - len(_MP3))
    cdn.return_value = httpx.Response(200, content=body)
    plugin._api.search = AsyncMock(return_value=[_SONG])
    plugin._playlist = SimpleNamespace(store=Mock())
    plugin.ctx.chat.get_all_streams = AsyncMock(return_value=[stream])
    upload = Upload(windows=client is None)

    async def call(name: str, *, version: str, **kwargs: Any) -> Dict[str, Any]:
        assert version == "1" and name.startswith(prefix)
        if name == prefix + "system.get_login_info":
            return {"user_id": "10001"}
        assert name == prefix + "file.upload_file_stream" and set(kwargs) == {"params"}
        return await upload.call(kwargs["params"])

    plugin.ctx.api.call = call
    monkeypatch.setattr(temporary_audio, "_encode_attachment", Mock(side_effect=AssertionError("整曲不应内联")))
    ok, detail, _ = await plugin.handle_music_command(**command)
    assert ok, detail
    assert upload.count == limit + 1 and upload.finished and upload.received == body
    assert plugin.ctx.chat.get_all_streams.await_count == 2
    plugin.ctx.call_host_method.assert_awaited_once()
    request = plugin.ctx.call_host_method.await_args.kwargs["payload"]
    assert request["capability"] == "send.custom"
    uri = f"file:///C:/temp/{upload.filename}" if upload.windows else f"file:///temp/{upload.stream}__{upload.filename}"
    assert request["args"] == {
        "message_type": "file", "stream_id": kind, "content": {"url": uri, "name": "晴天 - 周杰伦.mp3"},
        "storage_message": False, "return_details": True, "processed_plain_text": "[文件] 晴天 - 周杰伦.mp3",
    }
    plugin._playlist.store.remember.assert_not_called()
    cdn.assert_awaited_once()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("size_delta", [0, 1])
async def test_inline_boundary_and_config_limit(
    plugin: MusicPlugin, cdn: AsyncMock, monkeypatch: pytest.MonkeyPatch, size_delta: int,
) -> None:
    monkeypatch.setattr(temporary_audio, "host_attachment_limit_mib", lambda: 1)
    plugin.config.music.cache_max_file_size_mb = 1
    plugin._api.search = AsyncMock(return_value=[_SONG])
    cdn.return_value = httpx.Response(200, content=_MP3 + bytes((1 << 20) + size_delta - len(_MP3)))
    ok, detail, _ = await plugin.handle_music_command(**_command("group", "/点歌 晴天"))
    if size_delta:
        assert not ok and "缓存配置" in detail
        plugin.ctx.call_host_method.assert_not_awaited()
    else:
        assert ok
        plugin.ctx.call_host_method.assert_awaited_once()
        assert plugin.ctx.call_host_method.await_args.kwargs["payload"]["capability"] == "send.custom"


@pytest.mark.asyncio
@pytest.mark.parametrize("canonical", ["20002", "merged-user"])
async def test_private_upload_uses_mapped_session_and_checks_original_peer(
    plugin: MusicPlugin, deliveries: List[Dict[str, Any]], canonical: str,
) -> None:
    command = _command("private", "/点歌 晴天")
    info = command["message"]["message_info"]
    info["additional_config"].update(identity_original_user_id="10003", identity_canonical_user_id=canonical)
    info["user_info"]["user_id"] = command["user_id"] = canonical
    stream = {**_stream("private"), "user_id": canonical}
    plugin.ctx.chat.get_all_streams = AsyncMock(return_value=[stream])
    ok, detail, _ = await plugin.handle_music_command(**command)
    assert ok, detail
    assert len(deliveries) == 1 and deliveries[0]["stream_id"] == "private"
    assert "user_id" not in deliveries[0] and "platform_io_target_user_id" not in deliveries[0]
    assert plugin.ctx.chat.get_all_streams.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mapping", [
    {"identity_original_user_id": "10003"}, {"identity_canonical_user_id": "10003"},
    {"identity_original_user_id": "10003", "identity_canonical_user_id": "20002"},
    {"identity_original_user_id": "10004", "identity_canonical_user_id": "10003"},
    {"identity_original_user_id": "invalid", "identity_canonical_user_id": "10003"},
])
async def test_private_upload_rejects_incomplete_or_conflicting_mapping(
    plugin: MusicPlugin, deliveries: List[Dict[str, Any]], mapping: Dict[str, str],
) -> None:
    command = _command("private", "/点歌 晴天")
    command["message"]["message_info"]["additional_config"].update(mapping)
    ok, detail, _ = await plugin.handle_music_command(**command)
    assert not ok and "无法使用分块" in detail and not deliveries
    plugin.ctx.call_host_method.assert_not_awaited()


@pytest.mark.parametrize(("path", "uri"), [
    (r"C:\A B\#1%\song.mp3", "file:///C:/A%20B/%231%25/song.mp3"),
    ("/A B/#1%/song.mp3", "file:///A%20B/%231%25/song.mp3"),
])
def test_staged_file_uri_uses_remote_platform(path: str, uri: str) -> None:
    audio = temporary_audio.StagedAudioFile("歌曲.mp3", path)
    assert audio.as_attachment() == {"url": uri, "name": "歌曲.mp3"}


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", [
    "temporary", "relayed", "unsupported", "unknown", "compat", "target", "session", "command", "account",
])
async def test_untrusted_target_never_stages_an_attachment(
    plugin: MusicPlugin, deliveries: List[Dict[str, Any]], problem: str,
) -> None:
    command = _command("private", "/点歌 晴天")
    message = command["message"]
    meta = message["message_info"]["additional_config"]
    if problem == "temporary":
        meta["platform_io_temp_group_id"] = "10002"
    elif problem == "relayed":
        meta["relayed_by_plugin"] = "test"
    elif problem == "unsupported":
        meta["client_type"] = "onebot_v11"
    elif problem == "unknown":
        meta["client_type"] = "other"
    elif problem == "compat":
        meta["source_client_type"] = "other"
    elif problem == "target":
        meta["platform_io_target_user_id"] = "10004"
    elif problem == "session":
        message["session_id"] = "other"
    elif problem == "command":
        command["user_id"] = "10004"
    else:
        message["account_id"] = "0"
    ok, detail, _ = await plugin.handle_music_command(**command)
    assert not ok and "无法使用分块" in detail and not deliveries
    plugin.ctx.call_host_method.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["scope", "peer", "duplicate", "switch", "login_denied"])
async def test_ambiguous_or_changed_route_prevents_delivery(
    plugin: MusicPlugin, deliveries: List[Dict[str, Any]], problem: str, tmp_path: Path,
) -> None:
    command = _command("group", "/点歌 晴天")
    stream = _stream("group")
    actions: List[str] = []
    if problem == "scope":
        stream["scope"] = "other"
    elif problem == "peer":
        stream["group_id"] = "10009"
    plugin.ctx.chat.get_all_streams = AsyncMock(return_value=[stream] * (2 if problem == "duplicate" else 1))
    upload = Upload()

    async def call(name: str, **kwargs: Any) -> Dict[str, Any]:
        actions.append(name)
        if name.endswith(".get_login_info"):
            if problem == "login_denied":
                return {"success": False, "error": "access denied"}
            return {"user_id": 10009 if upload.finished else 10001}
        assert name.endswith(".upload_file_stream")
        return await upload.call(kwargs["params"])

    plugin.ctx.api.call = call
    ok, detail, _ = await plugin.handle_music_command(**command)
    assert not ok and not deliveries and not list(tmp_path.iterdir())
    assert not any(name.endswith(".upload_group_file") for name in actions)
    if problem == "switch":
        assert upload.finished and "登录" in detail
    elif problem == "login_denied":
        assert not upload.calls and "登录" in detail
    else:
        assert not actions and "会话" in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["timeout", "missing", "failed", "blocked", "message", "file_only", "zero"])
async def test_staged_file_is_never_resubmitted_after_final_action(
    plugin: MusicPlugin, deliveries: List[Dict[str, Any]], receipt: str, cdn: AsyncMock, caplog: pytest.LogCaptureFixture,
) -> None:
    plugin.config.music.auto_select_first = True
    plugin._api.search.return_value = [_SONG, SongInfo("124", _SONG.name, _SONG.artists, "", "163")]
    plugin._playlist = SimpleNamespace(store=Mock())
    host = plugin.ctx.call_host_method.side_effect

    async def submit(method: str, *, payload: Dict[str, Any], timeout_ms: int | None) -> Dict[str, Any]:
        response = await host(method, payload=payload, timeout_ms=timeout_ms)
        if payload["capability"] == "send.custom":
            if receipt == "timeout":
                raise TimeoutError("private-path")
            if receipt == "missing":
                return {}
            if receipt == "failed":
                return {"success": False, "sent": False, "error": "private-path"}
            if receipt == "blocked":
                return {"success": True, "sent": False}
            if receipt == "file_only":
                return {"success": True, "sent": True, "file_id": "file-1"}
            response["message_id"] = 0 if receipt == "zero" else 42
        return response

    plugin.ctx.call_host_method.side_effect = submit
    ok, detail, _ = await plugin.handle_music_command(**_command("group", "/点歌 晴天"))
    assert len(deliveries) == 1 and cdn.await_count == 1
    if receipt == "message":
        assert ok
        plugin._playlist.store.remember.assert_called_once_with("group", "42", _SONG)
    elif receipt in ("file_only", "zero"):
        assert ok
        plugin._playlist.store.remember.assert_not_called()
    else:
        assert not ok and "未确认" in detail and "private-" not in detail + caplog.text
        plugin._playlist.store.remember.assert_not_called()
