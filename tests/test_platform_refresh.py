from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Mapping
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs

import asyncio
import json
import logging
import re
import threading
import time

import httpx
import pytest

from maibot_music_test_target.credential_refresh import (
    CredentialRefresh,
    CredentialRefreshError,
    CredentialStore,
    RefreshUpdate,
    refresh_http_client,
)
from maibot_music_test_target.music_api import MusicSearchClient
from maibot_music_test_target.platform_refresh import refresh_kugou, refresh_qq
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig

_QQ = {
    "uin": "o00012345", "qqmusic_key": "old-qq-music-key", "refresh_key": "old-qq-refresh-key",
    "refresh_token": "old-qq-refresh-token", "openid": "demo-openid", "unionid": "", "access_token": "demo-access",
    "login_type": "2", "expired_at": "30", "str_musicid": "",
}
_BILI = {
    "SESSDATA": "old-bili-session%2C", "bili_jct": "old-bili-csrf",
    "ac_time_value": "old-bili-refresh-token", "DedeUserID": "12345",
}
_KU = {
    "KuGoo": "a_id=1001&KugooID=12345&ct=1&t=old%2Bkg%3D",
    "kg_mid": "test-device", "kg_dfid": "test-dfid",
}


def install_transport(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    async_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def build(**options: object) -> httpx.AsyncClient:
        assert options.get("trust_env") is False
        return async_client(transport=transport, **options)

    monkeypatch.setattr(httpx, "AsyncClient", build)


@pytest.mark.asyncio
async def test_refresh_logging_hides_headers_without_suppressing_other_requests(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="httpcore.http11")
    trace_logger = logging.getLogger("httpcore.http11")
    opened = asyncio.Event()
    finish = asyncio.Event()

    async def renew() -> None:
        async with refresh_http_client({"Cookie": "SESSDATA=old-session"}):
            trace_logger.debug("Set-Cookie: SESSDATA=renewed-private-value")
            opened.set()
            await finish.wait()

    task = asyncio.create_task(renew())
    try:
        await asyncio.wait_for(opened.wait(), timeout=2)
        trace_logger.debug("unrelated request completed")
    finally:
        finish.set()
        await task
    trace_logger.debug("scope ended")
    assert "renewed-private-value" not in caplog.text
    assert "unrelated request completed" in caplog.text and "scope ended" in caplog.text


@pytest.mark.asyncio
async def test_qq_rotation_updates_http_jar_and_search_body_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = asyncio.Event()
    refresh_count = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_count
        assert request.url == httpx.URL("https://u.y.qq.com/cgi-bin/musicu.fcg")
        payload = json.loads(request.content)
        if "req_0" in payload:
            refresh_count += 1
            assert payload["req_0"] == {"module": "music.login.LoginServer", "method": "Login", "param": {
                "loginMode": 2, "musicid": 12345, "musickey": _QQ["qqmusic_key"], "openid": _QQ["openid"],
                "refresh_key": _QQ["refresh_key"], "refresh_token": _QQ["refresh_token"],
                "access_token": _QQ["access_token"], "expired_in": 30,
            }}
            assert payload["comm"]["tmeLoginType"] == 2
            requested.set()
            return httpx.Response(200, json={"code": 0, "req_0": {"code": 0, "data": {
                "musicid": 12345, "musickey": "new-qq-music-key", "refresh_key": "new-qq-refresh-key",
                "refresh_token": "new-qq-refresh-token", "loginType": 2,
            }}})

        assert payload["comm"]["authst"] == "new-qq-music-key"
        assert "qqmusic_key=new-qq-music-key" in request.headers["Cookie"]
        return httpx.Response(200, json={"code": 0, "req_1": {"code": 0, "data": {"body": {"song": {"list": []}}}}})

    install_transport(monkeypatch, handle)
    state = tmp_path / "qq-session.json"
    cookie = {name: _QQ[name] for name in ("uin", "qqmusic_key")}
    client = MusicSearchClient(qq_cookie=cookie)
    try:
        await client.start_platform_refresh("qq", state, _QQ)
        await asyncio.wait_for(requested.wait(), timeout=2)
    finally:
        await client.close()
    saved = CredentialStore(state, _QQ, ("uin", "qqmusic_key", "refresh_key", "refresh_token")).load()
    assert saved is not None and saved[0]["refresh_token"] == "new-qq-refresh-token"

    restarted = MusicSearchClient(qq_cookie=cookie)
    try:
        await restarted.start_platform_refresh("qq", state, _QQ)
        assert await restarted.search_qq("示例歌曲") == []
    finally:
        await restarted.close()
    assert refresh_count == 1


@pytest.mark.asyncio
async def test_qq_rejects_new_credentials_for_another_account(monkeypatch: pytest.MonkeyPatch) -> None:
    wechat = {**_QQ, "qqmusic_key": "W_X_key", "login_type": "0", "unionid": "demo-union"}

    def handle(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["comm"]["tmeLoginType"] == 1
        fields = payload["req_0"]["param"]
        assert fields["str_musicid"] == "12345" and fields["unionid"] == "demo-union" and "musicid" not in fields
        return httpx.Response(200, json={"code": 0, "req_0": {"code": 0, "data": {
            "musicid": 12346, "musickey": "mismatched-account-key",
        }}})

    install_transport(monkeypatch, handle)
    with pytest.raises(CredentialRefreshError, match="账号"):
        await refresh_qq(wechat)


@pytest.mark.asyncio
async def test_close_interrupts_confirmation_after_persisting_new_credentials(tmp_path: Path) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def slow_confirm() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    new_values = {**_BILI, "ac_time_value": "new-token"}
    worker = CredentialRefresh(
        "B 站", tmp_path / "bilibili-session.json", _BILI, ("SESSDATA",),
        AsyncMock(return_value=RefreshUpdate(new_values, slow_confirm)), Mock(),
    )
    await worker.start()
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
    finally:
        await asyncio.wait_for(asyncio.gather(worker.close(), worker.close()), timeout=1)
    assert stopped.is_set()
    saved = worker._store.load()
    assert saved is not None and saved[0] == new_values


@pytest.mark.asyncio
async def test_close_waits_for_pending_save_without_starting_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    saving = asyncio.Event()
    resume = threading.Event()
    confirm = AsyncMock()
    new_values = {**_BILI, "ac_time_value": "new-token"}
    worker = CredentialRefresh(
        "B 站", tmp_path / "bilibili-session.json", _BILI, ("SESSDATA",),
        AsyncMock(return_value=RefreshUpdate(new_values, confirm)), Mock(),
    )
    save = worker._store.save

    def slow_save(values: Mapping[str, str], refreshed_at: float) -> None:
        loop.call_soon_threadsafe(saving.set)
        assert resume.wait(timeout=3)
        save(values, refreshed_at)

    monkeypatch.setattr(worker._store, "save", slow_save)
    await worker.start()
    try:
        await asyncio.wait_for(saving.wait(), timeout=2)
        closing = asyncio.create_task(worker.close())
        await asyncio.wait_for(worker._stop.wait(), timeout=1)
        assert not closing.done()
    finally:
        resume.set()
        await worker.close()
    await closing
    saved = worker._store.load()
    assert saved is not None and saved[0] == new_values
    confirm.assert_not_awaited()


@pytest.mark.asyncio
async def test_status_identifies_unsaved_update_without_exposing_paths_or_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    new_values = {**_BILI, "ac_time_value": "private-new-token"}
    confirm = AsyncMock()
    worker = CredentialRefresh(
        "B 站", tmp_path / "bilibili-session.json", _BILI, ("SESSDATA",),
        AsyncMock(return_value=RefreshUpdate(new_values, confirm)), Mock(),
    )
    monkeypatch.setattr(worker._store, "save", Mock(side_effect=OSError("private-error-with-path")))
    await worker.start()
    try:
        async with asyncio.timeout(2):
            while worker.status()["state"] == "checking":
                await asyncio.sleep(0.005)
        status = worker.status()
        assert status["state"] == "error" and "保存" in status["message"]
        assert status["last_refreshed_at"] is None and status["next_check_at"] > status["last_checked_at"]
        assert all(value not in status["message"] for value in (*new_values.values(), "private-error-with-path", str(tmp_path)))
        confirm.assert_not_awaited()
    finally:
        await worker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmation_code", [0, -111])
async def test_bilibili_saves_the_new_session_before_confirming_old_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, confirmation_code: int,
) -> None:
    confirmed = asyncio.Event()
    state = tmp_path / "bilibili-session.json"

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https"
        path = request.url.path
        if path.endswith("/confirm/refresh"):
            assert request.url.host == "passport.bilibili.com"
            assert "SESSDATA=new-bili-session%2C" in request.headers["Cookie"]
            assert "bili_jct=new-bili-csrf" in request.headers["Cookie"]
            assert parse_qs(request.content.decode()) == {"csrf": ["new-bili-csrf"], "refresh_token": [_BILI["ac_time_value"]]}
            saved = json.loads(state.read_text(encoding="utf-8"))
            assert saved["ac_time_value"] == "new-bili-refresh-token"
            assert _BILI["ac_time_value"] not in saved.values()
            confirmed.set()
            return httpx.Response(200, json={"code": confirmation_code})

        assert "SESSDATA=old-bili-session%2C" in request.headers["Cookie"]
        if path.endswith("/cookie/info"):
            assert request.url.host == "passport.bilibili.com" and not request.url.query
            return httpx.Response(200, json={"code": 0, "data": {"refresh": True, "timestamp": 1780000000000}})
        if path.startswith("/correspond/1/"):
            assert request.url.host == "www.bilibili.com" and re.fullmatch(r"/correspond/1/[0-9a-f]{256}", path)
            return httpx.Response(200, text='<div id="1-name">real-csrf</div>')
        assert request.url.host == "passport.bilibili.com" and path.endswith("/cookie/refresh")
        assert parse_qs(request.content.decode()) == {
            "csrf": [_BILI["bili_jct"]], "refresh_csrf": ["real-csrf"],
            "refresh_token": [_BILI["ac_time_value"]], "source": ["main_web"],
        }
        return httpx.Response(200, json={"code": 0, "data": {"status": 0, "refresh_token": "new-bili-refresh-token"}}, headers=[
            ("Set-Cookie", "SESSDATA=new-bili-session%2C; Domain=.bilibili.com; Path=/; Secure"),
            ("Set-Cookie", "bili_jct=new-bili-csrf; Domain=.bilibili.com; Path=/"),
            ("Set-Cookie", "DedeUserID=12345; Domain=.bilibili.com; Path=/"),
        ])

    install_transport(monkeypatch, handle)
    client = MusicSearchClient(bilibili_sessdata=_BILI["SESSDATA"])
    try:
        await client.start_platform_refresh("bilibili", state, _BILI)
        await asyncio.wait_for(confirmed.wait(), timeout=2)
        status = client.refresh_status("bilibili")
        assert status["state"] == ("error" if confirmation_code else "refreshed")
        assert status["last_refreshed_at"] == json.loads(state.read_text(encoding="utf-8"))["refreshed_at"]
        assert ("未确认" in status["message"]) == (confirmation_code != 0)
        assert all(value not in str(status) for value in ("new-bili-session", "old-bili-session", "new-bili-refresh-token"))
    finally:
        await client.close()
    active = client._public_sources._bilibili_client
    assert active is not None and active.headers["Cookie"] == "SESSDATA=new-bili-session%2C"
    assert ("未确认旧凭证失效" in caplog.text) == (confirmation_code != 0)
    assert "old-bili-refresh-token" not in caplog.text

    restarted = MusicSearchClient(bilibili_sessdata=_BILI["SESSDATA"])
    try:
        await restarted.start_platform_refresh("bilibili", state, _BILI)
        active = restarted._public_sources._bilibili_client
        assert active is not None and active.headers["Cookie"] == "SESSDATA=new-bili-session%2C"
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_bilibili_skips_rotation_when_platform_says_no_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"code": 0, "data": {"refresh": False}})

    install_transport(monkeypatch, handle)
    client = MusicSearchClient(bilibili_sessdata=_BILI["SESSDATA"])
    try:
        await client.start_platform_refresh("bilibili", tmp_path / "bilibili-session.json", _BILI)
        async with asyncio.timeout(2):
            while client.refresh_status("bilibili")["state"] == "checking":
                await asyncio.sleep(0.005)
        status = client.refresh_status("bilibili")
        assert status["state"] == "unchanged" and "无需" in status["message"]
        assert status["last_refreshed_at"] is None and status["last_checked_at"] < status["next_check_at"]
    finally:
        await client.close()
    assert paths == ["/x/passport-login/web/cookie/info"]


@pytest.mark.asyncio
@pytest.mark.parametrize("issued", [False, True])
async def test_kugou_uses_only_cookie_returned_by_official_autologin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, issued: bool,
) -> None:
    requested = asyncio.Event()
    caplog.set_level(logging.INFO, logger="httpx")
    new_cookie = f"a_id=1001&KugooID=12345&ct={int(time.time())}&t=new-kg-token"

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "login-user.kugou.com" and request.url.path == "/v1/autologin"
        assert request.url.scheme == "https" and request.url.params["t"] == "old+kg="
        assert request.url.params["userid"] == "12345" and request.url.params["plat"] == "3"
        assert request.url.params["mid"] == "test-device" and request.url.params["dfid"] == "test-dfid"
        assert f"KuGoo={_KU['KuGoo']}" in request.headers["Cookie"]
        requested.set()
        headers = {"Set-Cookie": f"KuGoo={new_cookie}; Domain=.kugou.com; Path=/"} if issued else {}
        return httpx.Response(200, text="", headers=headers)

    install_transport(monkeypatch, handle)
    state = tmp_path / "kugou-session.json"
    client = MusicSearchClient(kugou_cookies=_KU)
    try:
        await client.start_platform_refresh("kugou", state, _KU)
        await asyncio.wait_for(requested.wait(), timeout=2)
    finally:
        await client.close()
    assert state.is_file() == issued
    expected = new_cookie if issued else _KU["KuGoo"]
    assert f"KuGoo={expected}" in client._kugou._cookie
    assert "old%2Bkg" not in caplog.text and "/v1/autologin?" not in caplog.text


@pytest.mark.asyncio
async def test_kugou_rejects_cookie_for_another_account(monkeypatch: pytest.MonkeyPatch) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Set-Cookie": "KuGoo=KugooID=99999&t=different; Domain=.kugou.com; Path=/"})

    install_transport(monkeypatch, handle)
    with pytest.raises(CredentialRefreshError, match="账号不匹配"):
        await refresh_kugou(_KU)


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True])
async def test_plugin_starts_only_platforms_with_enough_refresh_credentials(tmp_path: Path, complete: bool) -> None:
    plugin = MusicPlugin()
    qq = {"uin": _QQ["uin"], "qqmusic_key": _QQ["qqmusic_key"]}
    bili = {"sessdata": _BILI["SESSDATA"]}
    if complete:
        qq.update({"refresh_key": _QQ["refresh_key"], "refresh_token": _QQ["refresh_token"]})
        bili.update({"bili_jct": _BILI["bili_jct"], "ac_time_value": _BILI["ac_time_value"]})
    plugin._plugin_config_instance = MusicPluginConfig.model_validate({"qq": qq, "bilibili": bili, "kugou": _KU})
    plugin._ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path), logger=Mock())
    start = AsyncMock()
    plugin._get_api = Mock(return_value=SimpleNamespace(start_platform_refresh=start))
    try:
        await plugin.on_load()
        calls = {awaited.args[0]: awaited.args[1] for awaited in start.await_args_list}
        expected = {"kugou": tmp_path / "kugou-session.json"}
        if complete:
            expected.update({"qq": tmp_path / "qq-session.json", "bilibili": tmp_path / "bilibili-session.json"})
        assert calls == expected
    finally:
        await plugin.on_unload()
