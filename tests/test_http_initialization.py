"""离线验证插件的直连策略、CA 加载和缓存目录初始化。"""

from contextlib import AsyncExitStack
from pathlib import Path
from threading import get_ident
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, Mock

import anyio
import asyncio
import httpx
import pytest
import ssl

from maibot_music_test_target.audio_cache import MusicAudioCache
from maibot_music_test_target.credential_refresh import refresh_http_client
from maibot_music_test_target.music_api import MusicSearchClient
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig
from maibot_music_test_target.temporary_audio import TemporaryAudio


@pytest.mark.asyncio
async def test_all_plugin_http_clients_connect_directly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """保留 HTTPX 的真实路由选择，在 TCP 连接前截断并核对目标。"""
    for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(variable, "http://proxy.invalid:8080")
    monkeypatch.setenv("NO_PROXY", "")
    connect = AsyncMock(side_effect=OSError("offline route probe"))
    monkeypatch.setattr(anyio, "connect_tcp", connect)

    async with AsyncExitStack() as stack:
        api = await asyncio.to_thread(
            MusicSearchClient, napcat_url="http://onebot.invalid", bilibili_sessdata="offline",
        )
        stack.push_async_callback(api.close)
        refresh = await stack.enter_async_context(refresh_http_client({}))
        cache = await asyncio.to_thread(
            MusicAudioCache, str(tmp_path), "", max_size_bytes=1024, max_file_size_bytes=1024,
            download_timeout_seconds=5, expire_seconds=60,
        )
        stack.push_async_callback(cache.close)
        audio = TemporaryAudio(tmp_path, 1024, 5)
        stack.push_async_callback(audio.close)
        temporary = await asyncio.to_thread(audio._new_cache, "163")
        stack.push_async_callback(temporary._client.aclose)
        for client, host in (
            (api._netease_client, "music.163.com"), (api._qq_client, "u.y.qq.com"),
            (api._kugou_client, "www.kugou.com"), (api._public_sources._client, "b23.tv"),
            (api._public_sources._bilibili_client, "api.bilibili.com"), (api._napcat_client, "onebot.invalid"),
            (refresh, "refresh.invalid"), (cache._client, "cache.invalid"),
            (temporary._client, "m10.music.126.net"),
        ):
            assert client is not None and not client.trust_env
            for scheme, port in (("http", 80), ("https", 443)):
                connect.reset_mock()
                with pytest.raises(httpx.ConnectError):
                    await client.get(f"{scheme}://{host}/")
                connect.assert_awaited_once()
                assert connect.await_args.kwargs["remote_host"] == host
                assert connect.await_args.kwargs["remote_port"] == port


@pytest.fixture
def ca_threads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> List[int]:
    threads: List[int] = []
    load = ssl.SSLContext.load_verify_locations

    def track_load(context: ssl.SSLContext, *args: Any, **kwargs: Any) -> None:
        threads.append(get_ident())
        load(context, *args, **kwargs)

    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ignore-environment.pem"))
    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", track_load)
    return threads


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_enabled", [True, False])
async def test_music_clients_share_ca_loaded_outside_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ca_threads: List[int], refresh_enabled: bool,
) -> None:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig.model_validate({
        "netease": {"MUSIC_U": "offline", "auto_refresh": refresh_enabled},
        "bilibili": {"sessdata": "offline", "auto_refresh": False},
        "napcat": {"http_url": "https://adapter.invalid"},
    })
    plugin._ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path), logger=Mock())
    monkeypatch.setattr(MusicSearchClient, "start_netease_refresh", AsyncMock())
    try:
        await plugin.on_load()
        assert (plugin._api is not None) == refresh_enabled
        first = plugin._get_api()
        await plugin.on_config_update("self", {}, "2")
        assert plugin._get_api() is not first
        assert ca_threads and get_ident() not in ca_threads
        assert len(ca_threads) == 1
    finally:
        await plugin.on_unload()


@pytest.mark.asyncio
async def test_refresh_client_loads_ca_outside_event_loop(ca_threads: List[int]) -> None:
    async with refresh_http_client({}) as client:
        assert not client.trust_env
    assert client.is_closed
    assert ca_threads and get_ident() not in ca_threads


@pytest.mark.asyncio
async def test_audio_cache_resolves_storage_outside_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ca_threads: List[int],
) -> None:
    storage = tmp_path / "cache"
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig.model_validate({
        "music": {"play_mode": "voice", "voice_source": "local", "cache_storage_dir": str(storage)},
    })
    threads = []
    resolve = Path.resolve

    def track_resolve(path: Path, strict: bool = False) -> Path:
        if path == storage:
            threads.append(get_ident())
        return resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", track_resolve)
    try:
        await plugin._start_audio_cache()
        assert threads and get_ident() not in threads
        assert ca_threads and get_ident() not in ca_threads
    finally:
        await plugin._stop_audio_cache()
