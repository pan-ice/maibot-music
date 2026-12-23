"""发送音频文件时验证平台是否提供了所选曲目的完整音源。"""

from typing import Any, Dict

import httpx
import json
import pytest

from maibot_music_test_target.music_api import MusicSearchClient, resolve_audio_source
from maibot_music_test_target.music_models import MusicPlaybackError, SongInfo


@pytest.mark.asyncio
@pytest.mark.parametrize("web_authorized", [True, False])
async def test_netease_file_source_rejects_trials_and_never_uses_public_redirect(web_authorized: bool) -> None:
    song = SongInfo("123", "作品", "歌手", "", "163")
    audio = "https://m10.music.126.net/123.mp3"
    paths = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        trial = None if web_authorized and request.method == "GET" else {"start": 0, "end": 30}
        return httpx.Response(200, json={"code": 200, "data": [{"url": audio, "freeTrialInfo": trial}]})

    api = object.__new__(MusicSearchClient)
    api._netease_cookie = {}
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as api._netease_client:
        result = await resolve_audio_source(api, song, mp3_only=True, full_track_only=True)

    assert paths == ["/eapi/api/song/enhance/player/url", "/api/song/enhance/player/url"]
    assert result == ("123", audio if web_authorized else None, [])


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "track_id", "track_code"), [
    (403, 123, 200), (200, 999, 200), (200, 123, 403), ("200", "123", "403"),
])
@pytest.mark.parametrize("valid_web", [False, True])
async def test_netease_file_source_checks_track_and_status_on_both_endpoints(
    code: int | str, track_id: int | str, track_code: int | str, valid_web: bool,
) -> None:
    song = SongInfo("123", "作品", "歌手", "", "163")
    audio = "https://m10.music.126.net/123.mp3"
    methods = []

    def respond(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if valid_web and request.method == "GET":
            return httpx.Response(200, json={"code": "200", "data": [{"id": "123", "code": 200, "url": audio}]})
        return httpx.Response(200, json={"code": code, "data": [{
            "id": track_id, "code": track_code, "url": "https://m10.music.126.net/rejected.mp3", "freeTrialInfo": None,
        }]})

    api = object.__new__(MusicSearchClient)
    api._netease_cookie = {}
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as api._netease_client:
        result = await resolve_audio_source(api, song, mp3_only=True, full_track_only=True)

    assert methods == ["POST", "GET"]
    assert result == ("123", audio if valid_web else None, [])


@pytest.mark.asyncio
@pytest.mark.parametrize(("mp3_only", "full_track_only"), [(True, True), (True, False), (False, False)])
@pytest.mark.parametrize("identity", [{"mid": "another-song"}, {"mid": ""}, {}])
async def test_qq_rejects_unverified_song_detail_before_requesting_vkey(
    mp3_only: bool, full_track_only: bool, identity: Dict[str, str],
) -> None:
    song = SongInfo("song", "作品", "歌手", "", "qq")
    methods = []

    def respond(request: httpx.Request) -> httpx.Response:
        req = json.loads(request.content)["req_0"]
        methods.append(req["method"])
        assert req["param"] == {"song_mid": song.song_id}
        track = {**identity, "name": "其他曲目", "file": {"media_mid": "other-media"}}
        return httpx.Response(200, json={"code": 0, "req_0": {"code": 0, "data": {"track_info": track}}})

    api = object.__new__(MusicSearchClient)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as api._qq_client:
        with pytest.raises(MusicPlaybackError, match="与所选曲目不符"):
            await resolve_audio_source(api, song, mp3_only=mp3_only, full_track_only=full_track_only)

    assert methods == ["get_song_detail_yqq"]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    {"result": -1}, {"subcode": 1001}, {"songmid": "another-song"}, {"purl": "preview.mp3?vkey=test"},
])
async def test_qq_file_source_uses_only_authorized_matching_mp3(invalid: Dict[str, Any]) -> None:
    song = SongInfo("song", "作品", "歌手", "", "qq", media_id="media")
    domain = "https://isure.stream.qqmusic.qq.com/"
    filenames = ["M800media.mp3", "M500media.mp3"]
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["req_0"]["param"]["filename"])
        high, low = [
            {"filename": name, "result": 0, "songmid": song.song_id, "purl": name + "?vkey=test"}
            for name in filenames
        ]
        high.update(invalid)
        if len(requests) == 2:
            low["purl"] = ""
        return httpx.Response(200, json={"code": 0, "req_0": {"code": 0, "data": {
            "sip": [domain], "midurlinfo": [low, high],
        }}})

    api = object.__new__(MusicSearchClient)
    api._qq_cookie = {}
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as api._qq_client:
        result = await resolve_audio_source(api, song, mp3_only=True, full_track_only=True)
        assert result == ("song", domain + filenames[1] + "?vkey=test", [])
        assert await resolve_audio_source(api, song, mp3_only=True, full_track_only=True) == ("song", None, [])

    assert requests == [filenames, filenames]
