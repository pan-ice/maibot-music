"""持久化会话歌单和永久曲目编号。"""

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
    """每个真实会话一张歌单，编号分配和写入在同一个事务中完成。"""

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
            """)

    def add(self, session_id: str, user_id: str, song: SongInfo) -> Tuple[int, bool]:
        data = _song_data(song)
        with self._connect(write=True) as db:
            db.execute(
                "INSERT INTO playlists(session_id) VALUES (?) ON CONFLICT(session_id) DO NOTHING", (session_id,),
            )
            playlist_id, number = db.execute(
                "SELECT id, next_number FROM playlists WHERE session_id = ?", (session_id,),
            ).fetchone()
            existing = db.execute(
                "SELECT number FROM playlist_tracks WHERE playlist_id = ? AND platform = ? AND song_id = ?",
                (playlist_id, song.platform, song.song_id),
            ).fetchone()
            if existing is not None:
                return existing[0], False
            count = db.execute("SELECT count(*) FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,)).fetchone()[0]
            if count >= PLAYLIST_LIMIT:
                raise PlaylistError(f"当前歌单已达到 {PLAYLIST_LIMIT} 首上限。")
            search_text = normalized_song_text(f"{song.display()} {PLATFORM_NAMES[song.platform]}")
            db.execute(
                "INSERT INTO playlist_tracks VALUES (?, ?, ?, ?, ?, ?, ?)",
                (playlist_id, number, song.platform, song.song_id, user_id, search_text, data),
            )
            db.execute("UPDATE playlists SET next_number = ? WHERE id = ?", (number + 1, playlist_id))
            return number, True

    @staticmethod
    def _track(row: Tuple[int, str]) -> PlaylistTrack:
        return PlaylistTrack(row[0], _read_song(row[1]))

    def page(self, session_id: str, query: str, *, after: int = 0, offset: int = 0) -> PlaylistPage:
        terms = query.split()
        conditions = _SESSION_TRACKS + " AND instr(search_text, ?) > 0" * len(terms)
        with self._connect() as db:
            db.execute("BEGIN")
            params = (session_id, *terms)
            total = db.execute(f"SELECT count(*) FROM playlist_tracks WHERE {conditions}", params).fetchone()[0]
            rows = db.execute(
                f"SELECT number, song FROM playlist_tracks WHERE {conditions} AND number > ? ORDER BY number LIMIT ? OFFSET ?",
                (*params, after, PLAYLIST_PAGE_SIZE + 1, offset),
            ).fetchall()
        return PlaylistPage([self._track(row) for row in rows[:PLAYLIST_PAGE_SIZE]], total, len(rows) > PLAYLIST_PAGE_SIZE)

    def get(self, session_id: str, number: int) -> PlaylistTrack:
        with self._connect() as db:
            row = db.execute(
                f"SELECT number, song FROM playlist_tracks WHERE {_SESSION_TRACKS} AND number = ?", (session_id, number),
            ).fetchone()
        if row is None:
            raise PlaylistError(f"当前歌单没有 #{number}。")
        return self._track(row)

    def remove(self, session_id: str, number: int, user_id: str, is_operator: bool) -> None:
        with self._connect(write=True) as db:
            row = db.execute(
                f"SELECT added_by FROM playlist_tracks WHERE {_SESSION_TRACKS} AND number = ?", (session_id, number),
            ).fetchone()
            if row is None:
                raise PlaylistError(f"当前歌单没有 #{number}。")
            if row[0] != user_id and not is_operator:
                raise PlaylistPermissionError("只有这首歌的添加者可以移除它。")
            db.execute(f"DELETE FROM playlist_tracks WHERE {_SESSION_TRACKS} AND number = ?", (session_id, number))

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
