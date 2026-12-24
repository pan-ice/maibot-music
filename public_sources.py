"""B 站和酷狗的搜索、播放地址与各平台的分享短链。"""

from __future__ import annotations

from html import unescape
from html.parser import HTMLParser
from ssl import SSLContext
from typing import Any, Dict, List, Literal, Set, Tuple
from urllib.parse import urljoin, urlsplit

import asyncio
import logging
import re

import httpx

from .music_models import BilibiliAccessError, MusicAPIResponseError, MusicPlatformUnavailable, SongInfo
from .url_parser import is_platform_page, is_public_media_url, parse_music_url, public_song_page

logger = logging.getLogger("maibot-music.api.public")

PUBLIC_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36"
_BILI_REFERER = "https://www.bilibili.com/"
_BILI_API = "https://api.bilibili.com"
_BILI_ACCESS_CONCURRENCY = 5
_KUGOU_REFERER = "https://www.kugou.com/"
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_MAX_SHORT_PAGE_BYTES = 512 * 1024
_META_REDIRECT = re.compile(r'<meta\s+http-equiv=["\']refresh["\']\s+content=["\']?\d+;\s*url=([^"\'>\s]+)', re.I)
_SCRIPT_REDIRECT = re.compile(r'window\.location(?:\.href)?\s*=\s*["\']([^"\']+)["\']')
_SEARCH_HIGHLIGHT = re.compile(r"</?em(?:\s+[^>]*?)?>", re.I)


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def normalize_bilibili_sessdata(value: str) -> str:
    """仅接受单个 Cookie 值，保留浏览器提供的百分号编码。"""
    value = value.strip().removeprefix("SESSDATA=").strip()
    if any(not 33 <= ord(char) <= 126 or char in ';"\\' for char in value):
        raise ValueError("请只填写 B 站 Cookie 中的 SESSDATA 值，不要粘贴整段 Cookie。")
    return value


class _BilibiliSearchPage(HTMLParser):
    """读取搜索页中已经服务端渲染的视频标题和链接。"""

    def __init__(self) -> None:
        super().__init__()
        self.results: Dict[str, SongInfo] = {}
        self.saw_results = False
        self._video_id = ""

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "a":
            link = _text(fields.get("href"))
            parsed = parse_music_url(urljoin(_BILI_REFERER, link))
            self._video_id = parsed[1] if parsed and parsed[0] == "bilibili" else ""

        classes = _text(fields.get("class")).split()
        if "video-list" in classes or "search-empty" in classes:
            self.saw_results = True
        if tag == "h3" and self._video_id and "bili-video-card__info--tit" in classes:
            name = _text(fields.get("title"))
            if name:
                self.results.setdefault(self._video_id, SongInfo(self._video_id, name, "", "", "bilibili"))

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._video_id = ""


class PublicMusicSources:
    """公开请求与 B 站的登录取源请求使用独立客户端。"""

    def __init__(
        self,
        timeout: float,
        *,
        bilibili_sessdata: str = "",
        verify: SSLContext | Literal[True] = True,
    ) -> None:
        sessdata = normalize_bilibili_sessdata(bilibili_sessdata)
        self._client = httpx.AsyncClient(
            verify=verify,
            headers={"User-Agent": PUBLIC_USER_AGENT},
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        )
        self._bilibili_client: httpx.AsyncClient | None = None
        if sessdata:
            self._bilibili_client = httpx.AsyncClient(
                verify=verify,
                headers={"User-Agent": PUBLIC_USER_AGENT, "Cookie": f"SESSDATA={sessdata}"},
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            )

    def update_bilibili_sessdata(self, sessdata: str) -> None:
        if self._bilibili_client is None:
            raise RuntimeError("B 站登录客户端尚未初始化")
        self._bilibili_client.headers["Cookie"] = f"SESSDATA={normalize_bilibili_sessdata(sessdata)}"

    async def close(self) -> None:
        try:
            await self._client.aclose()
        finally:
            if self._bilibili_client is not None:
                await self._bilibili_client.aclose()

    async def _get(
        self,
        url: str,
        operation: str,
        *,
        params: Dict[str, int | str] | None = None,
        headers: Dict[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> httpx.Response:
        try:
            request_client = self._client if client is None else client
            response = await request_client.get(url, params=params, headers=headers)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise MusicAPIResponseError(f"{operation}请求失败: HTTP {exc.response.status_code}") from exc
        except httpx.RequestError as exc:
            raise MusicAPIResponseError(f"{operation}请求失败: {type(exc).__name__}") from exc
        return response

    @staticmethod
    def _json(response: httpx.Response, operation: str) -> Dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise MusicAPIResponseError(f"{operation}返回的响应不是 JSON") from exc
        if not isinstance(data, dict):
            raise MusicAPIResponseError(f"{operation}返回的数据格式不正确")
        return data

    async def search(self, query: str, platform: str, limit: int) -> List[SongInfo]:
        search = {
            "bilibili": self._search_bilibili,
            "kugou": self._search_kugou,
        }[platform]
        return await search(query, limit)

    async def _search_bilibili(self, query: str, limit: int) -> List[SongInfo]:
        response = await self._get(
            "https://search.bilibili.com/all", "B站搜索",
            params={"keyword": query}, headers={"Referer": _BILI_REFERER},
        )
        parser = _BilibiliSearchPage()
        parser.feed(response.text)
        if not parser.results and not parser.saw_results:
            raise MusicAPIResponseError("B站搜索页面没有返回可识别的视频结果")
        return list(parser.results.values())[:limit]

    async def _search_kugou(self, query: str, limit: int) -> List[SongInfo]:
        operation = "酷狗搜索"
        data = self._json(await self._get(
            "https://songsearch.kugou.com/song_search_v2", operation,
            params={"keyword": query, "page": 1, "pagesize": limit, "platform": "WebFilter"},
            headers={"Referer": _KUGOU_REFERER},
        ), operation)
        rows = _as_dict(data.get("data")).get("lists")
        if data.get("status") != 1 or not isinstance(rows, list):
            raise MusicAPIResponseError(f"{operation}返回异常: error_code={data.get('error_code')!r}")

        songs: Dict[str, SongInfo] = {}
        for entry in rows:
            row = _as_dict(entry)
            album_id = str(row.get("AlbumID") or "0")
            song_id = f"{_text(row.get('FileHash')).upper()}:{album_id}"
            name = _SEARCH_HIGHLIGHT.sub("", _text(row.get("SongName")))
            if not name or public_song_page("kugou", song_id) is None:
                continue
            display = unescape(_SEARCH_HIGHLIGHT.sub("", _text(row.get("SingerName"))))
            singers = row.get("Singers")
            credits = tuple(
                unescape(_SEARCH_HIGHLIGHT.sub("", _text(_as_dict(singer).get("name")))) for singer in singers
            ) if isinstance(singers, list) else ()
            if not credits or not all(credits):
                credits = tuple(part.strip() for part in display.split("、") if part.strip())
            songs.setdefault(song_id, SongInfo(
                song_id, unescape(name), display or "、".join(credits), _text(row.get("AlbumName")), "kugou",
                artist_names=credits,
                album_id=album_id if album_id != "0" else "",
            ))
        return list(songs.values())[:limit]

    async def audio_url(self, platform: str, song_id: str) -> str | None:
        if public_song_page(platform, song_id) is None:
            raise ValueError("歌曲 ID 格式无效")
        if platform == "bilibili":
            urls = await self.bilibili_audio_urls(song_id)
            return urls[0] if urls else None
        raise MusicPlatformUnavailable("当前平台仅支持发送原站链接")

    async def _bilibili_data(
        self, path: str, operation: str, params: Dict[str, int | str],
    ) -> Dict[str, Any]:
        response = await self._get(
            f"{_BILI_API}{path}", operation, params=params,
            headers={"Referer": _BILI_REFERER}, client=self._bilibili_client,
        )
        payload = self._json(response, operation)
        code = payload.get("code")
        if code == -101:
            raise BilibiliAccessError("B 站要求登录，请在 B 站配置中填写或更新 SESSDATA。")
        if code == -403:
            raise BilibiliAccessError("B 站拒绝访问，请检查 SESSDATA 和当前账号的视频观看权限。")
        if not isinstance(code, int):
            raise MusicAPIResponseError(f"{operation}返回的状态码格式不正确")
        if code != 0:
            raise MusicAPIResponseError(f"{operation}请求失败: code={code}")
        return _as_dict(payload.get("data"))

    @staticmethod
    def _bilibili_video_key(video_id: str) -> Dict[str, str]:
        return {"bvid": video_id} if video_id.startswith("BV") else {"aid": video_id[2:]}

    async def bilibili_denied_ids(self, songs: List[SongInfo]) -> Set[str]:
        """只筛掉已知没有充电专属观看权限的投稿，不把查询失败判作无权。"""
        video_ids = list(dict.fromkeys(song.song_id.partition(":")[0] for song in songs))
        semaphore = asyncio.Semaphore(_BILI_ACCESS_CONCURRENCY)

        async def is_denied(video_id: str) -> bool:
            async with semaphore:
                try:
                    video = await self._bilibili_data(
                        "/x/web-interface/view", "B站投稿信息", self._bilibili_video_key(video_id),
                    )
                except MusicAPIResponseError as exc:
                    logger.warning("B 站投稿权限无法确认: video_id=%s error=%s", video_id, exc)
                    return False
            return video.get("is_upower_exclusive") is True and (
                self._bilibili_client is None or video.get("is_upower_play") is False
            )

        checks = await asyncio.gather(*(is_denied(video_id) for video_id in video_ids))
        denied = {video_id for video_id, blocked in zip(video_ids, checks, strict=True) if blocked}
        if denied and self._bilibili_client is not None:
            try:
                session = await self._bilibili_data("/x/web-interface/nav", "B站登录状态", {})
            except MusicAPIResponseError as exc:
                logger.warning("B 站登录状态无法确认: %s", exc)
                return set()
            if session.get("isLogin") is not True:
                return set()
        return {song.song_id for song in songs if song.song_id.partition(":")[0] in denied}

    async def _bilibili_play_data(self, song_id: str, media_type: Literal["audio", "video"]) -> Dict[str, Any] | None:
        video_id, _, page_number = song_id.partition(":")
        video_key = self._bilibili_video_key(video_id)
        video = await self._bilibili_data("/x/web-interface/view", "B站投稿信息", video_key)
        exclusive = video.get("is_upower_exclusive")
        rights = _as_dict(video.get("rights"))
        if exclusive:
            if self._bilibili_client is None:
                raise BilibiliAccessError("该 B 站投稿为充电专属，请填写具备观看权限的账号 SESSDATA。")
            if video.get("is_upower_play") is not True:
                raise BilibiliAccessError("B 站未确认该充电专属投稿的观看权限，请检查账号权益或更新 SESSDATA。")
        elif video.get("is_chargeable_season") or rights.get("pay") or rights.get("ugc_pay"):
            raise BilibiliAccessError("暂不支持验证这类 B 站付费投稿的观看权限，请打开原站观看。")
        if page_number:
            pages = video.get("pages")
            if not isinstance(pages, list):
                return None
            cid = next((item.get("cid") for item in pages if isinstance(item, dict)
                        and str(item.get("page")) == page_number), None)
        else:
            cid = video.get("cid")
        if not isinstance(cid, int) or cid <= 0:
            return None

        operation = "B站 MP4 视频" if media_type == "video" else "B站音轨"
        params = {**video_key, "cid": cid, "qn": 16}
        if media_type == "video":
            params.update(fnval=1, platform="html5")
        else:
            params["fnval"] = 16
        play_data = await self._bilibili_data("/x/player/wbi/playurl", operation, params)
        if play_data.get("is_preview") or play_data.get("is_upower_preview"):
            if exclusive:
                raise BilibiliAccessError("B 站只返回了试看流，未发送充电专属内容。")
            return None
        return play_data

    async def bilibili_audio_urls(self, song_id: str) -> List[str]:
        """返回同一授权分 P 的完整 M4A 音轨地址，保留可用的备用 CDN。"""
        if public_song_page("bilibili", song_id) is None:
            raise ValueError("B站视频或分 P 标识无效")
        play_data = await self._bilibili_play_data(song_id, "audio")
        if play_data is None:
            return []
        tracks = _as_dict(play_data.get("dash")).get("audio")
        if not isinstance(tracks, list):
            return []

        candidates: List[str] = []
        for entry in tracks:
            track = _as_dict(entry)
            mime = track.get("mimeType", track.get("mime_type"))
            if mime != "audio/mp4":
                continue
            primary = track.get("baseUrl", track.get("base_url"))
            backups = track.get("backupUrl", track.get("backup_url"))
            for url in [primary, *(backups if isinstance(backups, list) else [])]:
                if isinstance(url, str) and is_public_media_url(url, "bilibili"):
                    candidates.append(url)
        return sorted(dict.fromkeys(candidates), key=lambda url: not (urlsplit(url).hostname or "").endswith(".bilivideo.com"))

    async def bilibili_video_url(self, song_id: str) -> str | None:
        """返回所选分 P 的完整 MP4 地址，不拼接分段或试看内容。"""
        if public_song_page("bilibili", song_id) is None:
            raise ValueError("B站视频或分 P 标识无效")
        play_data = await self._bilibili_play_data(song_id, "video")
        if play_data is None or play_data.get("format") != "mp4":
            return None
        segments = play_data.get("durl")
        if not isinstance(segments, list) or len(segments) != 1:
            return None
        url = _text(_as_dict(segments[0]).get("url"))
        return url if is_public_media_url(url, "bilibili") else None

    async def resolve_short_url(self, url: str) -> str | None:
        """按平台校验首跳与每次跳转，只解析可识别的单曲链接。"""
        parsed = parse_music_url(url)
        if parsed is None or not parsed[0].endswith("_short"):
            return None
        platform = parsed[0].removesuffix("_short")
        current = url
        visited = set()
        for _ in range(5):
            if current in visited or not is_platform_page(current, platform):
                return None
            visited.add(current)
            try:
                async with self._client.stream("GET", current, follow_redirects=False) as response:
                    if response.status_code in _REDIRECT_CODES:
                        target = response.headers.get("location", "")
                    elif response.is_success:
                        body = bytearray()
                        async for chunk in response.aiter_bytes(16 * 1024):
                            if len(body) + len(chunk) > _MAX_SHORT_PAGE_BYTES:
                                return None
                            body.extend(chunk)
                        html = body.decode(response.encoding or "utf-8", errors="replace")
                        redirect = _META_REDIRECT.search(html) or _SCRIPT_REDIRECT.search(html)
                        target = redirect.group(1) if redirect else ""
                    else:
                        return None
            except (httpx.HTTPError, LookupError):
                return None
            if not target:
                return None
            try:
                current = urljoin(current, unescape(target.strip()))
            except ValueError:
                return None
            result = parse_music_url(current)
            if result and result[0] == platform:
                return current
        return None
