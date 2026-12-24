"""音乐音频与 B 站视频的本地缓存。"""

from __future__ import annotations

from contextlib import ExitStack, asynccontextmanager
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from typing import AsyncIterator, Callable, Dict, Literal, ParamSpec, Tuple, TypeVar
from urllib.parse import urljoin

import asyncio
import hashlib
import httpx
import os
import re
import time

from .platforms import M4A_PLATFORMS, PUBLIC_PLATFORMS
from .url_parser import is_public_media_url, kugou_audio_format, public_song_page

_MP3_CONTENT_TYPES = frozenset({
    "audio/mpeg",
    "audio/mp3",
    "audio/x-mpeg",
    "application/octet-stream",
})
_M4A_CONTENT_TYPES = frozenset({"audio/mp4", "audio/m4a", "audio/x-m4a", "video/mp4", "application/octet-stream"})
_MP4_CONTENT_TYPES = frozenset({"video/mp4", "application/octet-stream"})
_MEDIA_CONTENT_TYPES = {"mp3": _MP3_CONTENT_TYPES, "m4a": _M4A_CONTENT_TYPES, "mp4": _MP4_CONTENT_TYPES}
_MediaFormat = Literal["mp3", "m4a", "mp4"]
_M4A_CACHE_PREFIXES = tuple(f"{platform}_" for platform in (*M4A_PLATFORMS, "kugou"))
_DOWNLOAD_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
_PUBLIC_DOWNLOAD_USER_AGENT = _DOWNLOAD_USER_AGENT + " Chrome/130.0.0.0 Safari/537.36"
_MEDIA_DOWNLOAD_HEADERS = {
    "163": {
        "User-Agent": _DOWNLOAD_USER_AGENT,
        "Referer": "https://music.163.com/",
    },
    "qq": {
        "User-Agent": _DOWNLOAD_USER_AGENT,
        "Referer": "https://y.qq.com/",
    },
    "bilibili": {"User-Agent": _PUBLIC_DOWNLOAD_USER_AGENT, "Range": "bytes=0-", "Accept-Encoding": "identity"},
    "kugou": {"User-Agent": _PUBLIC_DOWNLOAD_USER_AGENT, "Referer": "https://www.kugou.com/"},
}
_SAFE_NAME_PATTERN = re.compile(r"[^A-Za-z0-9_-]+")
_MPEG1_LAYER3_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_MPEG2_LAYER3_BITRATES = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_MPEG1_SAMPLE_RATES = (44100, 48000, 32000)
_DiskArgs = ParamSpec("_DiskArgs")
_DiskResult = TypeVar("_DiskResult")


async def _run_disk_io(
    operation: Callable[_DiskArgs, _DiskResult], *args: _DiskArgs.args, **kwargs: _DiskArgs.kwargs,
) -> _DiskResult:
    """在线程中执行文件操作，取消时先等待在途操作结束。"""
    # Runner 卸载时会逐个取消插件创建的 Task。直接等待执行器的 Future，避免丢失线程的完成信号。
    worker = asyncio.get_running_loop().run_in_executor(None, copy_context().run, partial(operation, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
        worker.result()
        raise


class AudioCacheError(Exception):
    """音频缓存操作失败。"""


class MediaSizeLimitError(AudioCacheError):
    """媒体的声明大小或实际下载字节数超出了本次下载的限制。"""


class _MediaCDNError(AudioCacheError):
    """当前 CDN 地址或响应不可用，不代表整条音轨不可用。"""


@dataclass(frozen=True)
class _MpegFrameInfo:
    """MPEG Layer III 帧头信息。"""

    length: int
    version_id: int
    sample_rate_index: int


@dataclass
class _DownloadState:
    """同一缓存键的下载协调状态。"""

    lock: asyncio.Lock
    references: int = 0


class MusicAudioCache:
    """下载并维护供适配器读取的 MP3、M4A 和 B 站 MP4 缓存。"""

    def __init__(
        self,
        storage_dir: str,
        napcat_dir: str,
        *,
        max_size_bytes: int,
        expire_seconds: int,
        max_file_size_bytes: int,
        download_timeout_seconds: int,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.storage_dir = Path(storage_dir).expanduser().resolve()
        self.napcat_dir = napcat_dir.rstrip("/\\")
        self.max_size_bytes = max_size_bytes
        self.expire_seconds = expire_seconds
        self.max_file_size_bytes = max_file_size_bytes
        self._state_lock = asyncio.Lock()
        self._download_states: dict[str, _DownloadState] = {}
        self._active_paths: dict[Path, int] = {}
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(download_timeout_seconds),
            # 媒体 CDN 在国内，永远直连，不吃 HTTP_PROXY/HTTPS_PROXY
            trust_env=False,
        )

    async def initialize(self) -> None:
        """创建缓存目录并清理过期文件和残留临时文件。"""
        await _run_disk_io(self.storage_dir.mkdir, parents=True, exist_ok=True)
        await self.cleanup()

    async def close(self) -> None:
        """关闭缓存使用的 HTTP 客户端。"""
        if self._owns_client:
            await self._client.aclose()

    async def get_or_download(self, platform: str, song_id: str, audio_url: str, *backup_urls: str) -> Path:
        """返回已加发送保护的音频缓存；B 站可传入同一分 P 的备用地址。"""
        if backup_urls and platform != "bilibili":
            raise ValueError("仅 B 站音轨支持传入备用 CDN 地址")
        if platform == "kugou":
            audio_format = kugou_audio_format(audio_url)
            if audio_format is None:
                raise AudioCacheError("酷狗未提供受支持的官方音频地址")
            if not re.fullmatch(r"[0-9A-Fa-f]{32}:[0-9]+", song_id):
                raise AudioCacheError("缺少可核对整曲文件的酷狗曲目标识")
            try:
                return await self._get_or_download(platform, song_id, audio_url, audio_format)
            except httpx.RequestError as exc:
                raise AudioCacheError(f"酷狗音频 CDN 请求失败：{type(exc).__name__}") from None
        media_format: _MediaFormat = "m4a" if platform in M4A_PLATFORMS else "mp3"
        return await self._get_or_download(platform, song_id, audio_url, media_format, backup_urls)

    async def get_or_download_bilibili_video(self, song_id: str, video_url: str) -> Path:
        """返回已加发送保护的 B 站 MP4 缓存文件。"""
        return await self._get_or_download("bilibili", song_id, video_url, "mp4")

    async def _get_or_download(
        self, platform: str, song_id: str, url: str, media_format: _MediaFormat, backup_urls: Tuple[str, ...] = (),
    ) -> Path:
        namespace = "bilibili_v2" if platform == "bilibili" else platform
        cache_key = f"{self._build_cache_key(namespace, song_id)}.{media_format}"
        target_path = self.storage_dir / cache_key
        download_state = await self._acquire_download_state(cache_key)

        try:
            async with download_state.lock:
                target_key = target_path.absolute()
                async with self._state_lock:
                    if await _run_disk_io(target_path.is_symlink):
                        await _run_disk_io(target_path.unlink)
                    cache_hit = platform != "kugou" and await _run_disk_io(
                        self._is_valid_cache_file, target_path, media_format,
                    )
                    if cache_hit:
                        await _run_disk_io(os.utime, target_path, None)
                    self._active_paths[target_key] = self._active_paths.get(target_key, 0) + 1

                if cache_hit:
                    return target_path

                try:
                    if platform == "bilibili" and media_format == "m4a":
                        await self._download_bilibili_audio(song_id, (url, *backup_urls), target_path)
                    else:
                        await self._download(platform, song_id, url, target_path, media_format)
                    await self.enforce_size_limit(target_path)
                    return target_path
                except BaseException:
                    await self.release(target_path)
                    raise
        finally:
            await self._release_download_state(cache_key, download_state)

    async def _acquire_download_state(self, cache_key: str) -> _DownloadState:
        async with self._state_lock:
            state = self._download_states.get(cache_key)
            if state is None:
                state = _DownloadState(lock=asyncio.Lock())
                self._download_states[cache_key] = state
            state.references += 1
            return state

    async def _release_download_state(self, cache_key: str, state: _DownloadState) -> None:
        async with self._state_lock:
            state.references -= 1
            if state.references == 0 and not state.lock.locked():
                self._download_states.pop(cache_key, None)

    async def release(self, cache_path: Path) -> None:
        """取消一次缓存文件发送保护。"""
        async with self._state_lock:
            cache_key = cache_path.absolute()
            reference_count = self._active_paths.get(cache_key, 0)
            if reference_count <= 1:
                self._active_paths.pop(cache_key, None)
            else:
                self._active_paths[cache_key] = reference_count - 1

    def napcat_path(self, cache_path: Path) -> str:
        """将缓存文件转换为 NapCat 进程可见的路径。"""
        return str(PurePosixPath(self.napcat_dir) / cache_path.name)

    async def cleanup(self) -> None:
        """删除过期缓存、残留临时文件，并执行容量淘汰。"""
        async with self._state_lock:
            # to_thread 的工作线程不会随协程取消而停止，必须等待实际清理完成，
            # 避免旧缓存实例在热更新后继续删除新实例正在使用的文件。
            await _run_disk_io(self._cleanup_sync)

    async def enforce_size_limit(self, protected_path: Path | None = None) -> None:
        """缓存超过容量上限时按最近访问时间淘汰。"""
        async with self._state_lock:
            await _run_disk_io(self._enforce_size_limit_sync, protected_path)

    @asynccontextmanager
    async def _open_media_stream(
        self, url: str, headers: Dict[str, str], platform: str, media_label: str,
    ) -> AsyncIterator[httpx.Response]:
        if platform not in PUBLIC_PLATFORMS:
            async with self._client.stream("GET", url, headers=headers) as response:
                yield response
            return

        for hop in range(4):
            if not is_public_media_url(url, platform):
                source = "重定向目标" if hop else "地址"
                raise _MediaCDNError(f"{media_label}{source}不属于所选平台的公开 CDN")
            async with self._client.stream("GET", url, headers=headers, follow_redirects=False) as response:
                if response.has_redirect_location:
                    try:
                        url = urljoin(url, response.headers["location"])
                    except ValueError:
                        raise _MediaCDNError(f"{media_label} CDN 返回无效的重定向地址") from None
                    continue
                yield response
                return
        raise _MediaCDNError(f"{media_label} CDN 重定向次数过多")

    async def _download_bilibili_audio(self, song_id: str, urls: Tuple[str, ...], target_path: Path) -> None:
        for attempt, url in enumerate(urls, start=1):
            try:
                await self._download("bilibili", song_id, url, target_path, "m4a")
                return
            except (_MediaCDNError, httpx.RequestError) as exc:
                if attempt == len(urls):
                    reason = str(exc) if isinstance(exc, _MediaCDNError) else type(exc).__name__
                    raise AudioCacheError(f"本分 P 的 {attempt} 个音轨 CDN 地址均不可用，最后一次失败：{reason}") from None

    async def _download(
        self, platform: str, song_id: str, url: str, target_path: Path, media_format: _MediaFormat,
    ) -> None:
        is_public_media = platform in PUBLIC_PLATFORMS
        media_label = "视频" if media_format == "mp4" else "音频"
        expected_hash = song_id.partition(":")[0].lower() if platform == "kugou" else ""
        temp_path = target_path.with_suffix(f".{media_format}.part")
        await _run_disk_io(temp_path.unlink, missing_ok=True)
        headers = _MEDIA_DOWNLOAD_HEADERS.get(platform, {})
        if platform == "bilibili":
            referer = public_song_page(platform, song_id)
            if referer is None:
                raise AudioCacheError("B站视频或分 P 标识无效")
            headers = {**headers, "Referer": referer}

        try:
            async with self._open_media_stream(url, headers, platform, media_label) as response:
                if is_public_media and not response.is_success:
                    raise _MediaCDNError(f"{media_label} CDN 请求失败: HTTP {response.status_code}")
                response.raise_for_status()
                expected_length = None
                identity = response.headers.get("content-encoding", "identity").strip().lower() == "identity"
                if response.status_code == 206:
                    content_range = response.headers.get("content-range", "")
                    requested_range = re.fullmatch(r"bytes 0-([0-9]+)/([0-9]+)", content_range)
                    if not identity or not requested_range or int(requested_range[1]) + 1 != int(requested_range[2]):
                        media_item = "视频" if media_format == "mp4" else "音轨"
                        raise _MediaCDNError(f"{media_label} CDN 未返回完整{media_item}")
                    expected_length = int(requested_range[2])
                    if expected_length > self.max_file_size_bytes:
                        raise MediaSizeLimitError(f"{media_label}文件超过缓存单文件大小限制")
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type and content_type not in _MEDIA_CONTENT_TYPES[media_format]:
                    raise _MediaCDNError(f"{media_label}响应不是 {media_format.upper()} 媒体")

                content_length = response.headers.get("content-length")
                if content_length:
                    try:
                        declared_size = int(content_length)
                    except ValueError as exc:
                        raise _MediaCDNError(f"{media_label}响应的 Content-Length 无效") from exc
                    if declared_size < 0 or (expected_length is not None and expected_length != declared_size):
                        raise _MediaCDNError(f"{media_label} CDN 响应长度不一致")
                    if declared_size > self.max_file_size_bytes:
                        raise MediaSizeLimitError(f"{media_label}文件超过缓存单文件大小限制")
                    if identity:
                        expected_length = declared_size
                    if (identity and expected_hash and response.headers.get("etag", "").lower() == f'"{expected_hash}"'
                            and await _run_disk_io(
                                self._verified_kugou_cache, target_path, media_format, declared_size, expected_hash,
                            )):
                        await _run_disk_io(os.utime, target_path, None)
                        return

                total_size = 0
                digest = hashlib.md5(usedforsecurity=False) if expected_hash else None
                resources = ExitStack()
                try:
                    file = await _run_disk_io(lambda: resources.enter_context(temp_path.open("wb")))
                    async for chunk in response.aiter_bytes(64 * 1024):
                        if not chunk:
                            continue
                        total_size += len(chunk)
                        if total_size > self.max_file_size_bytes:
                            raise MediaSizeLimitError(f"{media_label}文件超过缓存单文件大小限制")
                        if digest is not None:
                            digest.update(chunk)
                        await _run_disk_io(file.write, chunk)
                finally:
                    await _run_disk_io(resources.close)

            if expected_length is not None and total_size != expected_length:
                raise _MediaCDNError(f"{media_label} CDN 响应长度不一致：实际 {total_size}，预期 {expected_length}")
            if digest is not None and digest.hexdigest() != expected_hash:
                raise AudioCacheError("酷狗返回的音频与所选整曲文件不一致（可能是试听），未发送")
            if total_size == 0 or not await _run_disk_io(self._is_valid_cache_file, temp_path, media_format):
                raise _MediaCDNError(f"下载内容不是有效的 {media_format.upper()} 文件")

            await _run_disk_io(temp_path.replace, target_path)
        except BaseException:
            await _run_disk_io(temp_path.unlink, missing_ok=True)
            raise

    @classmethod
    def _verified_kugou_cache(cls, path: Path, media_format: _MediaFormat, size: int, expected_hash: str) -> bool:
        if not cls._is_valid_cache_file(path, media_format) or path.stat().st_size != size:
            return False
        with path.open("rb") as audio:
            return hashlib.file_digest(audio, lambda: hashlib.md5(usedforsecurity=False)).hexdigest() == expected_hash

    def _cleanup_sync(self) -> None:
        now = time.time()
        for path in self.storage_dir.iterdir():
            # 切换共享目录时只清理插件命名的缓存，不能将其他下载任务、歌曲或链接当作缓存。
            partial = path.name.endswith(".part")
            if not self._has_cache_media_filename(path.with_suffix("") if partial else path):
                continue
            if path.is_symlink():
                path.unlink(missing_ok=True)
                continue
            if not path.is_file():
                continue
            if partial:
                if now - path.stat().st_mtime > 3600:
                    path.unlink(missing_ok=True)
                continue
            if path.absolute() in self._active_paths:
                continue
            if now - path.stat().st_mtime > self.expire_seconds:
                path.unlink(missing_ok=True)
        self._enforce_size_limit_sync()

    def _enforce_size_limit_sync(self, protected_path: Path | None = None) -> None:
        files = [
            path
            for path in self.storage_dir.iterdir()
            if not path.is_symlink() and path.is_file() and self._has_cache_media_filename(path)
        ]
        total_size = sum(path.stat().st_size for path in files)
        if total_size <= self.max_size_bytes:
            return

        protected_absolute = protected_path.absolute() if protected_path else None
        files.sort(key=lambda path: path.stat().st_mtime)
        for path in files:
            absolute_path = path.absolute()
            if absolute_path in self._active_paths:
                continue
            if protected_absolute is not None and absolute_path == protected_absolute:
                continue
            file_size = path.stat().st_size
            path.unlink(missing_ok=True)
            total_size -= file_size
            if total_size <= self.max_size_bytes:
                break

    @staticmethod
    def _build_cache_key(platform: str, song_id: str) -> str:
        safe_platform = _SAFE_NAME_PATTERN.sub("_", platform).strip("_") or "music"
        safe_song_id = _SAFE_NAME_PATTERN.sub("_", song_id).strip("_")
        if not safe_song_id:
            safe_song_id = hashlib.sha256(song_id.encode()).hexdigest()[:16]
        return f"{safe_platform}_{safe_song_id}"

    @staticmethod
    def _has_cache_media_filename(path: Path) -> bool:
        suffix = path.suffix.lower()
        return (
            (suffix == ".mp3" and path.name.startswith(("163_", "qq_", "kugou_")))
            or (suffix == ".m4a" and path.name.startswith(_M4A_CACHE_PREFIXES))
            or (suffix == ".mp4" and path.name.startswith("bilibili_"))
        )

    @staticmethod
    def _is_valid_cache_file(path: Path, media_format: _MediaFormat = "mp3") -> bool:
        if path.is_symlink() or not path.is_file() or path.stat().st_size < 4:
            return False

        with path.open("rb") as file:
            if media_format in {"m4a", "mp4"}:
                header = file.read(16)
                box_size = int.from_bytes(header[:4], "big")
                return len(header) == 16 and header[4:8] == b"ftyp" and 16 <= box_size < path.stat().st_size

            header = file.read(10)
            frame_offset = 0
            if header.startswith(b"ID3"):
                if len(header) < 10 or any(value & 0x80 for value in header[6:10]):
                    return False
                tag_size = (
                    (header[6] << 21)
                    | (header[7] << 14)
                    | (header[8] << 7)
                    | header[9]
                )
                frame_offset = 10 + tag_size
                if header[5] & 0x10:
                    frame_offset += 10
            file.seek(frame_offset)
            frame_data = file.read(2048)

        first_frame = MusicAudioCache._mpeg_layer3_frame_info(frame_data[:4])
        if first_frame is None or len(frame_data) < first_frame.length + 4:
            return False

        second_frame = MusicAudioCache._mpeg_layer3_frame_info(
            frame_data[first_frame.length : first_frame.length + 4]
        )
        return (
            second_frame is not None
            and second_frame.version_id == first_frame.version_id
            and second_frame.sample_rate_index == first_frame.sample_rate_index
        )

    @staticmethod
    def _mpeg_layer3_frame_info(header: bytes) -> _MpegFrameInfo | None:
        if len(header) < 4 or header[0] != 0xFF or header[1] & 0xE0 != 0xE0:
            return None

        version_id = (header[1] >> 3) & 0x03
        layer_id = (header[1] >> 1) & 0x03
        bitrate_index = (header[2] >> 4) & 0x0F
        sample_rate_index = (header[2] >> 2) & 0x03
        padding = (header[2] >> 1) & 0x01
        if version_id == 1 or layer_id != 1 or bitrate_index in (0, 15) or sample_rate_index == 3:
            return None

        if version_id == 3:
            bitrate = _MPEG1_LAYER3_BITRATES[bitrate_index] * 1000
            sample_rate = _MPEG1_SAMPLE_RATES[sample_rate_index]
            frame_length = (144 * bitrate) // sample_rate + padding
            return _MpegFrameInfo(frame_length, version_id, sample_rate_index)

        bitrate = _MPEG2_LAYER3_BITRATES[bitrate_index] * 1000
        divisor = 2 if version_id == 2 else 4
        sample_rate = _MPEG1_SAMPLE_RATES[sample_rate_index] // divisor
        frame_length = (72 * bitrate) // sample_rate + padding
        return _MpegFrameInfo(frame_length, version_id, sample_rate_index)
