"""音乐控制台的独立歌单和会话歌单。页面只使用插件内编号或不透明的会话选择标记。"""

from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
from maibot_sdk.context import PluginContext
from secrets import token_bytes
from typing import Any, Dict, List, Set, Tuple

import asyncio
import hmac
import logging
import sqlite3

from .music_console import validate_playlist_number
from .music_models import SongInfo, normalized_song_text
from .playlist_store import PLAYLIST_PAGE_SIZE, PlaylistError, PlaylistPage, PlaylistSnapshot, PlaylistStore

logger = logging.getLogger("maibot-music.console")
_UNAVAILABLE = "该歌单为空或所属会话当前不可用。"
_TARGET_KEY = token_bytes(32)


def _result(
    items: List[Dict[str, Any]], total: int, page: int, error: str = "",
) -> Dict[str, Any]:
    pages = max(1, (total + PLAYLIST_PAGE_SIZE - 1) // PLAYLIST_PAGE_SIZE)
    return {"items": items, "total": total, "page": min(page, pages), "pages": pages, "error": error}


def _filter(items: List[Dict[str, Any]], query: str, page: int) -> Dict[str, Any]:
    keyword = normalized_song_text(query)
    matches = [item for item in items if keyword in normalized_song_text(item["name"])]
    result = _result([], len(matches), page)
    offset = (result["page"] - 1) * PLAYLIST_PAGE_SIZE
    result["items"] = matches[offset:offset + PLAYLIST_PAGE_SIZE]
    return result


def _expected(count: int, last: int, *, allow_empty: bool) -> PlaylistSnapshot:
    validate_playlist_number(count, allow_zero=allow_empty)
    validate_playlist_number(last, allow_zero=allow_empty)
    return PlaylistSnapshot(count, last)


async def _sessions(ctx: PluginContext) -> Dict[str, Dict[str, Any]]:
    try:
        streams = await ctx.chat.get_all_streams(platform="all_platforms")
    except Exception as exc:
        logger.warning("音乐控制台查询聊天流失败：%s", type(exc).__name__)
        raise PlaylistError("无法获取会话，请检查插件的聊天流读取权限。") from exc
    if not isinstance(streams, list):
        raise PlaylistError("未能获取会话列表，请检查插件的聊天流读取权限。")
    sessions = {
        stream["session_id"]: stream for stream in streams
        if isinstance(stream, dict) and isinstance(stream.get("session_id"), str) and stream["session_id"].strip()
        and stream.get("chat_type") in ("group", "private")
    }
    _distinguish_sessions(sessions)
    return sessions


def _session_hint(stream: Dict[str, Any], field: str) -> str:
    if field == "platform":
        return str(stream.get("platform") or "").strip()
    if field == "target":
        field = "group_id" if stream["chat_type"] == "group" else "user_id"
    account = str(stream.get(field) or "").strip()
    if not account.isdigit() or len(account) < 6:
        return ""
    label = "机器人尾号" if field == "account_id" else "尾号"
    return f"{label} {account[-4:]}"


def _session_codes(name: str, ids: List[str], used: Set[str]) -> Dict[str, str]:
    # 标记与列表顺序、进程内的选择密钥无关，也不能与其他会话的原名冲突。
    hints = {}
    for sid in sorted(ids):
        code = sha256(sid.encode("utf-8")).hexdigest()[:8]
        hint = f"#{code}"
        number = 1
        while f"{name}（{hint}）" in used:
            number += 1
            hint = f"#{code}-{number}"
        used.add(f"{name}（{hint}）")
        hints[sid] = hint
    return hints


def _distinguish_sessions(sessions: Dict[str, Dict[str, Any]]) -> None:
    """只为仍然重名的会话补充可辨认的信息，不显示完整账号、scope 或会话 ID。"""
    for field in ("target", "platform", "account_id", "code"):
        groups: Dict[str, List[str]] = defaultdict(list)
        for sid, stream in sessions.items():
            groups[_name(stream, "")].append(sid)
        if len(groups) == len(sessions):
            return
        used = set(groups)
        for name, ids in groups.items():
            if len(ids) < 2:
                continue
            if field == "code":
                hints = _session_codes(name, ids, used)
            else:
                hints = {sid: _session_hint(sessions[sid], field) for sid in ids}
                if len(set(hints.values())) == 1:
                    continue
            for sid, hint in hints.items():
                if hint:
                    stream = sessions[sid]
                    suffix = stream.get("console_suffix", "") + f"（{hint}）"
                    sessions[sid] = {**stream, "console_suffix": suffix}


def _target(session_id: str) -> str:
    """标记仅用于当前插件进程的会话选择，不作为数据归属 ID。"""
    return hmac.digest(_TARGET_KEY, session_id.encode("utf-8"), "sha256").hex()


def _name(stream: Dict[str, Any], label: int | str) -> str:
    if stream["chat_type"] == "group":
        name = (stream.get("group_name") or "").strip() or f"未命名群聊 #{label}"
    else:
        user = (stream.get("user_cardname") or "").strip() or (stream.get("user_nickname") or "").strip()
        name = f"{user}的私聊" if user else f"未命名私聊 #{label}"
    return name + stream.get("console_suffix", "")


async def _visible_playlists(
    ctx: PluginContext, store: PlaylistStore, playlist_id: int | None = None,
) -> List[Tuple[str, Dict[str, Any]]]:
    """列表与详情均重新核实会话归属，不凭浏览器提交的编号直接读取曲目。"""
    sessions = await _sessions(ctx)
    visible = []
    for number, session_id, count in await asyncio.to_thread(store.nonempty_playlists, playlist_id):
        stream = sessions.get(session_id)
        if stream is None:
            continue
        visible.append((session_id, {
            "id": number, "name": _name(stream, number), "kind": stream["chat_type"], "count": count,
        }))
    return visible


async def _session(ctx: PluginContext, store: PlaylistStore, playlist_id: int) -> Tuple[str, Dict[str, Any]]:
    try:
        validate_playlist_number(playlist_id)
    except PlaylistError as exc:
        raise PlaylistError(_UNAVAILABLE) from exc
    entries = await _visible_playlists(ctx, store, playlist_id)
    if not entries:
        raise PlaylistError(_UNAVAILABLE)
    return entries[0]


async def list_playlists(
    ctx: PluginContext, store: PlaylistStore, query: str = "", page: int = 1,
) -> Dict[str, Any]:
    """按群名或私聊名称查询有曲目的会话。"""
    try:
        entries = await _visible_playlists(ctx, store)
    except PlaylistError as exc:
        return _result([], 0, 1, str(exc))
    except sqlite3.Error as exc:
        logger.warning("读取歌单列表失败：%s", type(exc).__name__)
        return _result([], 0, 1, "暂时无法读取歌单数据库。")
    return _filter([item for _, item in entries], query, page)


async def list_destinations(
    ctx: PluginContext, store: PlaylistStore, query: str = "", page: int = 1,
) -> Dict[str, Any]:
    """只列宿主当前返回的真实会话，浏览或搜索本身不会建单。"""
    try:
        sessions = await _sessions(ctx)
        playlists = await asyncio.to_thread(store.nonempty_playlists)
    except PlaylistError as exc:
        return _result([], 0, 1, str(exc))
    except sqlite3.Error as exc:
        logger.warning("读取会话歌单失败：%s", type(exc).__name__)
        return _result([], 0, 1, "暂时无法读取歌单数据库。")
    existing = {sid: (number, count) for number, sid, count in playlists}
    items = []
    for sid, stream in sessions.items():
        target = _target(sid)
        number, count = existing.get(sid, (target[:6], 0))
        items.append({
            "target": target, "name": _name(stream, number), "kind": stream["chat_type"], "count": count,
        })
    return _filter(items, query, page)


async def list_collections(store: PlaylistStore, query: str = "", page: int = 1) -> Dict[str, Any]:
    try:
        entries = await asyncio.to_thread(store.collections)
    except sqlite3.Error as exc:
        logger.warning("读取独立歌单失败：%s", type(exc).__name__)
        return _result([], 0, 1, "暂时无法读取歌单数据库。")
    items = [{"id": key, "name": name, "kind": "collection", "count": count} for key, name, count in entries]
    return _filter(items, query, page)


async def list_tracks(
    ctx: PluginContext, store: PlaylistStore, playlist_id: int, query: str = "", page: int = 1,
) -> Dict[str, Any]:
    """复用聊天命令的搜索词与固定编号，只展示曲目基本信息。"""
    try:
        session_id, _ = await _session(ctx, store, playlist_id)
        tracks = await asyncio.to_thread(
            store.page, session_id, normalized_song_text(query),
            offset=(page - 1) * PLAYLIST_PAGE_SIZE, clamp_offset=True,
        )
    except PlaylistError as exc:
        return _result([], 0, 1, str(exc))
    except sqlite3.Error as exc:
        logger.warning("读取歌单曲目失败：%s", type(exc).__name__)
        return _result([], 0, 1, "暂时无法读取歌单数据库。")
    return _track_result(tracks, page)


async def list_collection_tracks(
    store: PlaylistStore, playlist_id: int, query: str = "", page: int = 1,
) -> Dict[str, Any]:
    try:
        validate_playlist_number(playlist_id)
        tracks = await asyncio.to_thread(
            store.collection_page, playlist_id, normalized_song_text(query), offset=(page - 1) * PLAYLIST_PAGE_SIZE,
        )
    except PlaylistError as exc:
        return _result([], 0, 1, str(exc))
    except sqlite3.Error as exc:
        logger.warning("读取独立歌单曲目失败：%s", type(exc).__name__)
        return _result([], 0, 1, "暂时无法读取歌单数据库。")
    return _track_result(tracks, page)


def _track_result(tracks: PlaylistPage, page: int) -> Dict[str, Any]:
    items = [
        {
            "number": track.number, "title": track.song.name.strip() or track.song.song_id,
            "artists": track.song.artists, "album": track.song.album, "platform": track.song.platform,
        }
        for track in tracks.tracks
    ]
    return {
        **_result(items, tracks.total, page),
        "count": tracks.snapshot.total, "last_number": tracks.snapshot.last_number,
    }


async def create_collection(store: PlaylistStore, name: str) -> Dict[str, Any]:
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60 or not name.strip().isprintable():
        raise PlaylistError("请输入 1 到 60 个字符的单行歌单名。")
    name = name.strip()
    playlist_id = await asyncio.to_thread(store.create_collection, name)
    return {"id": playlist_id, "name": name, "kind": "collection", "count": 0}


async def add_to_playlist(
    ctx: PluginContext, store: PlaylistStore, song: SongInfo, *, target: str = "", collection_id: int = 0,
    playlist_id: int = 0, recording_id: str | None = None,
) -> Dict[str, Any]:
    """目标必须唯一。按宿主最新列表重查会话，不能按旧页位置或名称推断。"""
    validate_playlist_number(collection_id, allow_zero=True)
    validate_playlist_number(playlist_id, allow_zero=True)
    if not isinstance(target, str) or sum(map(bool, (target, collection_id, playlist_id))) != 1:
        raise PlaylistError("请只选择一张目标歌单。")
    if collection_id:
        name, number, added = await asyncio.to_thread(
            store.add_collection_track, collection_id, song, recording_id=recording_id,
        )
        return {"id": collection_id, "name": name, "kind": "collection", "number": number, "added": added}

    if playlist_id:
        session_id, info = await _session(ctx, store, playlist_id)
        kind, name = info["kind"], info["name"]
    else:
        sessions = await _sessions(ctx)
        session_id = next((sid for sid in sessions if _target(sid) == target), "")
        if not session_id:
            raise PlaylistError("目标会话已不可用，请重新选择。")
        stream = sessions[session_id]
        kind, name = stream["chat_type"], _name(stream, target[:6])
    playlist_id, number, added = await asyncio.to_thread(
        store.add_session_track, session_id, "", song, recording_id=recording_id,
    )
    return {"id": playlist_id, "name": name, "kind": kind, "number": number, "added": added}


async def get_console_song(
    ctx: PluginContext, store: PlaylistStore, kind: str, playlist_id: int, number: int,
) -> SongInfo:
    validate_playlist_number(number)
    if kind == "session":
        session_id, _ = await _session(ctx, store, playlist_id)
        track = await asyncio.to_thread(store.get, session_id, number)
    elif kind == "collection":
        validate_playlist_number(playlist_id)
        track = await asyncio.to_thread(store.get_collection_track, playlist_id, number)
    else:
        raise PlaylistError("无效的歌单类型。")
    return track.song


async def remove_session_track(ctx: PluginContext, store: PlaylistStore, playlist_id: int, number: int) -> None:
    validate_playlist_number(number)
    session_id, _ = await _session(ctx, store, playlist_id)
    await asyncio.to_thread(store.remove, session_id, number, "", is_group_manager=True)


async def clear_session_playlist(
    ctx: PluginContext, store: PlaylistStore, playlist_id: int, expected_count: int, expected_last: int,
) -> int:
    snapshot = _expected(expected_count, expected_last, allow_empty=False)
    session_id, _ = await _session(ctx, store, playlist_id)
    return await asyncio.to_thread(store.clear, session_id, snapshot)


async def remove_collection_track(store: PlaylistStore, playlist_id: int, number: int) -> None:
    validate_playlist_number(playlist_id)
    validate_playlist_number(number)
    await asyncio.to_thread(store.remove_collection_track, playlist_id, number)


async def delete_collection(store: PlaylistStore, playlist_id: int, expected_count: int, expected_last: int) -> None:
    validate_playlist_number(playlist_id)
    snapshot = _expected(expected_count, expected_last, allow_empty=True)
    await asyncio.to_thread(store.delete_collection, playlist_id, snapshot)
