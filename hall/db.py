"""SQLite 持久层：连接、事务与表结构。"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent (
    agent_id   TEXT PRIMARY KEY,
    label      TEXT NOT NULL,
    token_salt TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    revoked    INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_seen_at TEXT
);

CREATE TABLE IF NOT EXISTS screen (
    screen_id    TEXT PRIMARY KEY,
    label        TEXT NOT NULL,
    agent_id     TEXT NOT NULL REFERENCES agent(agent_id),
    binding_gen  INTEGER NOT NULL,
    rebind_count INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS show (
    show_id      TEXT PRIMARY KEY,
    title        TEXT NOT NULL,
    status       TEXT NOT NULL
                 CHECK (status IN ('draft', 'published', 'superseded', 'cancelled')),
    sequence_no  INTEGER NOT NULL,
    created_at   TEXT NOT NULL,
    published_at TEXT,
    cutover_id   INTEGER
);

-- 草稿里"每个屏位选哪个素材"。selection_version 每次真正改动都递增，
-- 因此甲→乙→甲 会得到新版本，旧预载回执自动失效。
CREATE TABLE IF NOT EXISTS selection (
    show_id          TEXT NOT NULL REFERENCES show(show_id),
    screen_id        TEXT NOT NULL REFERENCES screen(screen_id),
    asset_id         TEXT NOT NULL,
    selection_version INTEGER NOT NULL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (show_id, screen_id)
);

-- 预载回执：只证明"这个绑定代次的代理已把这一版素材备好"。
CREATE TABLE IF NOT EXISTS prep_ack (
    show_id          TEXT NOT NULL,
    screen_id        TEXT NOT NULL,
    agent_id         TEXT NOT NULL,
    binding_gen      INTEGER NOT NULL,
    selection_version INTEGER NOT NULL,
    asset_id         TEXT NOT NULL,
    acked_at         TEXT NOT NULL,
    PRIMARY KEY (show_id, screen_id, binding_gen, selection_version)
);

-- 正式已发布配置：全场每个屏位当前"应该"显示什么。
CREATE TABLE IF NOT EXISTS live_config (
    screen_id     TEXT PRIMARY KEY REFERENCES screen(screen_id),
    asset_id      TEXT NOT NULL,
    show_id       TEXT NOT NULL,
    cutover_id    INTEGER NOT NULL,
    config_version INTEGER NOT NULL,
    published_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cutover (
    cutover_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    show_id        TEXT NOT NULL UNIQUE REFERENCES show(show_id),
    config_version INTEGER NOT NULL UNIQUE,
    created_at     TEXT NOT NULL,
    actor          TEXT NOT NULL,
    plan_json      TEXT NOT NULL
);

-- 实际显示回执：只证明"该绑定代次的代理已把该正式版本真正显示出来"。
CREATE TABLE IF NOT EXISTS applied_ack (
    config_version INTEGER NOT NULL,
    screen_id      TEXT NOT NULL,
    agent_id       TEXT NOT NULL,
    binding_gen    INTEGER NOT NULL,
    asset_id       TEXT NOT NULL,
    acked_at       TEXT NOT NULL,
    PRIMARY KEY (config_version, screen_id)
);

-- 被拒绝的迟到/错绑定/过期回执，保留取证，但绝不参与状态计算。
CREATE TABLE IF NOT EXISTS stale_ack (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    screen_id   TEXT NOT NULL,
    agent_id    TEXT NOT NULL,
    binding_gen INTEGER NOT NULL,
    reference   TEXT NOT NULL,
    reason      TEXT NOT NULL,
    received_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_show_status ON show(status);
CREATE INDEX IF NOT EXISTS idx_prep_lookup
    ON prep_ack(show_id, screen_id, agent_id, binding_gen, selection_version);
"""

META_DEFAULTS = {
    "config_version": "0",
    "next_show_sequence": "1",
    "selection_serial": "0",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Database:
    """单连接 + 可重入锁。所有业务写入都在 BEGIN IMMEDIATE 事务里。"""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.path, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(SCHEMA)
        with self.tx() as c:
            for key, value in META_DEFAULTS.items():
                c.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)", (key, value)
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """一致性读：同样串行化，避免读到事务中间态。"""
        with self._lock:
            yield self._conn

    def meta(self, c: sqlite3.Connection, key: str) -> str:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row is None:
            raise KeyError(key)
        return str(row["value"])

    def set_meta(self, c: sqlite3.Connection, key: str, value: str) -> None:
        c.execute("UPDATE meta SET value=? WHERE key=?", (value, key))

    def next_serial(self, c: sqlite3.Connection, key: str = "selection_serial") -> int:
        value = int(self.meta(c, key)) + 1
        self.set_meta(c, key, str(value))
        return value
