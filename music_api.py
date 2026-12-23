"""音乐搜索、播放和适配器 API 客户端。"""

from __future__ import annotations

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from pathlib import Path
from ssl import SSLContext
from typing import Any, Dict, List, Literal, Set, Tuple
from urllib.parse import urljoin, urlparse

import asyncio
import hashlib
import httpx
import json
import logging
import re
import secrets

from .album_access import netease_album_ownership, positive_price, qq_album_ownership
from .credential_fields import CREDENTIAL_FIELDS
from .credential_refresh import (
    CredentialRefresh,
    CredentialRefreshError,
    CredentialStore,
    LoginRequired,
    RefreshUpdate,
    is_cookie_value,
    issued_cookie,
    refresh_http_client,
    response_object,
)
from .kugou_playback import KugouAudio, KugouPlayback
from .music_models import AlbumOwnership, MusicAPIResponseError, MusicPlatformUnavailable, MusicPlaybackError, SongInfo
from .platform_refresh import refresh_bilibili, refresh_kugou, refresh_qq
from .platforms import PLATFORM_NAMES, PUBLIC_PLATFORMS
from .public_sources import PublicMusicSources
from .url_parser import QQ_SONG_PAGE_TEMPLATE, kugou_audio_format, public_song_page, qq_album_cover_url, split_http_url

logger = logging.getLogger("maibot-music.api")

# 网络请求超时（秒）
_REQUEST_TIMEOUT = 10

# 上游异常文本的日志预览长度，避免异常响应淹没日志
_RESPONSE_ERROR_PREVIEW_LENGTH = 512

# 上游响应中可能包含凭据的字段名片段
_SENSITIVE_RESPONSE_KEY_PARTS = (
    "authst",
    "authorization",
    "cookie",
    "csrf",
    "credential",
    "key",
    "music_a",
    "music_u",
    "password",
    "session",
    "secret",
    "signature",
    "ticket",
    "token",
)

_SENSITIVE_TEXT_KEYS = (
    r"authst|authorization|cookie|csrf|credential|qqmusic_key|qm_keyst|p_skey|skey|key|music_a|music_u|"
    r"password|session|secret|signature|ticket|token"
)

_AUTHORIZATION_TEXT_PATTERN = re.compile(
    r"(?i)(?P<prefix>\bauthorization\s*[:=]\s*)"
    r"(?P<value>(?:basic|bearer|digest)\s+[^\s,;]+|[^\s,;]+)"
)

_COOKIE_HEADER_TEXT_PATTERN = re.compile(
    r"(?im)(?P<prefix>(?<![\"'])\b(?:cookie|set-cookie)\s*:\s*)(?P<value>[^\r\n]+)"
)

_SENSITIVE_TEXT_ASSIGNMENT_PATTERN = re.compile(
    rf"(?i)(?<![\w])(?P<prefix>[\"']?(?:{_SENSITIVE_TEXT_KEYS})[\"']?\s*[:=]\s*)"
)

# 网易云音乐 eapi 加密密钥（16 字节 AES-128-ECB）
_EAPI_KEY = b"e82ckenh8dichen8"

# 网易云音乐请求头 — Web 端
_NETEASE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://music.163.com/",
}
_NETEASE_REFRESH_PATH = "/api/login/token/refresh"

# 网易云音乐请求头 — 移动端 eapi
_EAPI_HEADERS = {
    "User-Agent": "NeteaseMusic/9.1.65.240916182646(9001065);Dalvik/2.1.0 (Linux; U; Android 14)",
    "Referer": "/api/song/enhance/player/url",
}

# QQ音乐请求头
_QQ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://y.qq.com/",
}

# 直链按 m4a(C400)、mp3-128k(M500)、mp3-320k(M800) 的顺序尝试
_QQ_CARD_AUDIO_QUALITIES = (("C400", ".m4a"), ("M500", ".mp3"), ("M800", ".mp3"))


def _netease_playback_url(data: Dict[str, Any], song_id: str, source: str, *, full_track_only: bool) -> str | None:
    """统一核对网易云 EAPI 和 Web 接口单曲响应，整曲模式不接收试听或非所选曲目。"""
    logger.debug("网易云%s响应: song_id=%s code=%s", source, song_id, data.get("code"))
    tracks = data.get("data")
    if not isinstance(tracks, list) or not tracks or not isinstance(track := tracks[0], dict):
        return None
    if full_track_only:
        if data.get("code") not in (200, "200") or ("code" in track and track["code"] not in (200, "200")):
            logger.debug("网易云%s取源未成功: song_id=%s code=%s", source, song_id, track.get("code"))
            return None
        if "id" in track and str(track["id"]) != song_id:
            logger.warning("网易云%s返回的曲目与请求不符: song_id=%s", source, song_id)
            return None
        if track.get("freeTrialInfo") is not None:
            logger.debug("网易云%s仅返回试听: song_id=%s", source, song_id)
            return None
    url = track.get("url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    logger.debug("网易云%s返回空URL: song_id=%s code=%s", source, song_id, track.get("code"))
    return None


def _sanitize_response_value(value: Any) -> Any:
    """递归移除上游响应中可能包含的凭据。"""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            normalized_key = key_text.lower()
            if any(part in normalized_key for part in _SENSITIVE_RESPONSE_KEY_PARTS):
                sanitized[key_text] = "[REDACTED]"
            else:
                sanitized[key_text] = _sanitize_response_value(item)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_response_value(item) for item in value]
    if isinstance(value, str):
        return _sanitize_response_text(value)
    return value


def _sanitize_response_text(value: str) -> str:
    """移除非 JSON 响应文本中的常见凭据。"""
    sanitized = _AUTHORIZATION_TEXT_PATTERN.sub(
        lambda match: f"{match.group('prefix')}[REDACTED]",
        value,
    )
    sanitized = _COOKIE_HEADER_TEXT_PATTERN.sub(
        lambda match: f"{match.group('prefix')}[REDACTED]",
        sanitized,
    )
    return _sanitize_text_assignments(sanitized)


def _sanitize_text_assignments(value: str) -> str:
    """扫描敏感字段赋值，完整遮蔽引号、数组和对象形式的值。"""
    parts: list[str] = []
    cursor = 0
    while match := _SENSITIVE_TEXT_ASSIGNMENT_PATTERN.search(value, cursor):
        value_start = match.end()
        replacement, value_end = _redact_text_value(value, value_start)
        parts.append(value[cursor:value_start])
        parts.append(replacement)
        cursor = value_end
    parts.append(value[cursor:])
    return "".join(parts)


def _redact_text_value(value: str, start: int) -> tuple[str, int]:
    """返回单个文本赋值的脱敏结果及原值结束位置。"""
    if start >= len(value):
        return "[REDACTED]", start

    first = value[start]
    if first in ("\"", "'"):
        end = _quoted_text_value_end(value, start, first)
        if end is None:
            return "[REDACTED]", _line_end(value, start)
        return f"{first}[REDACTED]{first}", end

    if first in ("[", "{"):
        end = _structured_text_value_end(value, start)
        return "[REDACTED]", end if end is not None else _line_end(value, start)

    end = start
    while end < len(value) and value[end] not in "\"'&,;\r\n\t }]":
        end += 1
    return "[REDACTED]", end


def _quoted_text_value_end(value: str, start: int, quote: str) -> int | None:
    """定位支持反斜杠转义的引号值结尾。"""
    escaped = False
    for index in range(start + 1, len(value)):
        char = value[index]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == quote:
            return index + 1
    return None


def _structured_text_value_end(value: str, start: int) -> int | None:
    """定位可能嵌套且包含字符串的数组或对象值结尾。"""
    expected_closers: list[str] = []
    quote = ""
    escaped = False
    pairs = {"[": "]", "{": "}"}

    for index in range(start, len(value)):
        char = value[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue

        if char in ("\"", "'"):
            quote = char
        elif char in pairs:
            expected_closers.append(pairs[char])
        elif expected_closers and char == expected_closers[-1]:
            expected_closers.pop()
            if not expected_closers:
                return index + 1

    return None


def _line_end(value: str, start: int) -> int:
    """返回当前行的结束位置，供无法确定值边界时保守脱敏。"""
    candidates = [position for marker in ("\r", "\n") if (position := value.find(marker, start)) >= 0]
    return min(candidates, default=len(value))


def _response_detail(value: Any) -> str:
    """将完整上游响应转换为脱敏的单行日志文本。"""
    sanitized = _sanitize_response_value(value)
    try:
        return json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return repr(sanitized)


def _http_response_detail(response: httpx.Response) -> str:
    """读取无法解析为 JSON 的 HTTP 响应文本。"""
    try:
        return _response_detail(response.json())
    except (json.JSONDecodeError, UnicodeDecodeError):
        pass

    try:
        return _response_detail(response.text)
    except (httpx.ResponseNotRead, UnicodeDecodeError):
        return "<response body unavailable>"


def _request_error_detail(exc: httpx.RequestError) -> str:
    """完整保留网络错误类型和原因，同时脱敏日志内容。"""
    return _response_detail(f"{type(exc).__name__}: {exc}")


# ===== eapi 加密工具 =====


def _aes_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    """AES-128-ECB 加密，PKCS7 填充。"""
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    encryptor = cipher.encryptor()
    pad_len = 16 - (len(data) % 16)
    padded = data + bytes([pad_len] * pad_len)
    return encryptor.update(padded) + encryptor.finalize()


def _eapi_encrypt(url: str, params: dict[str, Any]) -> str:
    """网易云音乐 eapi 加密。

    Args:
        url: API 路径，如 /api/song/enhance/player/url
        params: 请求参数字典。

    Returns:
        加密后的请求参数字符串。
    """
    data_text = json.dumps(params, separators=(",", ":"), ensure_ascii=False)

    # 签名：nobody{url}use{data}md5forencrypt → MD5 → 拼接 → 加密
    sign_src = f"nobody{url}use{data_text}md5forencrypt"
    md5_hash = hashlib.md5(sign_src.encode()).hexdigest()
    sign_text = f"{url}-36cd479b6b5-{data_text}-36cd479b6b5-{md5_hash}"

    enc_text = _aes_ecb_encrypt(_EAPI_KEY, sign_text.encode()).hex().upper()
    # 网易云 API 要求 hex 编码使用大写字母
    return enc_text


class MusicSearchClient:
    """音乐搜索客户端，支持网易云和QQ音乐。

    Args:
        netease_cookie: 网易云音乐 Cookie，形如 {"MUSIC_U": "...", "__csrf": "..."}。
        qq_cookie: QQ音乐登录 Cookie，形如 {"uin": "...", "qqmusic_key": "..."}。
        napcat_url: NapCat HTTP API 地址（用于获取消息原始 JSON 解析音乐卡片）。
        napcat_token: NapCat HTTP API 访问令牌。
        bilibili_sessdata: B 站取源时使用的 SESSDATA。
        kugou_cookies: 仅供酷狗官方播放接口使用的具名 Cookie 值。
        verify: 插件预加载的 TLS 验证上下文，独立使用时由 HTTPX 加载默认证书。
    """

    def __init__(
        self,
        netease_cookie: dict[str, str] | None = None,
        qq_cookie: dict[str, str] | None = None,
        napcat_url: str = "",
        napcat_token: str = "",
        *,
        bilibili_sessdata: str = "",
        kugou_cookies: Dict[str, str] | None = None,
        verify: SSLContext | Literal[True] = True,
    ) -> None:
        self._kugou_client = httpx.AsyncClient(
            timeout=_REQUEST_TIMEOUT, follow_redirects=False, trust_env=False, verify=verify,
        )
        self._kugou = KugouPlayback(self._kugou_client, kugou_cookies or {})
        self._netease_cookie = dict(netease_cookie or {})
        self._credential_refreshers: Dict[str, CredentialRefresh] = {}
        self._qq_cookie = {key: value.strip() for key, value in (qq_cookie or {}).items()}
        self._napcat_url = napcat_url.strip().rstrip("/")
        self._napcat_token = napcat_token.strip()

        # 将用户提供的 Cookie 注入到 HTTP 客户端
        netease_cookies = httpx.Cookies()
        if self._netease_cookie.get("MUSIC_U"):
            netease_cookies.set(
                "MUSIC_U",
                self._netease_cookie["MUSIC_U"],
                domain=".music.163.com",
                path="/",
            )
        if self._netease_cookie.get("__csrf"):
            netease_cookies.set(
                "__csrf",
                self._netease_cookie["__csrf"],
                domain=".music.163.com",
                path="/",
            )

        qq_cookies = httpx.Cookies()
        if self._qq_cookie.get("uin"):
            qq_cookies.set("uin", self._qq_cookie["uin"], domain=".qq.com", path="/")
        if self._qq_cookie.get("qqmusic_key"):
            qq_cookies.set("qqmusic_key", self._qq_cookie["qqmusic_key"], domain=".qq.com", path="/")

        # 搜索和播放地址接口必须共享网易云会话，确保搜索响应设置的
        # NMTID 等 Cookie 能用于首次 EAPI 播放地址请求。
        self._netease_client = httpx.AsyncClient(
            verify=verify,
            headers=_NETEASE_HEADERS,
            cookies=netease_cookies,
            timeout=_REQUEST_TIMEOUT,
            follow_redirects=True,
            # 网易云对海外 IP 返回加密响应体或直接断连，必须直连，不吃系统代理
            trust_env=False,
        )
        # QQ 音乐搜索、歌曲详情和播放资源请求都需要用户配置的登录态。
        self._qq_client = httpx.AsyncClient(
            verify=verify,
            headers=_QQ_HEADERS,
            cookies=qq_cookies,
            timeout=_REQUEST_TIMEOUT,
            # 同上：QQ 音乐同样是国内站点，走代理会被判成海外 IP
            trust_env=False,
        )
        self._public_sources = PublicMusicSources(
            _REQUEST_TIMEOUT, bilibili_sessdata=bilibili_sessdata, verify=verify,
        )
        # NapCat HTTP API 客户端（用于获取消息原始 JSON 解析音乐卡片）
        napcat_headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._napcat_token:
            napcat_headers["Authorization"] = f"Bearer {self._napcat_token}"
        self._napcat_client: httpx.AsyncClient | None = None
        if self._napcat_url:
            self._napcat_client = httpx.AsyncClient(
                verify=verify,
                base_url=self._napcat_url,
                headers=napcat_headers,
                timeout=_REQUEST_TIMEOUT,
                trust_env=False,
            )

    def credential_store(self, platform: str) -> CredentialStore | None:
        worker = self._credential_refreshers.get(platform)
        return worker.store if worker is not None else None

    def refresh_status(self, platform: str) -> Dict[str, Any] | None:
        """读取指定平台的续期任务快照，不发起网络请求。"""
        worker = self._credential_refreshers.get(platform)
        if worker is None:
            return None
        status = worker.status()
        if platform == "bilibili" and status["state"] == "unchanged":
            status["message"] = "B 站返回当前无需续期。"
        return status

    async def start_netease_refresh(self, path: Path) -> None:
        if self._netease_cookie.get("MUSIC_U"):
            await self.start_platform_refresh("163", path, {
                "MUSIC_U": self._netease_cookie["MUSIC_U"], "__csrf": self._netease_cookie.get("__csrf", ""),
            })

    async def start_platform_refresh(self, platform: str, path: Path, values: Dict[str, str]) -> None:
        if platform in self._credential_refreshers:
            return
        refresh, apply = {
            "163": (self._request_netease_refresh, self._apply_netease_cookie),
            "qq": (refresh_qq, self._apply_qq_cookie),
            "bilibili": (refresh_bilibili, self._apply_bilibili_cookie),
            "kugou": (refresh_kugou, self._kugou.update_cookies),
        }[platform]
        required = CREDENTIAL_FIELDS[platform].required
        worker = CredentialRefresh(PLATFORM_NAMES[platform], path, values, required, refresh, apply)
        self._credential_refreshers[platform] = worker
        await worker.start()

    def _apply_netease_cookie(self, cookies: Dict[str, str]) -> None:
        jar = self._netease_client.cookies
        for name in ("MUSIC_U", "__csrf"):
            jar.delete(name)
            if name in cookies:
                jar.set(name, cookies[name], domain=".music.163.com", path="/")
        self._netease_cookie = cookies

    def _apply_qq_cookie(self, values: Dict[str, str]) -> None:
        jar = self._qq_client.cookies
        self._qq_cookie = {name: values[name] for name in ("uin", "qqmusic_key")}
        for name, value in self._qq_cookie.items():
            jar.delete(name)
            jar.set(name, value, domain=".qq.com", path="/")

    def _apply_bilibili_cookie(self, values: Dict[str, str]) -> None:
        self._public_sources.update_bilibili_sessdata(values["SESSDATA"])

    async def _request_netease_refresh(self, values: Dict[str, str]) -> RefreshUpdate:
        csrf = values.get("__csrf", "")
        params = _eapi_encrypt(_NETEASE_REFRESH_PATH, {
            "cookieToken": values["MUSIC_U"], "csrf_token": csrf,
        })
        headers = {**_NETEASE_HEADERS, "User-Agent": _EAPI_HEADERS["User-Agent"]}
        async with refresh_http_client(headers, cookies=values) as client:
            response = await client.post("https://music.163.com/eapi/login/token/refresh", data={"params": params})
        code = response_object(response).get("code")
        if type(code) is not int:
            raise CredentialRefreshError("响应缺少业务码")
        if code in (301, 401):
            raise LoginRequired
        if code != 200:
            raise CredentialRefreshError(f"请求未成功，业务码 {code}")

        music_u = issued_cookie(response, "MUSIC_U")
        refreshed_csrf = issued_cookie(response, "__csrf")
        if not is_cookie_value(music_u):
            raise CredentialRefreshError("响应未下发有效的 MUSIC_U")
        return RefreshUpdate({"MUSIC_U": music_u, "__csrf": csrf if refreshed_csrf is None else refreshed_csrf})

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        try:
            outcomes = await asyncio.gather(
                *(worker.close() for worker in self._credential_refreshers.values()), return_exceptions=True,
            )
            for outcome in outcomes:
                if isinstance(outcome, Exception):
                    logger.warning("凭证续期任务异常结束：%s", type(outcome).__name__)
        finally:
            for client in (
                self._netease_client,
                self._qq_client,
                self._kugou_client,
                self._napcat_client,
            ):
                if client is None:
                    continue
                try:
                    await client.aclose()
                except Exception:
                    pass
            await self._public_sources.close()

    async def search(self, query: str, platform: str, limit: int = 5) -> list[SongInfo]:
        """搜索歌曲。

        Args:
            query: 搜索关键词。
            platform: 音乐平台标识。
            limit: 返回结果数量上限。

        Returns:
            歌曲信息列表。
        """
        if platform == "qq":
            return await self.search_qq(query, limit)
        if platform == "163":
            return await self.search_netease(query, limit)
        if platform in PUBLIC_PLATFORMS:
            return await self._public_sources.search(query, platform, limit)
        raise ValueError(f"不支持的音乐平台: {platform}")

    async def get_album_ownership(self, platform: str, songs: List[SongInfo]) -> Dict[str, AlbumOwnership]:
        """只返回有明确结论的账号专辑状态，状态未知或无需购买的歌曲不在其中。"""
        if platform == "163" and self._netease_cookie.get("MUSIC_U"):
            return await netease_album_ownership(self._netease_client, songs)
        if platform == "qq" and self._qq_cookie.get("uin") and self._qq_cookie.get("qqmusic_key"):
            return await qq_album_ownership(self._qq_client, songs, self._qq_cookie)
        return {}

    async def get_bilibili_denied_ids(self, songs: List[SongInfo]) -> Set[str]:
        return await self._public_sources.bilibili_denied_ids(songs)

    async def search_netease(self, query: str, limit: int = 5) -> list[SongInfo]:
        """搜索网易云音乐。

        Args:
            query: 搜索关键词。
            limit: 返回结果数量上限。

        Returns:
            歌曲信息列表。
        """
        try:
            resp = await self._netease_client.get(
                "https://music.163.com/api/search/get/web",
                params={"s": query, "type": "1", "limit": str(limit), "offset": "0"},
            )
            resp.raise_for_status()
        except httpx.TimeoutException as exc:
            raise MusicAPIResponseError(
                f"网易云音乐搜索超时: query={query!r}",
                response_detail=_request_error_detail(exc),
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise MusicAPIResponseError(
                f"网易云音乐搜索请求失败: query={query!r} status={exc.response.status_code}",
                response_detail=_http_response_detail(exc.response),
            ) from exc
        except httpx.RequestError as exc:
            raise MusicAPIResponseError(
                f"网易云音乐搜索网络异常: query={query!r}",
                response_detail=_request_error_detail(exc),
            ) from exc

        try:
            data = resp.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise MusicAPIResponseError(
                f"网易云音乐搜索响应不是有效 JSON: query={query!r}",
                response_detail=_http_response_detail(resp),
            ) from exc

        if not isinstance(data, dict):
            raise MusicAPIResponseError(
                f"网易云音乐搜索响应不是对象: query={query!r} type={type(data).__name__}",
                response_detail=_response_detail(data),
            )

        code = data.get("code")
        if code != 200:
            raise MusicAPIResponseError(
                f"网易云音乐搜索业务失败: query={query!r} code={code!r}",
                response_detail=_response_detail(data),
            )

        result = data.get("result")
        if not isinstance(result, dict):
            result_detail = ""
            if isinstance(result, str):
                result_preview = result[:_RESPONSE_ERROR_PREVIEW_LENGTH]
                result_detail = f" result={result_preview!r}"
                if len(result) > _RESPONSE_ERROR_PREVIEW_LENGTH:
                    result_detail += f" result_length={len(result)}"
            raise MusicAPIResponseError(
                "网易云音乐搜索响应格式错误: "
                f"query={query!r} result_type={type(result).__name__}{result_detail}",
                response_detail=_response_detail(data),
            )

        songs = result.get("songs", [])
        if not isinstance(songs, list):
            raise MusicAPIResponseError(
                "网易云音乐搜索 songs 不是列表: "
                f"query={query!r} type={type(songs).__name__}",
                response_detail=_response_detail(data),
            )
        if not songs:
            return []

        results: list[SongInfo] = []
        for song in songs:
            if not isinstance(song, dict):
                raise MusicAPIResponseError(
                    "网易云音乐搜索歌曲项不是对象: "
                    f"query={query!r} type={type(song).__name__}",
                    response_detail=_response_detail(data),
                )

            artists_data = song.get("artists", [])
            album_data = song.get("album", {})
            if not isinstance(artists_data, list) or not isinstance(album_data, dict):
                raise MusicAPIResponseError(
                    f"网易云音乐搜索歌曲字段格式错误: query={query!r}",
                    response_detail=_response_detail(data),
                )

            song_id = str(song.get("id", ""))
            name = str(song.get("name", ""))
            artist_names = tuple(
                str(artist.get("name", ""))
                for artist in artists_data
                if isinstance(artist, dict) and artist.get("name")
            )
            album = str(album_data.get("name") or "")
            if song_id and name:
                results.append(
                    SongInfo(
                        song_id=song_id,
                        name=name,
                        artists=", ".join(artist_names),
                        album=album,
                        platform="163",
                        artist_names=artist_names,
                        album_id=str(album_data.get("id") or ""),
                    )
                )
        return results

    async def search_qq(self, query: str, limit: int = 5) -> list[SongInfo]:
        """搜索QQ音乐。

        使用 musicu.fcg 的 SearchCgiService 接口，与 vkey 请求同域，
        避免旧接口 client_search_cp 在部分网络环境下不可达。

        Args:
            query: 搜索关键词。
            limit: 返回结果数量上限。

        Returns:
            歌曲信息列表。
        """
        uin = self._qq_cookie.get("uin", "").strip()
        qqmusic_key = self._qq_cookie.get("qqmusic_key", "").strip()
        missing_credentials: list[str] = []
        if not uin:
            missing_credentials.append("qq.uin")
        if not qqmusic_key:
            missing_credentials.append("qq.qqmusic_key")
        if missing_credentials:
            raise MusicPlatformUnavailable(
                f"QQ音乐搜索需要登录，缺少配置: {', '.join(missing_credentials)}"
            )

        req_data = {
            "req_1": {
                "module": "music.search.SearchCgiService",
                "method": "DoSearchForQQMusicDesktop",
                "param": {
                    "search_type": 0,
                    "query": query,
                    "page_num": 1,
                    "num_per_page": limit,
                },
            },
            "loginUin": uin,
            "comm": {
                "uin": uin,
                "format": "json",
                "ct": 19,
                "cv": 0,
                "authst": qqmusic_key,
            },
        }

        try:
            resp = await self._qq_client.post(
                "https://u.y.qq.com/cgi-bin/musicu.fcg",
                json=req_data,
            )
            resp.raise_for_status()
        except httpx.TimeoutException as exc:
            raise MusicAPIResponseError(
                f"QQ音乐搜索超时: query={query!r}",
                response_detail=_request_error_detail(exc),
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise MusicAPIResponseError(
                f"QQ音乐搜索请求失败: query={query!r} status={exc.response.status_code}",
                response_detail=_http_response_detail(exc.response),
            ) from exc
        except httpx.RequestError as exc:
            raise MusicAPIResponseError(
                f"QQ音乐搜索网络异常: query={query!r}",
                response_detail=_request_error_detail(exc),
            ) from exc

        try:
            data = resp.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise MusicAPIResponseError(
                f"QQ音乐搜索响应不是有效 JSON: query={query!r}",
                response_detail=_http_response_detail(resp),
            ) from exc

        if not isinstance(data, dict):
            raise MusicAPIResponseError(
                f"QQ音乐搜索响应不是对象: query={query!r} type={type(data).__name__}",
                response_detail=_response_detail(data),
            )

        req_result = data.get("req_1")
        if not isinstance(req_result, dict):
            raise MusicAPIResponseError(
                f"QQ音乐搜索响应缺少 req_1: query={query!r}",
                response_detail=_response_detail(data),
            )

        top_code = data.get("code")
        module_code = req_result.get("code")
        if top_code not in (None, 0) or module_code not in (None, 0):
            error_reason = (
                "QQ音乐搜索登录态失效或被拒绝"
                if module_code == 2001
                else "QQ音乐搜索业务失败"
            )
            raise MusicAPIResponseError(
                f"{error_reason}: "
                f"query={query!r} code={top_code!r} module_code={module_code!r}",
                response_detail=_response_detail(data),
            )

        result_data = req_result.get("data")
        body = result_data.get("body") if isinstance(result_data, dict) else None
        song_data = body.get("song") if isinstance(body, dict) else None
        song_list = song_data.get("list") if isinstance(song_data, dict) else None
        if not isinstance(song_list, list):
            raise MusicAPIResponseError(
                f"QQ音乐搜索响应歌曲列表格式错误: query={query!r} type={type(song_list).__name__}",
                response_detail=_response_detail(data),
            )

        if not song_list:
            return []

        results: list[SongInfo] = []
        for song in song_list:
            if not isinstance(song, dict):
                raise MusicAPIResponseError(
                    f"QQ音乐搜索歌曲项不是对象: query={query!r} type={type(song).__name__}",
                    response_detail=_response_detail(data),
                )

            singers = song.get("singer", [])
            album_data = song.get("album", {})
            file_data = song.get("file", {})
            if (
                not isinstance(singers, list)
                or not isinstance(album_data, dict)
                or not isinstance(file_data, dict)
            ):
                raise MusicAPIResponseError(
                    f"QQ音乐搜索歌曲字段格式错误: query={query!r}",
                    response_detail=_response_detail(data),
                )

            song_mid = str(song.get("mid", "") or song.get("songmid", ""))
            name = str(song.get("name", "") or song.get("songname", ""))
            artist_names = tuple(
                str(singer.get("name", ""))
                for singer in singers
                if isinstance(singer, dict) and singer.get("name")
            )
            album = str(album_data.get("name") or song.get("albumname") or "")
            album_mid = str(album_data.get("mid") or song.get("albummid") or "")
            pay = song.get("pay")
            priced_album = isinstance(pay, dict) and (
                positive_price(pay.get("price_album")) or positive_price(pay.get("payalbumprice"))
            )
            media_mid = str(
                file_data.get("media_mid", "")
                or song.get("strMediaMid", "")
                or song.get("media_mid", "")
            )
            if song_mid and name:
                results.append(
                    SongInfo(
                        song_id=song_mid,
                        name=name,
                        artists=", ".join(artist_names),
                        album=album,
                        platform="qq",
                        media_id=media_mid,
                        album_mid=album_mid,
                        artist_names=artist_names,
                        album_id=str(album_data.get("id") or song.get("albumid") or ""),
                        priced_album=priced_album,
                    )
                )
        return results

    # ===== 歌曲详情 =====

    async def get_qq_song_detail(self, song_mid: str) -> SongInfo | None:
        """通过 song_mid 查询 QQ 音乐歌曲详情，获取 strMediaMid 等信息。

        Args:
            song_mid: 歌曲 mid。

        Returns:
            歌曲详情，缺少歌名时返回 None。

        Raises:
            MusicAPIResponseError: 查询失败、详情格式错误或曲目标识与请求不符。
        """
        req_data = {
            "req_0": {
                "module": "music.pf_song_detail_svr",
                "method": "get_song_detail_yqq",
                "param": {"song_mid": song_mid},
            },
            "comm": {
                "format": "json",
                "ct": 19,
                "cv": 0,
            },
        }

        try:
            resp = await self._qq_client.post(
                "https://u.y.qq.com/cgi-bin/musicu.fcg",
                json=req_data,
            )
            resp.raise_for_status()
        except httpx.TimeoutException as exc:
            raise MusicAPIResponseError(f"QQ音乐歌曲详情查询超时: song_mid={song_mid}") from exc
        except httpx.HTTPStatusError as exc:
            raise MusicAPIResponseError(
                f"QQ音乐歌曲详情请求失败: song_mid={song_mid} status={exc.response.status_code}"
            ) from exc
        except httpx.RequestError as exc:
            raise MusicAPIResponseError(f"QQ音乐歌曲详情网络异常: song_mid={song_mid}") from exc

        try:
            data = resp.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise MusicAPIResponseError(
                f"QQ音乐歌曲详情响应不是有效 JSON: song_mid={song_mid}"
            ) from exc

        if not isinstance(data, dict):
            raise MusicAPIResponseError(
                f"QQ音乐歌曲详情响应不是对象: song_mid={song_mid} type={type(data).__name__}"
            )

        req_result = data.get("req_0")
        if not isinstance(req_result, dict):
            raise MusicAPIResponseError(f"QQ音乐歌曲详情响应缺少 req_0: song_mid={song_mid}")

        top_code = data.get("code")
        module_code = req_result.get("code")
        if top_code not in (None, 0) or module_code not in (None, 0):
            raise MusicAPIResponseError(
                "QQ音乐歌曲详情业务失败: "
                f"song_mid={song_mid} code={top_code!r} module_code={module_code!r}"
            )

        result_data = req_result.get("data")
        track = result_data.get("track_info") if isinstance(result_data, dict) else None
        if not isinstance(track, dict):
            raise MusicAPIResponseError(
                f"QQ音乐歌曲详情 track_info 不是对象: song_mid={song_mid} type={type(track).__name__}"
            )
        if not song_mid or track.get("mid") != song_mid:
            raise MusicPlaybackError("QQ 音乐返回的歌曲详情与所选曲目不符。")

        singers = track.get("singer", [])
        album_data = track.get("album", {})
        file_data = track.get("file", {})
        if (
            not isinstance(singers, list)
            or not isinstance(album_data, dict)
            or not isinstance(file_data, dict)
        ):
            raise MusicAPIResponseError(f"QQ音乐歌曲详情字段格式错误: song_mid={song_mid}")

        name = str(track.get("name", ""))
        artist_names = tuple(
            str(singer.get("name", ""))
            for singer in singers
            if isinstance(singer, dict) and singer.get("name")
        )
        album = str(album_data.get("name", ""))
        album_mid = str(album_data.get("mid", "") or "")
        media_mid = str(file_data.get("media_mid", ""))

        if not name:
            return None

        return SongInfo(
            song_id=song_mid,
            name=name,
            artists=", ".join(artist_names),
            album=album,
            platform="qq",
            media_id=media_mid,
            album_mid=album_mid,
            artist_names=artist_names,
        )

    # ===== 获取音频 URL =====

    async def get_song_url(
        self,
        song_id: str,
        platform: str,
        media_id: str = "",
        *,
        mp3_only: bool = False,
        full_track_only: bool = False,
    ) -> str | None:
        """获取歌曲的可播放音频 URL。

        Args:
            song_id: 歌曲ID。
            platform: 音乐平台标识。
            media_id: QQ音乐的 strMediaMid（用于构造播放URL的filename）。
            mp3_only: 是否只请求 MP3 音频，用于本地语音缓存和文件发送。
            full_track_only: 发送音频文件时只接受所选曲目的完整音源。

        Returns:
            音频 URL，获取失败返回 None。
        """
        if platform == "qq":
            return await self._get_qq_song_url(
                song_id, media_id, mp3_only=mp3_only, full_track_only=full_track_only,
            )
        if platform == "163":
            return await self._get_netease_song_url(song_id, mp3_only=mp3_only, full_track_only=full_track_only)
        if platform == "kugou":
            url = (await self.get_kugou_audio(song_id)).url
            return url if not mp3_only or kugou_audio_format(url) == "mp3" else None
        if platform in PUBLIC_PLATFORMS and not mp3_only:
            return await self._public_sources.audio_url(platform, song_id)
        raise ValueError(f"不支持的平台或音频格式: {platform}")

    async def get_kugou_audio(self, song_id: str) -> KugouAudio:
        """返回获准下载的音源及用来校验整曲文件的曲目标识。"""
        return await self._kugou.resolve(song_id)

    async def get_kugou_recording_id(self, song_id: str) -> str:
        """解析酷狗同一专辑录音的统一标识，供歌单去重。"""
        return await self._kugou.recording_id(song_id)

    async def get_bilibili_audio_urls(self, song_id: str) -> List[str]:
        return await self._public_sources.bilibili_audio_urls(song_id)

    async def get_bilibili_video_url(self, song_id: str) -> str | None:
        """获取 B 站公开投稿或指定分 P 的 MP4 地址。"""
        return await self._public_sources.bilibili_video_url(song_id)

    async def _get_netease_song_url(
        self, song_id: str, *, mp3_only: bool = False, full_track_only: bool = False
    ) -> str | None:
        """获取网易云音乐歌曲的播放 URL。

        依次尝试：
        1. eapi /api/song/enhance/player/url (移动端加密接口，付费歌曲首选)
        2. /api/song/enhance/player/url (标准 Web 接口，有登录态可获取高音质)
        3. /song/media/outer/url (仅非完整音源模式允许使用的公开直链)

        Args:
            song_id: 歌曲数字 ID。
            mp3_only: 是否请求适用于卡片或语音缓存的 MP3 音质。
            full_track_only: 是否拒绝试听和未经授权接口确认的公开直链。

        Returns:
            音频 URL，获取失败返回 None。
        """
        # 1. eapi 加密接口 — 对免费和付费歌曲都更友好
        bitrate = 320000 if mp3_only else 999000
        url = await self._get_netease_eapi_url(song_id, bitrate, full_track_only=full_track_only)
        if url:
            return url

        # 2. 标准 Web 接口
        url = await self._get_netease_web_url(song_id, bitrate, full_track_only=full_track_only)
        if url or full_track_only:
            return url

        # 3. 直链重定向兜底
        url = await self._get_netease_direct_url(song_id)
        if url:
            return url

        return None

    async def _get_netease_eapi_url(self, song_id: str, bitrate: int, *, full_track_only: bool = False) -> str | None:
        """通过 eapi 加密接口获取网易云歌曲播放 URL。

        eapi 是移动端接口，对付费/VIP 歌曲支持更好。
        需要有 MUSIC_U 登录态。

        Args:
            song_id: 歌曲数字 ID。
            bitrate: 请求的码率。
            full_track_only: 是否验证所选曲目的完整音源。

        Returns:
            音频 URL，获取失败返回 None。
        """
        api_path = "/api/song/enhance/player/url"
        csrf_token = self._netease_cookie.get("__csrf", "")

        params: dict[str, Any] = {
            "ids": f"[{song_id}]",
            "br": bitrate,
            "csrf_token": csrf_token,
        }

        try:
            enc_params = _eapi_encrypt(api_path, params)
            session_was_cold = not any(
                cookie.name == "NMTID" for cookie in self._netease_client.cookies.jar
            )
            request_url = f"https://interface.music.163.com/eapi{api_path}"
            request_data = {"params": enc_params}
            resp = await self._netease_client.post(
                request_url,
                data=request_data,
                headers=_EAPI_HEADERS,
                follow_redirects=False,
            )
            if session_was_cold and any(
                cookie.name == "NMTID" for cookie in self._netease_client.cookies.jar
            ):
                logger.debug("网易云EAPI会话已初始化，重新获取播放URL: %s", song_id)
                resp = await self._netease_client.post(
                    request_url,
                    data=request_data,
                    headers=_EAPI_HEADERS,
                    follow_redirects=False,
                )
            resp.raise_for_status()
            return _netease_playback_url(resp.json(), song_id, "EAPI", full_track_only=full_track_only)
        except httpx.TimeoutException:
            logger.warning("网易云eapi获取播放URL超时: %s", song_id)
        except Exception:
            logger.warning("网易云eapi获取失败: %s", song_id)

        return None

    async def _get_netease_web_url(self, song_id: str, bitrate: int, *, full_track_only: bool = False) -> str | None:
        """通过标准 Web 接口获取网易云歌曲播放 URL。

        Args:
            song_id: 歌曲数字 ID。
            bitrate: 请求的码率。
            full_track_only: 是否验证所选曲目的完整音源。

        Returns:
            音频 URL，获取失败返回 None。
        """
        params: dict[str, str] = {"ids": f"[{song_id}]", "br": str(bitrate)}
        csrf_token = self._netease_cookie.get("__csrf", "")
        if csrf_token:
            params["csrf_token"] = csrf_token

        try:
            resp = await self._netease_client.get(
                "https://music.163.com/api/song/enhance/player/url",
                params=params,
            )
            resp.raise_for_status()
            return _netease_playback_url(resp.json(), song_id, "标准接口", full_track_only=full_track_only)
        except httpx.TimeoutException:
            logger.warning("网易云音乐获取播放URL超时: %s", song_id)
        except Exception:
            logger.warning("网易云音乐标准接口获取失败: %s", song_id)

        return None

    async def _get_netease_direct_url(self, song_id: str) -> str | None:
        """通过直链重定向获取网易云歌曲播放 URL。

        Args:
            song_id: 歌曲数字 ID。

        Returns:
            音频 URL，获取失败返回 None。
        """
        try:
            async with self._netease_client.stream(
                "GET", "https://music.163.com/song/media/outer/url", params={"id": f"{song_id}.mp3"},
                follow_redirects=True,
            ) as response:
                mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                logger.debug("网易云直链探测: song_id=%s host=%s status=%s", song_id, response.url.host, response.status_code)
                if response.status_code not in (200, 206) or response.headers.get("content-length") == "0":
                    return None
                audio_suffix = response.url.path.lower().endswith((".mp3", ".flac", ".m4a", ".wav", ".ogg", ".aac"))
                binary_audio = mime in {"application/octet-stream", "binary/octet-stream"} and audio_suffix
                if mime.startswith("audio/") or binary_audio:
                    return str(response.url)
        except httpx.RequestError as exc:
            logger.debug("网易云音乐直链获取失败: song_id=%s error=%s", song_id, type(exc).__name__)

        return None

    async def _get_qq_song_url(
        self,
        song_mid: str,
        media_mid: str = "",
        *,
        mp3_only: bool = False,
        full_track_only: bool = False,
    ) -> str | None:
        """获取QQ音乐歌曲的播放 URL。

        使用 vkey.GetVkeyServer 接口，一次性请求所有音质等级，
        按优先级返回第一个有效的播放链接。

        Args:
            song_mid: 歌曲 mid。
            media_mid: 歌曲 strMediaMid，用于构造 filename。
                许多歌曲的 media_mid 与 song_mid 不同，
                使用错误的 mid 会导致有版权的歌也无法获取播放链接。
            mp3_only: 是否只请求 MP3 音质。
            full_track_only: 是否校验返回的资源与申请的整曲文件一致。

        Returns:
            音频 URL，获取失败返回 None。
        """
        resource_mid = media_mid or song_mid
        # QQ 音频文件名使用资源 media_mid；songmid 仅作为 vkey 请求中的歌曲标识。
        quality_prefixes = [
            ("M800", ".mp3"),
            ("M500", ".mp3"),
        ]
        if not mp3_only:
            quality_prefixes = [
                ("F000", ".flac"),
                *quality_prefixes,
                ("C400", ".m4a"),
            ]
        filenames = [f"{prefix}{resource_mid}{ext}" for prefix, ext in quality_prefixes]
        if full_track_only:
            return await self._get_qq_vkey_batch(filenames, song_mid, full_track_only=True)
        return await self._get_qq_vkey_batch(filenames, song_mid)

    async def _get_qq_vkey_batch(
        self, filenames: List[str], song_mid: str, *, full_track_only: bool = False,
    ) -> str | None:
        """通过 QQ 音乐 vkey 接口批量获取播放 URL，按音质优先级返回第一个有效链接。

        Args:
            filenames: 按音质从高到低排列的文件名列表。
            song_mid: 歌曲 mid。
            full_track_only: 不接受授权失败或指向其他文件的播放地址。

        Returns:
            音频 URL，获取失败返回 None。
        """
        guid = str(secrets.randbelow(9000000000) + 1000000000)

        # 从配置获取登录态。CgiGetVkey 在匿名请求中同样要求 loginflag=1。
        uin = self._qq_cookie.get("uin", "0")
        qqmusic_key = self._qq_cookie.get("qqmusic_key", "")

        # 一次请求发送所有音质 filename，songmid 也对应扩展
        req_data = {
            "req_0": {
                "module": "vkey.GetVkeyServer",
                "method": "CgiGetVkey",
                "param": {
                    "filename": filenames,
                    "guid": guid,
                    "songmid": [song_mid] * len(filenames),
                    "songtype": [0] * len(filenames),
                    "uin": uin,
                    "loginflag": 1,
                    "platform": "20",
                },
            },
            "loginUin": uin,
            "comm": {
                "uin": uin,
                "format": "json",
                "ct": 19,
                "cv": 0,
                "authst": qqmusic_key,
            },
        }

        try:
            resp = await self._qq_client.post(
                "https://u.y.qq.com/cgi-bin/musicu.fcg",
                json=req_data,
            )
            resp.raise_for_status()
            data = resp.json()
        except httpx.TimeoutException:
            logger.warning("QQ音乐获取vkey超时: %s", song_mid)
            return None
        except Exception:
            logger.exception("QQ音乐获取vkey异常: %s", song_mid)
            return None

        if not isinstance(data, dict):
            logger.warning("QQ音乐vkey响应不是对象: song_mid=%s type=%s", song_mid, type(data).__name__)
            return None

        req_result = data.get("req_0")
        top_code = data.get("code")
        if not isinstance(req_result, dict):
            logger.warning("QQ音乐vkey响应缺少req_0: song_mid=%s code=%r", song_mid, top_code)
            return None

        module_code = req_result.get("code")
        if top_code not in (None, 0) or module_code not in (None, 0):
            logger.warning(
                "QQ音乐vkey业务失败: song_mid=%s code=%r module_code=%r",
                song_mid,
                top_code,
                module_code,
            )
            return None

        result_data = req_result.get("data")
        if not isinstance(result_data, dict):
            logger.warning("QQ音乐vkey数据不是对象: song_mid=%s", song_mid)
            return None

        sip = result_data.get("sip")
        midurlinfo = result_data.get("midurlinfo")
        if not isinstance(sip, list) or not isinstance(midurlinfo, list):
            logger.warning(
                "QQ音乐vkey响应字段类型错误: song_mid=%s sip=%s midurlinfo=%s",
                song_mid,
                type(sip).__name__,
                type(midurlinfo).__name__,
            )
            return None

        # 按 filename 映射响应项，避免上游调整响应顺序后选错音质。
        info_by_filename = {
            str(info.get("filename", "")): info
            for info in midurlinfo
            if isinstance(info, dict) and info.get("filename")
        }
        ordered_info = [info_by_filename.get(filename) for filename in filenames]
        if not info_by_filename and len(midurlinfo) == len(filenames):
            ordered_info = [info if isinstance(info, dict) else None for info in midurlinfo]

        for filename, info in zip(filenames, ordered_info, strict=True):
            if not info:
                continue
            purl = str(info.get("purl", "") or "").strip()
            if not purl:
                continue

            if purl.startswith(("http://", "https://")):
                audio_url = purl
            else:
                domain = next(
                    (str(item) for item in sip if isinstance(item, str) and item.startswith("https://")),
                    "",
                )
                if not domain:
                    domain = next((str(item) for item in sip if isinstance(item, str) and item), "")
                if not domain:
                    logger.warning(
                        "QQ音乐vkey返回相对URL但没有播放域名，继续尝试下一音质: song_mid=%s",
                        song_mid,
                    )
                    continue
                audio_url = urljoin(domain, purl)

            parsed_url = urlparse(audio_url)
            # 文件发送只用本次申请的整曲资源，不能把返回的试听片段当成完整曲目。
            if full_track_only and (
                info.get("result", 0) not in (0, "0") or info.get("subcode", 0) not in (0, "0")
                or info.get("songmid", song_mid) != song_mid
                or parsed_url.path.rsplit("/", 1)[-1] != filename
            ):
                continue
            if parsed_url.scheme in {"http", "https"} and parsed_url.netloc:
                return audio_url

            logger.warning("QQ音乐vkey返回无效音频URL，继续尝试下一音质: song_mid=%s", song_mid)

        diagnostics = [
            {
                "filename": str(info.get("filename", "")),
                "result": info.get("result"),
                "subcode": info.get("subcode"),
                "purl_present": bool(info.get("purl")),
            }
            for info in midurlinfo
            if isinstance(info, dict)
        ]
        logger.warning(
            "QQ音乐vkey未返回可用音频: song_mid=%s authenticated=%s candidates=%s response=%s",
            song_mid,
            bool(uin != "0" and qqmusic_key),
            filenames,
            diagnostics,
        )
        return None

    # ===== 音乐卡片元数据 =====

    async def qq_music_card(self, song: SongInfo) -> dict[str, str] | None:
        """解析 QQ 音乐卡片的歌曲元数据和播放地址。

        元数据与可播放直链全部由插件自解析：
        - 元数据与可播放直链走 musicu.fcg，无需登录态即可用于多数歌曲
          （若配置了 qq cookie，则同时享受账号权益）；
        - 依次尝试 m4a、128 kbps MP3 和 320 kbps MP3，并确认直链不依赖登录凭证；
        - 直链不可用时返回 audio 为空串，调用方可区分无音源和信息不足；
        - 无法取得标题或封面时返回 None，调用方按发送失败处理。

        Args:
            song: 歌曲信息（QQ 点歌搜索命中通常已带全元数据；
                链接/卡片解析场景一般只有 song_id，会内部补查详情）。

        Returns:
            包含 type/url/title/image/content/audio 的字典，
            audio 可能为空串；无法构卡时返回 None。
        """
        song_id = song.song_id
        if not song_id:
            return None

        # 元数据不足时补查歌曲详情（匿名可用）
        name = song.name
        artists = song.artists
        media_id = song.media_id
        album_mid = song.album_mid
        if not (name and album_mid and media_id):
            try:
                detail = await self.get_qq_song_detail(song_id)
            except MusicAPIResponseError:
                detail = None
            if detail is not None:
                name = name or detail.name
                artists = artists or detail.artists
                media_id = media_id or detail.media_id
                album_mid = album_mid or detail.album_mid

        title = name.strip()
        cover = qq_album_cover_url(album_mid)
        if not title or not cover:
            # 缺少标题或封面（专辑 mid）时无法构卡
            return None

        # 按音质顺序获取并验证同一首歌的可播放直链
        audio = ""
        resource_mid = media_id or song_id
        for prefix, ext in _QQ_CARD_AUDIO_QUALITIES:
            if audio:
                break
            filename = f"{prefix}{resource_mid}{ext}"
            candidate = await self._get_qq_vkey_batch([filename], song_id)
            if candidate and await self._card_audio_available(self._qq_client, candidate):
                audio = candidate

        return {
            "type": "custom",
            "url": QQ_SONG_PAGE_TEMPLATE.format(song_id=song_id),
            "title": title,
            "image": cover,
            "content": artists,
            "audio": audio,
        }

    async def netease_music_card(self, song: SongInfo) -> Dict[str, str] | None:
        """补齐网易云单曲详情，并检查用于可播卡的音频直链。"""
        url = public_song_page("163", song.song_id)
        if url is None:
            return None
        try:
            response = await self._netease_client.get(
                "https://music.163.com/api/song/detail/", params={"ids": f"[{song.song_id}]"},
            )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            raise MusicAPIResponseError(f"网易云歌曲详情接口返回 HTTP {exc.response.status_code}。") from exc
        except httpx.RequestError as exc:
            raise MusicAPIResponseError(f"网易云歌曲详情请求失败：{type(exc).__name__}。") from exc
        except ValueError as exc:
            raise MusicAPIResponseError("网易云歌曲详情接口未返回有效 JSON。") from exc

        songs = data.get("songs") if isinstance(data, dict) and data.get("code") == 200 else None
        if not isinstance(songs, list) or (songs and not isinstance(songs[0], dict)):
            raise MusicAPIResponseError("网易云歌曲详情响应格式无效。")
        if not songs:
            return None
        detail = songs[0]
        title = detail.get("name")
        album = detail.get("album")
        cover = album.get("picUrl") if isinstance(album, dict) else None
        if not isinstance(title, str) or not title.strip() or not isinstance(cover, str) or not split_http_url(cover):
            return None
        artists = detail.get("artists")
        singer = ", ".join(
            artist["name"].strip() for artist in artists
            if isinstance(artist, dict) and isinstance(artist.get("name"), str) and artist["name"].strip()
        ) if isinstance(artists, list) else ""

        audio = await self._get_netease_song_url(song.song_id, mp3_only=True, full_track_only=True)
        if not audio or not await self._card_audio_available(self._netease_client, audio):
            audio = ""

        return {"type": "custom", "url": url, "title": title.strip(), "image": cover, "content": singer, "audio": audio}

    async def music_card_payload(self, song: SongInfo) -> Dict[str, str]:
        """把可播卡的原站数据转换为适配器的自定义音乐段。"""
        if song.platform == "qq":
            source = await self.qq_music_card(song)
        elif song.platform == "163":
            source = await self.netease_music_card(song)
        elif song.platform == "kugou":
            source = await self._kugou.music_card(song)
        else:
            raise MusicPlatformUnavailable("该平台不提供可播卡。")
        if source is None:
            raise MusicAPIResponseError("缺少生成卡片所需的标题或封面。")
        if not source["audio"]:
            raise MusicPlatformUnavailable("该歌曲没有可用的播放地址，无法生成可播卡。")
        return {
            "type": "custom",
            "url": source["url"],
            "audio": source["audio"],
            "title": source["title"],
            "image": source["image"],
            "content": source["content"],
        }

    @staticmethod
    async def _card_audio_available(client: httpx.AsyncClient, url: str) -> bool:
        """HEAD 检查直链在不带平台 Cookie 或 Referer 时能否返回音频。"""
        parts = split_http_url(url)
        if parts is None:
            return False
        try:
            request = httpx.Request("HEAD", url, extensions={"timeout": httpx.Timeout(5.0).as_dict()})
            response = await client.send(request, auth=None, follow_redirects=False)
        except (httpx.InvalidURL, httpx.RequestError):
            return False
        content_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        return response.status_code == httpx.codes.OK and response.headers.get("Content-Length") != "0" and (
            content_type.startswith("audio/")
            or content_type == "application/octet-stream"
            or (content_type == "video/mp4" and parts.path.lower().endswith(".m4a"))
        )

    # ===== 辅助方法 =====

    async def resolve_short_url(self, url: str) -> str | None:
        """用独立客户端逐跳解析音乐短链。"""
        return await self._public_sources.resolve_short_url(url)

    async def get_raw_message(self, message_id: int) -> dict[str, Any] | None:
        """通过 NapCat HTTP API 获取消息原始 JSON。

        Args:
            message_id: 消息 ID。

        Returns:
            响应 data 字段，失败返回 None。
        """
        if self._napcat_client is None:
            return None

        try:
            resp = await self._napcat_client.post(
                "/get_msg",
                json={"message_id": message_id},
            )
            resp.raise_for_status()
            raw_detail = resp.json()
        except Exception:
            logger.debug("调用 NapCat get_msg 失败: %s", message_id)
            return None

        data = raw_detail.get("data") if isinstance(raw_detail, dict) else None
        if not isinstance(data, dict):
            return None

        return data


async def resolve_audio_source(
    api: MusicSearchClient, song: SongInfo, *, mp3_only: bool, full_track_only: bool = False,
) -> Tuple[str, str | None, List[str]]:
    """为语音、音频文件和控制台播放取得缓存标识、音频地址与同一音轨的备用地址。"""
    if song.platform == "bilibili":
        audio_urls = await api.get_bilibili_audio_urls(song.song_id)
        if not audio_urls:
            raise MusicPlaybackError("B 站未提供所选分 P 可用的完整 M4A 音轨。")
        audio_url, *backup_urls = audio_urls
        return song.song_id, audio_url, backup_urls
    if song.platform == "kugou":
        source = await api.get_kugou_audio(song.song_id)
        return source.song_id, source.url, []

    # QQ 音乐专辑曲目的 songmid 和 strMediaMid 通常不同，
    # 如果 media_id 为空则通过详情接口补查，避免构造错误的播放 filename
    media_id = song.media_id
    if song.platform == "qq" and not media_id:
        detail = await api.get_qq_song_detail(song.song_id)
        if detail:
            media_id = detail.media_id
    if full_track_only:
        url = await api.get_song_url(song.song_id, song.platform, media_id, mp3_only=mp3_only, full_track_only=True)
    else:
        url = await api.get_song_url(song.song_id, song.platform, media_id, mp3_only=mp3_only)
    return song.song_id, url, []
