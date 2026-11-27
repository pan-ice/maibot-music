from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Dict, Literal, Tuple
from unittest.mock import AsyncMock, Mock

import json

from maibot_music_test_target.music_models import MusicPlatformUnavailable, SongInfo
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig
from maibot_music_test_target.public_sources import PublicMusicSources
from maibot_music_test_target.url_parser import parse_music_url, public_song_page
import httpx
import pytest

_TRACK_ID = "7682359221421754420"
_BVID = "BV1GJ411x7h7"
_BILI_MP4_URL = "https://cdn.bilivideo.com/video.mp4"
_KUGOU_HASH = "A9916DF27CCC9B13CC8E90C97A3DCECC"


@asynccontextmanager
async def _sources(
    handler: Callable[[httpx.Request], httpx.Response], *, qishui_url: str = "", qishui_key: str = "",
) -> AsyncIterator[PublicMusicSources]:
    sources = PublicMusicSources(3, qishui_url, qishui_key)
    await sources.close()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sources._client = client
        yield sources


@pytest.mark.parametrize(("url", "expected"), [
    ("https://music.163.com/#/song?id=123", ("163", "123")),
    ("https://i.y.qq.com/v8/playsong.html?from=share&songmid=01abc", ("qq", "01abc")),
    (f"https://music.douyin.com/qishui/share/track?track_id={_TRACK_ID}", ("qishui", _TRACK_ID)),
    (f"https://www.qishui.com/track/{_TRACK_ID}", ("qishui", _TRACK_ID)),
    (f"www.bilibili.com/video/{_BVID}/?p=2", ("bilibili", f"{_BVID}:2")),
    ("https://m.bilibili.com/video/av1234", ("bilibili", "av1234")),
    (f"https://m.kugou.com/share/song.html?hash={_KUGOU_HASH}&albumid=1", ("kugou", f"{_KUGOU_HASH}:1")),
    ("https://www.kugou.com/song/cpzxud0.html", ("kugou", "slug:cpzxud0")),
    ("https://b23.tv/TQnzTG", ("bilibili_short", "TQnzTG")),
    ("https://qishui.douyin.com/s/abc/", ("qishui_short", "abc")),
    ("https://t1.kugou.com/abc", ("kugou_short", "abc")),
    ("https://example.invalid/path/music.163.com/song?id=1", None),
    ("https://example.invalid/?target=https://b23.tv/Abcd", None),
    ("https://www.qishui.com/share/playlist?playlist_id=123", None),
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
        return httpx.Response(200, json={"status": 1, "data": {"lists": [
            {"FileHash": _KUGOU_HASH.lower(), "AlbumID": 42, "SongName": "<em>歌曲</em>", "SingerName": "歌手"},
        ]}})

    async with _sources(handler) as sources:
        song, = await sources.search("歌曲", "kugou", 2)
    assert song.name == "歌曲"
    assert public_song_page(song.platform, song.song_id) == f"https://www.kugou.com/song/#hash={_KUGOU_HASH}&album_id=42"


@pytest.mark.asyncio
async def test_qishui_search_uses_only_configured_service() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "music-gateway.test"
        assert request.url.path == "/search/qs/中文歌曲"
        assert request.headers["X-Server-Key"] == "test-key"
        return httpx.Response(200, json={"code": 0, "data": {"list": [
            {"songmid": _TRACK_ID, "name": "中文歌曲", "singer": "歌手", "albumName": "专辑"},
        ]}})

    async with _sources(handler, qishui_url="https://music-gateway.test", qishui_key="test-key") as sources:
        expected = SongInfo(_TRACK_ID, "中文歌曲", "歌手", "专辑", "qishui")
        assert await sources.search("中文歌曲", "qishui", 5) == [expected]
    async with _sources(handler) as sources:
        with pytest.raises(MusicPlatformUnavailable, match="search_api_url"):
            await sources.search("中文歌曲", "qishui", 5)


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
@pytest.mark.parametrize(
    "detail",
    [{"is_upower_exclusive": True}, {"is_chargeable_season": True}, {"rights": {"ugc_pay": 1}}],
    ids=["upower", "chargeable-season", "paid-video"],
)
async def test_bilibili_video_does_not_fetch_restricted_play_data(detail: Dict[str, Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/view")
        return httpx.Response(200, json={"code": 0, "data": {"cid": 20, **detail}})

    async with _sources(handler) as sources:
        assert await sources.bilibili_video_url(_BVID) is None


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


@pytest.mark.asyncio
@pytest.mark.parametrize("encrypted", [True, False])
async def test_qishui_only_returns_unencrypted_public_media(encrypted: bool) -> None:
    url = "https://cdn.douyinvod.com/public-audio"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["track_id"] == _TRACK_ID
        page_data = {"loaderData": {"track_page": {"track_id": _TRACK_ID, "audioWithLyricsOption": {
            "status_code": 0, "encrypt": encrypted, "url": url,
        }}}}
        return httpx.Response(200, text=f"<script>window._ROUTER_DATA={json.dumps(page_data)}</script>")

    async with _sources(handler) as sources:
        assert await sources.audio_url("qishui", _TRACK_ID) == (None if encrypted else url)


def _plugin() -> MusicPlugin:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig()
    plugin._ctx = SimpleNamespace(send=SimpleNamespace(text=AsyncMock(return_value=True)), logger=Mock())
    return plugin


@pytest.mark.asyncio
@pytest.mark.parametrize(("alias", "platform"), [
    ("汽", "qishui"), ("QS", "qishui"),
    ("B", "bilibili"), ("BiLi", "bilibili"), ("哔哩", "bilibili"), ("哔站", "bilibili"),
    ("酷", "kugou"), ("KG", "kugou"),
    ("WY", "163"), ("WYY", "163"), ("NCM", "163"), ("QQ", "qq"),
])
async def test_platform_aliases_work_in_command_tool_and_default_config(alias: str, platform: str) -> None:
    plugin = _plugin()
    search = AsyncMock(return_value=[])
    plugin._api = SimpleNamespace(search=search)

    await plugin.handle_music_command(stream_id="stream", text=f"/点歌 {alias} 晴天")
    search.assert_awaited_once_with("晴天", platform, limit=5)

    search.reset_mock()
    await plugin.handle_search_music(query="晴天", platform=alias, stream_id="stream")
    search.assert_awaited_once_with("晴天", platform, limit=5)

    plugin._plugin_config_instance.music.default_platform = alias
    assert plugin._resolve_platform() == platform


@pytest.mark.asyncio
async def test_platform_alias_does_not_match_song_title_prefix() -> None:
    plugin = _plugin()
    search = AsyncMock(return_value=[])
    plugin._api = SimpleNamespace(search=search)

    await plugin.handle_music_command(stream_id="stream", text="/点歌 Boys Don't Cry")

    search.assert_awaited_once_with("Boys Don't Cry", "163", limit=5)


@pytest.mark.asyncio
async def test_tool_selects_explicit_kugou_and_reports_link_not_playback() -> None:
    plugin = _plugin()
    song = SongInfo(f"{_KUGOU_HASH}:0", "测试歌曲", "", "", "kugou")
    plugin._api = SimpleNamespace(search=AsyncMock(return_value=[song]))

    result = await plugin.handle_search_music(query="测试歌曲", platform="酷狗", stream_id="stream")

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
async def test_bilibili_voice_sends_the_cached_m4a_reference(override: bool) -> None:
    plugin = _plugin()
    music = plugin.config.music
    music.play_mode = "link_card" if override else "voice"
    music.voice_source = "remote" if override else "local"
    plugin.config.bilibili.output_mode = "voice" if override else "inherit"
    url = "https://cdn.bilivideo.com/audio.m4s"
    reference = f"/shared/bilibili_{_BVID}.m4a"
    path = Path(f"bilibili_{_BVID}.m4a")
    plugin._api = SimpleNamespace(get_song_url=AsyncMock(return_value=url))
    plugin._audio_cache = SimpleNamespace(
        get_or_download=AsyncMock(return_value=path), napcat_path=Mock(return_value=reference), release=AsyncMock(),
    )
    plugin.ctx.send.custom = AsyncMock(return_value=True)

    assert await plugin._send_song(SongInfo(_BVID, "音乐视频", "", "", "bilibili"), "stream")
    plugin._api.get_song_url.assert_awaited_once_with(_BVID, "bilibili", "", mp3_only=False)
    plugin.ctx.send.custom.assert_awaited_once_with("voiceurl", {"url": reference}, "stream")
    plugin._audio_cache.release.assert_awaited_once_with(path)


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
    plugin.config.music.play_mode = "link_card"
    song_id = f"{_BVID}:2"
    song = SongInfo(song_id, "音乐视频", "", "", "bilibili")
    path = Path(f"bilibili_{_BVID}_2.mp4")
    reference = f"/shared/{path.name}"
    plugin._api = SimpleNamespace(
        search=AsyncMock(return_value=[song]),
        get_bilibili_video_url=AsyncMock(return_value=_BILI_MP4_URL if has_mp4 else None),
    )
    plugin._audio_cache = SimpleNamespace(
        get_or_download_bilibili_video=AsyncMock(return_value=path),
        napcat_path=Mock(return_value=reference),
        release=AsyncMock(),
    )
    plugin.ctx.send.custom = AsyncMock(return_value=True)

    if use_tool:
        result = await plugin.handle_search_music(query="音乐视频", platform="B站", stream_id="stream")
        assert ("已发送B站视频" if has_mp4 else "未能发送B站视频") in result["content"]
        plugin.ctx.send.text.assert_not_awaited()
    else:
        link = f"https://www.bilibili.com/video/{_BVID}/?p=2"
        result = await plugin.handle_music_command(stream_id="stream", text=f"/点歌 B站 {link}")
        assert result[0] is has_mp4
        if not has_mp4:
            plugin.ctx.send.text.assert_awaited_once_with("B 站视频未发送：B 站未提供完整的公开 MP4 视频", "stream")

    plugin._api.get_bilibili_video_url.assert_awaited_once_with(song_id)
    if has_mp4:
        plugin._audio_cache.get_or_download_bilibili_video.assert_awaited_once_with(song_id, _BILI_MP4_URL)
        plugin.ctx.send.custom.assert_awaited_once_with("videourl", {"url": reference}, "stream")
        plugin._audio_cache.release.assert_awaited_once_with(path)
    else:
        plugin._audio_cache.get_or_download_bilibili_video.assert_not_awaited()
        plugin.ctx.send.custom.assert_not_awaited()
