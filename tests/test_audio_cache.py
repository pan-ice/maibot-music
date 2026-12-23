from __future__ import annotations

from pathlib import Path
from threading import Event

import asyncio
import hashlib
import os
import time

from maibot_music_test_target.audio_cache import AudioCacheError, MusicAudioCache
import httpx
import pytest

_MP3_FRAME = b"\xff\xfb\x90\x00" + b"\x00" * 413
_MP3_DATA = _MP3_FRAME * 2
_M4A_DATA = b"\x00\x00\x00\x14ftypM4A \x00\x00\x00\x00isom" + b"\x00\x00\x00\x0cmdatmp4a"
_MP4_DATA = b"\x00\x00\x00\x14ftypmp42\x00\x00\x00\x00isom" + b"\x00\x00\x00\x0cmdatavc1"


def _build_cache(tmp_path: Path, handler: httpx.MockTransport, **kwargs: int) -> MusicAudioCache:
    client = httpx.AsyncClient(transport=handler)
    return MusicAudioCache(
        str(tmp_path),
        "/app/music_cache",
        max_size_bytes=kwargs.get("max_size_bytes", 1024),
        expire_seconds=kwargs.get("expire_seconds", 3600),
        max_file_size_bytes=kwargs.get("max_file_size_bytes", 1024),
        download_timeout_seconds=10,
        client=client,
    )


@pytest.mark.asyncio
async def test_caches_public_bilibili_audio_as_m4a(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Referer"] == "https://www.bilibili.com/video/BV1GJ411x7h7/?p=2"
        assert request.headers["Range"] == "bytes=0-"
        if request.url.path == "/audio.m4s":
            return httpx.Response(302, headers={"location": "https://edge.bilivideo.cn/full.m4s"})
        assert request.url.host == "edge.bilivideo.cn"
        headers = {"content-type": "video/mp4", "content-range": f"bytes 0-{len(_M4A_DATA) - 1}/{len(_M4A_DATA)}"}
        return httpx.Response(206, headers=headers, content=_M4A_DATA)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cache = MusicAudioCache(str(tmp_path), "/shared", max_size_bytes=1000, expire_seconds=60,
                                max_file_size_bytes=1000, download_timeout_seconds=10, client=client)
        path = await cache.get_or_download("bilibili", "BV1GJ411x7h7:2", "https://cdn.bilivideo.com/audio.m4s")
        assert path.suffix == ".m4a"
        assert path.read_bytes() == _M4A_DATA
        assert cache.napcat_path(path) == "/shared/bilibili_v2_BV1GJ411x7h7_2.m4a"
        await cache.release(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [True, False], ids=["full-range", "partial-range"])
async def test_bilibili_video_cache_accepts_only_complete_mp4(tmp_path: Path, complete: bool) -> None:
    content = _MP4_DATA if complete else _MP4_DATA[:-1]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Referer"] == "https://www.bilibili.com/video/BV1GJ411x7h7/?p=2"
        assert request.headers["Range"] == "bytes=0-"
        headers = {"content-type": "video/mp4", "content-range": f"bytes 0-{len(content) - 1}/{len(_MP4_DATA)}"}
        return httpx.Response(206, headers=headers, content=content)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        cache = MusicAudioCache(str(tmp_path), "/shared", max_size_bytes=1000, expire_seconds=60,
                                max_file_size_bytes=1000, download_timeout_seconds=10, client=client)
        if complete:
            path = await cache.get_or_download_bilibili_video("BV1GJ411x7h7:2", "https://cdn.bilivideo.com/video.mp4")
            assert path.read_bytes() == _MP4_DATA
            assert cache.napcat_path(path) == "/shared/bilibili_v2_BV1GJ411x7h7_2.mp4"
            await cache.release(path)
        else:
            with pytest.raises(AudioCacheError, match="未返回完整视频"):
                await cache.get_or_download_bilibili_video("BV1GJ411x7h7:2", "https://cdn.bilivideo.com/video.mp4")
            assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_public_audio_redirect_must_remain_on_platform_cdn(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "cdn.bilivideo.com"
        return httpx.Response(302, headers={"location": "https://example.invalid/a.m4a"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        cache = MusicAudioCache(str(tmp_path), "/shared", max_size_bytes=1000, expire_seconds=60,
                                max_file_size_bytes=1000, download_timeout_seconds=10, client=client)
        with pytest.raises(AudioCacheError, match="公开 CDN"):
            await cache.get_or_download("bilibili", "BV1GJ411x7h7", "https://cdn.bilivideo.com/a.m4a")
        assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "size-limit"])
async def test_bilibili_audio_retries_network_but_not_cache_limits(tmp_path: Path, failure: str) -> None:
    hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if failure == "timeout":
            raise httpx.ReadTimeout(str(request.url))
        return httpx.Response(200, headers={"Content-Type": "audio/mp4"}, content=_M4A_DATA)

    cache = _build_cache(tmp_path, httpx.MockTransport(handler), max_file_size_bytes=1)
    try:
        with pytest.raises(AudioCacheError, match="ReadTimeout" if failure == "timeout" else "单文件大小限制") as error:
            await cache.get_or_download("bilibili", "BV1GJ411x7h7", "https://first.bilivideo.com/a.m4s?ticket=private",
                                        "https://second.bilivideo.com/a.m4s?ticket=private")
        assert "private" not in str(error.value)
        assert hosts == (["first.bilivideo.com", "second.bilivideo.com"] if failure == "timeout" else ["first.bilivideo.com"])
        assert not list(tmp_path.iterdir())
    finally:
        await cache._client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("extension", "mime", "content"), [("mp3", "audio/mpeg", _MP3_DATA),
                                                          ("m4a", "audio/mp4", _M4A_DATA)])
async def test_kugou_media_is_downloaded_without_login_cookie(
    tmp_path: Path, extension: str, mime: str, content: bytes,
) -> None:
    file_hash = hashlib.md5(content, usedforsecurity=False).hexdigest().upper()

    def handler(request: httpx.Request) -> httpx.Response:
        assert "cookie" not in request.headers
        assert request.headers["Referer"] == "https://www.kugou.com/"
        return httpx.Response(200, headers={"content-type": mime}, content=content)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        cache = MusicAudioCache(str(tmp_path), "/shared", max_size_bytes=1000, expire_seconds=60,
                                max_file_size_bytes=1000, download_timeout_seconds=10, client=client)
        path = await cache.get_or_download("kugou", f"{file_hash}:42", f"https://webfs.tx.kugou.com/song.{extension}")
        assert path.name == f"kugou_{file_hash}_42.{extension}"
        assert path.read_bytes() == content
        await cache.release(path)
        cache.expire_seconds = 0
        os.utime(path, (0, 0))
        await cache.cleanup()
        assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["redirect", "partial", "http", "network", "wrong_file"])
async def test_kugou_download_failure_leaves_no_cache_or_signed_url(tmp_path: Path, failure: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "webfs.tx.kugou.com"
        if failure == "redirect":
            return httpx.Response(302, headers={"location": "https://other.test/song.mp3"})
        if failure == "partial":
            return httpx.Response(206, headers={"content-range": "bytes 0-99/1000"}, content=_MP3_DATA)
        if failure == "http":
            return httpx.Response(403)
        if failure == "wrong_file":
            return httpx.Response(200, content=_MP3_DATA)
        raise httpx.ReadError(str(request.url))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        cache = MusicAudioCache(str(tmp_path), "/shared", max_size_bytes=1000, expire_seconds=60,
                                max_file_size_bytes=1000, download_timeout_seconds=10, client=client)
        with pytest.raises(AudioCacheError) as error:
            await cache.get_or_download("kugou", f"{'B' * 32}:42", "https://webfs.tx.kugou.com/a.mp3?ticket=private-ticket")
        assert "private-ticket" not in str(error.value)
        assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["unchanged", "denied", "preview", "corrupt_cache"])
async def test_kugou_cache_reuse_requires_current_full_resource(tmp_path: Path, second: str) -> None:
    file_hash = hashlib.md5(_MP3_DATA, usedforsecurity=False).hexdigest()
    other_recording = _MP3_DATA[:-1] + b"\x01"
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 2:
            if second == "denied":
                return httpx.Response(403)
            if second == "preview":
                return httpx.Response(200, content=other_recording)
            if second == "unchanged":
                return httpx.Response(200, stream=httpx.AsyncByteStream(), headers={
                    "etag": f'"{file_hash}"', "content-length": str(len(_MP3_DATA)),
                })
        return httpx.Response(200, content=_MP3_DATA, headers={"etag": f'"{file_hash}"'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cache = MusicAudioCache(str(tmp_path), "/shared", max_size_bytes=1000, expire_seconds=60,
                                max_file_size_bytes=1000, download_timeout_seconds=10, client=client)
        options = ("kugou", f"{file_hash}:42", "https://sharefs.kugou.com/track.mp3")
        path = await cache.get_or_download(*options)
        await cache.release(path)
        if second == "corrupt_cache":
            path.write_bytes(other_recording)
        if second in {"denied", "preview"}:
            with pytest.raises(AudioCacheError, match="403" if second == "denied" else "试听"):
                await cache.get_or_download(*options)
        else:
            assert await cache.get_or_download(*options) == path
            await cache.release(path)
        assert path.read_bytes() == _MP3_DATA
        assert not list(tmp_path.glob("*.part")) and len(requests) == 2


@pytest.mark.asyncio
async def test_downloads_mp3_and_reuses_cache(tmp_path: Path) -> None:
    request_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        return httpx.Response(
            200,
            headers={"content-type": "audio/mpeg"},
            content=_MP3_DATA,
            request=request,
        )

    cache = _build_cache(tmp_path, httpx.MockTransport(handler))
    await cache.initialize()

    first_path = await cache.get_or_download("163", "123", "https://example.test/song.mp3")
    await cache.release(first_path)
    first_mtime = first_path.stat().st_mtime
    await cache.get_or_download("163", "123", "https://example.test/song.mp3")

    assert request_count == 1
    assert first_path.read_bytes() == _MP3_DATA
    assert first_path.stat().st_mtime >= first_mtime
    assert cache.napcat_path(first_path) == "/app/music_cache/163_123.mp3"

    await cache.release(first_path)
    await cache.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "expected_referer"),
    [
        ("163", "https://music.163.com/"),
        ("qq", "https://y.qq.com/"),
    ],
)
async def test_download_uses_fixed_platform_headers(
    tmp_path: Path,
    platform: str,
    expected_referer: str,
) -> None:
    captured_request: httpx.Request | None = None

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_request
        captured_request = request
        return httpx.Response(
            200,
            headers={"content-type": "audio/mpeg"},
            content=_MP3_DATA,
            request=request,
        )

    cache = _build_cache(tmp_path, httpx.MockTransport(handler))
    await cache.initialize()
    cache_path = await cache.get_or_download(platform, "123", "https://example.test/song.mp3")

    assert captured_request is not None
    assert (
        captured_request.headers["user-agent"]
        == "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    )
    assert captured_request.headers["referer"] == expected_referer
    assert "cookie" not in captured_request.headers

    await cache.release(cache_path)
    await cache.close()


@pytest.mark.asyncio
async def test_rejects_non_mp3_response(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "audio/flac"},
            content=b"fLaC" + b"\x00" * 64,
            request=request,
        )

    cache = _build_cache(tmp_path, httpx.MockTransport(handler))
    await cache.initialize()

    with pytest.raises(AudioCacheError, match="不是 MP3"):
        await cache.get_or_download("qq", "abc", "https://example.test/song.flac")

    assert list(tmp_path.iterdir()) == []
    await cache.close()


@pytest.mark.asyncio
async def test_rejects_oversized_download(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "audio/mpeg"},
            content=_MP3_DATA,
            request=request,
        )

    cache = _build_cache(
        tmp_path,
        httpx.MockTransport(handler),
        max_file_size_bytes=16,
    )
    await cache.initialize()

    with pytest.raises(AudioCacheError, match="大小限制"):
        await cache.get_or_download("163", "123", "https://example.test/song.mp3")

    assert list(tmp_path.iterdir()) == []
    await cache.close()


@pytest.mark.asyncio
async def test_cleanup_removes_expired_and_keeps_active_file(tmp_path: Path) -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=_MP3_DATA, request=request)
    )
    cache = _build_cache(tmp_path, transport, expire_seconds=60)
    await cache.initialize()

    expired_path = tmp_path / "163_expired.mp3"
    active_path = tmp_path / "163_active.mp3"
    expired_path.write_bytes(_MP3_DATA)
    active_path.write_bytes(_MP3_DATA)
    old_time = time.time() - 120
    os.utime(expired_path, (old_time, old_time))
    os.utime(active_path, (old_time, old_time))
    cache._active_paths[active_path.resolve()] = 1

    await cache.cleanup()

    assert not expired_path.exists()
    assert active_path.exists()

    await cache.release(active_path)
    await cache.close()


@pytest.mark.asyncio
async def test_initializing_shared_directory_leaves_unrelated_files_untouched(tmp_path: Path) -> None:
    old_time = time.time() - 7200
    unrelated = {"favorite.mp3", "other.mp3.part", "download.part"}
    for name in unrelated | {"qq_expired.mp3", "163_expired.mp3.part"}:
        path = tmp_path / name
        path.write_bytes(_MP3_DATA)
        os.utime(path, (old_time, old_time))
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404))) as client:
        cache = MusicAudioCache(
            str(tmp_path), "/shared", max_size_bytes=1, expire_seconds=60,
            max_file_size_bytes=1, download_timeout_seconds=10, client=client,
        )
        await cache.initialize()
    assert {item.name for item in tmp_path.iterdir()} == unrelated


@pytest.mark.asyncio
async def test_size_limit_evicts_least_recently_used_file(tmp_path: Path) -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=_MP3_DATA, request=request)
    )
    cache = _build_cache(tmp_path, transport, max_size_bytes=len(_MP3_DATA) * 2)
    await cache.initialize()

    oldest = tmp_path / "163_oldest.mp3"
    middle = tmp_path / "163_middle.mp3"
    newest = tmp_path / "163_newest.mp3"
    for path in (oldest, middle, newest):
        path.write_bytes(_MP3_DATA)
    now = time.time()
    os.utime(oldest, (now - 30, now - 30))
    os.utime(middle, (now - 20, now - 20))
    os.utime(newest, (now - 10, now - 10))

    await cache.enforce_size_limit()

    assert not oldest.exists()
    assert middle.exists()
    assert newest.exists()
    await cache.close()


@pytest.mark.asyncio
async def test_concurrent_references_keep_file_protected(tmp_path: Path) -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=_MP3_DATA, request=request)
    )
    cache = _build_cache(tmp_path, transport, expire_seconds=1)
    await cache.initialize()

    first_path = await cache.get_or_download("163", "123", "https://example.test/song.mp3")
    second_path = await cache.get_or_download("163", "123", "https://example.test/song.mp3")
    old_time = time.time() - 10
    os.utime(first_path, (old_time, old_time))

    await cache.release(first_path)
    await cache.cleanup()
    assert second_path.exists()

    await cache.release(second_path)
    await cache.cleanup()
    assert not second_path.exists()
    await cache.close()


@pytest.mark.asyncio
async def test_symlink_is_not_used_as_cache_file(tmp_path: Path) -> None:
    outside_path = tmp_path.parent / f"{tmp_path.name}-outside.mp3"
    outside_path.write_bytes(_MP3_DATA)
    symlink_path = tmp_path / "163_123.mp3"
    try:
        symlink_path.symlink_to(outside_path)
    except OSError:
        pytest.skip("当前环境不允许创建符号链接")

    request_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        return httpx.Response(200, content=_MP3_DATA, request=request)

    cache = _build_cache(tmp_path, httpx.MockTransport(handler))
    await cache.initialize()
    cache_path = await cache.get_or_download("163", "123", "https://example.test/song.mp3")

    assert request_count == 1
    assert not cache_path.is_symlink()
    assert outside_path.read_bytes() == _MP3_DATA

    await cache.release(cache_path)
    await cache.close()
    outside_path.unlink()


class BlockingStream(httpx.AsyncByteStream):
    def __init__(self, started: asyncio.Event) -> None:
        self.started = started
        self.wait_forever = asyncio.Event()

    async def __aiter__(self):
        yield _MP3_FRAME
        self.started.set()
        await self.wait_forever.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("during_download", [False, True])
async def test_cancelled_eviction_keeps_lock_until_worker_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_download: bool,
) -> None:
    cache = _build_cache(tmp_path, httpx.MockTransport(lambda request: httpx.Response(200, content=_MP3_DATA)))
    existing = tmp_path / "163_old.mp3"
    existing.write_bytes(_MP3_DATA)
    entered, finish = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()

    def evict(protected_path: Path | None = None) -> None:
        loop.call_soon_threadsafe(entered.set)
        assert finish.wait(5)

    monkeypatch.setattr(cache, "_enforce_size_limit_sync", evict)
    task = asyncio.create_task(cache.get_or_download("163", "new", "https://example.test/new.mp3")
                               if during_download else cache.enforce_size_limit())
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    contender = asyncio.create_task(cache.get_or_download("163", "old", "https://example.test/old.mp3"))
    try:
        await asyncio.sleep(0)
        assert not task.done() and cache._state_lock.locked()
        assert not contender.done()
    finally:
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        path = await contender
        await cache.release(path)
        await cache._client.aclose()
    assert path == existing and path.exists()
    assert not cache._active_paths and not cache._download_states


@pytest.mark.asyncio
@pytest.mark.parametrize("video", [False, True])
async def test_truncated_range_never_publishes_or_reuses_old_bilibili_cache(tmp_path: Path, video: bool) -> None:
    media = _MP4_DATA if video else _M4A_DATA
    legacy = tmp_path / ("bilibili_BV1GJ411x7h7_2.mp4" if video else "bilibili_BV1GJ411x7h7_2.m4a")
    legacy.write_bytes(media)
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/backup":
            return httpx.Response(200, content=media)
        return httpx.Response(206, headers={"content-range": "bytes 0-999/1000", "content-length": "1000"}, content=media)

    cache = _build_cache(tmp_path, httpx.MockTransport(handler))
    try:
        primary, backup = (f"https://edge.bilivideo.com/{name}" for name in ("primary", "backup"))
        if video:
            with pytest.raises(AudioCacheError, match="完整|长度"):
                await cache.get_or_download_bilibili_video("BV1GJ411x7h7:2", primary)
            assert paths == ["/primary"] and set(tmp_path.iterdir()) == {legacy}
        else:
            path = await cache.get_or_download("bilibili", "BV1GJ411x7h7:2", primary, backup)
            assert path != legacy and path.read_bytes() == media and paths == ["/primary", "/backup"]
            await cache.release(path)
            assert await cache.get_or_download("bilibili", "BV1GJ411x7h7:2", primary) == path
            assert paths == ["/primary", "/backup"]
            await cache.release(path)
    finally:
        await cache._client.aclose()


@pytest.mark.asyncio
async def test_cancelled_download_cleans_state_and_temp_file(tmp_path: Path) -> None:
    started = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=BlockingStream(started), request=request)

    cache = _build_cache(tmp_path, httpx.MockTransport(handler))
    await cache.initialize()
    task = asyncio.create_task(
        cache.get_or_download("163", "123", "https://example.test/song.mp3")
    )
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert cache._active_paths == {}
    assert cache._download_states == {}
    assert list(tmp_path.iterdir()) == []
    await cache.close()
