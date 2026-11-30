from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, List
from unittest.mock import AsyncMock, Mock

import json

import httpx
import pytest

from maibot_music_test_target.music_models import SongInfo
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig


_SIGN_URL = "https://signer.test/music/card"
_SONG = SongInfo("QQ123", '歌曲 ["示例"]', "歌手", "专辑", "qq", album_mid="album123")
_SOURCE = {
    "type": "custom",
    "url": "https://y.qq.com/n/ryqq/songDetail/QQ123",
    "audio": "https://music.test/QQ123.m4a?vkey=test-media-token",
    "title": _SONG.name,
    "image": "https://y.qq.com/music/photo_new/T002R300x300M000album123.jpg",
    "content": _SONG.artists,
}
_ARK = json.dumps({
    "app": "com.tencent.structmsg",
    "view": "music",
    "config": {"token": "offline-ark-token"},
    "meta": {"music": {"title": _SONG.name, "musicUrl": _SOURCE["audio"]}},
}, ensure_ascii=False, indent=2)


def test_signing_settings_move_out_of_qq_in_webui_and_config() -> None:
    plugin = MusicPlugin()
    sections = plugin.build_config_schema()["sections"]
    assert set(sections["qq"]["fields"]) == {"uin", "qqmusic_key"}
    assert sections["card_sign"]["title"] == "卡片签名"
    assert sections["card_sign"]["fields"]["token"]["input_type"] == "password"

    legacy_config = {
        "plugin": {"config_version": "1.10.0"},
        "qq": {"uin": "10001", "card_sign_url": _SIGN_URL, "card_sign_token": "old-token"},
    }
    migrated, changed = plugin.normalize_plugin_config(legacy_config)
    assert changed
    assert migrated["card_sign"] == {"url": _SIGN_URL, "token": "old-token", "sign_link_cards": False}
    assert migrated["qq"] == {"uin": "10001", "qqmusic_key": ""}
    assert "card_sign" not in legacy_config

    current_url = "https://new-signer.test/cards"
    current, _ = plugin.normalize_plugin_config({**legacy_config, "card_sign": {"url": current_url}})
    assert current["card_sign"] == {"url": current_url, "token": "", "sign_link_cards": False}


@asynccontextmanager
async def _card_plugin(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    sign_url: str = _SIGN_URL,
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
    config.card_sign.url = sign_url
    config.card_sign.token = "signer-token"
    config.napcat.http_url = "https://onebot.test"
    config.napcat.http_token = "onebot-token"
    plugin._plugin_config_instance = config
    plugin._ctx = SimpleNamespace(send=SimpleNamespace(text=AsyncMock(), custom=AsyncMock()), logger=Mock())
    plugin._qq_direct_targets["stream"] = {"group_id": "12345"}
    api = plugin._get_api()
    api.qq_music_card = AsyncMock(return_value=dict(_SOURCE))
    try:
        yield plugin
    finally:
        await plugin._close_http_clients()


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_qq_music_card_signs_then_sends_raw_ark(monkeypatch: pytest.MonkeyPatch, private: bool) -> None:
    requests: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "signer.test":
            return httpx.Response(200, text=json.dumps(_ARK) if private else _ARK)
        return httpx.Response(200, json={"status": "ok", "retcode": 0})

    target_key = "user_id" if private else "group_id"
    async with _card_plugin(monkeypatch, handler) as plugin:
        plugin._qq_direct_targets["stream"] = {target_key: "12345"}
        assert await plugin._send_song(_SONG, "stream")
        plugin.ctx.send.custom.assert_not_awaited()
        plugin.ctx.send.text.assert_not_awaited()

    sign_request, send_request = requests
    assert str(sign_request.url) == _SIGN_URL
    assert sign_request.method == "POST"
    assert sign_request.headers["Authorization"] == "Bearer signer-token"
    assert "Cookie" not in sign_request.headers
    source = dict(_SOURCE)
    source["singer"] = source.pop("content")
    assert json.loads(sign_request.content) == source
    assert send_request.url.host == "onebot.test"
    assert send_request.url.path == ("/send_private_msg" if private else "/send_group_msg")
    assert send_request.headers["Authorization"] == "Bearer onebot-token"
    assert json.loads(send_request.content) == {
        target_key: 12345,
        "message": [{"type": "json", "data": {"data": _ARK}}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "content_type", "expected"), [
    (200, "audio/mpeg", True),
    (404, "audio/mpeg", False),
    (200, "text/html", False),
])
async def test_netease_music_card_uses_shared_signer_for_playable_audio(
    monkeypatch: pytest.MonkeyPatch, status: int, content_type: str, expected: bool,
) -> None:
    requests: List[httpx.Request] = []
    cover = "https://images.test/album.jpg"
    audio = "https://cdn.test/song.mp3"
    netease_ark = json.dumps({
        **json.loads(_ARK), "meta": {"music": {"title": "网易云歌曲", "musicUrl": audio}},
    }, ensure_ascii=False, indent=2)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/song/detail/":
            assert request.url.params["ids"] == "[123]"
            assert "MUSIC_U=netease-cookie-token" in request.headers["Cookie"]
            return httpx.Response(200, json={"code": 200, "songs": [{
                "name": "网易云歌曲", "artists": [{"name": "歌手"}], "album": {"picUrl": cover},
            }]})
        if request.url.path == "/eapi/api/song/enhance/player/url":
            return httpx.Response(200, json={"code": 200, "data": [{"url": audio}]})
        if request.url.host == "cdn.test":
            assert request.method == "HEAD"
            return httpx.Response(status, headers={"Content-Type": content_type})
        if request.url.host == "signer.test":
            return httpx.Response(200, text=netease_ark)
        assert request.url.host == "onebot.test"
        return httpx.Response(200, json={"retcode": 0})

    async with _card_plugin(monkeypatch, handler) as plugin:
        sent = await plugin._send_song(SongInfo("123", "", "", "", "163"), "stream")
        assert sent is expected
        plugin.ctx.send.custom.assert_not_awaited()
        if expected:
            plugin.ctx.send.text.assert_not_awaited()
        else:
            assert "没有可用的播放地址" in plugin.ctx.send.text.await_args.args[0]

    assert [request.url.host for request in requests[:3]] == ["music.163.com", "interface.music.163.com", "cdn.test"]
    if not expected:
        assert len(requests) == 3
        return
    sign_request, send_request = requests[3:]
    assert str(sign_request.url) == _SIGN_URL
    assert sign_request.headers["Authorization"] == "Bearer signer-token"
    assert "Cookie" not in sign_request.headers
    assert json.loads(sign_request.content) == {
        "type": "custom", "url": "https://music.163.com/song?id=123", "audio": audio,
        "title": "网易云歌曲", "image": cover, "singer": "歌手",
    }
    assert json.loads(send_request.content)["message"] == [{"type": "json", "data": {"data": netease_ark}}]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sign_link_cards", "status", "expected"), [
    (False, 200, True),
    (True, 200, True),
    (True, 422, False),
])
async def test_link_card_can_use_shared_signer_without_fetching_audio(
    monkeypatch: pytest.MonkeyPatch, sign_link_cards: bool, status: int, expected: bool,
) -> None:
    requests: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "signer.test":
            payload = json.loads(request.content)
            assert payload["type"] == "ark"
            assert payload["ark"]["view"] == "news"
            assert payload["ark"]["meta"]["news"]["jumpUrl"] == "https://www.bilibili.com/video/BV1xx411c7mD/?p=2"
            signed = {**payload["ark"], "config": {"token": "link-ark-token"}}
            return httpx.Response(status, text=json.dumps(signed, ensure_ascii=False, indent=2))
        assert request.url.host == "onebot.test"
        return httpx.Response(200, json={"retcode": 0})

    async with _card_plugin(monkeypatch, handler) as plugin:
        plugin.config.music.play_mode = "link_card"
        plugin.config.card_sign.sign_link_cards = sign_link_cards
        song = SongInfo("BV1xx411c7mD:2", "B 站投稿", "UP 主", "", "bilibili")
        assert await plugin._send_song(song, "stream") is expected
        plugin.ctx.send.custom.assert_not_awaited()
        if not expected:
            assert "卡片签名服务返回 HTTP 422" in plugin.ctx.send.text.await_args.args[0]

    assert [request.url.host for request in requests] == (
        (["signer.test"] if sign_link_cards else []) + (["onebot.test"] if expected else [])
    )
    if expected:
        raw_ark = json.loads(requests[-1].content)["message"][0]["data"]["data"]
        ark = json.loads(raw_ark)
        assert ark["view"] == "news"
        if sign_link_cards:
            assert raw_ark == json.dumps({
                **json.loads(requests[0].content)["ark"], "config": {"token": "link-ark-token"},
            }, ensure_ascii=False, indent=2)
        else:
            assert "config" not in ark


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body", "reason"), [
    (302, "", "HTTP 302"),
    (502, "vkey=test-media-token", "HTTP 502"),
    (200, "<html>bad response</html>", "未返回有效 JSON"),
    (200, '{"app":"com.tencent.structmsg","view":"music","meta":{"music":{}}}', "未返回带签名 token"),
])
async def test_qq_music_card_rejects_signer_failure(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str, reason: str,
) -> None:
    requests: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        headers = {"Location": "https://redirect.test/cards"} if status == 302 else {}
        return httpx.Response(status, text=body, headers=headers)

    async with _card_plugin(monkeypatch, handler) as plugin:
        assert not await plugin._send_song(_SONG, "stream")
        plugin.ctx.send.custom.assert_not_awaited()
        assert reason in plugin.ctx.send.text.await_args.args[0]
        assert "test-media-token" not in str(plugin.ctx.logger.warning.call_args)
    assert [request.url.host for request in requests] == ["signer.test"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sign_url", "source", "reason"), [
    ("", _SOURCE, "[card_sign].url"),
    ("file:///ignored", _SOURCE, "HTTP(S) 地址"),
    (_SIGN_URL, None, "缺少生成卡片所需的标题或封面"),
    (_SIGN_URL, {**_SOURCE, "audio": ""}, "没有可用的播放地址"),
])
async def test_qq_music_card_does_not_sign_without_valid_inputs(
    monkeypatch: pytest.MonkeyPatch, sign_url: str, source: dict[str, str] | None, reason: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"unexpected HTTP request: {request.url.host}")

    async with _card_plugin(monkeypatch, handler, sign_url=sign_url) as plugin:
        plugin._get_api().qq_music_card.return_value = source
        assert not await plugin._send_song(_SONG, "stream")
        plugin.ctx.send.custom.assert_not_awaited()
        assert reason in plugin.ctx.send.text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("silent", [False, True])
async def test_qq_music_card_onebot_rejection_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, silent: bool,
) -> None:
    requests: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "signer.test":
            return httpx.Response(200, text=_ARK)
        return httpx.Response(200, json={"status": "failed", "retcode": 100, "wording": _ARK})

    async with _card_plugin(monkeypatch, handler) as plugin:
        assert not await plugin._send_song(_SONG, "stream", silent=silent)
        plugin.ctx.send.custom.assert_not_awaited()
        if silent:
            plugin.ctx.send.text.assert_not_awaited()
        else:
            assert "OneBot 未确认发送成功" in plugin.ctx.send.text.await_args.args[0]
    assert [request.url.host for request in requests] == ["signer.test", "onebot.test"]
    assert "offline-ark-token" not in caplog.text


@pytest.mark.asyncio
async def test_card_signer_is_recreated_on_config_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=_ARK)

    async with _card_plugin(monkeypatch, handler) as plugin:
        old_signer = plugin._get_card_signer()
        await old_signer.sign({"type": "custom"})
        plugin.config.card_sign.url = "https://new-signer.test/cards"
        plugin.config.card_sign.token = "new-token"
        await plugin.on_config_update("self", {}, "1.11.0")
        assert old_signer._client.is_closed
        await plugin._get_card_signer().sign({"type": "custom"})

    assert [request.url.host for request in requests] == ["signer.test", "new-signer.test"]
    assert [request.headers["Authorization"] for request in requests] == ["Bearer signer-token", "Bearer new-token"]
