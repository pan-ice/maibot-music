"""将平台授权的音频按宿主允许的大小传给音乐控制台。"""

from __future__ import annotations

from base64 import b64encode
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Dict, Iterator

import asyncio
import logging

import httpx

from .audio_cache import AudioCacheError, MusicAudioCache, _run_disk_io
from .music_api import MusicSearchClient, resolve_audio_source
from .music_models import MusicPlatformUnavailable, SongInfo
from .url_parser import public_song_page, split_http_url

if TYPE_CHECKING:
    from .plugin import MusicConfig

_CHUNK_BYTES = 360 * 1024  # Base64 编码后 480 KiB，留出 JSON 字段空间。
_IDLE_SECONDS = 60
_MAX_PLAYBACKS = 2
_EXPIRED = "播放任务已结束，请重新播放。"
_DOWNLOAD_HTTP = ContextVar("music_console_download", default=False)
_CDN_DOMAINS = {"163": ("music.163.com", "music.126.net"), "qq": ("qq.com", "qqmusic.com")}
logger = logging.getLogger("maibot-music.console")


@contextmanager
def _hide_media_urls() -> Iterator[None]:
    """HTTP 诊断可能包含带签名的播放地址，只过滤本次取源任务。"""
    def visible(record: logging.LogRecord) -> bool:
        return not _DOWNLOAD_HTTP.get()

    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore.http11", "httpcore.http2")]
    token = _DOWNLOAD_HTTP.set(True)
    for http_logger in loggers:
        http_logger.addFilter(visible)
    try:
        yield
    finally:
        for http_logger in loggers:
            http_logger.removeFilter(visible)
        _DOWNLOAD_HTTP.reset(token)


@dataclass
class _Playback:
    task: asyncio.Task[None] = field(init=False)
    timer: asyncio.TimerHandle | None = None
    path: Path | None = None
    error: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    resources: ExitStack = field(default_factory=ExitStack)
    client: httpx.AsyncClient | None = None

    def touch(self) -> None:
        if self.timer:
            self.timer.cancel()
        self.timer = asyncio.get_running_loop().call_later(_IDLE_SECONDS, self.task.cancel)


def _read_chunk(path: Path, offset: int, limit: int) -> Dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise AudioCacheError("临时音频不可用")
    total = path.stat().st_size
    if not 0 < total <= limit or not 0 <= offset < total:
        return {"error": "音频长度或读取位置无效，请重新播放。"}
    size = min(_CHUNK_BYTES, total - offset)
    with path.open("rb") as stream:
        stream.seek(offset)
        data = stream.read(size)
    if len(data) != size:
        raise AudioCacheError("临时音频不完整")
    mime = "audio/mp4" if path.suffix == ".m4a" else "audio/mpeg"
    return {"data": b64encode(data).decode("ascii"), "mime": mime, "total": total}


class ConsoleAudio:
    """独立于聊天发送缓存，每次播放在专用临时目录内重新取源和验权。"""

    def __init__(self, runtime_dir: Path, music_config: MusicConfig) -> None:
        self._runtime_dir = runtime_dir
        self._limit = min(music_config.cache_max_file_size_mb, music_config.cache_max_size_mb, 50) * 1024 * 1024
        self._timeout = min(music_config.cache_download_timeout_seconds, 90)
        self._jobs: Dict[str, _Playback] = {}
        self._closed = False

    async def start(self, api: MusicSearchClient, song: SongInfo) -> Dict[str, str]:
        if self._closed:
            return {"error": _EXPIRED}
        if len(self._jobs) >= _MAX_PLAYBACKS:
            return {"error": "已有两个音频在准备或传输，请稍后重试。"}
        if public_song_page(song.platform, song.song_id) is None:
            return {"error": "歌曲标识无效，请重新搜索。"}
        ticket = token_hex(16)
        job = self._jobs[ticket] = _Playback()
        job.task = asyncio.create_task(self._serve(job, api, song), name="maibot-music-console-audio")
        job.touch()

        def finished(task: asyncio.Task[None]) -> None:
            self._jobs.pop(ticket, None)
            if job.timer:
                job.timer.cancel()
            if not task.cancelled() and (exc := task.exception()) is not None:
                logger.warning("控制台音频任务退出异常：%s", type(exc).__name__)

        job.task.add_done_callback(finished)
        return {"ticket": ticket}

    def _new_cache(self, job: _Playback, platform: str) -> MusicAudioCache:
        """由工作线程建立临时目录和 HTTPS 客户端，取消期间也能回收两者。"""
        async def check_cdn(request: httpx.Request) -> None:
            # 酷狗和 B 站已有逐跳校验，另外两家由请求钩子逐跳检查。
            if platform not in _CDN_DOMAINS:
                return
            parts = split_http_url(str(request.url))
            if not parts or not parts.hostname or not any(
                parts.hostname == domain or parts.hostname.endswith("." + domain) for domain in _CDN_DOMAINS[platform]
            ):
                raise AudioCacheError("音频来源不属于所选平台")

        directory = job.resources.enter_context(TemporaryDirectory(prefix="console-audio-", dir=self._runtime_dir))
        job.client = httpx.AsyncClient(
            timeout=self._timeout, trust_env=False, follow_redirects=True, max_redirects=3,
            event_hooks={"request": [check_cdn]},
        )
        return MusicAudioCache(
            directory, "", max_size_bytes=self._limit, max_file_size_bytes=self._limit,
            expire_seconds=_IDLE_SECONDS, download_timeout_seconds=self._timeout, client=job.client,
        )

    async def _prepare(self, job: _Playback, api: MusicSearchClient, song: SongInfo) -> None:
        cache_id, url, backups = await resolve_audio_source(api, song, mp3_only=True)
        if not url:
            job.error = "平台未返回可播放的音频，请检查登录状态和曲目权限。"
            return
        try:
            cache = await _run_disk_io(self._new_cache, job, song.platform)
            await cache.initialize()
            path = await cache.get_or_download(song.platform, cache_id, url, *backups)
            await cache.release(path)
        finally:
            if job.client is not None:
                await job.client.aclose()
        job.path = path

    async def _serve(self, job: _Playback, api: MusicSearchClient, song: SongInfo) -> None:
        try:
            try:
                with _hide_media_urls():
                    async with asyncio.timeout(self._timeout + 30):
                        await self._prepare(job, api, song)
            except (TimeoutError, httpx.TimeoutException):
                job.error = "准备音频超时，请稍后重试。"
            except MusicPlatformUnavailable:
                job.error = "平台未提供可播放音轨，请检查登录状态和曲目权限。"
            except AudioCacheError:
                job.error = f"音频下载或校验失败，请检查音源及单曲大小限制（{self._limit // 1048576} MiB）。"
            except Exception as exc:
                logger.warning("控制台准备音频失败：%s", type(exc).__name__)
                job.error = "暂时无法获取音频，请稍后重试。"
            # 只由显式停止、闲置超时或插件卸载回收。读取最后一段不会消耗播放凭据。
            await asyncio.Event().wait()
        finally:
            async with job.lock:
                await _run_disk_io(job.resources.close)

    async def read(self, ticket: str, offset: int) -> Dict[str, Any]:
        """同一偏移可重复查询，读取只更新缓存访问时间，不结束任务或删除文件。"""
        job = self._jobs.get(ticket) if isinstance(ticket, str) else None
        if job is None or job.task.cancelling() or job.task.done():
            return {"error": _EXPIRED}
        if type(offset) is not int or not 0 <= offset < self._limit:
            return {"error": "读取位置无效。"}
        job.touch()
        if job.error:
            return {"error": job.error}
        if job.path is None:
            return {"pending": True}
        async with job.lock:
            if job.task.cancelling() or job.task.done():
                return {"error": _EXPIRED}
            try:
                return await _run_disk_io(_read_chunk, job.path, offset, self._limit)
            except (AudioCacheError, OSError):
                return {"error": "无法读取临时音频，请重新播放。"}

    async def stop(self, ticket: str) -> None:
        job = self._jobs.get(ticket) if isinstance(ticket, str) else None
        if job is None:
            return
        if job.timer:
            job.timer.cancel()
        if not job.task.cancelling():
            job.task.cancel()
        # 停止请求本身被取消时也不要再次打断清理。
        await asyncio.shield(asyncio.gather(job.task, return_exceptions=True))

    async def close(self) -> None:
        self._closed = True
        await asyncio.gather(*(self.stop(ticket) for ticket in list(self._jobs)))
