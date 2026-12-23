"""离线验证从平台取源到适配器接收音频附件的完整流程。"""

from base64 import b64decode
from maibot_sdk.context import PluginContext, PluginPaths
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, Mock

import asyncio
import hashlib
import logging
import re

import httpx
import pytest

from maibot_music_test_target.music_models import BilibiliAccessError, SongInfo
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig

_MP3 = (b"\xff\xfb\x90\x00" + b"\x00" * 413) * 2
_M4A = b"\x00\x00\x00\x14ftypM4A \x00\x00\x00\x00isom" + b"\x00\x00\x00\x0cmdatmp4a"
_SONG = SongInfo("123", "晴天", "周杰伦", "叶惠美", "163")
_URL = "https://m10.music.126.net/song.mp3?token=private-url"


@pytest.fixture
def plugin(tmp_path: Path) -> MusicPlugin:
    music = MusicPlugin()
    music._plugin_config_instance = MusicPluginConfig.model_validate({
        "music": {"play_mode": "file", "voice_source": "remote", "platform_priority": ["163"]},
        "netease": {"MUSIC_U": "private-cookie"},
        "kugou": {"KuGoo": "private-cookie"},
    })
    music._ctx = PluginContext(
        "github.pan-ice.music", paths=PluginPaths(runtime_dir=tmp_path, data_dir=tmp_path),
    )
    music._ctx.call_host_method = AsyncMock(return_value={"success": True, "sent": True})
    music._ctx.send.text = AsyncMock(return_value=True)
    music._api = SimpleNamespace(get_song_url=AsyncMock(return_value=_URL))
    return music


@pytest.fixture
def cdn(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    client = httpx.AsyncClient
    respond = AsyncMock(return_value=httpx.Response(200, content=_MP3))

    def build(**kwargs: Any) -> httpx.AsyncClient:
        return client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", build)
    return respond


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "song_id", "extension"), [
    ("163", "123", "mp3"), ("qq", "mid", "mp3"), ("kugou", "mixsong:123", "m4a"), ("bilibili", "BV1GJ411x7h7:2", "m4a"),
])
async def test_send_validated_audio_unchanged(
    platform: str, song_id: str, extension: str, plugin: MusicPlugin, cdn: AsyncMock, tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="httpx")
    song = SongInfo(song_id, "晴天", "周杰伦", "叶惠美", platform)
    body = _MP3 if extension == "mp3" else _M4A
    cdn.return_value = httpx.Response(200, content=body)
    if platform == "bilibili":
        plugin.config.music.play_mode = "card"
        plugin.config.bilibili.output_mode = "file"
        plugin._api.get_bilibili_audio_urls = AsyncMock(return_value=["https://cdn.bilivideo.com/2.m4s"])
    elif platform == "kugou":
        plugin._api.get_kugou_audio = AsyncMock(return_value=SimpleNamespace(
            url="https://audio.kugou.com/song.m4a", song_id=hashlib.md5(body, usedforsecurity=False).hexdigest() + ":1",
        ))
    elif platform == "qq":
        plugin._api.get_qq_song_detail = AsyncMock(return_value=SimpleNamespace(media_id="media-mid"))
        plugin._api.get_song_url.return_value = "https://ws.stream.qqmusic.qq.com/song.mp3?token=private-url"

    assert await plugin._send_song(song, "group")
    plugin.ctx.call_host_method.assert_awaited_once()
    request = plugin.ctx.call_host_method.await_args.kwargs["payload"]
    assert request["capability"] == "send.custom"
    args = request["args"]
    assert (args["message_type"], args["stream_id"], args["storage_message"]) == ("file", "group", False)
    assert "data" not in args  # RPC 中不能重复携带整份附件。
    data = args["content"]
    assert set(data) == {"url", "name"} and data["name"] == f"晴天 - 周杰伦.{extension}"
    assert data["url"].startswith("base64://")
    assert b64decode(data["url"].removeprefix("base64://"), validate=True) == body
    assert "cookie" not in cdn.await_args.args[0].headers
    assert "private-" not in str(data) + caplog.text
    if platform == "163":
        plugin._api.get_song_url.assert_awaited_once_with("123", "163", "", mp3_only=True, full_track_only=True)
    elif platform == "qq":
        assert plugin._api.get_song_url.await_args.args[2] == "media-mid"
    plugin.ctx.send.text.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_filename_and_playlist_receipt(plugin: MusicPlugin, cdn: AsyncMock) -> None:
    song = SongInfo("123", '../曲名\\:*?"<>|\r\n' + "长" * 150, "歌手", "", "163")
    plugin._playlist = SimpleNamespace(store=Mock())
    plugin.ctx.call_host_method.return_value = {"success": True, "sent": True, "message_id": "message-id"}
    assert await plugin._send_song(song, "private")
    args = plugin.ctx.call_host_method.await_args.kwargs["payload"]["args"]
    name = args["content"]["name"]
    assert name.endswith(".mp3") and len(name.encode()) <= 255 and not re.search(r'[\\/:*?"<>|\x00-\x1f]', name)
    assert args["return_details"] is True
    plugin._playlist.store.remember.assert_called_once_with("private", "message-id", song)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["denied", "missing_login", "invalid", "partial", "offline", "no_url"])
async def test_unavailable_file_is_not_sent(
    failure: str, plugin: MusicPlugin, cdn: AsyncMock, tmp_path: Path,
) -> None:
    song = _SONG
    if failure == "denied":
        song = SongInfo("av1", "充电专属", "", "", "bilibili")
        plugin._api.get_bilibili_audio_urls = AsyncMock(side_effect=BilibiliAccessError("当前账号无权观看"))
    elif failure == "missing_login":
        song = SongInfo("mixsong:123", "晴天", "周杰伦", "", "kugou")
        plugin.config.kugou.KuGoo = ""
    elif failure == "invalid":
        cdn.return_value = httpx.Response(200, content=b"<html>login</html>")
    elif failure == "partial":
        # 网易云返回的前两帧能通过 MP3 格式检查，但不是完整音轨。
        cdn.return_value = httpx.Response(
            206, headers={"content-range": f"bytes 0-{len(_MP3) - 1}/{2 * len(_MP3)}"}, content=_MP3,
        )
    elif failure == "offline":
        cdn.side_effect = httpx.ConnectError(_URL)
    else:
        plugin._api.get_song_url.return_value = None
    assert not await plugin._send_song(song, "group")
    plugin.ctx.call_host_method.assert_not_awaited()
    plugin.ctx.send.text.assert_awaited_once()
    assert "private-" not in str(plugin.ctx.send.text.await_args)
    if failure == "missing_login":
        assert "KuGoo" in plugin.ctx.send.text.await_args.args[0]
    if failure in {"denied", "missing_login", "no_url"}:
        cdn.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize(("host", "single", "total", "limit"), [
    ("1.3.6", 50, 100, 11), ("1.4.5", 50, 100, 11), ("1.4.6", 50, 100, 23),
    ("1.5.0", 50, 100, 23), ("1.5.0", 1, 50, 1), ("1.3.6", 50, 2, 2),
    ("", 50, 100, 11), ("unknown", 50, 100, 11),
])
async def test_file_size_checks_before_reading_body(
    host: str, single: int, total: int, limit: int, plugin: MusicPlugin, cdn: AsyncMock,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAIBOT_HOST_VERSION", host)
    read = asyncio.Event()

    async def content() -> AsyncIterator[bytes]:
        read.set()
        yield _MP3

    plugin.config.music.cache_max_file_size_mb = single
    plugin.config.music.cache_max_size_mb = total
    cdn.return_value = httpx.Response(200, headers={"content-length": str((limit << 20) + 1)}, content=content())
    assert not await plugin._send_song(_SONG, "group")
    cdn.assert_awaited_once()
    assert not read.is_set() and not list(tmp_path.iterdir())
    plugin.ctx.call_host_method.assert_not_awaited()
    reason = plugin.ctx.send.text.await_args.args[0]
    assert f"上限 {limit} MiB" in reason
    assert ("MaiBot" if limit < min(single, total) else "缓存配置") in reason


@pytest.mark.asyncio
async def test_legacy_host_skips_oversized_track_before_sending(
    plugin: MusicPlugin, cdn: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAIBOT_HOST_VERSION", "1.4.5")
    plugin.config.music.auto_select_first = True
    alternate = SongInfo("124", _SONG.name, _SONG.artists, "", "163")
    plugin._api.search = AsyncMock(return_value=[_SONG, alternate])
    cdn.side_effect = [
        httpx.Response(200, content=_MP3 * ((13 << 20) // len(_MP3))),
        httpx.Response(200, content=_MP3),
    ]
    sent, _ = await plugin._do_search_and_send(_SONG.name, stream_id="group")
    assert sent and cdn.await_count == 2
    plugin.ctx.call_host_method.assert_awaited_once()
    plugin.ctx.send.text.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_file_download_releases_temporary_audio(plugin: MusicPlugin, cdn: AsyncMock, tmp_path: Path) -> None:
    writing = asyncio.Event()

    async def content() -> AsyncIterator[bytes]:
        yield _MP3 * 100
        writing.set()
        await asyncio.Event().wait()

    cdn.return_value = httpx.Response(200, content=content())
    task = asyncio.create_task(plugin._send_song(_SONG, "group"))
    try:
        await asyncio.wait_for(writing.wait(), 3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and not list(tmp_path.iterdir())
    assert plugin._active_media_sends == 0
    plugin.ctx.call_host_method.assert_not_awaited()
    plugin.ctx.send.text.assert_not_awaited()


@pytest.mark.asyncio
async def test_share_link_uses_file_without_shared_cache(
    plugin: MusicPlugin, cdn: AsyncMock, tmp_path: Path,
) -> None:
    plugin.config.music.voice_source = "local"
    plugin.config.music.cache_storage_dir = str(tmp_path / "shared")
    plugin.config.bilibili.output_mode = "file"
    try:
        await plugin._start_audio_cache()
        assert plugin._audio_cache is None
        result = await plugin.handle_music_url_parse(message={
            "session_id": "group", "processed_plain_text": "https://music.163.com/song?id=123",
        })
        assert result == {"action": "abort"}
        args = plugin.ctx.call_host_method.await_args.kwargs["payload"]["args"]
        assert args["message_type"] == "file" and args["content"]["name"] == "网易云音乐 123.mp3"
        assert not list(tmp_path.iterdir())
    finally:
        await plugin._stop_audio_cache()


@pytest.mark.asyncio
async def test_manual_choice_reports_unconfirmed_file_once(plugin: MusicPlugin, cdn: AsyncMock) -> None:
    plugin._api.search = AsyncMock(return_value=[_SONG, SongInfo("124", "花海", "周杰伦", "", "163")])
    assert (await plugin.handle_music_command(stream_id="group", text="/点歌 周杰伦"))[0]
    plugin.ctx.send.text.reset_mock()
    plugin.ctx.call_host_method.return_value = {"success": True, "sent": False}
    sent, reason, _ = await plugin.handle_select_command(stream_id="group", text="/选歌 2")
    assert not sent and "未确认" in reason
    plugin.ctx.send.text.assert_awaited_once_with(reason, "group")
    plugin.ctx.call_host_method.assert_awaited_once()
    args = plugin.ctx.call_host_method.await_args.kwargs["payload"]["args"]
    assert args["content"]["name"] == "花海 - 周杰伦.mp3"


@pytest.mark.asyncio
async def test_source_failure_before_upload_can_switch_to_another_recording(plugin: MusicPlugin, cdn: AsyncMock) -> None:
    alternate = SongInfo("124", _SONG.name, _SONG.artists, "", "163")
    plugin.config.music.auto_select_first = True
    plugin._api.search = AsyncMock(return_value=[_SONG, alternate])
    plugin._api.get_song_url.side_effect = [None, _URL]

    sent, receipt = await plugin._do_search_and_send("晴天", stream_id="group")
    assert sent and "音频文件" in receipt
    assert [call.args[0] for call in plugin._api.get_song_url.await_args_list] == ["123", "124"]
    plugin.ctx.call_host_method.assert_awaited_once()
    plugin.ctx.send.text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "error"), [
    ("163", None), ("163", TimeoutError()), ("163", RuntimeError("private-error")), ("bilibili", None),
])
async def test_unconfirmed_upload_does_not_send_a_second_file(
    platform: str, error: Exception | None, plugin: MusicPlugin, cdn: AsyncMock, tmp_path: Path,
) -> None:
    plugin.config.music.auto_select_first = True
    if platform == "bilibili":
        # 无歌手的视频还可按原关键词切换到下一平台，未确认投递时也应停止。
        plugin.config.music.platform_priority = ["bilibili", "163"]
        video = SongInfo("av1", "晴天", "", "", "bilibili")
        plugin._api.search = AsyncMock(side_effect=[[video], [_SONG]])
        plugin._api.get_bilibili_denied_ids = AsyncMock(return_value=set())
        plugin._api.get_bilibili_audio_urls = AsyncMock(return_value=["https://cdn.bilivideo.com/1.m4s"])
        cdn.side_effect = [httpx.Response(200, content=_M4A), httpx.Response(200, content=_MP3)]
    else:
        alternate = SongInfo("124", _SONG.name, _SONG.artists, "", "163")
        plugin._api.search = AsyncMock(return_value=[_SONG, alternate])
    plugin.ctx.call_host_method.return_value = {"success": False, "sent": False}
    plugin.ctx.call_host_method.side_effect = error
    sent, reason = await plugin._do_search_and_send("晴天", stream_id="group")
    assert not sent and "未确认" in reason and "private-" not in reason
    plugin.ctx.call_host_method.assert_awaited_once()
    plugin._api.search.assert_awaited_once()
    assert not list(tmp_path.iterdir())
