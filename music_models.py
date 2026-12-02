"""音乐平台共用的歌曲和错误数据。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import FrozenSet, Mapping, Tuple
from unicodedata import normalize

import re

_UNKNOWN_CREDITS = frozenset({
    "未知", "未知歌手", "未知艺人", "未知藝人", "未知艺术家", "未知藝術家", "佚名", "unknown", "unknown artist",
})


def normalized_song_text(value: str) -> str:
    return " ".join(normalize("NFKC", value).casefold().split())


class MusicAPIResponseError(RuntimeError):
    """音乐平台返回的响应不符合预期协议。"""

    def __init__(self, message: str, *, response_detail: str = "") -> None:
        super().__init__(message)
        self.response_detail = response_detail

    def diagnostic_message(self) -> str:
        """返回适合写入独立错误日志的完整诊断信息。"""
        if not self.response_detail:
            return str(self)
        return f"{self} response={self.response_detail}"


class MusicPlatformUnavailable(MusicAPIResponseError):
    """当前未配置所请求的平台能力。"""


class MusicPlaybackError(MusicPlatformUnavailable):
    """平台未提供可发送的完整音频或视频。"""


class BilibiliAccessError(MusicPlaybackError):
    """当前 B 站登录态未获得完整投稿的播放授权。"""


class AlbumOwnership(Enum):
    OWNED = "owned"
    UNOWNED = "unowned"


@dataclass
class SongInfo:
    """歌曲信息。"""

    song_id: str  # 平台内的歌曲、投稿或分 P 标识
    name: str  # 歌曲名
    artists: str  # 歌手名（逗号分隔）
    album: str  # 专辑名
    platform: str  # 平台标识
    media_id: str = ""  # QQ音乐的 strMediaMid（用于构造播放URL的filename）
    album_mid: str = ""  # QQ音乐的专辑 mid（用于构造封面URL的filename）
    artist_names: Tuple[str, ...] = ()
    album_id: str = ""
    priced_album: bool = False

    def artist_keys(self, aliases: Mapping[str, str]) -> FrozenSet[str]:
        """优先使用平台的逐人署名，避免把艺名里的逗号当作分隔符。"""
        separator = "、" if self.platform == "kugou" else "[,、]"
        names = self.artist_names or re.split(separator, normalize("NFKC", self.artists))
        keys = {normalized_song_text(name) for name in names} - {""}
        canonical = frozenset(aliases.get(name, name) for name in keys)
        return canonical if keys.isdisjoint(_UNKNOWN_CREDITS) and canonical.isdisjoint(_UNKNOWN_CREDITS) else frozenset()

    def work_key(self, aliases: Mapping[str, str] | None = None) -> Tuple[str, FrozenSet[str]] | None:
        """按完整歌名和全部署名识别作品，保留歌名中的版本标记。"""
        title = normalized_song_text(self.name)
        credits = self.artist_keys(aliases or {})
        return (title, credits) if title and credits else None

    def display(self) -> str:
        """返回可读的歌曲描述。"""
        parts = [self.name]
        if self.artists:
            parts.append(f"- {self.artists}")
        if self.album:
            parts.append(f"({self.album})")
        return " ".join(parts)
