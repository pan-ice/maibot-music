"""音乐 URL 解析器 — 从文本中识别并提取音乐链接的歌曲 ID。"""

from __future__ import annotations

from typing import List, Tuple
from urllib.parse import SplitResult, parse_qs, urlsplit

import re


_PAGE_HOSTS = {
    "163": frozenset({"music.163.com", "y.music.163.com"}),
    "qq": frozenset({"y.qq.com", "i.y.qq.com"}),
    "qishui": frozenset({"qishui.com", "www.qishui.com", "music.douyin.com", "qishui.douyin.com"}),
    "bilibili": frozenset({"bilibili.com", "www.bilibili.com", "m.bilibili.com"}),
    "kugou": frozenset({"kugou.com", "www.kugou.com", "m.kugou.com"}),
}
_SHORT_HOSTS = {
    "163": frozenset({"163cn.tv"}),
    "qq": frozenset({"c6.y.qq.com"}),
    "qishui": frozenset({"qishui.douyin.com", "qishui.com", "www.qishui.com"}),
    "bilibili": frozenset({"b23.tv", "bili2233.cn"}),
    "kugou": frozenset({"t1.kugou.com", "t3.kugou.com", "t5.kugou.com"}),
}
_AUDIO_DOMAINS = {
    "bilibili": ("bilivideo.com", "bilivideo.cn"),
    "qishui": ("douyinvod.com", "qishui.com"),
}
_BILI_VIDEO = r"(?:BV[A-Za-z0-9]{10}|av[0-9]+)"
_KUGOU_HASH = r"[A-Fa-f0-9]{32}"
QQ_SONG_PAGE_TEMPLATE = "https://y.qq.com/n/ryqq/songDetail/{song_id}"


def split_http_url(url: str) -> SplitResult | None:
    """解析无用户信息、无非标准端口的 HTTP(S) 地址。"""
    if url.lower().startswith("www."):
        url = "https://" + url
    if not url or any(char.isspace() or char == "\\" for char in url):
        return None
    try:
        parts = urlsplit(url)
        standard_port = {"http": 80, "https": 443}.get(parts.scheme)
        if standard_port and parts.hostname and parts.username is None and parts.port in (None, standard_port):
            return parts
    except ValueError:
        return None
    return None


def is_platform_page(url: str, platform: str) -> bool:
    """校验链接属于所选平台的分享页或短链主机。"""
    parts = split_http_url(url)
    return bool(parts and (parts.hostname in _PAGE_HOSTS[platform] or _is_short_host(parts.hostname, platform)))


def _is_short_host(host: str | None, platform: str) -> bool:
    if platform == "qq" and host is not None:
        return re.fullmatch(r"c[0-9]+\.y\.qq\.com", host) is not None
    return host in _SHORT_HOSTS[platform]


def is_public_audio_url(url: str, platform: str) -> bool:
    """仅允许从对应平台的 HTTPS 音频 CDN 取流。"""
    parts = split_http_url(url)
    if parts is None or parts.scheme != "https" or parts.hostname is None:
        return False
    return any(parts.hostname == domain or parts.hostname.endswith(f".{domain}") for domain in _AUDIO_DOMAINS[platform])


def parse_music_url(url: str) -> Tuple[str, str] | None:
    """提取平台和歌曲 ID；短链返回以 ``_short`` 结尾的平台标识。"""
    parts = split_http_url(url)
    if parts is None:
        return None

    host, path = parts.hostname, parts.path.rstrip("/")
    query = parse_qs(parts.query)
    if host in _PAGE_HOSTS["163"]:
        route = urlsplit(parts.fragment) if re.match(r"^/(?:m/)?song/?\?", parts.fragment) else parts
        song_id = parse_qs(route.query).get("id", [""])[0]
        if route.path.rstrip("/") in {"/song", "/m/song"} and re.fullmatch(r"[0-9]+", song_id):
            return "163", song_id
    elif host in _PAGE_HOSTS["qq"]:
        detail = re.fullmatch(r"/n/(?:(?:ryqq/)?songDetail|m/detail/song)/([A-Za-z0-9]+)", path)
        if detail:
            return "qq", detail.group(1)
        song_mid = query.get("songmid", [""])[0]
        if path == "/v8/playsong.html" and re.fullmatch(r"[A-Za-z0-9]+", song_mid):
            return "qq", song_mid
    elif host in _PAGE_HOSTS["qishui"]:
        track = re.fullmatch(r"/track/([0-9]+)", path)
        if track:
            return "qishui", track.group(1)
        track_id = query.get("track_id", [""])[0]
        if path in {"/share/track", "/qishui/share/track"} and re.fullmatch(r"[0-9]+", track_id):
            return "qishui", track_id
    elif host in _PAGE_HOSTS["bilibili"]:
        video = re.fullmatch(rf"/video/({_BILI_VIDEO})", path)
        page = query.get("p", ["1"])[0]
        if video and re.fullmatch(r"[1-9][0-9]{0,4}", page):
            video_id = video.group(1)
            return "bilibili", video_id if page == "1" else f"{video_id}:{page}"
    elif host in _PAGE_HOSTS["kugou"]:
        slug = re.fullmatch(r"/(song|mixsong)/([A-Za-z0-9]+)\.html", path)
        if slug:
            kind = "slug" if slug.group(1) == "song" else "mixsong"
            return "kugou", f"{kind}:{slug.group(2)}"
        if path in {"/song", "/share/song.html"}:
            fields = {name.lower(): values[0] for name, values in {**query, **parse_qs(parts.fragment)}.items()}
            audio_hash = fields.get("hash", "")
            album_id = fields.get("album_id", fields.get("albumid", "0"))
            if re.fullmatch(_KUGOU_HASH, audio_hash) and re.fullmatch(r"[0-9]+", album_id):
                return "kugou", f"{audio_hash.upper()}:{album_id}"

    if host in _SHORT_HOSTS["163"] and re.fullmatch(r"/[A-Za-z0-9]+(?:/[A-Za-z0-9]+)*", path):
        return "163_short", path[1:]
    if _is_short_host(host, "qq") and path == "/base/fcgi-bin/u":
        share = parse_qs(parts.query.replace("+", "%2B")).get("__", [""])[0]
        if re.fullmatch(r"[A-Za-z0-9+/=_-]+", share):
            return "qq_short", share
    if host in _SHORT_HOSTS["qishui"] and re.fullmatch(r"/s/[A-Za-z0-9]+", path):
        return "qishui_short", path.rsplit("/", 1)[1]
    for platform in ("bilibili", "kugou"):
        if host in _SHORT_HOSTS[platform] and re.fullmatch(r"/[A-Za-z0-9_-]+", path):
            return f"{platform}_short", path[1:]
    return None


def public_song_page(platform: str, song_id: str) -> str | None:
    """从歌曲标识生成不含分享者或追踪参数的原站链接。"""
    if platform == "163" and re.fullmatch(r"[0-9]+", song_id):
        return f"https://music.163.com/song?id={song_id}"
    if platform == "qq" and re.fullmatch(r"[A-Za-z0-9]+", song_id):
        return QQ_SONG_PAGE_TEMPLATE.format(song_id=song_id)
    if platform == "qishui" and re.fullmatch(r"[0-9]+", song_id):
        return f"https://www.qishui.com/share/track?track_id={song_id}"
    if platform == "bilibili":
        video_id, _, page = song_id.partition(":")
        if re.fullmatch(_BILI_VIDEO, video_id) and (not page or re.fullmatch(r"[1-9][0-9]{0,4}", page)):
            return f"https://www.bilibili.com/video/{video_id}/" + (f"?p={page}" if page else "")
    if platform == "kugou":
        key, _, identifier = song_id.partition(":")
        if key in {"slug", "mixsong"} and re.fullmatch(r"[A-Za-z0-9]+", identifier):
            route = "song" if key == "slug" else "mixsong"
            return f"https://www.kugou.com/{route}/{identifier}.html"
        if re.fullmatch(_KUGOU_HASH, key) and re.fullmatch(r"[0-9]+", identifier):
            return f"https://www.kugou.com/song/#hash={key}&album_id={identifier}"
    return None


def qq_album_cover_url(album_mid: str) -> str:
    """从 QQ 音乐的专辑标识生成官方封面地址。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", album_mid):
        return ""
    return f"https://y.qq.com/music/photo_new/T002R300x300M000{album_mid}.jpg?max_age=2592000"


def extract_urls(text: str) -> List[str]:
    """从文本中提取所有 URL。

    自动去除 URL 尾部附带的标点符号（中英文句号、逗号、右括号等）。

    Args:
        text: 待提取文本。

    Returns:
        URL 列表。
    """
    url_pattern = re.compile(
        r"https?://[^\s<>\"]+|www\.[^\s<>\"]+",
        re.IGNORECASE,
    )
    raw_urls = url_pattern.findall(text)
    # 去除 URL 尾部附带的标点符号（逐个从尾部移除，避免误删合法字符）
    _TRAILING_PUNCTS = frozenset("。，、！？；：'））》」』,;!?).]")
    cleaned: List[str] = []
    for url in raw_urls:
        while url and url[-1] in _TRAILING_PUNCTS:
            url = url[:-1]
        if url:
            cleaned.append(url)
    return cleaned


# ===== 音乐卡片文本解析 =====

# 音乐分享卡片格式：[QQ音乐] 歌名 - 歌手  或  [网易云音乐] 歌名 - 歌手
# 歌名用贪婪匹配，以最后一个 " - " 作为分隔，避免歌名含横杠时截断
_MUSIC_CARD_PATTERN = re.compile(
    r"\[(QQ音乐|网易云音乐|音乐分享)\]\s*(.+)\s+-\s+(.+)$",
)

# 小程序分享格式：[小程序] QQ音乐：歌名 - 歌手  或  [小程序] 网易云音乐：歌名
_MINIAPP_MUSIC_PATTERN = re.compile(
    r"\[小程序\]\s*(QQ音乐|网易云音乐)\s*[：:]\s*(.+)\s+-\s+(.+)$",
)

# 网易云音乐分享格式：分享xxx的单曲《歌名》: URL (来自@网易云音乐)
# 歌名中可能含有》字符，需用贪婪匹配；URL 以空格/括号为边界
_NETEASE_SHARE_PATTERN = re.compile(
    r"分享.+?的单曲《(.+)》\s*[：:]\s*(https?://[^\s()]+)",
)

# QQ音乐分享格式：分享歌曲 《歌名》URL @QQ音乐
_QQ_SHARE_PATTERN = re.compile(
    r"分享歌曲\s*《(.+?)》\s*(https?://\S+)?\s*@?(QQ音乐|网易云音乐)?",
)

# 平台显示名 → 内部标识
_PLATFORM_TAG_MAP: dict[str, str] = {
    "QQ音乐": "qq",
    "网易云音乐": "163",
}


class MusicCardInfo:
    """从文本中解析出的音乐卡片信息。"""

    __slots__ = ("platform", "query", "song_name", "artist", "url")

    def __init__(
        self,
        platform: str,
        query: str,
        song_name: str = "",
        artist: str = "",
        url: str = "",
    ) -> None:
        self.platform = platform  # "163" 或 "qq"，空字符串表示无法确定平台
        self.query = query  # 搜索关键词（歌名 或 歌名 歌手）
        self.song_name = song_name  # 歌曲名
        self.artist = artist  # 歌手名
        self.url = url  # 分享文本中的音乐链接（可能包含精确的歌曲 ID）

    def __repr__(self) -> str:
        return (
            f"MusicCardInfo(platform={self.platform!r}, query={self.query!r}, "
            f"song_name={self.song_name!r}, artist={self.artist!r}, url={self.url!r})"
        )


def parse_music_card_text(text: str) -> MusicCardInfo | None:
    """从适配器转换后的纯文本中识别音乐分享卡片。

    识别格式：
        - 音乐卡片：[QQ音乐] 小城夏天 - LBI利比
        - 音乐卡片：[网易云音乐] 我的悲伤是水做的 - ChiliChill
        - 小程序：[小程序] QQ音乐：小城夏天 - LBI利比

    Args:
        text: 消息纯文本。

    Returns:
        MusicCardInfo，未匹配返回 None。
    """
    if not text:
        return None

    # 1. 尝试匹配音乐分享卡片
    match = _MUSIC_CARD_PATTERN.match(text.strip())
    if match:
        tag = match.group(1)
        song_name = match.group(2).strip()
        artist = (match.group(3) or "").strip()
        platform = _PLATFORM_TAG_MAP.get(tag)
        if not platform:
            # "音乐分享" 无法确定平台，用空字符串标记
            platform = ""
        query = f"{song_name} {artist}".strip() if artist else song_name
        return MusicCardInfo(platform=platform, query=query, song_name=song_name, artist=artist)

    # 2. 尝试匹配小程序分享
    match = _MINIAPP_MUSIC_PATTERN.match(text.strip())
    if match:
        tag = match.group(1)
        song_name = match.group(2).strip()
        artist = (match.group(3) or "").strip()
        platform = _PLATFORM_TAG_MAP.get(tag, "")
        query = f"{song_name} {artist}".strip() if artist else song_name
        return MusicCardInfo(platform=platform, query=query, song_name=song_name, artist=artist)

    # 3. 尝试匹配"分享xxx的单曲《歌名》"格式（网易云分享）
    match = _NETEASE_SHARE_PATTERN.search(text.strip())
    if match:
        song_name = match.group(1).strip()
        url = match.group(2).strip()
        return MusicCardInfo(platform="163", query=song_name, song_name=song_name, artist="", url=url)

    # 4. 尝试匹配"分享歌曲"格式
    match = _QQ_SHARE_PATTERN.search(text.strip())
    if match:
        song_name = match.group(1).strip()
        url = (match.group(2) or "").strip()
        tag = match.group(3) or ""
        platform = _PLATFORM_TAG_MAP.get(tag, "")
        return MusicCardInfo(platform=platform, query=song_name, song_name=song_name, artist="", url=url)

    return None
