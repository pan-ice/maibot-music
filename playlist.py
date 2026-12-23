"""文字歌单命令与按会话、用户隔离的短期状态。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Tuple
from weakref import WeakValueDictionary

import asyncio
import re
import time

from .music_models import MusicAPIResponseError, SongInfo, normalized_song_text
from .platforms import PLATFORM_NAMES
from .playlist_store import (
    PLAYLIST_LIMIT,
    PLAYLIST_PAGE_SIZE,
    PlaylistError,
    PlaylistPermissionError,
    PlaylistSnapshot,
    PlaylistStore,
)
from .url_parser import extract_urls

# 宿主同步匹配命令。每行只从首个「] @」扫描一次昵称，避免回复预览中的重复片段触发反复回溯。
PLAYLIST_COMMAND_PATTERN = (
    r"(?s)^(?:"
    r"(?:\[回复.*\]\s*+)?"  # 普通命令或仅带回复预览
    r"|(?:@"
    r"|\[回复.*\][^\S\r\n]*+[\r\n]\s*+@"  # 回复预览与 @ 之间有换行
    r"|\[回复(?:[^\r\n]*+[\r\n])*(?>[^\r\n]*?\][^\S\r\n]*+@))"
    r"[^\r\n]+(?:[^\S\r\n]|[\r\n]\s*+)"  # 昵称可以含空格，同一行只需留最后一个空白作分隔
    r")\S歌单(?:\s.*)?$"
)
PLAYLIST_EXPORT_FILENAME = "歌单.txt"
_COMMAND = re.compile(r"(?P<prefix>\S)歌单(?:\s+(?P<action>\S+)(?:\s+(?P<argument>.*))?)?", re.DOTALL)
_STATE_TTL = 300
_CLEAR_TTL = 60


@dataclass(frozen=True)
class PlaylistCommand:
    action: str
    argument: str
    reply_id: str


def parse_playlist_command(prefix: str, message: Any, text: str) -> PlaylistCommand | None:
    """只解释发送人实际输入的文本，不执行引用预览中的内容。"""
    segments = message.get("raw_message") if isinstance(message, Mapping) else None
    reply_ids: List[str] = []
    if isinstance(segments, list):
        parts = []
        for segment in segments:
            if not isinstance(segment, Mapping):
                return None
            kind, data = segment.get("type"), segment.get("data")
            if kind == "text" and isinstance(data, str):
                parts.append(data)
            elif kind == "reply" and isinstance(data, Mapping):
                reply_id = data.get("target_message_id")
                if isinstance(reply_id, str) and reply_id.strip():
                    reply_ids.append(reply_id.strip())
            elif kind == "at" and isinstance(data, Mapping) and data.get("target_user_id") == message.get("account_id"):
                continue
            else:
                return None
        text = "".join(parts)
    match = _COMMAND.fullmatch(text.strip())
    if match is None or match["prefix"] != prefix:
        return None
    return PlaylistCommand(match["action"] or "", (match["argument"] or "").strip(),
                           reply_ids[0] if len(reply_ids) == 1 else "")


@dataclass(frozen=True)
class _PageCursor:
    last_number: int
    expires_at: float


@dataclass(frozen=True)
class _AddChoice:
    songs: List[SongInfo]
    expires_at: float


@dataclass(frozen=True)
class _ClearRequest:
    snapshot: PlaylistSnapshot
    expires_at: float


def _number(value: str) -> int:
    if not re.fullmatch(r"#?[1-9][0-9]{0,17}", value):
        raise PlaylistError("请填写显示在列表或导出文件中的正整数编号。")
    return int(value.removeprefix("#"))


def _display(song: SongInfo) -> str:
    title = " ".join(song.display().split()) or song.song_id
    if len(title) > 106:
        title = title[:105] + "…"
    return f"{title}（{PLATFORM_NAMES[song.platform]}）"


class PlaylistFeature:
    """复用点歌的搜索、链接解析与发送，在插件侧管理歌单。"""

    def __init__(
        self,
        store: PlaylistStore,
        *,
        send_text: Callable[[str, str], Awaitable[bool]],
        send_file: Callable[[bytes, str], Awaitable[bool]],
        search: Callable[[str], Awaitable[List[SongInfo]]],
        resolve_link: Callable[[str], Awaitable[SongInfo | None]],
        recording_id: Callable[[SongInfo], Awaitable[str]],
        play: Callable[[SongInfo, str], Awaitable[bool]],
    ) -> None:
        self.store = store
        self._send_text = send_text
        self._send_file = send_file
        self._search = search
        self._resolve_link = resolve_link
        self._recording_id = recording_id
        self._play = play
        self._pages: Dict[Tuple[str, str, str], _PageCursor] = {}
        self._choices: Dict[Tuple[str, str], _AddChoice] = {}
        self._clear_requests: Dict[Tuple[str, str], _ClearRequest] = {}
        self._locks: WeakValueDictionary[Tuple[str, str], asyncio.Lock] = WeakValueDictionary()

    async def handle(
        self, command: PlaylistCommand, *, stream_id: str, user_id: str, prefix: str, relayed_by_plugin: bool,
        check_group_manager: Callable[[], Awaitable[bool]] | None = None,
        can_clear_private: bool = False,
    ) -> Tuple[bool, str]:
        if not stream_id or not user_id:
            reason = "无法核验当前会话或发送人身份，已停止操作歌单。"
            if stream_id:
                await self._send_text(reason, stream_id)
            return False, reason
        now = time.monotonic()
        self._pages = {key: cursor for key, cursor in self._pages.items() if cursor.expires_at > now}
        self._choices = {key: choice for key, choice in self._choices.items() if choice.expires_at > now}
        self._clear_requests = {key: request for key, request in self._clear_requests.items() if request.expires_at > now}
        key = (stream_id, user_id)
        async with self._locks.setdefault(key, asyncio.Lock()):
            try:
                if relayed_by_plugin and command.action in {"移除", "清空", "确认清空"}:
                    raise PlaylistError("移除曲目或清空歌单需要本人直接发送命令。")
                return await self._execute(command, key, prefix, check_group_manager, can_clear_private)
            except (PlaylistError, MusicAPIResponseError) as exc:
                await self._send_text(str(exc), stream_id)
                return False, str(exc)

    async def _execute(
        self, command: PlaylistCommand, key: Tuple[str, str], prefix: str,
        check_group_manager: Callable[[], Awaitable[bool]] | None,
        can_clear_private: bool,
    ) -> Tuple[bool, str]:
        stream_id, user_id = key
        action, argument = command.action, command.argument
        if action in {"导出", "下一页", "清空", "确认清空"} and argument:
            raise PlaylistError(f"用法：{prefix}歌单 {action}")
        if action in {"列表", "下一页", "搜索"}:
            return await self._show_page(key, prefix, action, argument)
        elif action == "添加":
            return await self._add(command, key, prefix)
        elif action == "确认":
            selection = self._choices.get(key)
            if selection is None or selection.expires_at <= time.monotonic():
                raise PlaylistError(f"没有待确认的候选，或候选已过期。请用 {prefix}歌单 添加 <歌名> 搜索。")
            argument = argument or "1"
            if not re.fullmatch(r"[1-9][0-9]?", argument) or (index := int(argument)) > len(selection.songs):
                raise PlaylistError(f"请输入 1 到 {len(selection.songs)} 之间的候选号。")
            result = await self._save(key, selection.songs[index - 1])
            self._choices.pop(key, None)
            return result
        elif action == "移除":
            number = _number(argument)
            try:
                await asyncio.to_thread(self.store.remove, stream_id, number, user_id)
            except PlaylistPermissionError as exc:
                if check_group_manager is None:
                    raise
                if not await check_group_manager():
                    raise PlaylistError("只有这首歌的添加者或本群群主、管理员可以移除它。") from exc
                await asyncio.to_thread(self.store.remove, stream_id, number, user_id, is_group_manager=True)
            text = f"已移除 #{number}，其他曲目的编号不变。"
        elif action in {"清空", "确认清空"}:
            return await self._clear_playlist(
                key, prefix, confirm=action == "确认清空", can_clear_private=can_clear_private,
                check_group_manager=check_group_manager,
            )
        elif action == "播放":
            track = await asyncio.to_thread(self.store.get, stream_id, _number(argument))
            if not await self._play(track.song, stream_id):
                raise PlaylistError(f"无法发送歌单曲目 #{track.number}，没有替换为其他版本。")
            return True, f"已发送歌单曲目 #{track.number}"
        elif action == "导出":
            content = await asyncio.to_thread(self.store.export, stream_id)
            if not await self._send_file(content, stream_id):
                raise PlaylistError(f"未能发送{PLAYLIST_EXPORT_FILENAME}：当前适配器未确认文件发送。")
            return True, f"已导出{PLAYLIST_EXPORT_FILENAME}"
        else:
            text = (f"{prefix}歌单 列表 [页码]／下一页／搜索 <关键词>／"
                    "添加 <单曲链接或歌名>／确认 [候选号]／播放 <编号>／移除 <编号>／导出／清空")
        return await self._send_text(text, stream_id), text

    async def _clear_playlist(
        self, key: Tuple[str, str], prefix: str, *, confirm: bool, can_clear_private: bool,
        check_group_manager: Callable[[], Awaitable[bool]] | None,
    ) -> Tuple[bool, str]:
        stream_id, _ = key
        pending = self._clear_requests.pop(key, None)
        if confirm and (pending is None or pending.expires_at <= time.monotonic()):
            raise PlaylistError(f"没有待确认的清空请求，或请求已过期。请先发送 {prefix}歌单 清空。")
        if not can_clear_private and (check_group_manager is None or not await check_group_manager()):
            raise PlaylistError("群歌单只能由本群群主或管理员清空；私聊只能清空自己的歌单。")

        if confirm:
            assert pending is not None
            removed = await asyncio.to_thread(self.store.clear, stream_id, pending.snapshot)
            self._pages = {view_key: cursor for view_key, cursor in self._pages.items() if view_key[0] != stream_id}
            text = f"已清空当前歌单，共移除 {removed} 首。后续添加不会复用旧编号。"
            return await self._send_text(text, stream_id), text

        snapshot = await asyncio.to_thread(self.store.snapshot, stream_id)
        if not snapshot.total:
            text = "当前歌单已经是空的。"
            return await self._send_text(text, stream_id), text
        text = (f"当前歌单有 {snapshot.total} 首歌，清空后无法撤销。"
                f"请在 {_CLEAR_TTL} 秒内发送 {prefix}歌单 确认清空；不确认就不会删除。")
        sent = await self._send_text(text, stream_id)
        if sent:
            self._clear_requests[key] = _ClearRequest(snapshot, time.monotonic() + _CLEAR_TTL)
        return sent, text

    async def _show_page(
        self, key: Tuple[str, str], prefix: str, action: str, argument: str,
    ) -> Tuple[bool, str]:
        query = normalized_song_text(argument) if action == "搜索" else ""
        if action == "搜索" and (not query or len(query) > 120):
            raise PlaylistError(f"用法：{prefix}歌单 搜索 <关键词>，最多 120 个字符。")
        view_key = (*key, query)
        explicit_page = _number(argument) if action == "列表" and argument else None
        if explicit_page is not None and explicit_page > (PLAYLIST_LIMIT + PLAYLIST_PAGE_SIZE - 1) // PLAYLIST_PAGE_SIZE:
            raise PlaylistError("没有这一页。")
        cursor = None if explicit_page else self._pages.get(view_key)
        if cursor is not None and cursor.expires_at <= time.monotonic():
            cursor = None
        page = await asyncio.to_thread(
            self.store.page, key[0], query,
            after=cursor.last_number if cursor else 0, offset=((explicit_page or 1) - 1) * PLAYLIST_PAGE_SIZE,
        )
        if not page.tracks:
            if cursor:
                text = f"已到最后一页；使用 {prefix}歌单 列表 1 可从头查看。"
            elif explicit_page and explicit_page > 1:
                text = "没有这一页。"
            elif query:
                text = "歌单中没有匹配的曲目。"
            else:
                text = f"当前歌单是空的。可用 {prefix}歌单 添加 <单曲链接或歌名> 添加歌曲。"
            return await self._send_text(text, key[0]), text
        lines = [f"{'歌单搜索' if query else '当前歌单'}（共 {page.total} 首）"]
        lines.extend(f"#{track.number}  {_display(track.song)}" for track in page.tracks)
        if page.has_more:
            next_command = f"搜索 {argument}" if query else "下一页"
            lines.append(f"5 分钟内可用 {prefix}歌单 {next_command} 查看下一页。")
        else:
            lines.append("已到最后一页。")
        text = "\n".join(lines)
        sent = await self._send_text(text, key[0])
        if sent:
            self._pages[view_key] = _PageCursor(page.tracks[-1].number, time.monotonic() + _STATE_TTL)
        return sent, text

    async def _save(self, key: Tuple[str, str], song: SongInfo) -> Tuple[bool, str]:
        recording_id = await self._recording_id(song)
        _, number, added = await asyncio.to_thread(self.store.add_session_track, *key, song, recording_id=recording_id)
        text = f"已添加 #{number}：{_display(song)}" if added else f"歌单已包含 #{number}。"
        return await self._send_text(text, key[0]), text

    async def _add(self, command: PlaylistCommand, key: Tuple[str, str], prefix: str) -> Tuple[bool, str]:
        self._choices.pop(key, None)
        argument = command.argument
        if not argument:
            if not command.reply_id:
                raise PlaylistError(f"请在 {prefix}歌单 添加 后输入歌名、单曲链接，或引用机器人发出的歌曲。")
            song = await asyncio.to_thread(self.store.referenced_song, key[0], command.reply_id)
            if song is None:
                raise PlaylistError("当前会话找不到这条引用对应的歌曲；请改用单曲分享链接添加。")
            return await self._save(key, song)
        if urls := list(dict.fromkeys(extract_urls(argument))):
            if len(urls) != 1:
                raise PlaylistError("一次只能用一个单曲分享链接添加。")
            song = await self._resolve_link(urls[0])
            if song is None:
                raise PlaylistError("未识别到支持的单曲链接；试用版不支持整张歌单导入。")
            return await self._save(key, song)
        if len(argument) > 120:
            raise PlaylistError("歌曲搜索关键词最多 120 个字符。")
        songs = await self._search(argument)
        if not songs:
            raise PlaylistError("没有找到可加入歌单的歌曲。")
        lines = [
            f"用 {prefix}歌单 确认 添加第一首，或用 {prefix}歌单 确认 <候选号> 指定曲目。"
            "仅限你最近一次添加的候选，5 分钟内有效："
        ]
        lines.extend(f"{index}. {_display(song)}" for index, song in enumerate(songs, 1))
        text = "\n".join(lines)
        sent = await self._send_text(text, key[0])
        if sent:
            self._choices[key] = _AddChoice(songs, time.monotonic() + _STATE_TTL)
        return sent, text
