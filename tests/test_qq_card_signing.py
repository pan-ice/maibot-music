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
    config.qq.card_sign_url = sign_url
    config.qq.card_sign_token = "signer-token"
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
        await api.close()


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
@pytest.mark.parametrize(("status", "body", "reason"), [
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
        return httpx.Response(status, text=body)

    async with _card_plugin(monkeypatch, handler) as plugin:
        assert not await plugin._send_song(_SONG, "stream")
        plugin.ctx.send.custom.assert_not_awaited()
        assert reason in plugin.ctx.send.text.await_args.args[0]
        assert "test-media-token" not in str(plugin.ctx.logger.warning.call_args)
    assert [request.url.host for request in requests] == ["signer.test"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sign_url", "source", "reason"), [
    ("", _SOURCE, "[qq].card_sign_url"),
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
