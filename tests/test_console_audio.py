"""用临时目录和离线 HTTP 响应测试音乐控制台播放。"""

from base64 import b64decode
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List
from unittest.mock import AsyncMock

import asyncio
import hashlib
import json
import logging
import re

import httpx
import pytest

from maibot_music_test_target import console_audio
from maibot_music_test_target.console_audio import ConsoleAudio
from maibot_music_test_target.music_models import MusicPlaybackError, SongInfo
from maibot_music_test_target.plugin import MusicConfig

_MP3 = (b"\xff\xfb\x90\x00" + b"\x00" * 413) * 1000
_M4A = b"\x00\x00\x00\x14ftypM4A \x00\x00\x00\x00isom" + b"\x00\x00\x00\x0cmdatmp4a"
_URL = "https://m10.music.126.net/1.mp3?token=private-value"
_SONG = SongInfo("123", "歌曲", "歌手", "专辑", "163")


def fake_cdn(
    monkeypatch: pytest.MonkeyPatch, respond: Callable[[httpx.Request], httpx.Response],
) -> List[httpx.AsyncClient]:
    clients = []
    build = httpx.AsyncClient

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        assert kwargs["trust_env"] is False
        client = build(transport=httpx.MockTransport(respond), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return clients


async def first_chunk(audio: ConsoleAudio, ticket: str) -> Dict[str, Any]:
    async with asyncio.timeout(3):
        while True:
            result = await audio.read(ticket, 0)
            if not result.get("pending"):
                return result
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_playback_is_chunked_and_discarded_between_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="httpx")
    clients = fake_cdn(monkeypatch, lambda request: httpx.Response(200, content=_MP3))
    api = SimpleNamespace(get_song_url=AsyncMock(return_value=_URL))
    audio = ConsoleAudio(tmp_path, MusicConfig(play_mode="card", voice_source="remote"))
    try:
        ticket = (await audio.start(api, _SONG))["ticket"]
        assert re.fullmatch("[a-f0-9]{32}", ticket)
        assert await audio.read(ticket, 0) == {"pending": True}
        assert "error" in await audio.read("../../config.toml", 0)
        assert "error" in await audio.read(ticket, -1)
        assert "error" in await audio.read(ticket, True)
        part = await first_chunk(audio, ticket)
        assert part["mime"] == "audio/mpeg" and part["total"] == len(_MP3)
        assert len(json.dumps(part).encode()) < 512 * 1024
        chunk = b64decode(part["data"])
        assert 0 < len(chunk) <= 360 * 1024
        final = await audio.read(ticket, len(chunk))
        assert chunk + b64decode(final["data"]) == _MP3
        assert await audio.read(ticket, len(chunk)) == final
        assert await audio.read(ticket, 0) == part
        await audio.stop(ticket)
        assert "error" in await audio.read(ticket, 0)
        assert not list(tmp_path.iterdir()) and clients[0].is_closed
        assert "private-value" not in caplog.text
        api.get_song_url.assert_awaited_once_with("123", "163", "", mp3_only=True)
        api.get_song_url.return_value = None
        new_ticket = (await audio.start(api, _SONG))["ticket"]
        assert new_ticket != ticket
        assert "error" in await first_chunk(audio, new_ticket)
        assert len(clients) == 1
    finally:
        await audio.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["qq", "bilibili", "kugou"])
async def test_platform_source_and_format(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = _MP3[:834] if platform == "qq" else _M4A
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert "cookie" not in request.headers
        calls.append(request.url.host)
        if request.url.host == "primary.bilivideo.com":
            return httpx.Response(403)
        return httpx.Response(200, content=body)

    clients = fake_cdn(monkeypatch, respond)
    song_id = {"qq": "mid", "bilibili": "BV1GJ411x7h7:2", "kugou": "mixsong:123"}[platform]
    song = SongInfo(song_id, "歌曲", "", "", platform)
    api = SimpleNamespace(
        get_song_url=AsyncMock(return_value="https://ws.stream.qqmusic.qq.com/test.mp3"),
        get_qq_song_detail=AsyncMock(return_value=SimpleNamespace(media_id="media-mid")),
        get_bilibili_audio_urls=AsyncMock(return_value=[
            "https://primary.bilivideo.com/1.m4s", "https://backup.bilivideo.cn/1.m4s",
        ]),
        get_kugou_audio=AsyncMock(return_value=SimpleNamespace(
            url="https://audio.kugou.com/song.m4a",
            song_id=hashlib.md5(body, usedforsecurity=False).hexdigest() + ":1",
        )),
    )
    audio = ConsoleAudio(tmp_path, MusicConfig())
    try:
        ticket = (await audio.start(api, song))["ticket"]
        result = await first_chunk(audio, ticket)
        assert result["mime"] == ("audio/mpeg" if platform == "qq" else "audio/mp4")
        assert b64decode(result["data"]) == body
        if platform == "qq":
            api.get_qq_song_detail.assert_awaited_once_with("mid")
            api.get_song_url.assert_awaited_once_with("mid", "qq", "media-mid", mp3_only=True)
        elif platform == "bilibili":
            assert calls == ["primary.bilivideo.com", "backup.bilivideo.cn"]
        else:
            api.get_kugou_audio.assert_awaited_once_with("mixsong:123")
        assert await audio.read(ticket, 0) == result
        await audio.stop(ticket)
        assert clients[0].is_closed and not list(tmp_path.iterdir())
    finally:
        await audio.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["foreign", "redirect", "denied", "timeout", "oversize", "invalid", "crash"])
async def test_failed_playback_does_not_leak_urls_or_leave_files(
    failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    requests = []
    foreign = "https://music.126.net.example.org/private-value"

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if failure == "redirect":
            return httpx.Response(302, headers={"location": foreign})
        if failure == "oversize":
            return httpx.Response(200, headers={"content-length": "1048577"}, content=_MP3)
        return httpx.Response(200, content=b"private-value")

    clients = fake_cdn(monkeypatch, respond)
    api = SimpleNamespace(get_song_url=AsyncMock(return_value=foreign if failure == "foreign" else _URL))
    errors = {"denied": MusicPlaybackError, "timeout": TimeoutError, "crash": RuntimeError}
    if failure in errors:
        api.get_song_url.side_effect = errors[failure]("private-value")
    audio = ConsoleAudio(tmp_path, MusicConfig(cache_max_file_size_mb=1))
    try:
        ticket = (await audio.start(api, _SONG))["ticket"]
        result = await first_chunk(audio, ticket)
        assert result["error"] and "private-value" not in str(result) + caplog.text
        assert await audio.read(ticket, 0) == result
        await audio.stop(ticket)
        assert all(item.url.host == "m10.music.126.net" for item in requests)
        assert all(client.is_closed for client in clients)
        assert not list(tmp_path.iterdir())
    finally:
        await audio.close()


@pytest.mark.asyncio
async def test_limit_cancel_and_idle_expiration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(console_audio, "_IDLE_SECONDS", 0.1)
    cancelled = asyncio.Event()

    async def wait(*args: Any, **kwargs: Any) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    api = SimpleNamespace(get_song_url=AsyncMock(side_effect=wait))
    audio = ConsoleAudio(tmp_path, MusicConfig())
    try:
        assert "error" in await audio.start(api, SongInfo("../secret", "", "", "", "163"))
        ticket = (await audio.start(api, _SONG))["ticket"]
        abandoned = (await audio.start(api, _SONG))["ticket"]
        assert "error" in await audio.start(api, _SONG)
        await asyncio.sleep(0)
        await asyncio.gather(audio.stop(ticket), audio.stop(ticket))
        assert cancelled.is_set()
        cancelled.clear()
        await asyncio.wait_for(cancelled.wait(), timeout=1)
        assert "error" in await audio.read(abandoned, 0)
        assert "ticket" in await audio.start(api, _SONG)
    finally:
        await audio.close()
    assert "error" in await audio.start(api, _SONG)
    assert not audio._jobs


@pytest.mark.asyncio
async def test_close_releases_partially_transferred_audio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cdn(monkeypatch, lambda request: httpx.Response(200, content=_MP3))
    api = SimpleNamespace(get_song_url=AsyncMock(return_value=_URL))
    audio = ConsoleAudio(tmp_path, MusicConfig())
    ticket = (await audio.start(api, _SONG))["ticket"]
    try:
        assert "data" in await first_chunk(audio, ticket)
        assert list(tmp_path.iterdir())
    finally:
        await audio.close()
    assert not list(tmp_path.iterdir()) and not audio._jobs
