"""歌手名的保守近似匹配；不推断仅有同音或完全不同写法的艺名。"""

from __future__ import annotations

from enum import IntEnum
from functools import lru_cache
from typing import FrozenSet, Tuple
from unicodedata import combining, normalize

from opencc import OpenCC

import re

_SIMPLIFIED = OpenCC("t2s.json")
_NAME_SEPARATORS = re.compile(r"[\s.,!'’·・/_\-\u2010-\u2014]+")
_PARENTHETICAL_NAME = re.compile(r"([^()]+)\(([^()]+)\)")
_EAST_ASIAN_NAME = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]{2,}")
_LATIN_NAME = re.compile(r"(?=.*[a-z])[a-z0-9]{3,}")
_CREDIT_QUALIFIER = re.compile(
    r"(?<![a-z])(?:covers?|tribute|parody|karaoke|instrumental|featuring|feat|ft|remix|live|official)(?![a-z])"
    r"|翻唱|仿唱|模仿|致敬|伴奏"
)
_MIN_SPELLING_LENGTH = 12


class ArtistMatch(IntEnum):
    NONE = 0
    SPELLING = 1
    NORMALIZED = 2
    EXACT = 3


def _compact_name(name: str) -> str:
    compact = _NAME_SEPARATORS.sub("", _SIMPLIFIED.convert(name))
    plain = "".join(char for char in normalize("NFD", compact) if not combining(char))
    return plain if plain.isascii() else compact


@lru_cache(maxsize=512)
def _name_forms(name: str) -> Tuple[str, ...]:
    compact = _compact_name(name)
    pair = _PARENTHETICAL_NAME.fullmatch(name)
    if pair is not None:
        main, alternate = map(_compact_name, pair.groups())
        if (_EAST_ASIAN_NAME.fullmatch(main) and _LATIN_NAME.fullmatch(alternate)) or (
            _LATIN_NAME.fullmatch(main) and _EAST_ASIAN_NAME.fullmatch(alternate)
        ):
            return compact, main, alternate
    return (compact,)


def _one_spelling_edit(left: str, right: str) -> bool:
    """只接受较长的拉丁字母名中的一次增删、替换或相邻换位。"""
    if len(left) > len(right):
        left, right = right, left
    if len(left) < _MIN_SPELLING_LENGTH or len(right) - len(left) > 1:
        return False
    if not (left.isascii() and right.isascii() and left.isalpha() and right.isalpha()):
        return False
    for index, (left_char, right_char) in enumerate(zip(left, right, strict=False)):
        if left_char != right_char:
            if len(left) < len(right):
                return left[index:] == right[index + 1:]
            return left[index + 1:] == right[index + 1:] or (
                left[index:index + 2] == right[index:index + 2][::-1] and left[index + 2:] == right[index + 2:]
            )
    return len(left) < len(right)


def match_artist(left: str, right: str) -> ArtistMatch:
    """匹配已经做过大小写、全半角和显式别名归一的歌手名。"""
    if left == right:
        return ArtistMatch.EXACT
    if _CREDIT_QUALIFIER.search(left) or _CREDIT_QUALIFIER.search(right):
        return ArtistMatch.NONE
    left_forms, right_forms = _name_forms(left), _name_forms(right)
    if len(left_forms) > 1 and len(right_forms) > 1:
        return ArtistMatch.NORMALIZED if set(left_forms[1:]) == set(right_forms[1:]) else ArtistMatch.NONE
    if any(form and form in right_forms for form in left_forms):
        return ArtistMatch.NORMALIZED
    if _one_spelling_edit(left_forms[0], right_forms[0]):
        return ArtistMatch.SPELLING
    return ArtistMatch.NONE


def match_credits(expected: FrozenSet[str], actual: FrozenSet[str]) -> ArtistMatch:
    """完整演唱名单必须等长、逐人唯一对应，以最弱的匹配确定可信度。"""
    if not expected or len(expected) != len(actual):
        return ArtistMatch.NONE
    if expected == actual:
        return ArtistMatch.EXACT

    used = set()
    quality = ArtistMatch.EXACT
    remaining = actual - expected
    for name in expected - actual:
        matches = [(other, score) for other in remaining if (score := match_artist(name, other))]
        if len(matches) != 1:
            return ArtistMatch.NONE
        other, score = matches[0]
        if other in used:
            return ArtistMatch.NONE
        used.add(other)
        quality = min(quality, score)
    return quality
