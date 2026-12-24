"""供控制台试听和聊天文件共用的临时音轨下载，每次重新取源和验权。"""

from __future__ import annotations

from base64 import b64encode
from contextlib import ExitStack
from dataclasses import dataclass, field
from packaging.version import InvalidVersion, Version
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Awaitable, Callable, Dict
from unicodedata import category

import httpx
import os
import re

from .audio_cache import AudioCacheError, MediaSizeLimitError, MusicAudioCache, _run_disk_io
from .http_logging import hide_private_http_logs
from .music_api import MusicSearchClient, resolve_audio_source
from .music_models import MusicPlaybackError, SongInfo
from .platforms import PLATFORM_NAMES
from .url_parser import public_song_page, split_http_url

if TYPE_CHECKING:
    from .plugin import MusicConfig

_CDN_DOMAINS = {"163": ("music.163.com", "music.126.net"), "qq": ("qq.com", "qqmusic.com")}


def host_attachment_limit_mib() -> int:
    """按 MaiBot 注入的宿主版本计算单个内联附件的原始大小上限。"""
    raw = os.environ.get("MAIBOT_HOST_VERSION", "").strip()
    try:
        version = Version(re.sub(r"-snapshot\.\d+$", "", raw))
    except InvalidVersion:
        # 无版本信息时，只使用所有受支持宿主均能传输的大小。
        return 11
    # 1.4.6 将 RPC 单帧从 16 MiB 提高到 32 MiB。Base64 膨胀约 1/3，还须留出消息头空间。
    return 23 if version >= Version("1.4.6") else 11


class TemporaryAudio:
    """单次下载独占目录，调用方在最后一次读取结束后关闭。"""

    def __init__(self, runtime_dir: Path, limit: int, timeout: int) -> None:
        self._runtime_dir = runtime_dir
        self._limit = limit
        self._timeout = timeout
        self._resources = ExitStack()
        self._client: httpx.AsyncClient | None = None

    def _new_cache(self, platform: str) -> MusicAudioCache:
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

        directory = self._resources.enter_context(TemporaryDirectory(prefix="music-audio-", dir=self._runtime_dir))
        self._client = httpx.AsyncClient(
            timeout=self._timeout, trust_env=False, follow_redirects=True, max_redirects=3,
            event_hooks={"request": [check_cdn]},
        )
        return MusicAudioCache(
            directory, "", max_size_bytes=self._limit, max_file_size_bytes=self._limit,
            expire_seconds=60, download_timeout_seconds=self._timeout, client=self._client,
        )

    async def download(self, api: MusicSearchClient, song: SongInfo, *, full_track_only: bool = False) -> Path:
        with hide_private_http_logs():
            cache_id, url, backups = await resolve_audio_source(
                api, song, mp3_only=True, full_track_only=full_track_only,
            )
            if not url:
                raise MusicPlaybackError("平台未返回可用音轨，请检查登录状态和曲目权限。")
            try:
                cache = await _run_disk_io(self._new_cache, song.platform)
                await cache.initialize()
                path = await cache.get_or_download(song.platform, cache_id, url, *backups)
                await cache.release(path)
                return path
            finally:
                if self._client is not None:
                    await self._client.aclose()

    async def close(self) -> None:
        await _run_disk_io(self._resources.close)


def _attachment_name(song: SongInfo, suffix: str) -> str:
    """文件名仅用于显示。去除路径分隔符、控制字符和可能倒置扩展名的方向控制符。"""
    title = song.name.strip() or f"{PLATFORM_NAMES[song.platform]} {song.song_id}"
    stem = f"{title} - {song.artists.strip()}" if song.artists.strip() else title
    stem = "".join(" " if category(char) in {"Cc", "Cf", "Cs"} else char for char in stem)
    stem = re.sub(r'[<>:"/\\|?*]+', "_", " ".join(stem.split())).strip(" .")
    if re.match(r"(?i)^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", stem):
        stem = "_" + stem
    stem = stem.encode("utf-8")[:240].decode("utf-8", errors="ignore").rstrip(" .")
    return (stem or "音频") + suffix


@dataclass(frozen=True)
class StagedAudioFile:
    name: str
    remote_path: str = field(repr=False)

    def as_attachment(self) -> Dict[str, str]:
        # 按协议端的路径格式编码，不能假设它和插件运行在同一种系统上。
        path = PurePosixPath(self.remote_path) if self.remote_path.startswith("/") else PureWindowsPath(self.remote_path)
        return {"url": path.as_uri(), "name": self.name}


def _attachment_size(path: Path, limit: int) -> int:
    if path.suffix not in {".mp3", ".m4a"} or path.is_symlink() or not path.is_file():
        raise AudioCacheError("临时音频不可用")
    size = path.stat().st_size
    if not 0 < size <= limit:
        raise AudioCacheError("音频文件大小无效")
    return size


def _encode_attachment(path: Path, size: int) -> str:
    with path.open("rb") as stream:
        data = stream.read(size + 1)
    if len(data) != size:
        raise AudioCacheError("临时音频长度发生变化")
    return "base64://" + b64encode(data).decode("ascii")


async def prepare_audio_file(
    api: MusicSearchClient, song: SongInfo, runtime_dir: Path, music: MusicConfig,
    *, stage: Callable[[Path, int], Awaitable[str]] | None = None,
) -> Dict[str, str] | StagedAudioFile:
    """只下载一次，按实际大小选择内联附件或适配器暂存，不传递音源地址、凭证或插件本地路径。"""
    if public_song_page(song.platform, song.song_id) is None:
        raise MusicPlaybackError("歌曲标识无效，请重新搜索。")
    inline_limit = host_attachment_limit_mib()
    configured_limit = min(music.cache_max_file_size_mb, music.cache_max_size_mb)
    limit_mb = configured_limit if stage else min(configured_limit, inline_limit)
    limit = limit_mb * 1024 * 1024
    audio = TemporaryAudio(runtime_dir, limit, music.cache_download_timeout_seconds)
    try:
        path = await audio.download(api, song, full_track_only=True)
        size = await _run_disk_io(_attachment_size, path, limit)
        name = _attachment_name(song, path.suffix)
        if stage is not None and size > inline_limit * 1024 * 1024:
            return StagedAudioFile(name, await stage(path, size))
        encoded = await _run_disk_io(_encode_attachment, path, size)
        return {"url": encoded, "name": name}
    except MediaSizeLimitError:
        if limit_mb < configured_limit:
            raise MusicPlaybackError(
                f"音频文件超过当前 MaiBot 的内联附件上限 {limit_mb} MiB，当前会话无法使用分块上传。"
            ) from None
        raise MusicPlaybackError(f"音频文件超过缓存配置的单曲上限 {limit_mb} MiB。") from None
    except AudioCacheError as exc:
        raise MusicPlaybackError(f"音频文件下载或校验失败（上限 {limit_mb} MiB）：{exc}") from None
    except (TimeoutError, httpx.TimeoutException):
        raise MusicPlaybackError("准备音频文件超时，请稍后重试。") from None
    except (OSError, httpx.HTTPError):
        raise MusicPlaybackError("无法下载或读取音频文件，请稍后重试。") from None
    finally:
        await audio.close()
