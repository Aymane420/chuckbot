"""SQLite storage. One shared connection; every feature table is scoped by guild_id."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Optional, Sequence

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    guild_id INTEGER NOT NULL,
    key      TEXT    NOT NULL,
    value    TEXT,
    PRIMARY KEY (guild_id, key)
);

CREATE TABLE IF NOT EXISTS starboard_posts (
    guild_id         INTEGER NOT NULL,
    message_id       INTEGER NOT NULL,
    channel_id       INTEGER NOT NULL,
    board_message_id INTEGER,
    stars            INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (guild_id, message_id)
);

-- Songs and movies share one table; `kind` is 'song' or 'movie'.
CREATE TABLE IF NOT EXISTS pool_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    kind         TEXT    NOT NULL,
    num          INTEGER NOT NULL,
    title        TEXT    NOT NULL,
    subtitle     TEXT,
    url          TEXT,
    meta         TEXT    NOT NULL DEFAULT '{}',
    used         INTEGER NOT NULL DEFAULT 0,
    times_posted INTEGER NOT NULL DEFAULT 0,
    added_by     INTEGER,
    added_at     TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (guild_id, kind, num)
);

CREATE TABLE IF NOT EXISTS quotes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id      INTEGER NOT NULL,
    num           INTEGER NOT NULL,
    content       TEXT,
    author_id     INTEGER,
    author_name   TEXT    NOT NULL,
    channel_id    INTEGER,
    message_id    INTEGER,
    jump_url      TEXT,
    image_url     TEXT,
    saved_by      INTEGER,
    saved_by_name TEXT,
    saved_at      TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (guild_id, num)
);
CREATE UNIQUE INDEX IF NOT EXISTS quotes_msg ON quotes (guild_id, message_id) WHERE message_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS suggestions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    num        INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    user_name  TEXT    NOT NULL,
    avatar_url TEXT,
    content    TEXT    NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'pending',
    response   TEXT,
    staff_name TEXT,
    anonymous  INTEGER NOT NULL DEFAULT 0,
    channel_id INTEGER,
    message_id INTEGER,
    created_at TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (guild_id, num)
);
CREATE INDEX IF NOT EXISTS suggestions_msg ON suggestions (message_id);

CREATE TABLE IF NOT EXISTS suggestion_votes (
    suggestion_id INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    vote          INTEGER NOT NULL,
    PRIMARY KEY (suggestion_id, user_id)
);

CREATE TABLE IF NOT EXISTS wishlists (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id         INTEGER NOT NULL,
    user_id          INTEGER NOT NULL,
    appid            INTEGER NOT NULL,
    name             TEXT    NOT NULL,
    min_discount     INTEGER,
    max_price        REAL,
    last_alert_final INTEGER,
    added_at         TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (guild_id, user_id, appid)
);

CREATE TABLE IF NOT EXISTS follows (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id      INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    appid         INTEGER NOT NULL,
    name          TEXT    NOT NULL,
    releases      INTEGER NOT NULL DEFAULT 1,
    early_access  INTEGER NOT NULL DEFAULT 0,
    updates       INTEGER NOT NULL DEFAULT 1,
    major_only    INTEGER NOT NULL DEFAULT 1,
    state         TEXT    NOT NULL DEFAULT 'released',
    last_news_ts  INTEGER NOT NULL DEFAULT 0,
    added_at      TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (guild_id, user_id, appid)
);

CREATE TABLE IF NOT EXISTS seen_items (
    source  TEXT NOT NULL,
    item_id TEXT NOT NULL,
    seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (source, item_id)
);

CREATE TABLE IF NOT EXISTS steam_links (
    user_id INTEGER PRIMARY KEY,
    steamid TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS triggers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    num        INTEGER NOT NULL,
    phrase     TEXT    NOT NULL,
    response   TEXT    NOT NULL,
    match_type TEXT    NOT NULL DEFAULT 'contains',
    cooldown   INTEGER NOT NULL DEFAULT 10,
    channel_id INTEGER,
    reply      INTEGER NOT NULL DEFAULT 1,
    enabled    INTEGER NOT NULL DEFAULT 1,
    uses       INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER,
    UNIQUE (guild_id, num)
);

CREATE TABLE IF NOT EXISTS links (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    num        INTEGER NOT NULL,
    url        TEXT    NOT NULL,
    title      TEXT,
    category   TEXT,
    note       TEXT,
    added_by   INTEGER,
    added_name TEXT,
    saved_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (guild_id, num),
    UNIQUE (guild_id, url)
);

CREATE TABLE IF NOT EXISTS aliases (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    name        TEXT    NOT NULL,
    content     TEXT    NOT NULL,
    description TEXT,
    created_by  INTEGER,
    uses        INTEGER NOT NULL DEFAULT 0,
    UNIQUE (guild_id, name)
);
"""

_TRUE = {"1", "true", "yes", "on"}


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.conn: Optional[aiosqlite.Connection] = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.execute("PRAGMA foreign_keys=ON")
        await self.conn.executescript(SCHEMA)
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn is not None:
            await self.conn.close()
            self.conn = None

    # ---- raw helpers -------------------------------------------------
    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run a write. Returns the affected row count."""
        async with self._lock:
            cur = await self.conn.execute(sql, params)
            await self.conn.commit()
            return cur.rowcount

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Optional[aiosqlite.Row]:
        async with self.conn.execute(sql, params) as cur:
            return await cur.fetchone()

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[aiosqlite.Row]:
        async with self.conn.execute(sql, params) as cur:
            return list(await cur.fetchall())

    async def insert_numbered(
        self, table: str, guild_id: int, data: dict[str, Any], scope: Optional[dict[str, Any]] = None
    ) -> int:
        """Insert a row with a per-guild running number (#1, #2, ...). Returns that number.

        `scope` adds extra columns that the numbering is unique within (e.g. kind='song').
        Table and column names are internal constants, never user input.
        """
        scope = scope or {}
        async with self._lock:
            where = "guild_id=?" + "".join(f" AND {k}=?" for k in scope)
            async with self.conn.execute(
                f"SELECT COALESCE(MAX(num),0)+1 AS n FROM {table} WHERE {where}",
                (guild_id, *scope.values()),
            ) as cur:
                num = (await cur.fetchone())["n"]
            cols = {"guild_id": guild_id, "num": num, **scope, **data}
            names = ", ".join(cols)
            marks = ", ".join("?" for _ in cols)
            await self.conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(cols.values()))
            await self.conn.commit()
            return num

    # ---- per-guild settings -----------------------------------------
    async def get(self, guild_id: int, key: str, default: Optional[str] = None) -> Optional[str]:
        row = await self.fetchone("SELECT value FROM settings WHERE guild_id=? AND key=?", (guild_id, key))
        return row["value"] if row is not None and row["value"] is not None else default

    async def set(self, guild_id: int, key: str, value: Any) -> None:
        if value is None:
            await self.execute("DELETE FROM settings WHERE guild_id=? AND key=?", (guild_id, key))
            return
        if isinstance(value, bool):
            value = "1" if value else "0"
        await self.execute(
            "INSERT INTO settings (guild_id, key, value) VALUES (?,?,?) "
            "ON CONFLICT(guild_id, key) DO UPDATE SET value=excluded.value",
            (guild_id, key, str(value)),
        )

    async def get_int(self, guild_id: int, key: str, default: Optional[int] = None) -> Optional[int]:
        raw = await self.get(guild_id, key)
        try:
            return int(raw) if raw is not None else default
        except ValueError:
            return default

    async def get_bool(self, guild_id: int, key: str, default: bool = False) -> bool:
        raw = await self.get(guild_id, key)
        return default if raw is None else raw.lower() in _TRUE

    async def get_json(self, guild_id: int, key: str, default: Any = None) -> Any:
        raw = await self.get(guild_id, key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except ValueError:
            return default

    async def set_json(self, guild_id: int, key: str, value: Any) -> None:
        await self.set(guild_id, key, json.dumps(value))

    async def reset_prefix(self, guild_id: int, prefix: str) -> int:
        return await self.execute(
            "DELETE FROM settings WHERE guild_id=? AND key LIKE ?", (guild_id, prefix + "%")
        )
