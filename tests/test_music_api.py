from __future__ import annotations

from types import SimpleNamespace
from typing import AsyncIterator
from unittest.mock import AsyncMock

import logging

import anyio
import httpx
import pytest

from maibot_music_test_target import music_api as _MODULE

AlbumOwnership = _MODULE.AlbumOwnership
MusicAPIResponseError = _MODULE.MusicAPIResponseError
MusicSearchClient = _MODULE.MusicSearchClient
SongInfo = _MODULE.SongInfo


class FakeResponse:
    def __init__(self, data: object, text: str = "") -> None:
        self._data = data
        self.text = text

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self._data


class InvalidJsonResponse(FakeResponse):
    def json(self) -> object:
        raise _MODULE.json.JSONDecodeError("invalid", "<html>", 0)


def make_client() -> MusicSearchClient:
    client = object.__new__(MusicSearchClient)
    client._netease_client = SimpleNamespace(get=AsyncMock())
    client._qq_client = SimpleNamespace(get=AsyncMock(), post=AsyncMock())
    client._netease_cookie = {}
    client._qq_cookie = {
        "uin": "1234567890",
        "qqmusic_key": "configured-key",
    }
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "mime", "resource", "playable"), [
    (200, "text/html", None, False), (403, "audio/mpeg", "/song.mp3", False),
    (404, "application/octet-stream", "/song.mp3", False), (200, "text/html", "/song.mp3", False),
    (200, "application/octet-stream", None, False), (200, "application/octet-stream", "/song.mp3", True),
    (200, "audio/mpeg", "/stream", True),
])
async def test_netease_direct_probe_validates_headers_without_downloading(
    status: int, mime: str, resource: str | None, playable: bool,
) -> None:
    class ProbeBody(httpx.AsyncByteStream):
        read = False
        closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            self.read = True
            yield b"payload"

        async def aclose(self) -> None:
            self.closed = True

    body = ProbeBody()

    def handler(request: httpx.Request) -> httpx.Response:
        if resource and request.url.host == "music.163.com":
            return httpx.Response(302, headers={"location": f"https://music.126.net{resource}"})
        return httpx.Response(status, headers={"content-type": mime}, stream=body)

    client = make_client()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client._netease_client:
        url = await client._get_netease_direct_url("123")
    assert url == (f"https://music.126.net{resource}" if playable else None)
    assert body.closed and not body.read


@pytest.mark.asyncio
@pytest.mark.parametrize(("scheme", "port"), [("http", 80), ("https", 443)])
async def test_onebot_connects_to_adapter_instead_of_environment_proxy(
    scheme: str, port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for variable in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(variable, "http://proxy.invalid:8080")
    monkeypatch.setenv("no_proxy", "")
    connect = AsyncMock(side_effect=OSError("offline route probe"))
    monkeypatch.setattr(anyio, "connect_tcp", connect)

    client = MusicSearchClient(napcat_url=f"{scheme}://onebot.invalid")
    try:
        await client.get_raw_message(1)
        connect.assert_awaited_once()
        assert connect.await_args.kwargs["remote_host"] == "onebot.invalid"
        assert connect.await_args.kwargs["remote_port"] == port
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_qq_client_uses_configured_login_cookie() -> None:
    client = MusicSearchClient(
        qq_cookie={
            "uin": " 1234567890 ",
            "qqmusic_key": " configured-key ",
        }
    )

    try:
        request = client._qq_client.build_request(
            "POST",
            "https://u.y.qq.com/cgi-bin/musicu.fcg",
        )

        assert "uin=1234567890" in request.headers["cookie"]
        assert "qqmusic_key=configured-key" in request.headers["cookie"]
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("qq_cookie", "expected_missing"),
    [
        ({}, "qq.uin, qq.qqmusic_key"),
        ({"uin": "1234567890"}, "qq.qqmusic_key"),
        ({"qqmusic_key": "configured-key"}, "qq.uin"),
        ({"uin": " ", "qqmusic_key": "\t"}, "qq.uin, qq.qqmusic_key"),
    ],
)
async def test_search_qq_requires_complete_login_credentials(
    qq_cookie: dict[str, str],
    expected_missing: str,
) -> None:
    client = make_client()
    client._qq_cookie = qq_cookie

    with pytest.raises(_MODULE.MusicPlatformUnavailable) as exc_info:
        await client.search_qq("测试")

    assert str(exc_info.value) == f"QQ音乐搜索需要登录，缺少配置: {expected_missing}"
    client._qq_client.post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("album_name", ["测试专辑", None])
async def test_search_netease_parses_valid_response(album_name: str | None) -> None:
    client = make_client()
    client._netease_client.get.return_value = FakeResponse(
        {
            "code": 200,
            "result": {
                "songs": [
                    {
                        "id": 123,
                        "name": "测试歌曲",
                        "artists": [{"name": "Artist, Jr."}, {"name": "测试歌手"}],
                        "album": {"id": 456, "name": album_name},
                    }
                ]
            },
        }
    )

    results = await client.search_netease("测试", limit=3)

    assert len(results) == 1
    assert results[0].song_id == "123"
    assert results[0].artists == "Artist, Jr., 测试歌手"
    assert results[0].album == (album_name or "")
    assert results[0].album_id == "456"
    assert results[0].artist_names == ("Artist, Jr.", "测试歌手")
    client._netease_client.get.assert_awaited_once_with(
        "https://music.163.com/api/search/get/web",
        params={"s": "测试", "type": "1", "limit": "3", "offset": "0"},
    )


@pytest.mark.asyncio
async def test_netease_album_ownership_uses_login_and_deduplicates_albums() -> None:
    client = make_client()
    client._netease_cookie = {"MUSIC_U": "test-login"}
    paid = {"albumfee": 4, "price": 20}

    def detail(album_id: str, *, visitor_id: int, has_album: bool, product: dict[str, object]) -> FakeResponse:
        return FakeResponse({
            "code": 200, "album": {"albumId": int(album_id)}, "visitorId": visitor_id,
            "hasAlbum": has_album, "product": product,
        })

    responses = {
        "1": detail("1", visitor_id=123, has_album=True, product=paid),
        "2": detail("2", visitor_id=123, has_album=False, product=paid),
        "3": detail("3", visitor_id=0, has_album=False, product=paid),
        "4": detail("4", visitor_id=123, has_album=False, product={**paid, "isFree": True}),
        "5": FakeResponse({"code": 404, "message": "无专辑商品"}),
    }

    async def get_detail(url: str, *, params: dict[str, str], follow_redirects: bool) -> FakeResponse:
        assert url == "https://music.163.com/api/vipmall/albumproduct/detail"
        assert not follow_redirects
        return responses[params["id"]]

    client._netease_client.get.side_effect = get_detail
    songs = [SongInfo(f"song-{album}", "歌曲", "歌手", "专辑", "163", album_id=album) for album in responses]
    songs.append(SongInfo("same-album", "同专辑另一首", "歌手", "专辑", "163", album_id="1"))

    assert await client.get_album_ownership("163", songs) == {
        "song-1": AlbumOwnership.OWNED, "same-album": AlbumOwnership.OWNED, "song-2": AlbumOwnership.UNOWNED,
    }
    assert client._netease_client.get.await_count == len(responses)


@pytest.mark.asyncio
@pytest.mark.parametrize("signed_in", [True, False])
async def test_qq_album_ownership_never_uses_anonymous_buy_zero_to_hide_tracks(signed_in: bool) -> None:
    client = make_client()
    songs = [
        SongInfo("owned", "歌曲", "歌手", "专辑", "qq", album_mid="ownedMid"),
        SongInfo("unowned", "歌曲", "歌手", "专辑", "qq", album_id="42"),
        SongInfo("same", "另一首", "歌手", "专辑", "qq", album_id="42", priced_album=True),
        SongInfo("regular", "歌曲", "歌手", "专辑", "qq", album_mid="regularMid"),
        SongInfo("paid", "歌曲", "歌手", "专辑", "qq", album_mid="paidMid"),
    ]
    client._qq_client.post.return_value = FakeResponse({
        "code": 0,
        "req_0": {"code": 0, "data": {"buy": 1, "price": 0}},
        "req_1": {"code": 0, "data": {"buy": 0, "price": 0}},
        "req_2": {"code": 0, "data": {"buy": 0, "price": 0}},
        "req_3": {"code": 0, "data": {"buy": 0, "price": 2000}},
    })
    order_status = {"code": 0, "data": {"albumlist": [], "total": 0}} if signed_in else {"code": 1000}
    client._qq_client.get.return_value = FakeResponse(order_status)

    states = await client.get_album_ownership("qq", songs)

    assert states == ({
        "owned": AlbumOwnership.OWNED, "unowned": AlbumOwnership.UNOWNED,
        "same": AlbumOwnership.UNOWNED, "paid": AlbumOwnership.UNOWNED,
    } if signed_in else {"owned": AlbumOwnership.OWNED})
    client._qq_client.post.assert_awaited_once()
    sent = client._qq_client.post.await_args.kwargs["json"]
    assert sent["req_0"] == {
        "module": "mall.MusicMallSvr", "method": "QueryAlbumDetail", "param": {"albumid": 0, "albummid": "ownedMid"},
    }
    assert sent["req_1"]["param"] == {"albumid": 42, "albummid": ""}
    assert "req_4" not in sent
    client._qq_client.get.assert_awaited_once()
    assert client._qq_client.get.await_args.args[0] == "https://c.y.qq.com/shop/fcgi-bin/fcg_get_order"
    assert client._qq_client.get.await_args.kwargs["params"]["type"] == 1


@pytest.mark.asyncio
async def test_album_ownership_is_not_assumed_without_credentials_or_for_other_platforms() -> None:
    client = make_client()
    client._qq_cookie = {}

    for platform in ("163", "qq", "bilibili", "kugou"):
        song = SongInfo("song", "歌曲", "歌手", "专辑", platform, album_id="42", priced_album=True)
        assert await client.get_album_ownership(platform, [song]) == {}

    client._netease_client.get.assert_not_awaited()
    client._qq_client.post.assert_not_awaited()
    client._qq_client.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_netease_eapi_reuses_search_session_cookie() -> None:
    captured_requests: list[_MODULE.httpx.Request] = []

    def handler(request: _MODULE.httpx.Request) -> _MODULE.httpx.Response:
        captured_requests.append(request)
        if request.url.path == "/api/search/get/web":
            return _MODULE.httpx.Response(
                200,
                headers={"Set-Cookie": "NMTID=session-id; Domain=.music.163.com; Path=/"},
                json={"code": 200, "result": {}},
                request=request,
            )
        if request.url.path == "/redirect":
            return _MODULE.httpx.Response(
                302,
                headers={"Location": "https://example.test/song.mp3"},
                request=request,
            )
        if request.url.host == "example.test":
            return _MODULE.httpx.Response(200, request=request)
        return _MODULE.httpx.Response(
            200,
            json={
                "code": 200,
                "data": [{"url": "https://example.test/song.mp3"}],
            },
            request=request,
        )

    client = MusicSearchClient(
        netease_cookie={
            "MUSIC_U": "configured-music-u",
            "__csrf": "configured-csrf",
        }
    )
    netease_cookies = client._netease_client.cookies
    await client._netease_client.aclose()
    client._netease_client = _MODULE.httpx.AsyncClient(
        headers=_MODULE._NETEASE_HEADERS,
        cookies=netease_cookies,
        transport=_MODULE.httpx.MockTransport(handler),
        timeout=_MODULE._REQUEST_TIMEOUT,
        follow_redirects=True,
    )

    try:
        await client.search_netease("测试", limit=1)
        audio_url = await client._get_netease_eapi_url("123", 320000)

        assert audio_url == "https://example.test/song.mp3"
        assert len(captured_requests) == 2
        eapi_request = captured_requests[1]
        assert eapi_request.url.host == "interface.music.163.com"
        assert "NMTID=session-id" in eapi_request.headers["cookie"]
        assert "MUSIC_U=configured-music-u" in eapi_request.headers["cookie"]
        assert "__csrf=configured-csrf" in eapi_request.headers["cookie"]
        assert eapi_request.headers["user-agent"] == _MODULE._EAPI_HEADERS["User-Agent"]
        assert eapi_request.headers["referer"] == _MODULE._EAPI_HEADERS["Referer"]

        external_request = client._netease_client.build_request(
            "GET",
            "https://example.test/song.mp3",
        )
        assert "cookie" not in external_request.headers

        redirect_response = await client._netease_client.get(
            "https://music.163.com/redirect",
        )
        assert redirect_response.status_code == 200
        assert "MUSIC_U=configured-music-u" in captured_requests[2].headers["cookie"]
        assert "__csrf=configured-csrf" in captured_requests[2].headers["cookie"]
        assert "cookie" not in captured_requests[3].headers
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_netease_eapi_refreshes_url_after_cold_session_initialization() -> None:
    captured_requests: list[_MODULE.httpx.Request] = []

    def handler(request: _MODULE.httpx.Request) -> _MODULE.httpx.Response:
        captured_requests.append(request)
        response_url = (
            "https://example.test/cold.mp3"
            if len(captured_requests) == 1
            else "https://example.test/initialized.mp3"
        )
        headers = {}
        if len(captured_requests) == 1:
            headers["Set-Cookie"] = "NMTID=session-id; Domain=.music.163.com; Path=/"
        return _MODULE.httpx.Response(
            200,
            headers=headers,
            json={"code": 200, "data": [{"url": response_url}]},
            request=request,
        )

    client = MusicSearchClient()
    await client._netease_client.aclose()
    client._netease_client = _MODULE.httpx.AsyncClient(
        headers=_MODULE._NETEASE_HEADERS,
        transport=_MODULE.httpx.MockTransport(handler),
        timeout=_MODULE._REQUEST_TIMEOUT,
        follow_redirects=True,
    )

    try:
        audio_url = await client._get_netease_eapi_url("123", 320000)

        assert audio_url == "https://example.test/initialized.mp3"
        assert len(captured_requests) == 2
        assert "cookie" not in captured_requests[0].headers
        assert "NMTID=session-id" in captured_requests[1].headers["cookie"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_netease_eapi_does_not_follow_redirects() -> None:
    captured_requests: list[_MODULE.httpx.Request] = []

    def handler(request: _MODULE.httpx.Request) -> _MODULE.httpx.Response:
        captured_requests.append(request)
        if request.url.host == "interface.music.163.com":
            return _MODULE.httpx.Response(
                302,
                headers={"Location": "https://example.test/redirected"},
                request=request,
            )
        return _MODULE.httpx.Response(200, request=request)

    client = MusicSearchClient()
    await client._netease_client.aclose()
    client._netease_client = _MODULE.httpx.AsyncClient(
        headers=_MODULE._NETEASE_HEADERS,
        transport=_MODULE.httpx.MockTransport(handler),
        timeout=_MODULE._REQUEST_TIMEOUT,
        follow_redirects=True,
    )
    client._netease_client.cookies.set(
        "NMTID",
        "session-id",
        domain=".music.163.com",
        path="/",
    )

    try:
        audio_url = await client._get_netease_eapi_url("123", 320000)

        assert audio_url is None
        assert len(captured_requests) == 1
        assert captured_requests[0].url.host == "interface.music.163.com"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_search_netease_accepts_valid_empty_result() -> None:
    client = make_client()
    client._netease_client.get.return_value = FakeResponse({"code": 200, "result": {}})

    assert await client.search_netease("不存在") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "message"),
    [
        ({"code": 200, "result": "异常响应"}, "result_type=str result='异常响应'"),
        ({"code": 500, "result": {}}, "code=500"),
        ({"code": 200, "result": {"songs": "异常响应"}}, "songs 不是列表"),
    ],
)
async def test_search_netease_rejects_invalid_response(response: object, message: str) -> None:
    client = make_client()
    client._netease_client.get.return_value = FakeResponse(response)

    with pytest.raises(MusicAPIResponseError, match=message):
        await client.search_netease("everlasting liberty")


@pytest.mark.asyncio
async def test_search_netease_preserves_full_string_result_in_diagnostic() -> None:
    client = make_client()
    result = "异常响应" * 3000
    client._netease_client.get.return_value = FakeResponse({"code": 200, "result": result})

    with pytest.raises(MusicAPIResponseError) as exc_info:
        await client.search_netease("测试")

    message = str(exc_info.value)
    assert f"result={result[:512]!r}" in message
    assert f"result_length={len(result)}" in message
    assert result not in message

    diagnostic = exc_info.value.diagnostic_message()
    assert result in diagnostic
    assert "truncated original_length" not in diagnostic


@pytest.mark.asyncio
async def test_search_netease_rejects_invalid_json() -> None:
    client = make_client()
    client._netease_client.get.return_value = InvalidJsonResponse(None)

    with pytest.raises(MusicAPIResponseError, match="不是有效 JSON"):
        await client.search_netease("everlasting liberty")


@pytest.mark.asyncio
async def test_search_netease_timeout_preserves_reason() -> None:
    client = make_client()
    client._netease_client.get.side_effect = _MODULE.httpx.ReadTimeout("request timed out")

    with pytest.raises(MusicAPIResponseError, match="网易云音乐搜索超时") as exc_info:
        await client.search_netease("测试")

    diagnostic = exc_info.value.diagnostic_message()
    assert "ReadTimeout" in diagnostic
    assert "request timed out" in diagnostic


@pytest.mark.asyncio
async def test_search_netease_http_error_preserves_full_response() -> None:
    client = make_client()
    body = "上游拦截响应" * 3000
    request = _MODULE.httpx.Request("GET", "https://music.163.com/api/search/get/web")
    client._netease_client.get.return_value = _MODULE.httpx.Response(
        403,
        request=request,
        text=body,
    )

    with pytest.raises(MusicAPIResponseError, match="status=403") as exc_info:
        await client.search_netease("测试")

    diagnostic = exc_info.value.diagnostic_message()
    assert body in diagnostic
    assert "truncated original_length" not in diagnostic


@pytest.mark.asyncio
async def test_search_netease_network_error_preserves_reason() -> None:
    client = make_client()
    client._netease_client.get.side_effect = _MODULE.httpx.ConnectError("connection refused")

    with pytest.raises(MusicAPIResponseError, match="网易云音乐搜索网络异常") as exc_info:
        await client.search_netease("测试")

    diagnostic = exc_info.value.diagnostic_message()
    assert "ConnectError" in diagnostic
    assert "connection refused" in diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize(("album_name", "legacy_album_name", "expected_album"), [
    ("测试专辑", None, "测试专辑"),
    (None, "测试旧字段", "测试旧字段"),
    (None, None, ""),
])
async def test_search_qq_extracts_media_mid(
    album_name: str | None, legacy_album_name: str | None, expected_album: str,
) -> None:
    client = make_client()
    client._qq_client.post.return_value = FakeResponse(
        {
            "code": 0,
            "req_1": {
                "code": 0,
                "data": {
                    "body": {
                        "song": {
                            "list": [
                                {
                                    "mid": "song-mid",
                                    "name": "测试歌曲",
                                    "singer": [{"name": "测试歌手"}],
                                    "album": {"id": 789, "name": album_name},
                                    "albumname": legacy_album_name,
                                    "pay": {"price_album": 2500},
                                    "file": {"media_mid": "media-mid"},
                                }
                            ]
                        }
                    }
                },
            },
        }
    )

    results = await client.search_qq("测试")

    assert len(results) == 1
    assert results[0].song_id == "song-mid"
    assert results[0].media_id == "media-mid"
    assert results[0].album == expected_album
    assert results[0].album_id == "789"
    assert results[0].priced_album
    assert results[0].artist_names == ("测试歌手",)
    client._qq_client.post.assert_awaited_once()
    req_data = client._qq_client.post.await_args.kwargs["json"]
    assert req_data["loginUin"] == "1234567890"
    assert req_data["comm"]["uin"] == "1234567890"
    assert req_data["comm"]["authst"] == "configured-key"


@pytest.mark.asyncio
async def test_search_qq_rejects_business_error() -> None:
    client = make_client()
    client._qq_client.post.return_value = FakeResponse(
        {
            "code": 0,
            "traceid": "trace-123",
            "req_1": {
                "code": 2001,
                "data": {
                    "area": "sz",
                    "feedbackURL": "https://y.qq.com/wk_v17/common_login.html#/login?QQAppid=100497308",
                    "reason": "需要登录",
                    "authst": "secret-authst",
                    "MUSIC_A": "secret-music-a",
                    "MUSIC_U": "secret-music-u",
                    "token": "secret-token",
                },
            },
        }
    )

    with pytest.raises(
        MusicAPIResponseError,
        match="登录态失效或被拒绝.*module_code=2001",
    ) as exc_info:
        await client.search_qq("测试")

    diagnostic = exc_info.value.diagnostic_message()
    assert '"traceid":"trace-123"' in diagnostic
    assert '"area":"sz"' in diagnostic
    assert '"feedbackURL":"https://y.qq.com/wk_v17/common_login.html#/login?QQAppid=100497308"' in diagnostic
    assert '"reason":"需要登录"' in diagnostic
    assert diagnostic.count("[REDACTED]") == 4
    assert "secret-authst" not in diagnostic
    assert "secret-music-a" not in diagnostic
    assert "secret-music-u" not in diagnostic
    assert "secret-token" not in diagnostic


@pytest.mark.asyncio
async def test_search_qq_preserves_full_large_error_response() -> None:
    client = make_client()
    reason = "完整上游错误内容" * 2000
    client._qq_client.post.return_value = FakeResponse(
        {
            "code": 0,
            "req_1": {
                "code": 2001,
                "data": {"reason": reason},
            },
        }
    )

    with pytest.raises(MusicAPIResponseError) as exc_info:
        await client.search_qq("测试")

    diagnostic = exc_info.value.diagnostic_message()
    assert reason in diagnostic
    assert "truncated original_length" not in diagnostic


@pytest.mark.asyncio
async def test_search_qq_invalid_json_redacts_text_response() -> None:
    client = make_client()
    client._qq_client.post.return_value = InvalidJsonResponse(
        None,
        (
            "upstream failed token='space separated secret'; "
            "Authorization: Bearer secret-authorization\n"
            "Cookie: session=secret-session; MUSIC_U=secret-music-u\n"
            'callback({"credential":{"primary":"secret-primary"},'
            '"ticket":["secret-a","secret-b"],'
            '"secret":"escaped \\"secret-value\\" text"});\n'
            "reason=访问过于频繁; "
            "qqmusic_key=secret-qqmusic-key; "
            "qm_keyst=secret-qm-keyst; "
            "p_skey=secret-p-skey; "
            "skey=secret-skey; "
            "MUSIC_A=secret-music-a"
        ),
    )

    with pytest.raises(MusicAPIResponseError, match="不是有效 JSON") as exc_info:
        await client.search_qq("测试")

    diagnostic = exc_info.value.diagnostic_message()
    assert "upstream failed" in diagnostic
    assert "reason=访问过于频繁" in diagnostic
    assert diagnostic.count("[REDACTED]") == 11
    assert "space separated secret" not in diagnostic
    assert "secret-authorization" not in diagnostic
    assert "secret-session" not in diagnostic
    assert "secret-music-u" not in diagnostic
    assert "secret-primary" not in diagnostic
    assert "secret-a" not in diagnostic
    assert "secret-b" not in diagnostic
    assert "secret-value" not in diagnostic
    assert "secret-qqmusic-key" not in diagnostic
    assert "secret-qm-keyst" not in diagnostic
    assert "secret-p-skey" not in diagnostic
    assert "secret-skey" not in diagnostic
    assert "secret-music-a" not in diagnostic


@pytest.mark.asyncio
async def test_search_qq_network_error_preserves_reason() -> None:
    client = make_client()
    client._qq_client.post.side_effect = _MODULE.httpx.ConnectError("connection refused")

    with pytest.raises(MusicAPIResponseError, match="QQ音乐搜索网络异常") as exc_info:
        await client.search_qq("测试")

    diagnostic = exc_info.value.diagnostic_message()
    assert "ConnectError" in diagnostic
    assert "connection refused" in diagnostic


@pytest.mark.asyncio
async def test_qq_song_detail_extracts_media_mid() -> None:
    client = make_client()
    client._qq_client.post.return_value = FakeResponse(
        {
            "code": 0,
            "req_0": {
                "code": 0,
                "data": {
                    "track_info": {
                        "mid": "song-mid",
                        "name": "测试歌曲",
                        "singer": [{"name": "测试歌手"}],
                        "album": {"name": "测试专辑"},
                        "file": {"media_mid": "different-media-mid"},
                    }
                },
            },
        }
    )

    detail = await client.get_qq_song_detail("song-mid")

    assert detail is not None
    assert detail.media_id == "different-media-mid"


@pytest.mark.asyncio
async def test_qq_song_detail_rejects_business_error() -> None:
    client = make_client()
    client._qq_client.post.return_value = FakeResponse(
        {"code": 0, "req_0": {"code": 1000, "data": {}}}
    )

    with pytest.raises(MusicAPIResponseError, match="QQ音乐歌曲详情业务失败"):
        await client.get_qq_song_detail("song-mid")


@pytest.mark.asyncio
async def test_qq_song_detail_rejects_invalid_json() -> None:
    client = make_client()
    client._qq_client.post.return_value = InvalidJsonResponse(None)

    with pytest.raises(MusicAPIResponseError, match="歌曲详情响应不是有效 JSON"):
        await client.get_qq_song_detail("song-mid")


@pytest.mark.asyncio
async def test_qq_local_mode_requests_only_mp3_candidates() -> None:
    client = make_client()
    client._get_qq_vkey_batch = AsyncMock(return_value="https://example.test/song.mp3")

    await client._get_qq_song_url("song-mid", "media-mid", mp3_only=True)

    client._get_qq_vkey_batch.assert_awaited_once_with(
        [
            "M800media-mid.mp3",
            "M500media-mid.mp3",
        ],
        "song-mid",
    )


@pytest.mark.asyncio
async def test_qq_remote_mode_preserves_all_candidates() -> None:
    client = make_client()
    client._get_qq_vkey_batch = AsyncMock(return_value="https://example.test/song.flac")

    await client._get_qq_song_url("song-mid", "media-mid", mp3_only=False)

    client._get_qq_vkey_batch.assert_awaited_once_with(
        [
            "F000media-mid.flac",
            "M800media-mid.mp3",
            "M500media-mid.mp3",
            "C400media-mid.m4a",
        ],
        "song-mid",
    )


@pytest.mark.asyncio
async def test_qq_missing_media_mid_uses_song_mid_as_resource_id() -> None:
    client = make_client()
    client._get_qq_vkey_batch = AsyncMock(return_value=None)

    await client._get_qq_song_url("song-mid", mp3_only=True)

    client._get_qq_vkey_batch.assert_awaited_once_with(
        ["M800song-mid.mp3", "M500song-mid.mp3"],
        "song-mid",
    )


@pytest.mark.asyncio
async def test_qq_vkey_uses_login_credentials_and_falls_back_by_quality() -> None:
    client = make_client()
    filenames = ["M800media-mid.mp3", "M500media-mid.mp3"]
    client._qq_client.post.return_value = FakeResponse(
        {
            "code": 0,
            "req_0": {
                "code": 0,
                "data": {
                    "sip": ["https://isure.stream.qqmusic.qq.com/"],
                    "midurlinfo": [
                        {"filename": filenames[0], "purl": "", "result": 0},
                        {"filename": filenames[1], "purl": "audio/test.mp3", "result": 0},
                    ],
                },
            },
        }
    )

    audio_url = await client._get_qq_vkey_batch(filenames, "song-mid")

    assert audio_url == "https://isure.stream.qqmusic.qq.com/audio/test.mp3"
    request_data = client._qq_client.post.await_args.kwargs["json"]
    assert request_data["req_0"]["param"]["loginflag"] == 1
    assert request_data["req_0"]["param"]["uin"] == "1234567890"
    assert request_data["loginUin"] == "1234567890"
    assert request_data["comm"]["uin"] == "1234567890"
    assert request_data["comm"]["authst"] == "configured-key"


@pytest.mark.asyncio
async def test_qq_vkey_skips_invalid_url_and_uses_next_quality() -> None:
    client = make_client()
    filenames = ["M800media-mid.mp3", "M500media-mid.mp3"]
    client._qq_client.post.return_value = FakeResponse(
        {
            "code": 0,
            "req_0": {
                "code": 0,
                "data": {
                    "sip": [],
                    "midurlinfo": [
                        {"filename": filenames[0], "purl": "not-a-valid-url", "result": 0},
                        {
                            "filename": filenames[1],
                            "purl": "https://example.test/audio.mp3",
                            "result": 0,
                        },
                    ],
                },
            },
        }
    )

    audio_url = await client._get_qq_vkey_batch(filenames, "song-mid")

    assert audio_url == "https://example.test/audio.mp3"


@pytest.mark.asyncio
async def test_qq_vkey_rejects_business_error() -> None:
    client = make_client()
    client._qq_client.post.return_value = FakeResponse(
        {"code": 0, "req_0": {"code": 1000, "data": {}}}
    )

    assert await client._get_qq_vkey_batch(["M500media-mid.mp3"], "song-mid") is None


@pytest.mark.asyncio
async def test_qq_vkey_logs_empty_candidates(caplog: pytest.LogCaptureFixture) -> None:
    client = make_client()
    client._qq_client.post.return_value = FakeResponse(
        {
            "code": 0,
            "req_0": {
                "code": 0,
                "data": {
                    "sip": ["https://isure.stream.qqmusic.qq.com/"],
                    "midurlinfo": [
                        {
                            "filename": "M500media-mid.mp3",
                            "purl": "",
                            "result": -1,
                            "subcode": 1001,
                        }
                    ],
                },
            },
        }
    )

    with caplog.at_level(logging.WARNING, logger="maibot-music.api"):
        result = await client._get_qq_vkey_batch(["M500media-mid.mp3"], "song-mid")

    assert result is None
    assert "QQ音乐vkey未返回可用音频" in caplog.text
    assert "purl_present" in caplog.text


@pytest.mark.asyncio
async def test_qq_paid_album_card_tries_320k_mp3_when_other_qualities_are_unavailable() -> None:
    client = make_client()
    song = SongInfo(
        "song-mid", "专辑单曲", "歌手", "数字专辑", "qq", media_id="media-mid",
        album_mid="album-mid", priced_album=True,
    )
    filenames = []
    audio = "https://isure.stream.qqmusic.qq.com/M800media-mid.mp3?vkey=test-ticket"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            assert str(request.url) == audio
            assert "Cookie" not in request.headers and "Referer" not in request.headers
            return httpx.Response(200, headers={"Content-Type": "audio/mpeg", "Content-Length": "4096"})
        payload = _MODULE.json.loads(request.content)
        assert payload["comm"]["authst"] == "configured-key"
        filename, = payload["req_0"]["param"]["filename"]
        filenames.append(filename)
        return httpx.Response(200, json={"code": 0, "req_0": {"code": 0, "data": {
            "sip": ["https://isure.stream.qqmusic.qq.com/"],
            "midurlinfo": [{"filename": filename, "purl": audio if filename.startswith("M800") else ""}],
        }}})

    cookies = httpx.Cookies()
    cookies.set("qqmusic_key", "configured-key", domain=".qq.com")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), cookies=cookies, headers=_MODULE._QQ_HEADERS,
    ) as client._qq_client:
        payload = await client.music_card_payload(song)

    assert payload["audio"] == audio
    assert filenames == ["C400media-mid.m4a", "M500media-mid.mp3", "M800media-mid.mp3"]


@pytest.mark.asyncio
async def test_qq_music_card_uses_provided_meta_and_prefers_m4a() -> None:
    client = make_client()
    song = _MODULE.SongInfo(
        song_id="song-mid",
        name="测试歌曲",
        artists="测试歌手",
        album="测试专辑",
        platform="qq",
        media_id="media-mid",
        album_mid="album-mid",
    )
    client.get_qq_song_detail = AsyncMock()
    client._get_qq_vkey_batch = AsyncMock(
        return_value="https://example.test/C400media-mid.m4a?vkey=secret"
    )
    client._card_audio_available = AsyncMock(return_value=True)

    payload = await client.qq_music_card(song)

    assert payload == {
        "type": "custom",
        "url": "https://y.qq.com/n/ryqq/songDetail/song-mid",
        "title": "测试歌曲",
        "image": "https://y.qq.com/music/photo_new/T002R300x300M000album-mid.jpg?max_age=2592000",
        "content": "测试歌手",
        "audio": "https://example.test/C400media-mid.m4a?vkey=secret",
    }
    client.get_qq_song_detail.assert_not_awaited()
    client._get_qq_vkey_batch.assert_awaited_once_with(["C400media-mid.m4a"], "song-mid")
    client._card_audio_available.assert_awaited_once_with(
        client._qq_client, "https://example.test/C400media-mid.m4a?vkey=secret",
    )


@pytest.mark.asyncio
async def test_qq_music_card_unavailable_m4a_uses_mp3() -> None:
    client = make_client()
    song = _MODULE.SongInfo(
        song_id="song-mid",
        name="测试歌曲",
        artists="测试歌手",
        album="测试专辑",
        platform="qq",
        media_id="media-mid",
        album_mid="album-mid",
    )
    client.get_qq_song_detail = AsyncMock()
    client._get_qq_vkey_batch = AsyncMock(
        side_effect=[
            "https://example.test/C400media-mid.m4a?vkey=secret",
            "https://example.test/M500media-mid.mp3?vkey=secret2",
        ]
    )
    client._card_audio_available = AsyncMock(side_effect=[False, True])

    payload = await client.qq_music_card(song)

    assert payload["audio"] == "https://example.test/M500media-mid.mp3?vkey=secret2"
    assert client._get_qq_vkey_batch.await_count == 2
    assert client._get_qq_vkey_batch.await_args_list[0].args == (["C400media-mid.m4a"], "song-mid")
    assert client._get_qq_vkey_batch.await_args_list[1].args == (["M500media-mid.mp3"], "song-mid")


@pytest.mark.asyncio
async def test_qq_music_card_preserves_metadata_without_audio() -> None:
    client = make_client()
    song = _MODULE.SongInfo(
        song_id="song-mid",
        name="测试歌曲",
        artists="测试歌手",
        album="测试专辑",
        platform="qq",
        media_id="media-mid",
        album_mid="album-mid",
    )
    client.get_qq_song_detail = AsyncMock()
    client._get_qq_vkey_batch = AsyncMock(return_value=None)

    payload = await client.qq_music_card(song)

    assert payload is not None
    assert payload["audio"] == ""
    assert payload["type"] == "custom"
    assert payload["title"] == "测试歌曲"


@pytest.mark.asyncio
async def test_qq_music_card_fills_meta_from_detail() -> None:
    client = make_client()
    song = _MODULE.SongInfo(
        song_id="song-mid",
        name="",
        artists="",
        album="",
        platform="qq",
    )
    detail = _MODULE.SongInfo(
        song_id="song-mid",
        name="详情标题",
        artists="详情歌手",
        album="详情专辑",
        platform="qq",
        media_id="detail-media-mid",
        album_mid="detail-album-mid",
    )
    client.get_qq_song_detail = AsyncMock(return_value=detail)
    client._get_qq_vkey_batch = AsyncMock(return_value=None)

    payload = await client.qq_music_card(song)

    assert payload is not None
    assert payload["title"] == "详情标题"
    assert payload["content"] == "详情歌手"
    assert payload["image"] == (
        "https://y.qq.com/music/photo_new/T002R300x300M000detail-album-mid.jpg?max_age=2592000"
    )
    client.get_qq_song_detail.assert_awaited_once_with("song-mid")
    assert [call.args for call in client._get_qq_vkey_batch.await_args_list] == [
        (["C400detail-media-mid.m4a"], "song-mid"),
        (["M500detail-media-mid.mp3"], "song-mid"),
        (["M800detail-media-mid.mp3"], "song-mid"),
    ]


@pytest.mark.asyncio
async def test_qq_music_card_detail_error_without_meta_returns_none() -> None:
    client = make_client()
    song = _MODULE.SongInfo(
        song_id="song-mid",
        name="",
        artists="",
        album="",
        platform="qq",
    )
    client.get_qq_song_detail = AsyncMock(
        side_effect=MusicAPIResponseError("QQ音乐歌曲详情查询超时: song_mid=song-mid")
    )

    assert await client.qq_music_card(song) is None


@pytest.mark.asyncio
async def test_qq_music_card_missing_album_mid_returns_none() -> None:
    client = make_client()
    song = _MODULE.SongInfo(
        song_id="song-mid",
        name="测试歌曲",
        artists="测试歌手",
        album="",
        platform="qq",
        media_id="media-mid",
    )
    client.get_qq_song_detail = AsyncMock(return_value=None)

    assert await client.qq_music_card(song) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("status_code", "content_type", "length", "expected"), [
    (200, "audio/mp4", "4096", True),
    (200, "video/mp4", "4096", True),
    (200, "application/octet-stream", "4096", True),
    (200, "text/html; charset=utf-8", "4096", False),
    (200, "audio/mp4", "0", False),
    (204, "audio/mp4", None, False),
    (302, "audio/mp4", "4096", False),
    (403, "audio/mp4", "4096", False),
])
async def test_card_audio_available_without_credentials(
    status_code: int, content_type: str, length: str | None, expected: bool,
) -> None:
    url = "https://example.test/track.m4a?vkey=offline-ticket"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "HEAD" and str(request.url) == url
        assert "Cookie" not in request.headers and "Referer" not in request.headers
        headers = {"Content-Type": content_type}
        if length is not None:
            headers["Content-Length"] = length
        if status_code == 302:
            headers["Location"] = "/login"
        return httpx.Response(status_code, headers=headers)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True,
        cookies={"MUSIC_U": "configured-cookie"}, headers={"Referer": "https://example.test/"},
    ) as client:
        assert await MusicSearchClient._card_audio_available(client, url) is expected


@pytest.mark.asyncio
async def test_card_audio_available_handles_network_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert not await MusicSearchClient._card_audio_available(client, "https://example.test/track.mp3")
