"""持久化会话歌单、控制台独立歌单和永久曲目编号。"""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterator, List, Tuple

import json
import sqlite3
import time

from .music_models import SongInfo, normalized_song_text
from .platforms import PLATFORM_NAMES
from .url_parser import public_song_page

PLAYLIST_PAGE_SIZE = 10
PLAYLIST_LIMIT = 2000
_REFERENCE_TTL = 7 * 86400
_SESSION_TRACKS = "playlist_id = (SELECT id FROM playlists WHERE session_id = ?)"


class PlaylistError(ValueError):
    """可以直接告知用户的歌单操作错误。"""


class PlaylistPermissionError(PlaylistError):
    """非添加者移除曲目需要管理权限。"""


@dataclass(frozen=True)
class PlaylistTrack:
    number: int
    song: SongInfo


@dataclass(frozen=True)
class PlaylistPage:
    tracks: List[PlaylistTrack]
    total: int
    has_more: bool
    snapshot: PlaylistSnapshot


@dataclass(frozen=True)
class PlaylistSnapshot:
    total: int
    last_number: int


def _song_data(song: SongInfo) -> str:
    if public_song_page(song.platform, song.song_id) is None:
        raise PlaylistError("这条记录缺少有效的原曲标识，不能加入歌单。")
    return json.dumps(asdict(song), ensure_ascii=False)


def _read_song(data: str) -> SongInfo:
    fields = json.loads(data)
    fields["artist_names"] = tuple(fields["artist_names"])
    return SongInfo(**fields)


class PlaylistStore:
    """每个真实会话一张歌单，独立歌单另表保存。编号分配和写入在同一个事务中完成。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def initialize(self) -> None:
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS playlists (
                    id INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL UNIQUE,
                    next_number INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS playlist_tracks (
                    playlist_id INTEGER NOT NULL REFERENCES playlists(id),
                    number INTEGER NOT NULL,
                    platform TEXT NOT NULL,
                    song_id TEXT NOT NULL,
                    added_by TEXT NOT NULL,
                    search_text TEXT NOT NULL,
                    song TEXT NOT NULL,
                    PRIMARY KEY (playlist_id, number),
                    UNIQUE (playlist_id, platform, song_id)
                );
                CREATE TABLE IF NOT EXISTS playlist_references (
                    session_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    song TEXT NOT NULL,
                    PRIMARY KEY (session_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS playlist_references_expiration ON playlist_references(expires_at);
                CREATE TABLE IF NOT EXISTS collections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    name_key TEXT NOT NULL UNIQUE,
                    next_number INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS collection_tracks (
                    playlist_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
                    number INTEGER NOT NULL,
                    platform TEXT NOT NULL,
                    song_id TEXT NOT NULL,
                    search_text TEXT NOT NULL,
                    song TEXT NOT NULL,
                    PRIMARY KEY (playlist_id, number),
                    UNIQUE (playlist_id, platform, song_id)
                );
            """)

    def add(self, session_id: str, user_id: str, song: SongInfo) -> Tuple[int, bool]:
        _, number, added = self.add_session_track(session_id, user_id, song)
        return number, added

    def add_session_track(
        self, session_id: str, user_id: str, song: SongInfo, *, recording_id: str | None = None,
    ) -> Tuple[int, int, bool]:
        with self._connect(write=True) as db:
            db.execute(
                "INSERT INTO playlists(session_id) VALUES (?) ON CONFLICT(session_id) DO NOTHING", (session_id,),
            )
            playlist_id, number = db.execute(
                "SELECT id, next_number FROM playlists WHERE session_id = ?", (session_id,),
            ).fetchone()
            number, added = self._append(
                db, playlist_id, number, song, collection=False, user_id=user_id, recording_id=recording_id,
            )
            return playlist_id, number, added

    @staticmethod
    def _append(
        db: sqlite3.Connection, playlist_id: int, number: int, song: SongInfo, *, collection: bool,
        recording_id: str | None, user_id: str = "",
    ) -> Tuple[int, bool]:
        """独立歌单无添加者列。会话中的控制台操作以空字符串区分于聊天用户。"""
        data = _song_data(song)
        tracks = "collection_tracks" if collection else "playlist_tracks"
        # 唯一索引存已核对的曲目标识，JSON 保留添加时的原链接供播放和导出。
        key = song.song_id if recording_id is None else recording_id
        existing = db.execute(
            f"SELECT number, song_id FROM {tracks} WHERE playlist_id = ? AND platform = ? AND song_id IN (?, ?) "
            "ORDER BY song_id = ? DESC LIMIT 1",
            (playlist_id, song.platform, key, song.song_id, key),
        ).fetchone()
        if existing is not None:
            if existing[1] != key:
                # 旧记录再次通过同一分享页核验后，只更新查重键，保留原编号与添加人。
                db.execute(
                    f"UPDATE {tracks} SET song_id = ? WHERE playlist_id = ? AND number = ?",
                    (key, playlist_id, existing[0]),
                )
            return existing[0], False
        count = db.execute(f"SELECT count(*) FROM {tracks} WHERE playlist_id = ?", (playlist_id,)).fetchone()[0]
        if count >= PLAYLIST_LIMIT:
            raise PlaylistError(f"当前歌单已达到 {PLAYLIST_LIMIT} 首上限。")
        search_text = normalized_song_text(f"{song.display()} {PLATFORM_NAMES[song.platform]}")
        if collection:
            db.execute(
                "INSERT INTO collection_tracks VALUES (?, ?, ?, ?, ?, ?)",
                (playlist_id, number, song.platform, key, search_text, data),
            )
            db.execute("UPDATE collections SET next_number = ? WHERE id = ?", (number + 1, playlist_id))
        else:
            db.execute(
                "INSERT INTO playlist_tracks VALUES (?, ?, ?, ?, ?, ?, ?)",
                (playlist_id, number, song.platform, key, user_id, search_text, data),
            )
            db.execute("UPDATE playlists SET next_number = ? WHERE id = ?", (number + 1, playlist_id))
        return number, True

    def create_collection(self, name: str) -> int:
        with self._connect(write=True) as db:
            cursor = db.execute(
                "INSERT INTO collections(name, name_key) VALUES (?, ?) ON CONFLICT(name_key) DO NOTHING",
                (name, normalized_song_text(name)),
            )
            if not cursor.rowcount:
                raise PlaylistError("已有同名独立歌单，请换个名称。")
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    def collections(self) -> List[Tuple[int, str, int]]:
        with self._connect() as db:
            return db.execute(
                "SELECT c.id, c.name, count(t.number) FROM collections c "
                "LEFT JOIN collection_tracks t ON t.playlist_id = c.id GROUP BY c.id ORDER BY c.id DESC"
            ).fetchall()

    @staticmethod
    def _collection(db: sqlite3.Connection, playlist_id: int) -> Tuple[str, int]:
        row = db.execute("SELECT name, next_number FROM collections WHERE id = ?", (playlist_id,)).fetchone()
        if row is None:
            raise PlaylistError("独立歌单不存在，请刷新歌单列表。")
        return row

    def add_collection_track(
        self, playlist_id: int, song: SongInfo, *, recording_id: str | None = None,
    ) -> Tuple[str, int, bool]:
        with self._connect(write=True) as db:
            name, number = self._collection(db, playlist_id)
            number, added = self._append(db, playlist_id, number, song, collection=True, recording_id=recording_id)
            return name, number, added

    def get_collection_track(self, playlist_id: int, number: int) -> PlaylistTrack:
        with self._connect() as db:
            row = db.execute(
                "SELECT number, song FROM collection_tracks WHERE playlist_id = ? AND number = ?", (playlist_id, number),
            ).fetchone()
        if row is None:
            raise PlaylistError(f"当前独立歌单没有 #{number}。")
        return self._track(row)

    def remove_collection_track(self, playlist_id: int, number: int) -> None:
        with self._connect(write=True) as db:
            cursor = db.execute(
                "DELETE FROM collection_tracks WHERE playlist_id = ? AND number = ?", (playlist_id, number),
            )
            if not cursor.rowcount:
                raise PlaylistError(f"当前独立歌单没有 #{number}。")

    def delete_collection(self, playlist_id: int, expected: PlaylistSnapshot) -> None:
        with self._connect(write=True) as db:
            self._collection(db, playlist_id)
            if self._collection_snapshot(db, playlist_id) != expected:
                raise PlaylistError("歌单内容已变化，请刷新后重新确认删除。")
            db.execute("DELETE FROM collections WHERE id = ?", (playlist_id,))

    @staticmethod
    def _track(row: Tuple[int, str]) -> PlaylistTrack:
        return PlaylistTrack(row[0], _read_song(row[1]))

    def nonempty_playlists(self, playlist_id: int | None = None) -> List[Tuple[int, str, int]]:
        """返回非空歌单的本地编号、真实会话 ID 和曲目总数。"""
        where = "" if playlist_id is None else "WHERE p.id = ?"
        with self._connect() as db:
            return db.execute(
                "SELECT p.id, p.session_id, count(*) FROM playlists p "
                "JOIN playlist_tracks t ON t.playlist_id = p.id "
                f"{where} GROUP BY p.id ORDER BY p.id",
                () if playlist_id is None else (playlist_id,),
            ).fetchall()

    def page(
        self, session_id: str, query: str, *, after: int = 0, offset: int = 0, clamp_offset: bool = False,
    ) -> PlaylistPage:
        with self._connect() as db:
            db.execute("BEGIN")
            return self._page(
                db, session_id, query, self._snapshot(db, session_id),
                after=after, offset=offset, clamp_offset=clamp_offset, collection=False,
            )

    def collection_page(self, playlist_id: int, query: str, *, offset: int = 0) -> PlaylistPage:
        with self._connect() as db:
            db.execute("BEGIN")
            self._collection(db, playlist_id)
            return self._page(
                db, playlist_id, query, self._collection_snapshot(db, playlist_id),
                after=0, offset=offset, clamp_offset=True, collection=True,
            )

    def _page(
        self, db: sqlite3.Connection, key: str | int, query: str, snapshot: PlaylistSnapshot,
        *, after: int, offset: int, clamp_offset: bool, collection: bool,
    ) -> PlaylistPage:
        """在同一个读取事务内取得筛选结果和整张歌单的操作快照。"""
        scope = "collection_tracks WHERE playlist_id = ?" if collection else f"playlist_tracks WHERE {_SESSION_TRACKS}"
        terms = query.split()
        conditions = scope + " AND instr(search_text, ?) > 0" * len(terms)
        params = (key, *terms)
        total = snapshot.total
        if terms:
            total = db.execute(f"SELECT count(*) FROM {conditions}", params).fetchone()[0]
        if clamp_offset and offset >= total:
            offset = max(0, (total - 1) // PLAYLIST_PAGE_SIZE) * PLAYLIST_PAGE_SIZE
        rows = db.execute(
            f"SELECT number, song FROM {conditions} AND number > ? ORDER BY number LIMIT ? OFFSET ?",
            (*params, after, PLAYLIST_PAGE_SIZE + 1, offset),
        ).fetchall()
        tracks = [self._track(row) for row in rows[:PLAYLIST_PAGE_SIZE]]
        return PlaylistPage(tracks, total, len(rows) > PLAYLIST_PAGE_SIZE, snapshot)

    def get(self, session_id: str, number: int) -> PlaylistTrack:
        with self._connect() as db:
            row = db.execute(
                f"SELECT number, song FROM playlist_tracks WHERE {_SESSION_TRACKS} AND number = ?", (session_id, number),
            ).fetchone()
        if row is None:
            raise PlaylistError(f"当前歌单没有 #{number}。")
        return self._track(row)

    def remove(self, session_id: str, number: int, user_id: str, *, is_group_manager: bool = False) -> None:
        with self._connect(write=True) as db:
            row = db.execute(
                f"SELECT added_by FROM playlist_tracks WHERE {_SESSION_TRACKS} AND number = ?", (session_id, number),
            ).fetchone()
            if row is None:
                raise PlaylistError(f"当前歌单没有 #{number}。")
            if not is_group_manager and (not row[0] or row[0] != user_id):
                raise PlaylistPermissionError("只有这首歌的添加者可以移除它。")
            db.execute(f"DELETE FROM playlist_tracks WHERE {_SESSION_TRACKS} AND number = ?", (session_id, number))

    @staticmethod
    def _collection_snapshot(db: sqlite3.Connection, playlist_id: int) -> PlaylistSnapshot:
        total, last_number = db.execute(
            "SELECT count(*), coalesce(max(number), 0) FROM collection_tracks WHERE playlist_id = ?", (playlist_id,),
        ).fetchone()
        return PlaylistSnapshot(total, last_number)

    @staticmethod
    def _snapshot(db: sqlite3.Connection, session_id: str) -> PlaylistSnapshot:
        total, last_number = db.execute(
            f"SELECT count(*), coalesce(max(number), 0) FROM playlist_tracks WHERE {_SESSION_TRACKS}", (session_id,),
        ).fetchone()
        return PlaylistSnapshot(total, last_number)

    def snapshot(self, session_id: str) -> PlaylistSnapshot:
        with self._connect() as db:
            return self._snapshot(db, session_id)

    def clear(self, session_id: str, expected: PlaylistSnapshot) -> int:
        with self._connect(write=True) as db:
            if self._snapshot(db, session_id) != expected:
                raise PlaylistError("歌单内容已变化，请重新发起清空。")
            return db.execute(f"DELETE FROM playlist_tracks WHERE {_SESSION_TRACKS}", (session_id,)).rowcount

    def export(self, session_id: str) -> bytes:
        with self._connect() as db:
            rows = db.execute(
                f"SELECT number, song FROM playlist_tracks WHERE {_SESSION_TRACKS} ORDER BY number", (session_id,),
            ).fetchall()
        if not rows:
            return "当前歌单是空的。\n".encode("utf-8")
        lines = []
        for row in rows:
            track = self._track(row)
            song = track.song
            url = public_song_page(song.platform, song.song_id)
            if url is None:
                raise PlaylistError(f"歌单曲目 #{track.number} 缺少有效的原曲链接，无法导出。")
            title = " ".join(song.name.split()) or song.song_id
            artists = " ".join(song.artists.split())
            if artists:
                title = f"{title} - {artists}"
            lines.append(f"{track.number}｜{title}｜{PLATFORM_NAMES[song.platform]}｜{url}")
        return ("\n".join(lines) + "\n").encode("utf-8")

    def remember(self, session_id: str, message_id: str, song: SongInfo) -> None:
        data = _song_data(song)
        now = time.time()
        with self._connect(write=True) as db:
            db.execute("DELETE FROM playlist_references WHERE expires_at <= ?", (now,))
            db.execute(
                "INSERT OR REPLACE INTO playlist_references VALUES (?, ?, ?, ?)",
                (session_id, message_id, now + _REFERENCE_TTL, data),
            )

    def referenced_song(self, session_id: str, message_id: str) -> SongInfo | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT song FROM playlist_references WHERE session_id = ? AND message_id = ? AND expires_at > ?",
                (session_id, message_id, time.time()),
            ).fetchone()
        return _read_song(row[0]) if row else None
