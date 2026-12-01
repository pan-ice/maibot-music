"""点歌平台名称、命令别名和输出能力。"""

from __future__ import annotations

import re

_PLATFORM_NAMES = {
    "163": ("网易云音乐", "网易云", "网易", "netease", "wy", "wyy", "ncm"),
    "qq": ("QQ音乐", "qqmusic"),
    "bilibili": ("B站", "哔哩哔哩", "哔哩", "哔站", "bili", "b"),
    "kugou": ("酷狗音乐", "酷狗", "酷", "kg"),
}

PLATFORM_NAMES = {platform: names[0] for platform, names in _PLATFORM_NAMES.items()}
_ALIASES = {
    alias.casefold(): platform
    for platform, names in _PLATFORM_NAMES.items()
    for alias in (platform, *names)
}
PLATFORM_COMMAND_PATTERN = "(?i:" + "|".join(map(re.escape, sorted(_ALIASES, key=len, reverse=True))) + ")"
PUBLIC_PLATFORMS = frozenset({"bilibili", "kugou"})
M4A_PLATFORMS = frozenset({"bilibili"})


def normalize_platform(value: str) -> str | None:
    """解析点歌平台标识或别名。"""
    return _ALIASES.get(value.strip().casefold())
