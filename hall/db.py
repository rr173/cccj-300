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
                 CHECK (status IN ('draft', 'published', 'superseded', 'ended',
                                   'finished', 'closed', 'completed', 'cancelled')),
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

-- =====================================================================
-- 团体售票：场次、座位、保留、订单
-- =====================================================================

-- 一幕展演只对应一个售票场次（show_id 唯一）；场次各自管理座位。
CREATE TABLE IF NOT EXISTS ticket_session (
    session_id TEXT PRIMARY KEY,
    show_id    TEXT NOT NULL UNIQUE REFERENCES show(show_id),
    title      TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 固定座位布局：按区域 (zone)、排段 (row_section)、段内顺序 (ordinal) 标明。
-- 过道两侧是不同的排段，因此连续落座要求同一排段内 ordinal 连续。
-- blocked 是工作人员因设施问题持久封闭的座位；它是唯一持久化的"不可用"位，
-- 已出票座位由 order_seat 表达，保留不占用具体座位。
CREATE TABLE IF NOT EXISTS seat (
    session_id  TEXT NOT NULL REFERENCES ticket_session(session_id),
    seat_id     TEXT NOT NULL,
    zone        TEXT NOT NULL,
    row_section TEXT NOT NULL,
    ordinal     INTEGER NOT NULL,
    accessible  INTEGER NOT NULL DEFAULT 0,
    blocked     INTEGER NOT NULL DEFAULT 0,
    blocked_at  TEXT,
    PRIMARY KEY (session_id, seat_id),
    UNIQUE (session_id, zone, row_section, ordinal)
);

-- 保留：只承诺"能安排"，不承诺座号。到期后未出票即失效、不再占座。
CREATE TABLE IF NOT EXISTS hold (
    hold_id          TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL REFERENCES ticket_session(session_id),
    party_size       INTEGER NOT NULL,
    zones_json       TEXT NOT NULL,
    needs_accessible INTEGER NOT NULL DEFAULT 0,
    status           TEXT NOT NULL
                     CHECK (status IN ('held', 'ticketed', 'cancelled', 'expired')),
    created_at       TEXT NOT NULL,
    expires_at       TEXT NOT NULL
);

-- 订单：确认付款时为保留出票，座号一经出票不可挪动。
-- ticket_request_id / checkin_request_id 是成功请求号（唯一），用于幂等重试；
-- 只在成功时写入，被拒的请求不消耗请求号。
CREATE TABLE IF NOT EXISTS ticket_order (
    order_id           TEXT PRIMARY KEY,
    hold_id            TEXT NOT NULL UNIQUE REFERENCES hold(hold_id),
    session_id         TEXT NOT NULL REFERENCES ticket_session(session_id),
    party_size         INTEGER NOT NULL,
    status             TEXT NOT NULL
                       CHECK (status IN ('ticketed', 'cancelled', 'checked_in', 'exchanged')),
    seats_json         TEXT NOT NULL,
    ticket_request_id  TEXT UNIQUE,
    ticket_result_json TEXT,
    created_at         TEXT NOT NULL,
    cancelled_at       TEXT,
    checked_in_at      TEXT,
    checkin_request_id TEXT UNIQUE,
    checkin_result_json TEXT,
    checkin_entrance   TEXT,
    exchanged_at       TEXT,
    exchanged_from_order_id TEXT,
    exchanged_to_order_id   TEXT,
    exchange_root_order_id  TEXT,
    origin_exchange_request_id TEXT
);

-- 当前占用座位的订单座位。取消订单时删除这些行以释放座位；
-- (session_id, seat_id) 为主键保证一票一座、不会双重出票。
CREATE TABLE IF NOT EXISTS order_seat (
    order_id   TEXT NOT NULL REFERENCES ticket_order(order_id),
    session_id TEXT NOT NULL,
    seat_id    TEXT NOT NULL,
    PRIMARY KEY (session_id, seat_id)
);

-- 改签申请：一张当前有效团体票（一个订单/一团）最多一份 pending。
-- 申请只表达愿望，不写目的场次座位；accept_seq 是受理先后的持久全序。
CREATE TABLE IF NOT EXISTS exchange_request (
    exchange_request_id TEXT PRIMARY KEY,
    order_id            TEXT NOT NULL REFERENCES ticket_order(order_id),
    from_session_id     TEXT NOT NULL REFERENCES ticket_session(session_id),
    to_session_id       TEXT NOT NULL REFERENCES ticket_session(session_id),
    party_size          INTEGER NOT NULL,
    needs_accessible    INTEGER NOT NULL DEFAULT 0,
    status              TEXT NOT NULL
                        CHECK (status IN ('pending', 'withdrawn', 'settled', 'invalid')),
    accept_seq          INTEGER NOT NULL UNIQUE,
    client_request_id   TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    withdrawn_at        TEXT,
    processed_at        TEXT,
    invalid_reason      TEXT,
    settlement_id       TEXT,
    settlement_request_id TEXT,
    new_order_id        TEXT
);

-- 两场之间批量结算的幂等记录。request_id 是工作人员给出的结算请求号；
-- result_json 保存当时的完整结果，重启后可原样取回。
CREATE TABLE IF NOT EXISTS exchange_settlement (
    settlement_id      TEXT PRIMARY KEY,
    request_id         TEXT NOT NULL UNIQUE,
    session_a_id       TEXT NOT NULL,
    session_b_id       TEXT NOT NULL,
    request_ids_json   TEXT NOT NULL,
    fingerprint_json   TEXT NOT NULL,
    result_json        TEXT NOT NULL,
    created_at         TEXT NOT NULL
);

-- =====================================================================
-- 匿名在场人员与疏散清点
-- =====================================================================

-- 匿名个人：整团首次验票成功时，为订单里每位成员生成一个全馆稳定且不同的
-- label。不存姓名等任何实名信息。status='inside' 表示尚未登记离馆。
CREATE TABLE IF NOT EXISTS person (
    label           TEXT PRIMARY KEY,
    order_id        TEXT NOT NULL REFERENCES ticket_order(order_id),
    session_id      TEXT,
    member_index    INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'inside'
                    CHECK (status IN ('inside', 'departed')),
    created_at      TEXT NOT NULL,
    departed_at     TEXT,
    departure_kind  TEXT,
    departure_note  TEXT,
    UNIQUE(order_id, member_index)
);

-- “确认空馆”基线留痕。本功能从一次确认空馆开始使用，不补录历史验票。
CREATE TABLE IF NOT EXISTS hall_clearance (
    clearance_id INTEGER PRIMARY KEY AUTOINCREMENT,
    confirmed_at TEXT NOT NULL,
    cleared_persons INTEGER NOT NULL DEFAULT 0,
    note TEXT
);

-- 一次疏散清点。全馆同一时刻最多一个 status='open'（部分唯一索引）。
CREATE TABLE IF NOT EXISTS rollcall (
    rollcall_id        TEXT PRIMARY KEY,
    status             TEXT NOT NULL CHECK (status IN ('open', 'finished')),
    request_id         TEXT UNIQUE,
    title              TEXT,
    payload_json       TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    finished_at        TEXT,
    finish_request_id  TEXT,
    result_json        TEXT
);

-- 本次清点指定的集合点。point_id 可以由调用方给出，也可由服务生成。
CREATE TABLE IF NOT EXISTS rollcall_point (
    rollcall_id TEXT NOT NULL REFERENCES rollcall(rollcall_id),
    point_id    TEXT NOT NULL,
    seq_index   INTEGER NOT NULL,
    name        TEXT NOT NULL,
    final_no    INTEGER,
    declared_at TEXT,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (rollcall_id, point_id)
);

-- 开启当刻的应清点名单快照。之后离馆不改名单。
-- disposition: unreported（未报到）/ conflict（冲突待核对）/ confirmed（已确认）。
CREATE TABLE IF NOT EXISTS rollcall_person (
    rollcall_id            TEXT NOT NULL REFERENCES rollcall(rollcall_id),
    label                  TEXT NOT NULL,
    order_id               TEXT NOT NULL,
    member_index           INTEGER NOT NULL,
    disposition            TEXT NOT NULL DEFAULT 'unreported'
                           CHECK (disposition IN ('unreported', 'conflict', 'confirmed')),
    confirmed_point_id     TEXT,
    last_confirmed_point_id TEXT,
    confirmation_kind      TEXT,
    review_points_json     TEXT,
    candidate_points_json  TEXT,
    candidate_version      INTEGER NOT NULL DEFAULT 0,
    confirmed_at           TEXT,
    PRIMARY KEY (rollcall_id, label)
);

-- 集合点回传的“连续编号 + 标签”。同点同编号唯一：同编号同标签重传幂等，
-- 同编号换标签被拒绝。
CREATE TABLE IF NOT EXISTS rollcall_report (
    rollcall_id TEXT NOT NULL,
    point_id    TEXT NOT NULL,
    seq_no      INTEGER NOT NULL,
    label       TEXT NOT NULL,
    batch_ref   TEXT,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (rollcall_id, point_id, seq_no),
    FOREIGN KEY (rollcall_id, point_id)
        REFERENCES rollcall_point(rollcall_id, point_id)
);

CREATE INDEX IF NOT EXISTS idx_show_status ON show(status);
CREATE INDEX IF NOT EXISTS idx_prep_lookup
    ON prep_ack(show_id, screen_id, agent_id, binding_gen, selection_version);
CREATE INDEX IF NOT EXISTS idx_hold_session_status ON hold(session_id, status);
CREATE INDEX IF NOT EXISTS idx_order_session ON ticket_order(session_id);
CREATE INDEX IF NOT EXISTS idx_order_seat_order ON order_seat(order_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_exchange_one_pending
    ON exchange_request(order_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_exchange_status_seq
    ON exchange_request(status, accept_seq);
CREATE INDEX IF NOT EXISTS idx_exchange_from_session
    ON exchange_request(from_session_id, status);
CREATE INDEX IF NOT EXISTS idx_exchange_to_session
    ON exchange_request(to_session_id, status);
CREATE INDEX IF NOT EXISTS idx_exchange_order
    ON exchange_request(order_id, status);

CREATE INDEX IF NOT EXISTS idx_person_status ON person(status);
CREATE INDEX IF NOT EXISTS idx_person_order ON person(order_id);
CREATE INDEX IF NOT EXISTS idx_rollcall_status ON rollcall(status);
CREATE INDEX IF NOT EXISTS idx_rollcall_report_label
    ON rollcall_report(rollcall_id, label);
CREATE INDEX IF NOT EXISTS idx_rollcall_report_point_label
    ON rollcall_report(rollcall_id, point_id, label);
-- 全馆同一时间只能有一次清点：所有 open 行在该索引里的键都是 'open'。
CREATE UNIQUE INDEX IF NOT EXISTS idx_rollcall_one_open
    ON rollcall(status) WHERE status = 'open';
"""

META_DEFAULTS = {
    "config_version": "0",
    "next_show_sequence": "1",
    "selection_serial": "0",
    "exchange_request_serial": "0",
}


def format_dt(value: datetime) -> str:
    """固定长度、可按字典序比较的 UTC 时间戳（毫秒精度 + Z）。"""
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def utc_now() -> str:
    return format_dt(utc_now_dt())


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
        self._migrate_columns()
        # 迁移可能重建/补建表后，再次确保索引存在。
        self._conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_show_status ON show(status);
            CREATE INDEX IF NOT EXISTS idx_prep_lookup
                ON prep_ack(show_id, screen_id, agent_id, binding_gen, selection_version);
            CREATE INDEX IF NOT EXISTS idx_hold_session_status ON hold(session_id, status);
            CREATE INDEX IF NOT EXISTS idx_order_session ON ticket_order(session_id);
            CREATE INDEX IF NOT EXISTS idx_order_seat_order ON order_seat(order_id);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_exchange_one_pending
                ON exchange_request(order_id) WHERE status = 'pending';
            """
        )
        with self.tx() as c:
            for key, value in META_DEFAULTS.items():
                c.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)", (key, value)
                )

    def _migrate_columns(self) -> None:
        """给早期版本的 ticket_order 补充改签血缘列。

        新库的 CREATE TABLE 已包含这些列；这里只处理旧 SQLite 文件。状态
        CHECK 的扩展在全新建库时生效，测试与本地演示均使用新库。
        """
        existing = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(ticket_order)").fetchall()
        }
        additions = {
            "exchanged_at": "TEXT",
            "exchanged_from_order_id": "TEXT",
            "exchanged_to_order_id": "TEXT",
            "exchange_root_order_id": "TEXT",
            "origin_exchange_request_id": "TEXT",
        }
        for name, declaration in additions.items():
            if name not in existing:
                self._conn.execute(
                    f"ALTER TABLE ticket_order ADD COLUMN {name} {declaration}"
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
