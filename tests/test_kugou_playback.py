from __future__ import annotations

from maibot_sdk.context import PluginContext, PluginPaths
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Literal
from unittest.mock import AsyncMock, Mock

import json

import httpx
import pytest

from maibot_music_test_target.kugou_playback import KugouPlayback
from maibot_music_test_target.music_models import MusicPlaybackError, SongInfo
from maibot_music_test_target.playlist import PlaylistCommand
from maibot_music_test_target.playlist_store import PlaylistPermissionError, PlaylistStore
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig

_HASH = "A" * 32
_SONG = SongInfo(f"{_HASH}:42", "专辑单曲", "歌手", "数字专辑", "kugou")
_URL = "https://sharefs.kugou.com/music/album-track.mp3?ticket=private-ticket"
_COOKIES = {"KuGoo": "KugooID=42&t=test%2Btoken%3D&NickName=sample", "kg_mid": "test-mid", "kg_dfid": "test-dfid"}


def _info(**fields: Any) -> Dict[str, Any]:
    return {"status": 1, "errcode": 0, "hash": _HASH.lower(), "albumid": 42, "album_audio_id": 120,
            "url": _URL, **fields}


def _page(**fields: Any) -> str:
    tracks = [{"hash": _HASH, "album_id": "42", "mixsongid": 120, "encode_album_audio_id": "mix120", **fields}]
    return f"<script>var dataFromSmarty = {json.dumps(tracks)}, other = 42;</script>"


@pytest.mark.asyncio
@pytest.mark.parametrize("search_first", [True, False])
async def test_playlist_matches_shares_replies_and_search_without_playback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, search_first: bool,
) -> None:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig()
    plugin._ctx = PluginContext("github.pan-ice.music", paths=PluginPaths(runtime_dir=tmp_path, data_dir=tmp_path))
    plugin.ctx.send.text = AsyncMock(return_value=True)
    plugin.ctx.chat.get_all_streams = AsyncMock(return_value=[
        {"session_id": "group", "chat_type": "group", "group_name": "音乐社"},
    ])
    await plugin.on_load()
    feature = plugin._playlist
    assert feature is not None
    store = feature.store
    share = "https://www.kugou.com/mixsong/mix120.html"
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.kugou.com" and "cookie" not in request.headers
        requests.append(request.url.path)
        return httpx.Response(200, text=_page())

    async def add(argument: str = "", reply: str = "") -> str:
        success, text = await feature.handle(
            PlaylistCommand("添加", argument, reply), stream_id="group", user_id="owner", prefix="/",
            relayed_by_plugin=False,
        )
        assert success, text
        return text

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
            monkeypatch.setattr(plugin._get_api(), "_kugou", KugouPlayback(client, {}))
            ref = plugin._console_results.remember(_SONG)
            target = (await plugin.music_console_playlists(kind="destinations"))["items"][0]["target"]
            if search_first:
                assert (await plugin.music_console_add_track(ref, target=target))["added"]
                assert not requests
                assert "已包含 #1" in await add(share)
            else:
                assert "已添加 #1" in await add(share)
                assert not (await plugin.music_console_add_track(ref, target=target))["added"]
                assert share in store.export("group").decode()
                with pytest.raises(PlaylistPermissionError):
                    store.remove("group", 1, "other")
            store.remember("group", "reply", SongInfo("slug:oldslug", "", "", "", "kugou"))
            assert "已包含 #1" in await add(reply="reply")
            assert requests == ["/mixsong/mix120.html", "/song/oldslug.html"]
            assert store.snapshot("group").total == 1
            reopened = PlaylistStore(store.path)
            assert reopened.add("group", "other", _SONG) == (1, False)
            other_album = SongInfo(f"{_HASH}:43", "", "", "", "kugou")
            assert reopened.add("group", "other", other_album) == (2, True)
            wrong_page = "https://www.kugou.com/mixsong/different.html"
            success, text = await feature.handle(
                PlaylistCommand("添加", wrong_page, ""), stream_id="group", user_id="owner", prefix="/",
                relayed_by_plugin=False,
            )
            assert not success and "未确认链接" in text
            assert reopened.snapshot("group").total == 2
    finally:
        await plugin.on_unload()


@pytest.mark.asyncio
async def test_unknown_album_does_not_merge_distinct_kugou_shares() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=_page(album_id=0)))
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        player = KugouPlayback(client, {})
        assert await player.recording_id("slug:oldslug") == "slug:oldslug"
        assert await player.recording_id("mixsong:mix120") == "mixsong:mix120"


def test_rechecking_legacy_playlist_keys_preserves_number_and_original_share(tmp_path: Path) -> None:
    store = PlaylistStore(tmp_path / "playlists.sqlite3")
    store.initialize()
    share = SongInfo("mixsong:mix120", "", "", "", "kugou")
    assert store.add("group", "member", share) == (1, True)
    assert store.add_session_track("group", "other", share, recording_id=_SONG.song_id) == (1, 1, False)
    assert store.add("group", "other", _SONG) == (1, False)
    assert store.get("group", 1).song == share
    with pytest.raises(PlaylistPermissionError):
        store.remove("group", 1, "other")

    collection = store.create_collection("独立歌单")
    assert store.add_collection_track(collection, share) == ("独立歌单", 1, True)
    assert store.add_collection_track(collection, share, recording_id=_SONG.song_id) == ("独立歌单", 1, False)
    assert store.add_collection_track(collection, _SONG) == ("独立歌单", 1, False)
    assert store.get_collection_track(collection, 1).song == share


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [_SONG.song_id, f"{_HASH}:0", "slug:oldslug", "mixsong:mix120"])
async def test_direct_http_playback_and_cookie_scope(identity: str) -> None:
    hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        assert request.method == "GET" and "token" not in str(request.url)
        if request.url.host == "www.kugou.com":
            assert "Cookie" not in request.headers
            return httpx.Response(200, text=_page(), headers={"set-cookie": "tracker=page; Domain=.kugou.com; Path=/"})
        assert (request.url.host, request.url.path) == ("m.kugou.com", "/app/i/getSongInfo.php")
        assert dict(request.url.params) == {"cmd": "playInfo", "hash": _HASH,
                                            "album_id": "0" if identity.endswith(":0") else "42"}
        assert request.headers["Cookie"] == "; ".join(f"{name}={value}" for name, value in _COOKIES.items())
        return httpx.Response(200, json=_info())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), cookies={"tracker": "private"}) as client:
        result = await KugouPlayback(client, {**_COOKIES, "analytics": "ignored"}).resolve(identity)
    assert (result.song_id, result.url) == (_SONG.song_id, _URL)
    assert result.page_url == (
        "https://m.kugou.com/mixsong/mix120.html" if identity.startswith("mixsong:")
        else f"https://m.kugou.com/play/info?hash={_HASH}&album_id=42"
    )
    assert "private-ticket" not in repr(result)
    assert hosts == (["www.kugou.com"] if identity.startswith(("slug:", "mixsong:")) else []) + ["m.kugou.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("fields", "reason"), [
    ({"is_free_part": 1}, "试听"), ({"is_free_part": "1"}, "试听"), ({"is_free_part": None}, "完整"),
    ({"status": 0, "error": "需要付费"}, "需要付费"), ({"status": 0, "error": "无版权"}, "无版权"),
    ({"errcode": 30020}, "30020"), ({"errcode": "private-ticket", "error": "private-ticket"}, "未知"),
    ({"hash": "B" * 32}, "所选专辑"), ({"albumid": 7}, "所选专辑"), ({"url": ""}, "MP3/M4A"),
    ({"url": "https://kugou.com.example.test/test.mp3"}, "MP3/M4A"),
    ({"url": "http://sharefs.kugou.com/test.mp3"}, "MP3/M4A"), ({"url": "blob:protected"}, "MP3/M4A"),
    ({"url": "https://sharefs.kugou.com/encrypted.kgm"}, "MP3/M4A"),
])
async def test_denied_preview_wrong_recording_and_unsafe_streams(fields: Dict[str, Any], reason: str) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=_info(**fields)))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(MusicPlaybackError, match=reason) as error:
            await KugouPlayback(client, _COOKIES).resolve(_SONG.song_id)
    assert "private-ticket" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["page_redirect", "api_redirect", "invalid_page", "wrong_slug", "wrong_mix_id",
                                      "invalid_json", "http", "network"])
async def test_bad_share_or_api_response_never_forwards_credentials_or_private_errors(failure: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host in {"www.kugou.com", "m.kugou.com"}
        if request.url.host == "www.kugou.com":
            assert "cookie" not in request.headers
            if failure == "page_redirect":
                return httpx.Response(302, headers={"location": "https://example.test/"})
            if failure == "invalid_page":
                return httpx.Response(200, text="<script>var dataFromSmarty = [broken</script>")
            return httpx.Response(200, text=_page(encode_album_audio_id="other" if failure == "wrong_slug" else "mix120"))
        if failure == "wrong_mix_id":
            return httpx.Response(200, json=_info(album_audio_id=99))
        if failure == "api_redirect":
            return httpx.Response(307, headers={"location": "https://example.test/private-ticket"})
        if failure == "invalid_json":
            return httpx.Response(200, text="<html>private-ticket</html>")
        if failure == "http":
            return httpx.Response(403, text="private-ticket")
        if failure == "network":
            raise httpx.ReadError("private-ticket")
        pytest.fail("无效的分享页不应请求播放接口")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        with pytest.raises(MusicPlaybackError) as error:
            await KugouPlayback(client, _COOKIES).resolve("mixsong:mix120")
    assert "private-ticket" not in str(error.value) and _COOKIES["KuGoo"] not in str(error.value)


@pytest.mark.parametrize("explicit", [{}, {"KuGoo": "KugooID=43&t=new-token", "kg_dfid": "", "auto_refresh": False}])
def test_legacy_cookie_migrates_only_playback_fields_and_keeps_explicit_edits(explicit: Dict[str, str | bool]) -> None:
    plugin = MusicPlugin()
    config = plugin.build_default_config()
    config["plugin"]["config_version"] = "1.20.0"
    header = "; ".join(f"{name}={value}" for name, value in _COOKIES.items())
    config["kugou"] = {"cookie": f"Cookie: {header}; analytics=test-tracker", **explicit}
    normalized, changed = plugin.normalize_plugin_config(config)
    assert changed and normalized["kugou"] == {**_COOKIES, "auto_refresh": True, **explicit}
    assert plugin.normalize_plugin_config(normalized) == (normalized, False)
    assert "kugou" in plugin.get_webui_config_schema()["sections"]["music"]["fields"]["platform_priority"]["choices"]


@pytest.mark.parametrize(("name", "value"), [
    ("KuGoo", "KuGoo=fake-secret"), ("kg_mid", "fake-secret; kg_dfid=other"),
    ("kg_dfid", "fake-secret\r\nOther: header"), ("cookie", "session=fake-secret\r\nOther: header"),
])
def test_cookie_errors_do_not_expose_values(name: str, value: str) -> None:
    plugin = MusicPlugin()
    config = plugin.build_default_config()
    config["kugou"] = {name: value}
    with pytest.raises(ValueError) as error:
        plugin.normalize_plugin_config(config)
    assert "fake-secret" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tool", [False, True])
@pytest.mark.parametrize("share_link", [False, True])
@pytest.mark.parametrize("voice_source", ["local", "remote"])
async def test_command_and_tool_recheck_entitlement_and_use_configured_voice_source(
    monkeypatch: pytest.MonkeyPatch, use_tool: bool, share_link: bool, voice_source: Literal["local", "remote"],
) -> None:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig()
    plugin.config.kugou.KuGoo = _COOKIES["KuGoo"]
    plugin.config.music.play_mode = "voice"
    plugin.config.music.voice_source = voice_source
    plugin._ctx = SimpleNamespace(send=SimpleNamespace(text=AsyncMock(return_value=True),
                                                       custom=AsyncMock(return_value=True)), logger=Mock())
    path = Path("cache/authorized.mp3")
    cache = SimpleNamespace(get_or_download=AsyncMock(return_value=path), napcat_path=Mock(return_value="/shared/song.mp3"),
                            release=AsyncMock())
    plugin._audio_cache = cache
    api = plugin._get_api()
    search = AsyncMock(return_value=[_SONG])
    monkeypatch.setattr(api, "search", search)
    responses = iter([_info(), _info(status=0, error="需要付费"), _info(is_free_part=1)])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.kugou.com":
            return httpx.Response(200, text=_page())
        assert request.url.host == "m.kugou.com"
        return httpx.Response(200, json=next(responses))

    query = "https://www.kugou.com/mixsong/mix120.html" if share_link else _SONG.name
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(api, "_kugou", KugouPlayback(client, _COOKIES))
            for expected in ("已发送酷狗音乐音频", "需要付费", "试听"):
                if use_tool:
                    receipt = await plugin.handle_search_music(query=query, music_platform="酷狗", stream_id="stream")
                    assert expected in receipt["content"]
                else:
                    sent, _, _ = await plugin.handle_music_command(stream_id="stream", text=f"/点歌 酷狗 {query}")
                    assert sent is (expected == "已发送酷狗音乐音频")
                    if not sent:
                        assert expected in plugin.ctx.send.text.await_args.args[0]
        if voice_source == "local":
            cache.get_or_download.assert_awaited_once_with("kugou", _SONG.song_id, _URL)
            cache.release.assert_awaited_once_with(path)
            reference = "/shared/song.mp3"
        else:
            cache.get_or_download.assert_not_awaited()
            cache.napcat_path.assert_not_called()
            cache.release.assert_not_awaited()
            reference = _URL
        plugin.ctx.send.custom.assert_awaited_once_with("voiceurl", {"url": reference}, "stream")
        if use_tool:
            plugin.ctx.send.text.assert_not_awaited()
        if share_link:
            search.assert_not_awaited()
    finally:
        await api.close()
    assert api._kugou_client.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("voice_source", ["local", "remote"])
async def test_kugou_voice_initializes_cache_only_in_local_mode(
    tmp_path: Path, voice_source: Literal["local", "remote"],
) -> None:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig()
    plugin.config.kugou.KuGoo = _COOKIES["KuGoo"]
    assert plugin._send_mode(_SONG) == "card"
    plugin.config.music.play_mode = "voice"
    plugin.config.music.voice_source = voice_source
    cache_dir = tmp_path / "cache"
    plugin.config.music.cache_storage_dir = str(cache_dir)
    try:
        await plugin._start_audio_cache()
        assert (plugin._audio_cache is not None) is (voice_source == "local")
        assert cache_dir.exists() is (voice_source == "local")
        assert plugin._send_mode(_SONG) == "voice"
        plugin.config.kugou.KuGoo = ""
        assert plugin._send_mode(_SONG) == "original_page"
    finally:
        await plugin._stop_audio_cache()


@pytest.mark.asyncio
async def test_kugou_remote_send_rejection_reports_failure_without_using_cache() -> None:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig.model_validate({
        "music": {"play_mode": "voice", "voice_source": "remote"},
        "kugou": _COOKIES,
    })
    plugin._ctx = SimpleNamespace(send=SimpleNamespace(text=AsyncMock(return_value=True),
                                                       custom=AsyncMock(return_value=False)), logger=Mock())
    source = SimpleNamespace(song_id=_SONG.song_id, url=_URL)
    plugin._api = SimpleNamespace(get_kugou_audio=AsyncMock(return_value=source))
    cache = SimpleNamespace(get_or_download=AsyncMock(), release=AsyncMock())
    plugin._audio_cache = cache

    assert not await plugin._send_song(_SONG, "stream")

    plugin.ctx.send.custom.assert_awaited_once_with("voiceurl", {"url": _URL}, "stream")
    plugin.ctx.send.text.assert_awaited_once()
    assert "酷狗远程语音发送失败" in plugin.ctx.send.text.await_args.args[0]
    assert "private-ticket" not in plugin.ctx.send.text.await_args.args[0]
    cache.get_or_download.assert_not_awaited()
    cache.release.assert_not_awaited()


@pytest.mark.asyncio
async def test_device_cookies_alone_do_not_enable_login_playback(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig()
    plugin.config.kugou.kg_mid = _COOKIES["kg_mid"]
    plugin.config.kugou.kg_dfid = _COOKIES["kg_dfid"]
    plugin.config.music.play_mode = "voice"
    plugin.config.music.voice_source = "remote"
    read = AsyncMock()
    monkeypatch.setattr(KugouPlayback, "_read", read)
    try:
        await plugin._start_audio_cache()
        assert plugin._audio_cache is None
        assert plugin._send_mode(_SONG) == "original_page"
        with pytest.raises(MusicPlaybackError, match="KuGoo"):
            await plugin._get_api().get_song_url(_SONG.song_id, "kugou")
        read.assert_not_awaited()
    finally:
        await plugin._close_http_clients()
        await plugin._stop_audio_cache()
