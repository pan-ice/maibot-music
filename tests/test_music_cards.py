from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Dict, List
from unittest.mock import AsyncMock, Mock

import json

import httpx
import pytest

from maibot_music_test_target.music_models import MusicPlatformUnavailable, SongInfo
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig


_SONG = SongInfo("QQ123", '歌曲 ["示例"]', "歌手", "专辑", "qq", album_mid="album123")
_SOURCE = {
    "type": "custom",
    "url": "https://y.qq.com/n/ryqq/songDetail/QQ123",
    "audio": "https://music.test/QQ123.m4a?vkey=test-media-token",
    "title": _SONG.name,
    "image": "https://y.qq.com/music/photo_new/T002R300x300M000album123.jpg",
    "content": _SONG.artists,
}
_KG_HASH = "A" * 32
_KG_AUDIO = "https://sharefs.kugou.com/music/track.mp3?ticket=offline-media-ticket"
_KG_COVER = "https://imge.kugou.com/stdmusic/400/cover.jpg"
_KG_INFO = {
    "status": 1, "errcode": 0, "hash": _KG_HASH, "albumid": 42, "album_audio_id": 120,
    "songName": "示例歌曲", "singerName": "示例歌手", "album_img": "http://imge.kugou.com/stdmusic/{size}/cover.jpg",
    "imgUrl": "https://singerimg.kugou.com/400/artist.jpg", "url": _KG_AUDIO, "is_free_part": 0,
}


def test_legacy_card_settings_migrate_without_plugin_signing() -> None:
    plugin = MusicPlugin()
    sections = plugin.get_webui_config_schema()["sections"]
    assert "card_sign" not in sections
    qq_fields = sections["qq"]["fields"]
    assert set(qq_fields) == {
        "uin", "qqmusic_key", "auto_refresh", "refresh_key", "refresh_token", "openid", "unionid",
        "access_token", "login_type", "expired_at",
    }
    assert all(qq_fields[name]["input_type"] == "password" for name in ("qqmusic_key", "refresh_key", "refresh_token"))
    play_mode = sections["music"]["fields"]["play_mode"]
    assert play_mode["choices"] == ["voice", "card", "file"]
    assert play_mode["i18n"]["zh-CN"] == {"choice:voice": "语音", "choice:card": "卡片", "choice:file": "音频文件"}
    bilibili = sections["bilibili"]["fields"]["output_mode"]
    assert "file" in bilibili["choices"] and bilibili["i18n"]["zh-CN"]["choice:file"] == "音频文件"

    legacy_config = plugin.build_default_config()
    default_qq = legacy_config["qq"].copy()
    legacy_config["plugin"]["config_version"] = "1.23.0"
    legacy_config["music"]["play_mode"] = "link_card"
    legacy_config["card_sign"] = {"url": "https://signer.test/cards", "token": "old-token", "sign_link_cards": True}
    legacy_config["qq"].update(uin="10001", qqmusic_key="offline-cookie", card_sign_token="old-qq-token")
    legacy_config["bilibili"]["output_mode"] = "video"

    migrated, changed = plugin.normalize_plugin_config(legacy_config)

    assert changed
    assert migrated["music"]["play_mode"] == "card"
    assert "card_sign" not in migrated
    assert migrated["qq"] == {**default_qq, "uin": "10001", "qqmusic_key": "offline-cookie"}
    assert migrated["bilibili"]["output_mode"] == "video"


@asynccontextmanager
async def _card_plugin(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    kugou_cookie: str = "offline-kugou-cookie",
) -> AsyncIterator[MusicPlugin]:
    client_class = httpx.AsyncClient

    def build_client(**kwargs: Any) -> httpx.AsyncClient:
        return client_class(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", build_client)
    plugin = MusicPlugin()
    config = MusicPluginConfig()
    config.qq.uin = "10001"
    config.qq.qqmusic_key = "qq-cookie-token"
    config.netease.MUSIC_U = "netease-cookie-token"
    config.kugou.KuGoo = kugou_cookie
    config.napcat.http_url = ""
    plugin._plugin_config_instance = config
    plugin._ctx = SimpleNamespace(send=SimpleNamespace(text=AsyncMock(), custom=AsyncMock(return_value=True)), logger=Mock())
    plugin._get_api().qq_music_card = AsyncMock(return_value={**_SOURCE, "cookie": "not-for-adapters"})
    try:
        yield plugin
    finally:
        await plugin._close_http_clients()


def _unexpected_request(request: httpx.Request) -> httpx.Response:
    pytest.fail(f"不应请求 {request.url.host}")


@pytest.mark.asyncio
async def test_qq_music_card_sends_only_music_fields_to_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _card_plugin(monkeypatch, _unexpected_request) as plugin:
        assert await plugin._send_song(_SONG, "stream")
        plugin.ctx.send.custom.assert_awaited_once_with("music", _SOURCE, "stream", storage_message=False)
        plugin.ctx.send.text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("share_host", [None, "www.kugou.com", "m.kugou.com"], ids=["keyword", "desktop", "mobile"])
async def test_kugou_card_passes_its_own_playable_source_to_adapter(
    monkeypatch: pytest.MonkeyPatch, share_host: str | None,
) -> None:
    hosts: List[str] = []
    share_link = f"https://{share_host}/mixsong/mix120.html" if share_host else None
    jump = ("https://m.kugou.com/mixsong/mix120.html" if share_link
            else f"https://m.kugou.com/play/info?hash={_KG_HASH}&album_id=42")
    audio = _KG_AUDIO.replace(".mp3", ".m4a") if share_link else _KG_AUDIO
    title = "示例歌曲" if share_link else "示例歌曲 (现场)"
    cover = "https://singerimg.kugou.com/400/artist.jpg" if share_link else _KG_COVER

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        hosts.append(host)
        if host == "m.kugou.com":
            assert request.headers["Cookie"] == "KuGoo=offline-kugou-cookie"
            assert dict(request.url.params) == {"cmd": "playInfo", "hash": _KG_HASH, "album_id": "42"}
            return httpx.Response(200, json={**_KG_INFO, "url": audio, "album_img": ""} if share_link else _KG_INFO)
        assert "Cookie" not in request.headers
        if host == "songsearch.kugou.com":
            return httpx.Response(200, json={"status": 1, "data": {"lists": [
                {"FileHash": _KG_HASH, "AlbumID": 42, "SongName": title, "SingerName": "示例歌手"},
            ]}})
        if host == "www.kugou.com":
            rows = [{"hash": _KG_HASH, "album_id": "42", "encode_album_audio_id": "mix120", "mixsongid": 120}]
            return httpx.Response(200, text=f"var dataFromSmarty = {json.dumps(rows)};")
        if host == "sharefs.kugou.com":
            assert request.method == "HEAD" and str(request.url) == audio
            return httpx.Response(200, headers={"Content-Type": "video/mp4" if share_link else "audio/mpeg",
                                               "Content-Length": "4096"})
        return _unexpected_request(request)

    async with _card_plugin(monkeypatch, handler) as plugin:
        if share_link:
            result = await plugin.handle_search_music(query=share_link, music_platform="酷狗", stream_id="stream")
            assert "已发送酷狗音乐可播卡" in result["content"]
        else:
            sent, receipt, _ = await plugin.handle_music_command(stream_id="stream", text=f"/点歌 酷狗 {title}")
            assert sent and "已发送酷狗音乐可播卡" in receipt
        plugin.ctx.send.text.assert_not_awaited()
        plugin.ctx.send.custom.assert_awaited_once_with("music", {
            "type": "custom", "url": jump, "audio": audio, "title": title, "image": cover, "content": "示例歌手",
        }, "stream", storage_message=False)
        plugin._get_api().qq_music_card.assert_not_awaited()
    assert hosts == ["www.kugou.com" if share_link else "songsearch.kugou.com", "m.kugou.com", "sharefs.kugou.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "reason"), [
    ("cookie", "KuGoo"), ("preview", "试听"), ("cover", "封面"),
    ("cdn", "403"), ("not-audio", "音频"), ("empty", "音频"),
])
async def test_kugou_card_does_not_send_a_link_or_an_unplayable_card(
    monkeypatch: pytest.MonkeyPatch, failure: str, reason: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "m.kugou.com" and failure != "cookie":
            media = dict(_KG_INFO)
            if failure == "preview":
                media["is_free_part"] = 1
            elif failure == "cover":
                media.update(album_img="https://elsewhere.test/cover.jpg", imgUrl=None)
            return httpx.Response(200, json=media)
        if request.url.host == "sharefs.kugou.com" and failure in {"cdn", "not-audio", "empty"}:
            assert request.method == "HEAD"
            return httpx.Response(403 if failure == "cdn" else 200, headers={
                "Content-Type": "text/html" if failure == "not-audio" else "audio/mpeg",
                "Content-Length": "0" if failure == "empty" else "4096",
            })
        return _unexpected_request(request)

    async with _card_plugin(monkeypatch, handler, kugou_cookie="" if failure == "cookie" else "offline-kugou-cookie") as plugin:
        song = SongInfo(f"{_KG_HASH}:42", "示例歌曲", "示例歌手", "", "kugou")
        assert not await plugin._send_song(song, "stream")
        plugin.ctx.send.custom.assert_not_awaited()
        plugin.ctx.send.text.assert_awaited_once()
        message = plugin.ctx.send.text.await_args.args[0]
        assert reason in message and "https://" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tool", [False, True], ids=["command-keyword", "tool-link"])
async def test_kugou_card_reports_account_denial_to_the_requester(monkeypatch: pytest.MonkeyPatch, use_tool: bool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "songsearch.kugou.com" and not use_tool:
            return httpx.Response(200, json={"status": 1, "data": {"lists": [
                {"FileHash": _KG_HASH, "AlbumID": 42, "SongName": "示例歌曲", "SingerName": "示例歌手"},
            ]}})
        assert request.url.host == "m.kugou.com"
        return httpx.Response(200, json={"status": 0, "error": "需要付费"})

    async with _card_plugin(monkeypatch, handler) as plugin:
        if use_tool:
            jump = f"https://m.kugou.com/share/song.html?hash={_KG_HASH}&albumid=42"
            result = await plugin.handle_search_music(query=jump, music_platform="酷狗", stream_id="stream")
            assert "需要付费" in result["content"]
            plugin.ctx.send.text.assert_not_awaited()
        else:
            sent, receipt, _ = await plugin.handle_music_command(stream_id="stream", text="/点歌 酷狗 示例歌曲 示例歌手")
            assert not sent and "需要付费" in receipt
            plugin.ctx.send.text.assert_awaited_once_with(receipt, "stream")
        plugin.ctx.send.custom.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "content_type", "trial", "web_full_track", "expected"), [
    (200, "audio/mpeg", None, False, True),
    (404, "audio/mpeg", None, False, False),
    (200, "text/html", None, False, False),
    (200, "audio/mpeg", {"start": 0, "end": 30}, False, False),
    (200, "audio/mpeg", {"start": 0, "end": 30}, True, True),
])
async def test_netease_logged_in_card_sends_only_playable_full_track(
    monkeypatch: pytest.MonkeyPatch, status: int, content_type: str, trial: Dict[str, int] | None,
    web_full_track: bool, expected: bool,
) -> None:
    hosts: List[str] = []
    cover = "https://images.test/album.jpg"
    audio = "https://cdn.test/song.mp3"

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.path == "/api/song/detail/":
            assert request.url.params["ids"] == "[123]"
            assert "MUSIC_U=netease-cookie-token" in request.headers["Cookie"]
            return httpx.Response(200, json={"code": 200, "songs": [{
                "name": "网易云歌曲", "artists": [{"name": "歌手"}], "album": {"picUrl": cover},
            }]})
        if request.url.path in {"/eapi/api/song/enhance/player/url", "/api/song/enhance/player/url"}:
            assert "MUSIC_U=netease-cookie-token" in request.headers["Cookie"]
            trial_info = None if web_full_track and request.url.host == "music.163.com" else trial
            return httpx.Response(200, json={"code": 200, "data": [{"url": audio, "freeTrialInfo": trial_info}]})
        if request.url.host == "cdn.test":
            assert request.method == "HEAD" and "Cookie" not in request.headers
            return httpx.Response(status, headers={"Content-Type": content_type, "Content-Length": "4096"})
        return _unexpected_request(request)

    async with _card_plugin(monkeypatch, handler) as plugin:
        song = SongInfo("123", "", "", "", "163")
        if expected:
            assert await plugin._send_song(song, "stream")
            plugin.ctx.send.custom.assert_awaited_once_with("music", {
                "type": "custom", "url": "https://music.163.com/song?id=123", "audio": audio,
                "title": "网易云歌曲", "image": cover, "content": "歌手",
            }, "stream", storage_message=False)
        else:
            with pytest.raises(MusicPlatformUnavailable, match="没有可用的播放地址"):
                await plugin._send_song(song, "stream", silent=True)
            plugin.ctx.send.custom.assert_not_awaited()

    expected_hosts = ["music.163.com", "interface.music.163.com"]
    if trial:
        expected_hosts.append("music.163.com")
    if trial is None or web_full_track:
        expected_hosts.append("cdn.test")
    assert hosts == expected_hosts


@pytest.mark.asyncio
async def test_bilibili_inheriting_card_mode_sends_the_original_link(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _card_plugin(monkeypatch, _unexpected_request) as plugin:
        song = SongInfo("BV1xx411c7mD:2", "B 站投稿", "UP 主", "", "bilibili")
        plugin.ctx.send.text.return_value = True
        assert await plugin._send_song(song, "stream")
        plugin.ctx.send.text.assert_awaited_once_with(
            f"【B站】{song.display()}\nhttps://www.bilibili.com/video/BV1xx411c7mD/?p=2", "stream",
        )
        plugin.ctx.send.custom.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "reason"), [
    (None, "缺少生成卡片所需的标题或封面"), ({**_SOURCE, "audio": ""}, "没有可用的播放地址"),
])
async def test_qq_music_card_does_not_send_without_valid_inputs(
    monkeypatch: pytest.MonkeyPatch, source: Dict[str, str] | None, reason: str,
) -> None:
    async with _card_plugin(monkeypatch, _unexpected_request) as plugin:
        plugin._get_api().qq_music_card.return_value = source
        assert not await plugin._send_song(_SONG, "stream")
        plugin.ctx.send.custom.assert_not_awaited()
        assert reason in plugin.ctx.send.text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("silent", [False, True])
async def test_qq_music_card_reports_adapter_rejection(monkeypatch: pytest.MonkeyPatch, silent: bool) -> None:
    async with _card_plugin(monkeypatch, _unexpected_request) as plugin:
        plugin.ctx.send.custom.return_value = False
        assert not await plugin._send_song(_SONG, "stream", silent=silent)
        plugin.ctx.send.custom.assert_awaited_once_with("music", _SOURCE, "stream", storage_message=False)
        if silent:
            plugin.ctx.send.text.assert_not_awaited()
        else:
            assert "适配器未确认发送成功" in plugin.ctx.send.text.await_args.args[0]
        assert "test-media-token" not in str(plugin.ctx.logger.warning.call_args)
