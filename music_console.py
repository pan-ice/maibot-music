"""音乐控制台的脱敏摘要、搜索结果引用和请求校验。"""

from __future__ import annotations

from functools import wraps
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, ParamSpec, Tuple
from uuid import uuid4

import sqlite3
import time

from .credential_fields import BILIBILI_LOGIN_HINT, CREDENTIAL_FIELDS
from .music_models import SongInfo
from .playlist_store import PlaylistError
from .platforms import PLATFORM_NAMES

if TYPE_CHECKING:
    from .music_api import MusicSearchClient
    from .plugin import MusicPluginConfig


_Args = ParamSpec("_Args")
_Result = Dict[str, Any]


def console_operation(operation: Callable[_Args, Awaitable[_Result]]) -> Callable[_Args, Awaitable[_Result]]:
    """页面只接收可公开的业务错误，不返回 SQLite 路径或底层异常。"""
    @wraps(operation)
    async def execute(*args: _Args.args, **kwargs: _Args.kwargs) -> _Result:
        try:
            return await operation(*args, **kwargs)
        except PlaylistError as exc:
            return {"error": str(exc)}
        except sqlite3.Error:
            return {"error": "歌单数据库操作失败，请检查数据目录权限后重试。"}

    return execute


def validate_playlist_number(number: int, *, allow_zero: bool = False) -> None:
    if type(number) is not int or not (0 if allow_zero else 1) <= number <= 2**53 - 1:
        raise PlaylistError("歌单编号或曲目编号无效。")


class SearchResults:
    """浏览器只能用短期引用操作插件实际搜到的歌曲，不能指定音频地址或伪造曲目。"""

    def __init__(self) -> None:
        self._songs: Dict[str, Tuple[float, SongInfo]] = {}

    def remember(self, song: SongInfo) -> str:
        now = time.monotonic()
        while self._songs:
            oldest = next(iter(self._songs))
            if len(self._songs) < 512 and self._songs[oldest][0] > now:
                break
            del self._songs[oldest]
        ref = uuid4().hex
        self._songs[ref] = (now + 900, song)
        return ref

    def resolve(self, ref: str) -> SongInfo:
        entry = self._songs.get(ref) if isinstance(ref, str) else None
        if entry is None or entry[0] <= time.monotonic():
            raise PlaylistError("搜索结果已过期，请重新搜歌。")
        return entry[1]


def validate_page(query: str, page: int) -> None:
    if not isinstance(query, str) or len(query) > 100 or type(page) is not int or not 1 <= page <= 1_000_000:
        raise ValueError("歌单搜索词或页码无效。")


def platform_summary(config: MusicPluginConfig, client: MusicSearchClient | None) -> Dict[str, Any]:
    """只提供字段名称、配置完整性和任务状态，不传递凭证值或推断在线状态。"""
    sections = config.model_dump(include={spec.section for spec in CREDENTIAL_FIELDS.values()})
    platforms = []
    for key, spec in CREDENTIAL_FIELDS.items():
        section = sections[spec.section]
        values = spec.session(section)
        missing_login = [name for name in spec.login_cookies if not values[name].strip()]
        missing_refresh = [name for name in spec.renewal if not values[name]]
        status = None
        if not section["auto_refresh"] or missing_login:
            state = "unconfigured" if section["auto_refresh"] else "disabled"
            message = f"请填写 {'、'.join(missing_login)}。" if missing_login else "已保留登录凭证，Cookie 过期后请手动更新。"
        elif missing_refresh:
            state, message = "incomplete", f"续期还需要同一次登录的 {'、'.join(missing_refresh)}。"
        else:
            status = client.refresh_status(key) if client is not None else None
            if status is None:
                state, message = "stopped", "续期任务未运行，请检查插件加载记录。"
            else:
                state, message = status["state"], status["message"]
        if key == "bilibili" and missing_login:
            message = BILIBILI_LOGIN_HINT
        platforms.append({
            "id": key, "name": PLATFORM_NAMES[key], "configured": not missing_login,
            "auto_refresh": section["auto_refresh"], "renewal_fields": list(spec.renewal),
            "state": state, "message": message,
            "last_checked_at": status["last_checked_at"] if status else None,
            "last_refreshed_at": status["last_refreshed_at"] if status else None,
            "next_check_at": status["next_check_at"] if status else None,
        })
    return {"platforms": platforms, "priority": list(config.music.platform_priority)}
