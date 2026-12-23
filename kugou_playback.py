"""通过酷狗移动官网的播放接口获取当前账号可播放的单曲。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Mapping

import json
import re

import httpx

from .music_models import MusicPlaybackError, SongInfo
from .public_sources import PUBLIC_USER_AGENT
from .url_parser import is_public_media_url, kugou_audio_format, public_song_page

KUGOU_COOKIE_NAMES = ("KuGoo", "kg_mid", "kg_dfid")
_COOKIE_NAME = re.compile(r"[!#$%&'*+.^_`|~A-Za-z0-9-]+")
_PLAY_INFO = "https://m.kugou.com/app/i/getSongInfo.php"
_PAGE_TRACK = re.compile(r"\bvar\s+dataFromSmarty\s*=\s*")
_FILE_HASH = re.compile(r"[0-9a-fA-F]{32}")


def split_legacy_kugou_cookie(value: str) -> Dict[str, str]:
    if not isinstance(value, str) or any(not 32 <= ord(char) <= 126 for char in value):
        raise ValueError("旧版酷狗 Cookie 不是单行文本，请在酷狗音乐配置中分别填写各项原始值。")
    value = value.strip()
    if value.lower().startswith("cookie:"):
        value = value[7:].strip()
    cookies = {}
    for entry in filter(None, (part.strip() for part in value.split(";"))):
        name, separator, content = entry.partition("=")
        if not separator or not _COOKIE_NAME.fullmatch(name) or name in cookies or " " in content:
            raise ValueError("无法拆分旧版酷狗 Cookie，请在酷狗音乐配置中分别填写各项原始值。")
        cookies[name] = content
    return {name: cookies[name] for name in KUGOU_COOKIE_NAMES if name in cookies}


@dataclass(frozen=True)
class KugouAudio:
    song_id: str
    url: str = field(repr=False)
    page_url: str
    title: str
    singer: str
    cover_url: str


def _cover_url(value: object) -> str:
    if not isinstance(value, str):
        return ""
    url = value.strip().replace("{size}", "400")
    if url.startswith("http://"):
        url = "https://" + url.removeprefix("http://")
    return url if is_public_media_url(url, "kugou") else ""


@dataclass(frozen=True)
class _Recording:
    file_hash: str
    album_id: str
    mix_id: str = ""
    mix_slug: str = ""

    @classmethod
    def from_share(cls, html: bytes, kind: str, slug: str) -> _Recording:
        try:
            page = html.decode("utf-8")
            start = _PAGE_TRACK.search(page)
            rows = json.JSONDecoder().raw_decode(page, start.end())[0] if start else None
        except (UnicodeDecodeError, ValueError):
            rows = None
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise MusicPlaybackError("酷狗分享页未提供可识别的单曲。")
        track = rows[0]
        file_hash, album_id = str(track.get("hash")), str(track.get("album_id"))
        if (not _FILE_HASH.fullmatch(file_hash) or not re.fullmatch(r"[0-9]+", album_id)
                or (kind == "mixsong" and track.get("encode_album_audio_id") != slug)):
            raise MusicPlaybackError("酷狗分享页未确认链接对应的专辑曲目。")
        return cls(file_hash.upper(), album_id, str(track.get("mixsongid") or ""), slug if kind == "mixsong" else "")

    def audio(self, body: bytes) -> KugouAudio:
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise MusicPlaybackError("酷狗播放接口未返回有效的 JSON。") from None
        if not isinstance(data, dict):
            raise MusicPlaybackError("酷狗播放接口的响应格式异常。")
        if str(data.get("status")) != "1" or str(data.get("errcode")) != "0":
            reason = data.get("error")
            if reason in ("需要付费", "无版权", "需要登录", "没有权限"):
                raise MusicPlaybackError(f"酷狗播放接口返回「{reason}」，未发送。请检查登录态和该曲的播放权限。")
            code = str(data.get("errcode"))
            code = code if re.fullmatch(r"-?[0-9]{1,10}", code) else "未知"
            raise MusicPlaybackError(f"酷狗播放接口未返回可用音源（errcode={code}）。")
        album_id = str(data.get("albumid"))
        if (str(data.get("hash")).upper() != self.file_hash or not re.fullmatch(r"[0-9]+", album_id)
                or (self.album_id != "0" and album_id != self.album_id)
                or (self.mix_id and str(data.get("album_audio_id")) != self.mix_id)):
            raise MusicPlaybackError("酷狗播放接口返回的不是所选专辑的这首歌，未发送。")
        if "is_free_part" in data and str(data["is_free_part"]) != "0":
            raise MusicPlaybackError("酷狗仅提供试听或未确认完整播放权限，未发送。")
        url = data.get("url")
        if not isinstance(url, str) or kugou_audio_format(url) is None:
            raise MusicPlaybackError("酷狗播放接口未提供可下载的官方 MP3/M4A 音频。")
        title = data.get("songName")
        singer = data.get("singerName") or data.get("author_name")
        page_url = (
            f"https://m.kugou.com/mixsong/{self.mix_slug}.html" if self.mix_slug
            else f"https://m.kugou.com/play/info?hash={self.file_hash}&album_id={album_id}"
        )
        return KugouAudio(
            f"{self.file_hash}:{album_id}", url, page_url,
            title.strip() if isinstance(title, str) else "", singer.strip() if isinstance(singer, str) else "",
            _cover_url(data.get("album_img")) or _cover_url(data.get("imgUrl")),
        )


class KugouPlayback:
    def __init__(self, client: httpx.AsyncClient, cookies: Mapping[str, str]) -> None:
        self._client = client
        self.update_cookies(cookies)

    def update_cookies(self, cookies: Mapping[str, str]) -> None:
        self._cookie = ""
        if cookies.get("KuGoo"):
            self._cookie = "; ".join(f"{name}={cookies[name]}" for name in KUGOU_COOKIE_NAMES if cookies.get(name))

    async def _recording(self, song_id: str) -> _Recording:
        page = public_song_page("kugou", song_id)
        if not page:
            raise MusicPlaybackError("酷狗需要有效的单曲标识。")
        kind, identifier = song_id.split(":")
        if kind in {"slug", "mixsong"}:
            return _Recording.from_share(await self._read(page, "酷狗分享页"), kind, identifier)
        return _Recording(kind.upper(), identifier)

    async def recording_id(self, song_id: str) -> str:
        """歌单按文件哈希和专辑编号查重，只读取公开分享页，不申请播放授权。"""
        recording = await self._recording(song_id)
        if recording.album_id == "0":
            # 缺少专辑编号时，同一音频文件可能属于不同专辑。
            return song_id
        return f"{recording.file_hash}:{recording.album_id}"

    async def resolve(self, song_id: str) -> KugouAudio:
        if not self._cookie:
            raise MusicPlaybackError("请先填写酷狗音乐的登录凭证（KuGoo），再发送酷狗语音或可播卡。")
        recording = await self._recording(song_id)
        params = {"cmd": "playInfo", "hash": recording.file_hash, "album_id": recording.album_id}
        return recording.audio(await self._read(_PLAY_INFO, "酷狗播放接口", params=params))

    async def music_card(self, song: SongInfo) -> Dict[str, str]:
        """用已核对的同一首单曲构卡；直链必须可在不带账号 Cookie 时访问。"""
        track = await self.resolve(song.song_id)
        title = song.name.strip() or track.title
        if not title or not track.cover_url:
            raise MusicPlaybackError("酷狗未提供生成可播卡所需的标题或封面。")
        try:
            response = await self._client.send(httpx.Request("HEAD", track.url), follow_redirects=False)
        except httpx.RequestError as exc:
            raise MusicPlaybackError(f"酷狗可播卡音频直链校验失败：{type(exc).__name__}。") from None
        if response.status_code != 200:
            raise MusicPlaybackError(f"酷狗音频直链未返回完整文件：HTTP {response.status_code}。")
        media_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        is_audio = (media_type.startswith("audio/") or media_type == "application/octet-stream"
                    or (media_type == "video/mp4" and kugou_audio_format(track.url) == "m4a"))
        if not is_audio or response.headers.get("Content-Length") == "0":
            raise MusicPlaybackError("酷狗可播卡直链未返回音频文件。")
        return {"type": "custom", "url": track.page_url, "audio": track.url, "title": title,
                "image": track.cover_url, "content": song.artists.strip() or track.singer}

    async def _read(self, url: str, operation: str, *, params: Dict[str, str] | None = None) -> bytes:
        headers = {"User-Agent": PUBLIC_USER_AGENT, "Referer": "https://www.kugou.com/"}
        if url == _PLAY_INFO:
            headers["Cookie"] = self._cookie
        request = httpx.Request("GET", url, headers=headers, params=params)
        try:
            response = await self._client.send(request, stream=True, follow_redirects=False)
            try:
                if not response.is_success:
                    raise MusicPlaybackError(f"{operation}请求失败：HTTP {response.status_code}。")
                body = bytearray()
                async for chunk in response.aiter_bytes(64 * 1024):
                    if len(body) + len(chunk) > 1024 * 1024:
                        raise MusicPlaybackError(f"{operation}响应过大。")
                    body.extend(chunk)
                return bytes(body)
            finally:
                await response.aclose()
        except httpx.RequestError as exc:
            raise MusicPlaybackError(f"{operation}请求失败：{type(exc).__name__}。") from None
