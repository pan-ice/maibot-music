"""按点歌请求和已知版本信息排列搜索候选。"""

from __future__ import annotations

from typing import FrozenSet, Literal, Mapping, Tuple

import re

from .music_models import SongInfo, normalized_song_text

SongSortStrategy = Literal["default", "original", "album", "original_album"]
ALBUM_SORT_STRATEGIES = frozenset({"album", "original_album"})

_VERSION_LABELS = {
    label: version
    for version, labels in {
        "original": ("原唱", "原唱版", "原版", "original", "original version", "original recording"),
        "cover": ("翻唱", "翻唱版", "cover", "cover version"),
        "live": ("现场", "现场版", "演唱会版", "live", "live版", "live version"),
        "instrumental": ("伴奏", "伴奏版", "纯音乐版", "instrumental", "instrumental version", "karaoke"),
        "remix": ("混音", "混音版", "dj版", "remix", "remix version"),
        "remaster": ("重制", "重制版", "remaster", "remastered"),
    }.items()
    for label in labels
}
_LABELS = "|".join(map(re.escape, _VERSION_LABELS))
_SUFFIXES = "|".join(re.escape(label) for label in _VERSION_LABELS if label.endswith("版"))
_WORD_SUFFIXES = "|".join(re.escape(label) for label in _VERSION_LABELS if label.isascii())
_TITLE_VERSION = re.compile(
    rf"\(\s*(?:{_LABELS})\s*\)|\[\s*(?:{_LABELS})\s*\]|【\s*(?:{_LABELS})\s*】"
    rf"|(?:\s*[-–—]\s*(?:{_LABELS})|\s+(?:{_WORD_SUFFIXES})|(?:{_SUFFIXES}))$"
)


def _title_and_versions(name: str) -> Tuple[str, FrozenSet[str]]:
    title = normalized_song_text(name)
    versions = set()

    def remove_label(match: re.Match[str]) -> str:
        versions.add(_VERSION_LABELS[match[0].strip(" ()[]【】-–—")])
        return " "

    base_title = _TITLE_VERSION.sub(remove_label, title)
    if not versions:
        return title, frozenset()
    base_title = normalized_song_text(base_title).strip(" -–—")
    return (base_title, frozenset(versions)) if base_title else (title, frozenset())


def _find_phrase(text: str, phrase: str) -> re.Match[str] | None:
    if not phrase:
        return None
    left = r"(?<![a-z0-9])" if phrase[0].isascii() and phrase[0].isalnum() else ""
    right = r"(?![a-z0-9])" if phrase[-1].isascii() and phrase[-1].isalnum() else ""
    return re.search(f"{left}{re.escape(phrase)}{right}", text)


def song_strategy_rank(
    song: SongInfo,
    query: str,
    strategy: SongSortStrategy,
    aliases: Mapping[str, str],
    *,
    owned_album: bool,
) -> Tuple[int, int, int, int, int]:
    """优先匹配请求中的标题和限定词，其次按所选版本策略排名。"""
    if strategy == "default":
        return 0, 0, 0, 0, 0

    title, versions = _title_and_versions(song.name)
    album = normalized_song_text(song.album)
    query = normalized_song_text(query)
    full_title = normalized_song_text(song.name)
    if versions and _find_phrase(query, full_title):
        title = full_title
    title_match = _find_phrase(query, title)
    qualifiers = f"{query[: title_match.start()]} {query[title_match.end() :]}" if title_match else query
    credits = song.artist_keys(aliases)
    artist_names = credits.union(alias for alias, primary in aliases.items() if primary in credits)
    artist_match = any(_find_phrase(qualifiers, artist) for artist in artist_names)
    album_match = _find_phrase(qualifiers, album) is not None
    version_match = any(
        version in versions and _find_phrase(qualifiers, label) for label, version in _VERSION_LABELS.items()
    )
    original_rank = 2 if versions == {"original"} else int(not versions)
    return (
        len(title) if title_match else 0,
        int(artist_match) + int(album_match),
        int(version_match),
        original_rank if strategy in {"original", "original_album"} else 0,
        int(owned_album) if strategy in ALBUM_SORT_STRATEGIES else 0,
    )
