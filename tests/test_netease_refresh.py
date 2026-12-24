from pathlib import Path
from types import SimpleNamespace
from typing import Awaitable, Callable
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs

import asyncio
import time

import httpx
import pytest

from maibot_music_test_target import credential_refresh, music_api
from maibot_music_test_target.credential_refresh import CredentialStore
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig

_CONFIGURED = {"MUSIC_U": "configured-cookie", "__csrf": "configured-csrf"}
_RENEWED = {"MUSIC_U": "renewed-cookie", "__csrf": "renewed-csrf"}
_REFRESH_PATH = "/eapi/login/token/refresh"


def install_transport(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]],
) -> None:
    async_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def build(**options: object) -> httpx.AsyncClient:
        assert options.get("trust_env") is False
        return async_client(transport=transport, **options)

    monkeypatch.setattr(music_api.httpx, "AsyncClient", build)


@pytest.mark.asyncio
async def test_renewed_cookie_is_used_for_requests_and_restored_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    refresh_requested = asyncio.Event()
    refresh_count = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_count
        if request.url.path == _REFRESH_PATH:
            refresh_count += 1
            assert request.method == "POST"
            assert request.url.scheme == "https" and request.url.host == "music.163.com" and not request.url.query
            assert "MUSIC_U=configured-cookie" in request.headers["Cookie"]
            assert "__csrf=configured-csrf" in request.headers["Cookie"]
            expected = music_api._eapi_encrypt("/api/login/token/refresh", {
                "cookieToken": _CONFIGURED["MUSIC_U"], "csrf_token": _CONFIGURED["__csrf"],
            })
            assert parse_qs(request.content.decode()) == {"params": [expected]}
            refresh_requested.set()
            return httpx.Response(200, json={"code": 200}, headers=[
                ("Set-Cookie", "MUSIC_U=renewed-cookie; Path=/; Secure; HttpOnly"),
                ("Set-Cookie", "__csrf=renewed-csrf; Domain=.music.163.com; Path=/; Secure"),
            ])

        assert request.url.host in {"music.163.com", "interface.music.163.com"}
        assert "MUSIC_U=renewed-cookie" in request.headers["Cookie"]
        assert "__csrf=renewed-csrf" in request.headers["Cookie"]
        if request.url.path == "/api/search/get/web":
            return httpx.Response(200, json={"code": 200, "result": {}})
        assert request.url.path == "/eapi/api/song/enhance/player/url"
        expected = music_api._eapi_encrypt("/api/song/enhance/player/url", {
            "ids": "[123]", "br": 320000, "csrf_token": "renewed-csrf",
        })
        assert parse_qs(request.content.decode()) == {"params": [expected]}
        return httpx.Response(200, json={"code": 200, "data": [{"url": "https://audio.test/123.mp3"}]})

    install_transport(monkeypatch, handle)
    state = tmp_path / "netease-session.json"
    first = music_api.MusicSearchClient(netease_cookie=_CONFIGURED)
    first._netease_client.cookies.set("MUSIC_U", "stale-host-cookie", domain="music.163.com", path="/")
    first._netease_client.cookies.set("NMTID", "device-cookie", domain=".music.163.com", path="/")
    try:
        assert first.refresh_status("163") is None
        await first.start_netease_refresh(state)
        await asyncio.wait_for(refresh_requested.wait(), timeout=2)
        async with asyncio.timeout(2):
            while first.refresh_status("163")["state"] == "checking":
                await asyncio.sleep(0.005)
        status = first.refresh_status("163")
        assert status["state"] == "refreshed"
        assert 0 < status["last_refreshed_at"] <= status["last_checked_at"] < status["next_check_at"]
        assert set(status) == {"state", "message", "last_checked_at", "last_refreshed_at", "next_check_at"}
        assert all(secret not in str(status) for secret in (*_CONFIGURED.values(), *_RENEWED.values(), str(state)))
    finally:
        await first.close()
    assert first.refresh_status("163")["state"] == "stopped"
    assert first.refresh_status("163")["next_check_at"] is None
    assert first._netease_client.cookies.get("MUSIC_U") == _RENEWED["MUSIC_U"]
    assert first._netease_client.cookies.get("NMTID") == "device-cookie"

    restarted = music_api.MusicSearchClient(netease_cookie=_CONFIGURED)
    try:
        await restarted.start_netease_refresh(state)
        restored = restarted.refresh_status("163")
        assert restored["state"] == "scheduled" and restored["last_checked_at"] is None
        assert restored["last_refreshed_at"] == status["last_refreshed_at"]
        assert restored["next_check_at"] == pytest.approx(restored["last_refreshed_at"] + 12 * 3600, abs=1)
        restored["message"] = "修改返回值"
        assert restarted.refresh_status("163")["message"] != restored["message"]
        assert await restarted.search_netease("示例歌曲") == []
        assert await restarted._get_netease_song_url("123", mp3_only=True) == "https://audio.test/123.mp3"
    finally:
        await restarted.close()
    assert refresh_count == 1
    assert _CONFIGURED == {"MUSIC_U": "configured-cookie", "__csrf": "configured-csrf"}
    assert CredentialStore(state, {"MUSIC_U": "new-account-cookie"}, ("MUSIC_U",)).load() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("http_status", "upstream_code", "set_cookie", "message"), [
    (200, 301, "MUSIC_U=do-not-use; Path=/", "请重新登录"),
    (401, 200, "MUSIC_U=do-not-use; Path=/", "请重新登录"),
    (302, 200, "MUSIC_U=do-not-use; Path=/", "HTTP 302"),
    (200, 500, "MUSIC_U=do-not-use; Path=/", "业务码 500"),
    (200, 200, "MUSIC_U=; Path=/; Max-Age=0", "未下发有效的 MUSIC_U"),
    (200, 200, "__csrf=csrf-only; Path=/", "未下发有效的 MUSIC_U"),
])
async def test_failed_refresh_does_not_replace_the_stored_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, http_status: int,
    upstream_code: int, set_cookie: str, message: str,
) -> None:
    refresh_requested = asyncio.Event()

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "music.163.com" and request.url.path == _REFRESH_PATH
        assert "MUSIC_U=renewed-cookie" in request.headers["Cookie"]
        refresh_requested.set()
        return httpx.Response(http_status, json={"code": upstream_code, "message": "secret-from-response"}, headers={
            "Set-Cookie": set_cookie,
            "Location": "https://other.example.test/redirect",
        })

    install_transport(monkeypatch, handle)
    state = tmp_path / "netease-session.json"
    previous = time.time() - 86400
    CredentialStore(state, _CONFIGURED, ("MUSIC_U",)).save(_RENEWED, previous)
    saved = state.read_bytes()
    client = music_api.MusicSearchClient(netease_cookie=_CONFIGURED)
    try:
        await client.start_netease_refresh(state)
        await asyncio.wait_for(refresh_requested.wait(), timeout=2)
        status = client.refresh_status("163")
        assert status["last_refreshed_at"] == previous and status["last_checked_at"] > previous
        if http_status == 401 or upstream_code == 301:
            assert status["state"] == "login_required" and status["next_check_at"] is None
        else:
            assert status["state"] == "retry"
            assert status["next_check_at"] == pytest.approx(status["last_checked_at"] + 3600, abs=1)
        assert all(secret not in str(status) for secret in ("secret-from-response", "do-not-use", "renewed-cookie"))
    finally:
        await client.close()
    assert client._netease_client.cookies.get("MUSIC_U") == _RENEWED["MUSIC_U"]
    assert client._netease_client.cookies.get("__csrf") == _RENEWED["__csrf"]
    assert state.read_bytes() == saved
    assert message in caplog.text
    assert all(secret not in caplog.text for secret in ("renewed-cookie", "secret-from-response", "do-not-use"))


@pytest.mark.asyncio
async def test_refresh_keeps_existing_csrf_when_response_does_not_set_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    refresh_requested = asyncio.Event()

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _REFRESH_PATH
        refresh_requested.set()
        return httpx.Response(200, json={"code": 200}, headers={"Set-Cookie": "MUSIC_U=renewed-cookie; Path=/"})

    install_transport(monkeypatch, handle)
    state = tmp_path / "netease-session.json"
    client = music_api.MusicSearchClient(netease_cookie=_CONFIGURED)
    try:
        await client.start_netease_refresh(state)
        await asyncio.wait_for(refresh_requested.wait(), timeout=2)
    finally:
        await client.close()
    assert client._netease_client.cookies.get("MUSIC_U") == _RENEWED["MUSIC_U"]
    assert client._netease_client.cookies.get("__csrf") == _CONFIGURED["__csrf"]


@pytest.mark.asyncio
async def test_refresh_retries_transient_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    retried = asyncio.Event()
    attempts = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        assert request.url.path == _REFRESH_PATH
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("temporary test timeout", request=request)
        retried.set()
        return httpx.Response(200, json={"code": 200}, headers={"Set-Cookie": "MUSIC_U=renewed-cookie; Path=/"})

    install_transport(monkeypatch, handle)
    monkeypatch.setattr(credential_refresh, "RETRY_SECONDS", 0.01)
    state = tmp_path / "netease-session.json"
    client = music_api.MusicSearchClient(netease_cookie=_CONFIGURED)
    try:
        await client.start_netease_refresh(state)
        await asyncio.wait_for(retried.wait(), timeout=2)
    finally:
        await client.close()
    assert attempts == 2
    assert state.is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("reload_config", [True, False])
async def test_plugin_interrupts_pending_renewal_on_reload_or_unload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reload_config: bool,
) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def slow_request(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _REFRESH_PATH
        started.set()
        try:
            return await asyncio.Future[httpx.Response]()
        finally:
            stopped.set()

    install_transport(monkeypatch, slow_request)
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig.model_validate({"netease": {"MUSIC_U": _CONFIGURED["MUSIC_U"]}})
    plugin._ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path), logger=Mock())
    await plugin.on_load()
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        client = plugin._get_api()
        status = client.refresh_status("163")
        assert status["state"] == "checking" and status["next_check_at"] is None
        assert status["last_checked_at"] is None and status["last_refreshed_at"] is None
        task = client._credential_refreshers["163"]._task
        if reload_config:
            plugin.config.netease.auto_refresh = False
            await asyncio.wait_for(plugin.on_config_update("self", {}, "updated"), timeout=1)
        else:
            await asyncio.wait_for(plugin.on_unload(), timeout=1)
        assert stopped.is_set() and task is not None and task.done()
        assert client._netease_client.is_closed
        assert not (tmp_path / "netease-session.json").exists()
    finally:
        if reload_config:
            await plugin.on_unload()


@pytest.mark.asyncio
async def test_config_reload_ignores_old_cookie_and_disables_previous_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_request(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected request to {request.url.path}")

    install_transport(monkeypatch, unexpected_request)
    state = tmp_path / "netease-session.json"
    CredentialStore(state, _CONFIGURED, ("MUSIC_U",)).save(_RENEWED, time.time())
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig.model_validate({
        "netease": {"MUSIC_U": _CONFIGURED["MUSIC_U"], "csrf_token": _CONFIGURED["__csrf"]},
    })
    plugin._ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path), logger=Mock())
    try:
        await plugin.on_load()
        old_client = plugin._get_api()
        old_task = old_client._credential_refreshers["163"]._task
        assert old_task is not None and not old_task.done()
        assert old_client._netease_client.cookies.get("MUSIC_U") == _RENEWED["MUSIC_U"]

        plugin.config.netease.MUSIC_U = "replacement-cookie"
        plugin.config.netease.auto_refresh = False
        await plugin.on_config_update("self", {}, "updated")
        new_client = plugin._get_api()
        assert old_task.done() and old_client._netease_client.is_closed
        assert not new_client._credential_refreshers
        assert new_client._netease_client.cookies.get("MUSIC_U") == "replacement-cookie"
    finally:
        await plugin.on_unload()


@pytest.mark.asyncio
@pytest.mark.parametrize(("music_u", "auto_refresh", "enabled"), [
    ("configured-cookie", True, True), ("configured-cookie", False, False), ("", True, False),
])
async def test_plugin_only_starts_refresh_for_configured_and_enabled_session(
    tmp_path: Path, music_u: str, auto_refresh: bool, enabled: bool,
) -> None:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig.model_validate({
        "netease": {"MUSIC_U": music_u, "auto_refresh": auto_refresh},
    })
    plugin._ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path), logger=Mock())
    refresh = AsyncMock()
    plugin._get_api = Mock(return_value=SimpleNamespace(start_netease_refresh=refresh))
    try:
        await plugin.on_load()
        if enabled:
            refresh.assert_awaited_once_with(tmp_path / "netease-session.json")
        else:
            plugin._get_api.assert_not_called()
    finally:
        await plugin.on_unload()
