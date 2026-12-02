from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Dict, Literal, Tuple
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from maibot_music_test_target.music_models import BilibiliAccessError, MusicAPIResponseError, SongInfo
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig
from maibot_music_test_target.public_sources import PublicMusicSources
from maibot_music_test_target.url_parser import parse_music_url, public_song_page

_BVID = "BV1GJ411x7h7"
_BILI_MP4_URL = "https://cdn.bilivideo.com/video.mp4"
_BILI_AUDIO_URL = "https://cdn.bilivideo.com/audio.m4s"
_BILI_SESSDATA = "test-session%2C123%2Cvalue"
_KUGOU_HASH = "A9916DF27CCC9B13CC8E90C97A3DCECC"


@asynccontextmanager
async def _sources(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    bilibili_sessdata: str = "",
) -> AsyncIterator[PublicMusicSources]:
    client_class = httpx.AsyncClient
    with patch.object(httpx, "AsyncClient", side_effect=lambda **kwargs: client_class(
        transport=httpx.MockTransport(handler), **kwargs,
    )):
        sources = PublicMusicSources(3, bilibili_sessdata=bilibili_sessdata)
    try:
        yield sources
    finally:
        await sources.close()


@pytest.mark.parametrize(("url", "expected"), [
    ("https://music.163.com/#/song?id=123", ("163", "123")),
    ("https://i.y.qq.com/v8/playsong.html?from=share&songmid=01abc", ("qq", "01abc")),
    (f"www.bilibili.com/video/{_BVID}/?p=2", ("bilibili", f"{_BVID}:2")),
    ("https://m.bilibili.com/video/av1234", ("bilibili", "av1234")),
    (f"https://m.kugou.com/share/song.html?hash={_KUGOU_HASH}&albumid=1", ("kugou", f"{_KUGOU_HASH}:1")),
    (f"https://m.kugou.com/play/info?hash={_KUGOU_HASH.lower()}&album_id=42", ("kugou", f"{_KUGOU_HASH}:42")),
    ("https://www.kugou.com/song/cpzxud0.html", ("kugou", "slug:cpzxud0")),
    ("https://b23.tv/TQnzTG", ("bilibili_short", "TQnzTG")),
    ("https://t1.kugou.com/abc", ("kugou_short", "abc")),
    ("https://example.invalid/path/music.163.com/song?id=1", None),
    ("https://example.invalid/?target=https://b23.tv/Abcd", None),
    ("https://www.qishui.com/share/track?track_id=123", None),
    ("https://qishui.douyin.com/s/abc/", None),
])
def test_parse_music_url(url: str, expected: Tuple[str, str] | None) -> None:
    assert parse_music_url(url) == expected


@pytest.mark.asyncio
async def test_short_link_only_follows_same_platform_hops() -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        assert "cookie" not in request.headers
        locations = {
            "/first": "/second",
            "/second": f"https://www.bilibili.com/video/{_BVID}/?p=2",
            "/other": "https://example.invalid/song",
        }
        return httpx.Response(302, headers={"location": locations[request.url.path]})

    async with _sources(handler) as sources:
        assert await sources.resolve_short_url("https://b23.tv/first") == f"https://www.bilibili.com/video/{_BVID}/?p=2"
        assert await sources.resolve_short_url("https://b23.tv/other") is None
    assert requests == ["https://b23.tv/first", "https://b23.tv/second", "https://b23.tv/other"]


@pytest.mark.asyncio
async def test_bilibili_search_parses_rendered_titles() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "search.bilibili.com"
        assert request.url.params["keyword"] == "古典音乐"
        card = f'<a href="//www.bilibili.com/video/{_BVID}/">' \
               '<h3 class="bili-video-card__info--tit" title="音乐 &amp; 钢琴">音乐</h3></a>'
        return httpx.Response(200, text=card * 2)

    async with _sources(handler) as sources:
        assert await sources.search("古典音乐", "bilibili", 5) == [SongInfo(_BVID, "音乐 & 钢琴", "", "", "bilibili")]


@pytest.mark.asyncio
async def test_kugou_search_builds_playable_site_identity() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "songsearch.kugou.com"
        assert request.url.params["keyword"] == "歌曲"
        assert "cookie" not in request.headers
        return httpx.Response(200, json={"status": 1, "data": {"lists": [
            {"FileHash": _KUGOU_HASH.lower(), "AlbumID": 42, "SongName": "<em>歌曲</em>", "SingerName": "歌手"},
        ]}})

    async with _sources(handler) as sources:
        song, = await sources.search("歌曲", "kugou", 2)
    assert song.name == "歌曲"
    assert song.album_id == "42"
    assert public_song_page(song.platform, song.song_id) == f"https://www.kugou.com/song/#hash={_KUGOU_HASH}&album_id=42"


@pytest.mark.asyncio
@pytest.mark.parametrize("structured", [False, True])
async def test_kugou_keeps_commas_in_individual_artist_names(structured: bool) -> None:
    row = {"FileHash": _KUGOU_HASH, "SongName": "歌曲", "SingerName": "甲、Tyler, The Creator"}
    if structured:
        row.update(SingerName="甲, Tyler, The Creator", Singers=[{"name": "甲"}, {"name": "Tyler, The Creator"}])
    async with _sources(lambda req: httpx.Response(200, json={"status": 1, "data": {"lists": [row]}})) as sources:
        song, = await sources.search("歌曲", "kugou", 5)
    assert song.artist_keys({}) == {"甲", "tyler, the creator"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("sessdata", "signed_in"), [("", False), (_BILI_SESSDATA, False), (_BILI_SESSDATA, True)])
async def test_bilibili_search_preflight_distinguishes_denied_from_unknown(sessdata: str, signed_in: bool) -> None:
    viewed = []
    nav_checks = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.bilibili.com"
        assert request.headers.get("cookie", "") == (f"SESSDATA={sessdata}" if sessdata else "")
        if request.url.path == "/x/web-interface/nav":
            nav_checks.append(request)
            return httpx.Response(200, json={"code": 0, "data": {"isLogin": signed_in}})
        assert request.url.path == "/x/web-interface/view"
        video_id = request.url.params.get("bvid") or request.url.params["aid"]
        viewed.append(video_id)
        if video_id == "103":
            return httpx.Response(200, json={"code": -403})
        metadata = {
            _BVID: {"is_upower_exclusive": True, "is_upower_play": False},
            "101": {"is_upower_exclusive": True, "is_upower_play": True} if sessdata else {},
            "102": {"is_upower_exclusive": False, "is_upower_play": False},
            "104": {"is_upower_exclusive": True} if sessdata else {},
        }
        return httpx.Response(200, json={"code": 0, "data": metadata[video_id]})

    video_ids = [_BVID, f"{_BVID}:2", "av101", "av102", "av103", "av104"]
    songs = [SongInfo(video_id, "投稿", "", "", "bilibili") for video_id in video_ids]
    async with _sources(handler, bilibili_sessdata=sessdata) as sources:
        denied = await sources.bilibili_denied_ids(songs)

    assert denied == ({_BVID, f"{_BVID}:2"} if signed_in or not sessdata else set())
    assert sorted(viewed) == ["101", "102", "103", "104", _BVID]
    assert len(nav_checks) == int(bool(sessdata))


@pytest.mark.asyncio
async def test_bilibili_audio_keeps_page_and_uses_bilibili_cdn() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/view"):
            assert request.url.params["bvid"] == _BVID
            return httpx.Response(200, json={"code": 0, "data": {"cid": 20, "pages": [{"page": 2, "cid": 21}]}})
        assert request.url.params["cid"] == "21"
        return httpx.Response(200, json={"code": 0, "data": {"dash": {"audio": [
            {"mimeType": "audio/mp4", "baseUrl": "https://example.invalid/audio",
             "backupUrl": ["https://cache.bilivideo.com/audio.m4s"]},
        ]}}})

    async with _sources(handler) as sources:
        assert await sources.audio_url("bilibili", f"{_BVID}:2") == "https://cache.bilivideo.com/audio.m4s"


@pytest.mark.asyncio
async def test_bilibili_video_requests_mp4_for_the_selected_part() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "cookie" not in request.headers
        assert request.url.params["bvid"] == _BVID
        if request.url.path.endswith("/view"):
            return httpx.Response(200, json={"code": 0, "data": {"cid": 20, "pages": [{"page": 2, "cid": 21}]}})
        assert request.url.params["cid"] == "21"
        assert request.url.params["fnval"] == "1"
        assert request.url.params["platform"] == "html5"
        return httpx.Response(200, json={"code": 0, "data": {"format": "mp4", "durl": [{"url": _BILI_MP4_URL}]}})

    async with _sources(handler) as sources:
        assert await sources.bilibili_video_url(f"{_BVID}:2") == _BILI_MP4_URL


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["audio", "video"])
@pytest.mark.parametrize(
    ("detail", "sessdata", "reason"),
    [
        ({"is_upower_exclusive": True, "is_upower_play": False}, "", "请填写.*SESSDATA"),
        ({"is_upower_exclusive": True, "is_upower_play": False}, _BILI_SESSDATA, "未确认.*观看权限"),
        ({"is_upower_exclusive": True}, _BILI_SESSDATA, "未确认.*观看权限"),
        ({"is_chargeable_season": True}, _BILI_SESSDATA, "暂不支持"),
        ({"rights": {"ugc_pay": 1}}, _BILI_SESSDATA, "暂不支持"),
    ],
    ids=["missing-cookie", "no-entitlement", "missing-entitlement-flag", "chargeable-season", "paid-video"],
)
async def test_bilibili_does_not_fetch_restricted_play_data_without_permission(
    media_type: str, detail: Dict[str, Any], sessdata: str, reason: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/view")
        assert request.headers.get("Cookie") == (f"SESSDATA={sessdata}" if sessdata else None)
        return httpx.Response(200, json={"code": 0, "data": {"cid": 20, **detail}})

    async with _sources(handler, bilibili_sessdata=sessdata) as sources:
        with pytest.raises(BilibiliAccessError, match=reason) as error:
            if media_type == "audio":
                await sources.audio_url("bilibili", _BVID)
            else:
                await sources.bilibili_video_url(_BVID)
        assert _BILI_SESSDATA not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["audio", "video"])
@pytest.mark.parametrize("preview", [False, True], ids=["full", "preview"])
async def test_bilibili_fetches_only_full_media_for_the_authorized_part(media_type: str, preview: bool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https"
        assert request.url.host == "api.bilibili.com"
        assert request.headers["Cookie"] == f"SESSDATA={_BILI_SESSDATA}"
        assert request.url.params["bvid"] == _BVID
        if request.url.path.endswith("/view"):
            data = {
                "cid": 20, "pages": [{"page": 2, "cid": 21}],
                "is_upower_exclusive": True, "is_upower_play": True, "is_upower_preview": True,
            }
        else:
            assert request.url.params["cid"] == "21"
            assert request.url.params["fnval"] == ("1" if media_type == "video" else "16")
            data = {
                "format": "mp4", "durl": [{"url": _BILI_MP4_URL}], "is_preview": preview,
                "dash": {"audio": [{"mimeType": "audio/mp4", "baseUrl": _BILI_AUDIO_URL}]},
            }
        return httpx.Response(200, json={"code": 0, "data": data})

    async with _sources(handler, bilibili_sessdata=f"SESSDATA={_BILI_SESSDATA}") as sources:
        song_id = f"{_BVID}:2"
        request = sources.audio_url("bilibili", song_id) if media_type == "audio" else sources.bilibili_video_url(song_id)
        if preview:
            with pytest.raises(BilibiliAccessError, match="试看流"):
                await request
        else:
            assert await request == (_BILI_AUDIO_URL if media_type == "audio" else _BILI_MP4_URL)


@pytest.mark.asyncio
async def test_bilibili_cookie_is_not_forwarded_on_redirects_or_sent_to_public_clients() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.bilibili.com":
            assert request.url.path.endswith("/view")
            assert request.headers["Cookie"] == f"SESSDATA={_BILI_SESSDATA}"
            return httpx.Response(302, headers={
                "Location": "https://example.invalid/redirect",
                "Set-Cookie": "bili_session=private; Domain=.bilibili.com; Path=/; Secure",
            })
        assert "cookie" not in request.headers
        if request.url.host == "search.bilibili.com":
            return httpx.Response(200, text='<div class="search-empty"></div>')
        if request.url.host == "b23.tv":
            return httpx.Response(302, headers={"Location": f"https://www.bilibili.com/video/{_BVID}/"})
        assert request.url.host == "songsearch.kugou.com"
        return httpx.Response(200, json={"status": 1, "data": {"lists": []}})

    async with _sources(handler, bilibili_sessdata=_BILI_SESSDATA) as sources:
        with pytest.raises(MusicAPIResponseError, match="HTTP 302"):
            await sources.bilibili_video_url(_BVID)
        assert await sources.search("测试", "bilibili", 5) == []
        assert await sources.resolve_short_url("https://b23.tv/public") == f"https://www.bilibili.com/video/{_BVID}/"
        assert await sources.search("测试", "kugou", 5) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("format_name", "preview", "urls"),
    [
        ("flv", 0, (_BILI_MP4_URL,)),
        ("mp4", 1, (_BILI_MP4_URL,)),
        ("mp4", 0, (_BILI_MP4_URL, _BILI_MP4_URL)),
        ("mp4", 0, ("https://example.invalid/video.mp4",)),
    ],
    ids=["non-mp4", "preview", "split-video", "non-cdn-url"],
)
async def test_bilibili_video_requires_one_public_mp4(format_name: str, preview: int, urls: Tuple[str, ...]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        data = {"cid": 20} if request.url.path.endswith("/view") else {
            "format": format_name, "is_preview": preview, "durl": [{"url": url} for url in urls],
        }
        return httpx.Response(200, json={"code": 0, "data": data})

    async with _sources(handler) as sources:
        assert await sources.bilibili_video_url(_BVID) is None


def _plugin() -> MusicPlugin:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig()
    plugin._ctx = SimpleNamespace(send=SimpleNamespace(text=AsyncMock(return_value=True)), logger=Mock())
    return plugin


@pytest.mark.asyncio
@pytest.mark.parametrize(("alias", "platform"), [
    ("B", "bilibili"), ("BiLi", "bilibili"), ("哔哩", "bilibili"), ("哔站", "bilibili"),
    ("酷", "kugou"), ("KG", "kugou"),
    ("WY", "163"), ("WYY", "163"), ("NCM", "163"), ("QQ", "qq"),
])
async def test_platform_aliases_work_in_command_and_tool(alias: str, platform: str) -> None:
    plugin = _plugin()
    search = AsyncMock(return_value=[])
    plugin._api = SimpleNamespace(search=search)

    await plugin.handle_music_command(stream_id="stream", text=f"/点歌 {alias} 晴天")
    search.assert_awaited_once_with("晴天", platform, limit=5)

    search.reset_mock()
    await plugin.handle_search_music(query="晴天", music_platform=alias, stream_id="stream")
    search.assert_awaited_once_with("晴天", platform, limit=5)

@pytest.mark.asyncio
async def test_platform_alias_does_not_match_song_title_prefix() -> None:
    plugin = _plugin()
    plugin.config.netease.MUSIC_U = "test-cookie"
    plugin.config.music.platform_priority = ["163"]
    search = AsyncMock(return_value=[])
    plugin._api = SimpleNamespace(search=search)

    await plugin.handle_music_command(stream_id="stream", text="/点歌 Boys Don't Cry")

    search.assert_awaited_once_with("Boys Don't Cry", "163", limit=5)


@pytest.mark.asyncio
async def test_kugou_voice_without_cookie_reports_link_not_playback() -> None:
    plugin = _plugin()
    plugin.config.music.play_mode = "voice"
    song = SongInfo(f"{_KUGOU_HASH}:0", "测试歌曲", "", "", "kugou")
    plugin._api = SimpleNamespace(search=AsyncMock(return_value=[song]))

    result = await plugin.handle_search_music(query="测试歌曲", music_platform="酷狗", stream_id="stream")

    plugin._api.search.assert_awaited_once_with("测试歌曲", "kugou", limit=5)
    assert "已发送酷狗音乐原站链接" in result["content"]
    assert "已播放" not in result["content"]


@pytest.mark.asyncio
async def test_command_can_process_bilibili_url_without_auto_parse() -> None:
    plugin = _plugin()
    link = f"https://www.bilibili.com/video/{_BVID}/?p=2"
    message = {"session_id": "stream", "processed_plain_text": link}

    assert await plugin.handle_music_url_parse(message=message) == {"action": "continue"}
    plugin.ctx.send.text.assert_not_awaited()
    assert (await plugin.handle_music_command(stream_id="stream", text=f"/点歌 B站 {link}"))[0]
    assert link in plugin.ctx.send.text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [False, True], ids=["inherit", "separate-voice"])
@pytest.mark.parametrize("delivered", [True, False], ids=["delivered", "adapter-rejected"])
async def test_bilibili_voice_sends_the_cached_m4a_reference(override: bool, delivered: bool) -> None:
    plugin = _plugin()
    music = plugin.config.music
    music.play_mode = "card" if override else "voice"
    music.voice_source = "remote" if override else "local"
    plugin.config.bilibili.output_mode = "voice" if override else "inherit"
    url = "https://cdn.bilivideo.com/audio.m4s"
    reference = f"/shared/bilibili_{_BVID}.m4a"
    path = Path(f"bilibili_{_BVID}.m4a")
    plugin._api = SimpleNamespace(get_bilibili_audio_urls=AsyncMock(return_value=[url]))
    plugin._audio_cache = SimpleNamespace(
        get_or_download=AsyncMock(return_value=path), napcat_path=Mock(return_value=reference), release=AsyncMock(),
    )
    plugin.ctx.send.custom = AsyncMock(return_value=delivered)

    assert await plugin._send_song(SongInfo(_BVID, "音乐视频", "", "", "bilibili"), "stream") is delivered
    plugin._api.get_bilibili_audio_urls.assert_awaited_once_with(_BVID)
    plugin.ctx.send.custom.assert_awaited_once_with("voiceurl", {"url": reference}, "stream")
    plugin._audio_cache.release.assert_awaited_once_with(path)
    if not delivered:
        assert "音轨已缓存，但适配器未确认语音发送" in plugin.ctx.send.text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tool", [False, True], ids=["command", "tool"])
@pytest.mark.parametrize("outcome", ["primary", "backup", "blocked"])
async def test_bilibili_voice_uses_only_playable_mirrors_of_the_selected_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_tool: bool, outcome: str,
) -> None:
    song = SongInfo(f"{_BVID}:2", "风之子", "", "", "bilibili")
    primary = "https://primary.bilivideo.com/audio.m4s?ticket=private-ticket"
    backup = "https://backup.bilivideo.cn/audio.m4s?ticket=private-ticket"
    untrusted = "https://unlisted.example/audio.m4s?ticket=private-ticket"
    audio = b"\x00\x00\x00\x14ftypM4A \x00\x00\x00\x00isom\x00\x00\x00\x0cmdatmp4a"
    cdn_hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.bilibili.com":
            assert request.headers["Cookie"] == f"SESSDATA={_BILI_SESSDATA}"
            if request.url.path.endswith("/view"):
                return httpx.Response(200, json={"code": 0, "data": {"cid": 20, "pages": [{"page": 2, "cid": 21}]}})
            assert request.url.path.endswith("/playurl") and request.url.params["cid"] == "21"
            return httpx.Response(200, json={"code": 0, "data": {"dash": {"audio": [
                {"mimeType": "audio/mp4", "baseUrl": primary, "backupUrl": [primary, untrusted, backup]},
            ]}}})
        assert str(request.url) in {primary, backup}
        assert "Cookie" not in request.headers
        assert request.headers["Referer"] == f"https://www.bilibili.com/video/{_BVID}/?p=2"
        cdn_hosts.append(request.url.host)
        if outcome == "blocked" or (outcome == "backup" and str(request.url) == primary):
            return httpx.Response(302, headers={"Location": untrusted})
        return httpx.Response(200, content=audio, headers={"Content-Type": "audio/mp4"})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client_class(transport=httpx.MockTransport(handler), **options))
    plugin = _plugin()
    plugin.config.bilibili.output_mode = "voice"
    plugin.config.bilibili.sessdata = _BILI_SESSDATA
    plugin.config.music.cache_storage_dir = str(tmp_path)
    plugin.config.music.cache_napcat_dir = "/shared"
    plugin.ctx.send.custom = AsyncMock(return_value=True)
    monkeypatch.setattr(plugin._get_api(), "search", AsyncMock(return_value=[song]))
    await plugin._start_audio_cache()
    try:
        if use_tool:
            result = await plugin.handle_search_music(query=song.name, music_platform="B站", stream_id="stream")
            receipt = result["content"]
            plugin.ctx.send.text.assert_not_awaited()
        else:
            sent, receipt, _ = await plugin.handle_music_command(stream_id="stream", text=f"/点歌 B站 {song.name}")
            assert sent == (outcome != "blocked")
        if outcome == "blocked":
            assert "CDN" in receipt and "未能发送B站音频（语音），请查看插件日志" not in receipt
            assert "private-ticket" not in receipt and _BILI_SESSDATA not in receipt
            plugin.ctx.send.custom.assert_not_awaited()
            assert not list(tmp_path.iterdir())
            if not use_tool:
                plugin.ctx.send.text.assert_awaited_once_with(receipt, "stream")
        else:
            assert "已发送B站音频（语音）" in receipt
            cached, = tmp_path.iterdir()
            assert cached.read_bytes() == audio
            plugin.ctx.send.custom.assert_awaited_once_with("voiceurl", {"url": f"/shared/{cached.name}"}, "stream")
        assert cdn_hosts == (["primary.bilivideo.com"] if outcome == "primary" else ["primary.bilivideo.com", "backup.bilivideo.cn"])
    finally:
        await plugin._stop_audio_cache()
        await plugin._close_http_clients()


@pytest.mark.asyncio
@pytest.mark.parametrize("output_mode", ["voice", "video"])
async def test_bilibili_media_override_starts_shared_cache(tmp_path: Path, output_mode: Literal["voice", "video"]) -> None:
    plugin = _plugin()
    plugin.config.bilibili.output_mode = output_mode
    plugin.config.music.cache_storage_dir = str(tmp_path / "cache")
    plugin.config.music.voice_source = "remote"

    try:
        await plugin._start_audio_cache()
        assert plugin._audio_cache is not None
        assert plugin._audio_cache.storage_dir == tmp_path / "cache"
    finally:
        await plugin._stop_audio_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tool", [False, True], ids=["command", "tool"])
@pytest.mark.parametrize("has_mp4", [True, False], ids=["available", "missing-mp4"])
async def test_bilibili_video_mode_sends_video_or_reports_failure(use_tool: bool, has_mp4: bool) -> None:
    plugin = _plugin()
    plugin.config.bilibili.output_mode = "video"
    plugin.config.music.play_mode = "card"
    song_id = f"{_BVID}:2"
    song = SongInfo(song_id, "音乐视频", "", "", "bilibili")
    path = Path(f"bilibili_{_BVID}_2.mp4")
    reference = f"/shared/{path.name}"
    plugin._api = SimpleNamespace(
        search=AsyncMock(return_value=[song]),
        get_bilibili_denied_ids=AsyncMock(return_value=set()),
        get_bilibili_video_url=AsyncMock(return_value=_BILI_MP4_URL if has_mp4 else None),
    )
    plugin._audio_cache = SimpleNamespace(
        get_or_download_bilibili_video=AsyncMock(return_value=path),
        napcat_path=Mock(return_value=reference),
        release=AsyncMock(),
    )
    plugin.ctx.send.custom = AsyncMock(return_value=True)

    if use_tool:
        result = await plugin.handle_search_music(query="音乐视频", music_platform="B站", stream_id="stream")
        assert ("已发送B站视频" if has_mp4 else "未能发送B站视频") in result["content"]
        plugin.ctx.send.text.assert_not_awaited()
    else:
        link = f"https://www.bilibili.com/video/{_BVID}/?p=2"
        result = await plugin.handle_music_command(stream_id="stream", text=f"/点歌 B站 {link}")
        assert result[0] is has_mp4
        if not has_mp4:
            plugin.ctx.send.text.assert_awaited_once_with("B 站视频未发送：B 站未提供完整的 MP4 视频", "stream")

    plugin._api.get_bilibili_video_url.assert_awaited_once_with(song_id)
    if has_mp4:
        plugin._audio_cache.get_or_download_bilibili_video.assert_awaited_once_with(song_id, _BILI_MP4_URL)
        plugin.ctx.send.custom.assert_awaited_once_with("videourl", {"url": reference}, "stream")
        plugin._audio_cache.release.assert_awaited_once_with(path)
    else:
        plugin._audio_cache.get_or_download_bilibili_video.assert_not_awaited()
        plugin.ctx.send.custom.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["voice", "video"])
@pytest.mark.parametrize("is_link", [False, True], ids=["keyword", "link"])
@pytest.mark.parametrize("use_tool", [False, True], ids=["command", "tool"])
async def test_bilibili_playback_access_failure_explains_sessdata_without_sending_media(
    mode: Literal["voice", "video"], is_link: bool, use_tool: bool,
) -> None:
    plugin = _plugin()
    plugin.config.bilibili.output_mode = mode
    reason = "该 B 站投稿为充电专属，请填写具备观看权限的账号 SESSDATA。"
    plugin._api = SimpleNamespace(
        search=AsyncMock(return_value=[SongInfo(_BVID, "音乐视频", "", "", "bilibili")]),
        get_bilibili_denied_ids=AsyncMock(return_value=set()),
        get_bilibili_video_url=AsyncMock(side_effect=BilibiliAccessError(reason)),
        get_bilibili_audio_urls=AsyncMock(side_effect=BilibiliAccessError(reason)),
    )
    plugin._audio_cache = SimpleNamespace(get_or_download=AsyncMock(), get_or_download_bilibili_video=AsyncMock())
    plugin.ctx.send.custom = AsyncMock()
    query = f"https://www.bilibili.com/video/{_BVID}/" if is_link else "音乐视频"

    if use_tool:
        result = await plugin.handle_search_music(query=query, music_platform="B站", stream_id="stream")
        assert reason in result["content"]
        plugin.ctx.send.text.assert_not_awaited()
    else:
        sent, _receipt, _handled = await plugin.handle_music_command(stream_id="stream", text=f"/点歌 B站 {query}")
        assert not sent
        plugin.ctx.send.text.assert_awaited_once()
        assert reason in plugin.ctx.send.text.await_args.args[0]
    assert plugin._api.search.await_count == (0 if is_link else 1)
    plugin._audio_cache.get_or_download.assert_not_awaited()
    plugin._audio_cache.get_or_download_bilibili_video.assert_not_awaited()
    plugin.ctx.send.custom.assert_not_awaited()
