"""不发起网络请求，记录真实 CA 加载及缓存目录解析所在的线程。"""

from pathlib import Path
from threading import get_ident
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, Mock

import ssl

import pytest

from maibot_music_test_target.credential_refresh import refresh_http_client
from maibot_music_test_target.music_api import MusicSearchClient
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig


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
