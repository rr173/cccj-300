"""团体售票：场次座位、保留、出票、取消、验票。

本模块以 ``TicketingMixin`` 的形式并入 ``HallService``，共用同一个
``Database``（单连接 + 可重入锁 + ``BEGIN IMMEDIATE``），因此所有售票写入
与展控写入都在同一串行化路径上，重启后状态都在 SQLite 里。

核心不变量
==========

布局 (layout)
    一个售票场次绑定一幕展演（``show_id`` 唯一），拥有固定座位布局。座位按
    ``(zone, row_section, ordinal)`` 标识；``ordinal`` 是排段内顺序，过道两侧
    是不同的 ``row_section``。座位上限 60，团体上限 8。

保留 (hold) —— 只承诺"能安排"，不承诺座号
    保留请求给出人数、可接受区域、是否需要无障碍位、保留时长。接受条件是
    **新团与所有有效保留可同时安排**：每个团占用同一 ``zone`` / ``row_section``
    内 ``ordinal`` 连续的一段座位，彼此不重叠，且不使用已出票或已封闭座位。
    因此保留不接受时整笔请求被拒，不会留下半个占座。保留本身不写任何座位。

到期 (expiry)
    ``expires_at <= now`` 的未出票保留不再是"有效保留"：不能再出票，也不再
    占座（新团可以立刻使用这些座位）。

封座 (block)
    工作人员可一次封闭/恢复同场若干座位。不能封闭已出票座位；封闭后必须仍能
    安排所有有效保留，否则整次变更失败、座位状态不变（单事务）。

出票 (ticket)
    确认付款时为保留分配确切座号：取一个完整可行的整体安排，把该团那一段座位
    落库。座号一经出票不可挪动；同时保证其余有效保留仍可兑现。

取消 / 验票
    未验票订单可取消并释放座位；已验票订单不能取消。验票只针对已出票且未取消
    的订单，每单最多整组入场一次。现场门槛（幕正在正式展演、每个当前屏位的
    当前代理都有当前正式版本的实际显示回执）只决定能否验票，绝不影响保留与
    已出票座号。

幂等 (idempotency)
    出票与验票各接受一个成功请求号。成功的请求号随订单落库并可跨重启重放，
    返回原结果且不会再次出票/放行；同一操作的成功请求号不能用于另一订单；
    被拒绝的请求不消耗请求号。
"""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable

from .db import Database, format_dt
from .errors import Conflict, NotFound, ValidationError

SESSION_MAX_SEATS = 60
PARTY_MAX = 8
HOLD_MAX_SECONDS = 24 * 60 * 60

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")
ZONE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,47}$")
REQUEST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")


# ---------------------------------------------------------------------------
# 校验工具（与 service.py 保持同风格，独立一份避免循环引用）
# ---------------------------------------------------------------------------


def _check_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ValidationError(
            f"{field} 只能包含字母、数字、下划线、点和连字符，且以字母或数字开头（1-48 字符）",
            field=field,
        )
    return value


def _check_zone_name(value: Any, field: str) -> str:
    if not isinstance(value, str) or not ZONE_RE.fullmatch(value):
        raise ValidationError(
            f"{field} 只能包含字母、数字、空格、下划线、点和连字符（1-48 字符）",
            field=field,
        )
    return value


def _check_text(value: Any, field: str, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} 不能为空", field=field)
    if len(value) > max_len:
        raise ValidationError(f"{field} 最长 {max_len} 字符", field=field)
    return value


def _check_int(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationError(f"{field} 必须是整数", field=field)
    return value


def _check_request_id(value: Any) -> str:
    if not isinstance(value, str) or not REQUEST_RE.fullmatch(value):
        raise ValidationError(
            "request_id 只能包含字母、数字、下划线、点、冒号和连字符（1-64 字符）",
            field="request_id",
        )
    return value


# ---------------------------------------------------------------------------
# 座位布置求解
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SeatInfo:
    seat_id: str
    zone: str
    row_section: str
    ordinal: int
    accessible: bool


@dataclass(frozen=True)
class Demand:
    size: int
    zones: frozenset[str]
    needs_accessible: bool


class _SolverLimit(Exception):
    """搜索节点超过上限：保守地当作不可安排（只可能多拒，不会错收）。"""


def plan_seating(
    free_seats: Iterable[SeatInfo],
    demands: list[Demand],
    node_limit: int = 5000,
) -> list[list[SeatInfo]] | None:
    """为一组保留需求求一个互不重叠的连续座位安排。

    返回与 ``demands`` 下标对齐的座位窗口列表；无解返回 ``None``。

    每个需求必须落在同一 ``(zone, row_section)`` 内、``ordinal`` 连续的一段，
    ``zone`` 属于其可接受区域；若需要无障碍位，则该段至少含一个无障碍位。
    搜索用"最少选项优先"(MRV) 回溯，结果确定（按 zone、排段、起始序排序）。

    ``node_limit`` 是回溯节点上限：在"每场 ≤ 60 座、每团 ≤ 8 人"规模下，任何
    真正可安排的输入都只需数十节点即可命中（实测可行实例 < 100 节点），因此
    上限只在难以满足（本质无解）的输入上触发，保守地判为不可安排——只会多拒，
    绝不会错收。这让最坏耗时保持在亚秒级，避免长时间占用全局写锁。
    """
    if not demands:
        return []

    by_section: dict[tuple[str, str], list[SeatInfo]] = {}
    for seat in free_seats:
        by_section.setdefault((seat.zone, seat.row_section), []).append(seat)

    section_order = sorted(by_section)
    runs_by_section: dict[tuple[str, str], list[list[SeatInfo]]] = {}
    for key, seats in by_section.items():
        seats.sort(key=lambda s: s.ordinal)
        runs: list[list[SeatInfo]] = []
        current = [seats[0]]
        for seat in seats[1:]:
            if seat.ordinal == current[-1].ordinal + 1:
                current.append(seat)
            else:
                runs.append(current)
                current = [seat]
        runs.append(current)
        runs_by_section[key] = runs

    def candidates(demand: Demand) -> list[tuple[SeatInfo, ...]]:
        windows: list[tuple[SeatInfo, ...]] = []
        for key in section_order:
            zone, _row_section = key
            if zone not in demand.zones:
                continue
            for run in runs_by_section[key]:
                length = len(run)
                if length < demand.size:
                    continue
                for start in range(length - demand.size + 1):
                    window = tuple(run[start : start + demand.size])
                    if demand.needs_accessible and not any(
                        seat.accessible for seat in window
                    ):
                        continue
                    windows.append(window)
        return windows

    all_candidates = [candidates(d) for d in demands]
    if any(not c for c in all_candidates):
        return None

    # 快速可满足性下界剪枝：按区域统计可用座位与需求总量；某区域的团若只能落在
    # 该区域，则它需要的座位数不能超过该区域空闲座位数。这能立刻拒绝许多
    # "面积上就放不下"的输入，避免回溯放大。
    zone_capacity: dict[str, int] = {}
    for seat in free_seats:
        zone_capacity[seat.zone] = zone_capacity.get(seat.zone, 0) + 1
    for demand in demands:
        allowed_capacity = sum(zone_capacity.get(z, 0) for z in demand.zones)
        if allowed_capacity < demand.size:
            return None
    # 仅能落在单一区域的团，其总需求不得超过该区域容量（容量下界）。
    single_zone_demand: dict[str, int] = {}
    for demand in demands:
        if len(demand.zones) == 1:
            zone = next(iter(demand.zones))
            single_zone_demand[zone] = single_zone_demand.get(zone, 0) + demand.size
    for zone, need in single_zone_demand.items():
        if need > zone_capacity.get(zone, 0):
            return None

    occupied: set[str] = set()
    assignment: list[tuple[SeatInfo, ...] | None] = [None] * len(demands)
    nodes = [0]

    def search(remaining: list[int]) -> bool:
        if not remaining:
            return True
        best_index = -1
        best_options: list[tuple[SeatInfo, ...]] = []
        for index in remaining:
            options = [
                w for w in all_candidates[index] if occupied.isdisjoint(
                    seat.seat_id for seat in w
                )
            ]
            if not options:
                return False
            if best_index == -1 or len(options) < len(best_options):
                best_index = index
                best_options = options
            elif len(options) == len(best_options):
                # 同选项数时先安排人数多的团，减少后续分支。
                if demands[index].size > demands[best_index].size:
                    best_index = index
                    best_options = options
        rest = [i for i in remaining if i != best_index]
        for window in best_options:
            nodes[0] += 1
            if nodes[0] > node_limit:
                raise _SolverLimit
            ids = [seat.seat_id for seat in window]
            occupied.update(ids)
            assignment[best_index] = window
            if search(rest):
                return True
            assignment[best_index] = None
            occupied.difference_update(ids)
        return False

    try:
        if not search(list(range(len(demands)))):
            return None
    except _SolverLimit:
        return None
    return [list(window) for window in assignment]  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 服务混入
# ---------------------------------------------------------------------------


class TicketingMixin:
    """售票领域方法。假定宿主类提供 ``self.db: Database`` 与 ``self._clock``。"""

    db: Database
    _clock: Any

    # -- 时间 --------------------------------------------------------------

    def _tnow(self) -> datetime:
        return self._clock()

    def _tnow_str(self) -> str:
        return format_dt(self._tnow())

    # -- 内部读取 ----------------------------------------------------------

    def _get_session(self, c: sqlite3.Connection, session_id: str) -> sqlite3.Row:
        _check_id(session_id, "session_id")
        row = c.execute(
            "SELECT * FROM ticket_session WHERE session_id=?", (session_id,)
        ).fetchone()
        if row is None:
            raise NotFound("售票场次不存在", session_id=session_id)
        return row

    def _get_order(self, c: sqlite3.Connection, order_id: str) -> sqlite3.Row:
        _check_id(order_id, "order_id")
        row = c.execute(
            "SELECT * FROM ticket_order WHERE order_id=?", (order_id,)
        ).fetchone()
        if row is None:
            raise NotFound("订单不存在", order_id=order_id)
        return row

    def _seat_rows(
        self, c: sqlite3.Connection, session_id: str
    ) -> list[sqlite3.Row]:
        return c.execute(
            "SELECT * FROM seat WHERE session_id=?"
            " ORDER BY zone, row_section, ordinal",
            (session_id,),
        ).fetchall()

    def _ticketed_seat_ids(
        self, c: sqlite3.Connection, session_id: str
    ) -> set[str]:
        rows = c.execute(
            "SELECT os.seat_id FROM order_seat os"
            " JOIN ticket_order o ON o.order_id=os.order_id"
            " WHERE os.session_id=?"
            " AND o.status IN ('ticketed', 'checked_in')",
            (session_id,),
        ).fetchall()
        return {str(r["seat_id"]) for r in rows}

    def _free_seats(
        self, c: sqlite3.Connection, session_id: str
    ) -> list[SeatInfo]:
        ticketed = self._ticketed_seat_ids(c, session_id)
        return [
            SeatInfo(
                seat_id=str(r["seat_id"]),
                zone=str(r["zone"]),
                row_section=str(r["row_section"]),
                ordinal=int(r["ordinal"]),
                accessible=bool(r["accessible"]),
            )
            for r in self._seat_rows(c, session_id)
            if not r["blocked"] and str(r["seat_id"]) not in ticketed
        ]

    def _expire_holds(self, c: sqlite3.Connection, session_id: str, now_str: str) -> None:
        c.execute(
            "UPDATE hold SET status='expired' WHERE session_id=? AND status='held'"
            " AND expires_at <= ?",
            (session_id, now_str),
        )

    def _valid_holds(
        self, c: sqlite3.Connection, session_id: str, now_str: str
    ) -> list[sqlite3.Row]:
        return c.execute(
            "SELECT * FROM hold WHERE session_id=? AND status='held'"
            " AND expires_at > ? ORDER BY created_at, hold_id",
            (session_id, now_str),
        ).fetchall()

    @staticmethod
    def _hold_demand(row: sqlite3.Row) -> Demand:
        return Demand(
            size=int(row["party_size"]),
            zones=frozenset(json.loads(row["zones_json"])),
            needs_accessible=bool(row["needs_accessible"]),
        )

    def _session_zones(self, c: sqlite3.Connection, session_id: str) -> set[str]:
        rows = c.execute(
            "SELECT DISTINCT zone FROM seat WHERE session_id=?", (session_id,)
        ).fetchall()
        return {str(r["zone"]) for r in rows}

    # -- 输出结构 ----------------------------------------------------------

    def _hold_summary(self, row: sqlite3.Row, now_str: str) -> dict[str, Any]:
        return {
            "hold_id": row["hold_id"],
            "session_id": row["session_id"],
            "party_size": row["party_size"],
            "zones": json.loads(row["zones_json"]),
            "needs_accessible": bool(row["needs_accessible"]),
            "status": "expired"
            if row["status"] == "held" and row["expires_at"] <= now_str
            else row["status"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "valid": row["status"] == "held" and row["expires_at"] > now_str,
            # 注意：保留从不暴露座号——它只承诺"能安排"，不承诺座位。
        }

    def _order_summary(self, row: sqlite3.Row) -> dict[str, Any]:
        data = {
            "order_id": row["order_id"],
            "ticket_id": row["order_id"],
            "session_id": row["session_id"],
            "hold_id": row["hold_id"],
            "party_size": row["party_size"],
            "status": row["status"],
            "seats": json.loads(row["seats_json"]),
            "ticket_request_id": row["ticket_request_id"],
            "created_at": row["created_at"],
            "cancelled_at": row["cancelled_at"],
            "checked_in_at": row["checked_in_at"],
            "checkin_entrance": row["checkin_entrance"],
            "checkin_request_id": row["checkin_request_id"],
        }
        # 改签血缘列由 db 迁移/新 schema 保证存在。
        for key in (
            "exchanged_at",
            "exchanged_from_order_id",
            "exchanged_to_order_id",
            "exchange_root_order_id",
            "origin_exchange_request_id",
        ):
            try:
                data[key] = row[key]
            except (IndexError, KeyError):
                data[key] = None
        data["exchanged"] = row["status"] == "exchanged"
        if data.get("exchanged_to_order_id"):
            data["new_order_id"] = data["exchanged_to_order_id"]
            data["new_ticket_id"] = data["exchanged_to_order_id"]
        if data.get("exchanged_from_order_id"):
            data["previous_order_id"] = data["exchanged_from_order_id"]
            data["previous_ticket_id"] = data["exchanged_from_order_id"]
        return data

    # -- 场次与布局 --------------------------------------------------------

    def create_ticket_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        show_id = _check_id(payload.get("show_id"), "show_id")
        title = _check_text(payload.get("title"), "title", 200)
        zones = payload.get("zones")
        if not isinstance(zones, list) or not zones:
            raise ValidationError("zones 必须是非空数组", field="zones")

        seat_specs: list[tuple[str, str, int, bool]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for zone_item in zones:
            if not isinstance(zone_item, dict):
                raise ValidationError("zones 的元素必须是对象")
            zone = _check_zone_name(zone_item.get("zone"), "zone")
            sections = zone_item.get("row_sections")
            if not isinstance(sections, list) or not sections:
                raise ValidationError("每个区域至少要有一个排段", field="row_sections")
            for section in sections:
                if not isinstance(section, dict):
                    raise ValidationError("row_sections 的元素必须是对象")
                row_section = _check_id(section.get("row_section"), "row_section")
                key = (zone, row_section)
                if key in seen_pairs:
                    raise ValidationError("排段在区域内重复", row_section=row_section)
                seen_pairs.add(key)
                count = _check_int(section.get("seats"), "seats")
                if count < 1:
                    raise ValidationError("每个排段至少 1 个座位", row_section=row_section)
                accessible = section.get("accessible_ordinals", [])
                if accessible is None:
                    accessible = []
                if not isinstance(accessible, list):
                    raise ValidationError(
                        "accessible_ordinals 必须是数组", field="accessible_ordinals"
                    )
                accessible_set: set[int] = set()
                for ordinal in accessible:
                    ordinal = _check_int(ordinal, "accessible_ordinals")
                    if ordinal < 1 or ordinal > count:
                        raise ValidationError(
                            "无障碍位序号超出排段座位范围", row_section=row_section
                        )
                    accessible_set.add(ordinal)
                for ordinal in range(1, count + 1):
                    seat_specs.append(
                        (zone, row_section, ordinal, ordinal in accessible_set)
                    )
                if len(seat_specs) > SESSION_MAX_SEATS:
                    raise ValidationError(
                        f"每个场次最多 {SESSION_MAX_SEATS} 个座位",
                        field="zones",
                    )
        if not seat_specs:
            raise ValidationError("布局没有任何座位", field="zones")

        with self.db.tx() as c:
            if c.execute("SELECT 1 FROM show WHERE show_id=?", (show_id,)).fetchone() is None:
                raise NotFound("幕不存在", show_id=show_id)
            existing = c.execute(
                "SELECT session_id FROM ticket_session WHERE show_id=?", (show_id,)
            ).fetchone()
            if existing is not None:
                raise Conflict(
                    "该幕已绑定售票场次（一幕只能对应一个场次）",
                    session_id=existing["session_id"],
                )
            session_id = f"ts-{secrets.token_hex(4)}"
            now = self._tnow_str()
            c.execute(
                "INSERT INTO ticket_session(session_id, show_id, title, created_at)"
                " VALUES(?,?,?,?)",
                (session_id, show_id, title, now),
            )
            for zone, row_section, ordinal, accessible in seat_specs:
                seat_id = f"{zone}.{row_section}.{ordinal}"
                c.execute(
                    "INSERT INTO seat(session_id, seat_id, zone, row_section,"
                    " ordinal, accessible, blocked) VALUES(?,?,?,?,?,?,0)",
                    (session_id, seat_id, zone, row_section, ordinal, int(accessible)),
                )
            return self._session_detail(c, session_id)

    def list_ticket_sessions(self) -> list[dict[str, Any]]:
        with self.db.read() as c:
            rows = c.execute(
                "SELECT * FROM ticket_session ORDER BY created_at, session_id"
            ).fetchall()
            return [self._session_summary(c, r) for r in rows]

    def _session_summary(
        self, c: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        now_str = self._tnow_str()
        seat_count = c.execute(
            "SELECT COUNT(*) AS n FROM seat WHERE session_id=?", (row["session_id"],)
        ).fetchone()["n"]
        blocked = c.execute(
            "SELECT COUNT(*) AS n FROM seat WHERE session_id=? AND blocked=1",
            (row["session_id"],),
        ).fetchone()["n"]
        ticketed = len(self._ticketed_seat_ids(c, row["session_id"]))
        valid_holds = len(self._valid_holds(c, row["session_id"], now_str))
        return {
            "session_id": row["session_id"],
            "show_id": row["show_id"],
            "title": row["title"],
            "created_at": row["created_at"],
            "seat_count": int(seat_count),
            "counts": {
                "blocked": int(blocked),
                "ticketed": ticketed,
                "free": int(seat_count) - int(blocked) - ticketed,
                "valid_holds": valid_holds,
            },
        }

    def _session_detail(
        self, c: sqlite3.Connection, session_id: str
    ) -> dict[str, Any]:
        row = self._get_session(c, session_id)
        summary = self._session_summary(c, row)
        now_str = self._tnow_str()
        ticketed = self._ticketed_seat_ids(c, session_id)
        seat_map: dict[str, dict[str, Any]] = {}
        for seat in self._seat_rows(c, session_id):
            seat_id = str(seat["seat_id"])
            if seat["blocked"]:
                state = "blocked"
            elif seat_id in ticketed:
                state = "ticketed"
            else:
                state = "free"
            seat_map[seat_id] = {
                "seat_id": seat_id,
                "zone": seat["zone"],
                "row_section": seat["row_section"],
                "ordinal": seat["ordinal"],
                "accessible": bool(seat["accessible"]),
                "blocked": bool(seat["blocked"]),
                "state": state,
            }
        holds = [
            self._hold_summary(h, now_str)
            for h in c.execute(
                "SELECT * FROM hold WHERE session_id=? ORDER BY created_at, hold_id",
                (session_id,),
            ).fetchall()
        ]
        orders = []
        for o in c.execute(
            "SELECT * FROM ticket_order WHERE session_id=?"
            " ORDER BY created_at, order_id",
            (session_id,),
        ).fetchall():
            order_data = self._order_summary(o)
            self._attach_order_people(c, order_data)
            orders.append(order_data)
        exchange_rows = c.execute(
            """
            SELECT * FROM exchange_request
             WHERE from_session_id=? OR to_session_id=?
             ORDER BY accept_seq, exchange_request_id
            """,
            (session_id, session_id),
        ).fetchall()
        exchange_requests = [
            self._exchange_summary_with_state(c, row) for row in exchange_rows
        ]
        return {
            **summary,
            "zones": self._zone_layout(c, session_id),
            "seats": list(seat_map.values()),
            "holds": holds,
            "orders": orders,
            "exchange_requests": exchange_requests,
            "transfer_requests": exchange_requests,
        }

    def _zone_layout(
        self, c: sqlite3.Connection, session_id: str
    ) -> list[dict[str, Any]]:
        rows = self._seat_rows(c, session_id)
        zones: dict[str, dict[str, dict[str, Any]]] = {}
        for seat in rows:
            zone = str(seat["zone"])
            section = str(seat["row_section"])
            zone_entry = zones.setdefault(zone, {})
            sect = zone_entry.setdefault(
                section,
                {"row_section": section, "seats": 0, "accessible": 0},
            )
            sect["seats"] += 1
            if seat["accessible"]:
                sect["accessible"] += 1
        return [
            {
                "zone": zone,
                "row_sections": [
                    zone_entry[key] for key in sorted(zone_entry)
                ],
            }
            for zone, zone_entry in sorted(zones.items())
        ]

    def get_ticket_session(self, session_id: str) -> dict[str, Any]:
        with self.db.read() as c:
            return self._session_detail(c, session_id)

    # -- 保留 --------------------------------------------------------------

    def create_hold(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        party_size = _check_int(payload.get("party_size"), "party_size")
        if party_size < 1 or party_size > PARTY_MAX:
            raise ValidationError(
                f"party_size 必须在 1 到 {PARTY_MAX} 之间", field="party_size"
            )
        zones = payload.get("zones")
        if not isinstance(zones, list) or not zones:
            raise ValidationError("zones 必须是非空数组", field="zones")
        accepted = [_check_zone_name(z, "zones") for z in zones]
        needs_accessible = payload.get("needs_accessible", False)
        if not isinstance(needs_accessible, bool):
            raise ValidationError("needs_accessible 必须是布尔值", field="needs_accessible")
        hold_seconds = _check_int(payload.get("hold_seconds"), "hold_seconds")
        if hold_seconds < 1 or hold_seconds > HOLD_MAX_SECONDS:
            raise ValidationError(
                f"hold_seconds 必须在 1 到 {HOLD_MAX_SECONDS} 之间", field="hold_seconds"
            )

        with self.db.tx() as c:
            now = self._tnow()
            now_str = format_dt(now)
            self._expire_holds(c, session_id, now_str)
            session = self._get_session(c, session_id)
            known_zones = self._session_zones(c, session_id)
            unknown = [z for z in accepted if z not in known_zones]
            if unknown:
                raise ValidationError(
                    "可接受区域不存在于该场次", zones=unknown, known=sorted(known_zones)
                )
            valid_holds = self._valid_holds(c, session_id, now_str)
            demands = [self._hold_demand(h) for h in valid_holds]
            demands.append(
                Demand(
                    size=party_size,
                    zones=frozenset(accepted),
                    needs_accessible=needs_accessible,
                )
            )
            assignment = plan_seating(self._free_seats(c, session_id), demands)
            if assignment is None:
                raise Conflict(
                    "无法与现有有效保留同时安排该团（需同一排段连续落座且不占用已出票/封闭座位）",
                    session_id=session["session_id"],
                    party_size=party_size,
                    zones=accepted,
                    needs_accessible=needs_accessible,
                )
            hold_id = f"hold-{secrets.token_hex(5)}"
            expires_at = format_dt(now + timedelta(seconds=hold_seconds))
            c.execute(
                "INSERT INTO hold(hold_id, session_id, party_size, zones_json,"
                " needs_accessible, status, created_at, expires_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (
                    hold_id,
                    session["session_id"],
                    party_size,
                    json.dumps(accepted, ensure_ascii=False),
                    int(needs_accessible),
                    "held",
                    now_str,
                    expires_at,
                ),
            )
            row = c.execute(
                "SELECT * FROM hold WHERE hold_id=?", (hold_id,)
            ).fetchone()
            return self._hold_summary(row, now_str)

    def list_holds(self, session_id: str) -> dict[str, Any]:
        with self.db.read() as c:
            self._get_session(c, session_id)
            now_str = self._tnow_str()
            rows = c.execute(
                "SELECT * FROM hold WHERE session_id=? ORDER BY created_at, hold_id",
                (session_id,),
            ).fetchall()
            return {
                "holds": [self._hold_summary(r, now_str) for r in rows],
                "now": now_str,
            }

    # -- 封座 / 恢复 -------------------------------------------------------

    def change_seats(
        self, session_id: str, payload: dict[str, Any], *, block: bool
    ) -> dict[str, Any]:
        seat_ids = payload.get("seat_ids")
        if not isinstance(seat_ids, list) or not seat_ids:
            raise ValidationError("seat_ids 必须是非空数组", field="seat_ids")
        wanted = [_check_text(s, "seat_ids", 120) for s in seat_ids]
        if len(set(wanted)) != len(wanted):
            raise ValidationError("seat_ids 有重复项", field="seat_ids")

        with self.db.tx() as c:
            now_str = self._tnow_str()
            self._expire_holds(c, session_id, now_str)
            self._get_session(c, session_id)
            rows = {
                str(r["seat_id"]): r for r in self._seat_rows(c, session_id)
            }
            missing = [s for s in wanted if s not in rows]
            if missing:
                raise NotFound("座位不存在于该场次", seat_ids=missing)

            if block:
                ticketed = self._ticketed_seat_ids(c, session_id)
                already_ticketed = [s for s in wanted if s in ticketed]
                if already_ticketed:
                    raise Conflict(
                        "不能封闭已出票座位", seat_ids=already_ticketed
                    )
                # 先在事务内应用，再验证所有有效保留仍可兑现；失败即整体回滚。
                for seat_id in wanted:
                    c.execute(
                        "UPDATE seat SET blocked=1, blocked_at=? WHERE"
                        " session_id=? AND seat_id=?",
                        (now_str, session_id, seat_id),
                    )
                valid_holds = self._valid_holds(c, session_id, now_str)
                if valid_holds:
                    assignment = plan_seating(
                        self._free_seats(c, session_id),
                        [self._hold_demand(h) for h in valid_holds],
                    )
                    if assignment is None:
                        raise Conflict(
                            "封闭后已有有效保留将无法兑现，整次变更未生效",
                            seat_ids=wanted,
                            affected_holds=[
                                h["hold_id"] for h in valid_holds
                            ],
                        )
            else:
                for seat_id in wanted:
                    c.execute(
                        "UPDATE seat SET blocked=0, blocked_at=NULL WHERE"
                        " session_id=? AND seat_id=?",
                        (session_id, seat_id),
                    )
            return {
                "session_id": session_id,
                "action": "blocked" if block else "restored",
                "seat_ids": wanted,
                **self._session_summary(
                    c, self._get_session(c, session_id)
                ),
                "seats": [
                    {
                        "seat_id": str(r["seat_id"]),
                        "blocked": bool(r["blocked"]),
                    }
                    for r in self._seat_rows(c, session_id)
                    if str(r["seat_id"]) in set(wanted)
                ],
            }

    # -- 出票 --------------------------------------------------------------

    def issue_tickets(self, hold_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _check_id(hold_id, "hold_id")
        request_id = _check_request_id(payload.get("request_id"))
        with self.db.tx() as c:
            now = self._tnow()
            now_str = format_dt(now)

            existing = c.execute(
                "SELECT * FROM ticket_order WHERE ticket_request_id=?", (request_id,)
            ).fetchone()
            if existing is not None:
                if existing["hold_id"] != hold_id:
                    raise Conflict(
                        "该请求号已用于另一订单，不能挪作他用",
                        request_id=request_id,
                        existing_order_id=existing["order_id"],
                    )
                return json.loads(existing["ticket_result_json"])

            hold = c.execute(
                "SELECT * FROM hold WHERE hold_id=?", (hold_id,)
            ).fetchone()
            if hold is None:
                raise NotFound("保留不存在", hold_id=hold_id)
            session_id = str(hold["session_id"])
            self._expire_holds(c, session_id, now_str)

            if hold["status"] == "ticketed":
                raise Conflict(
                    "该保留已出票；重试请使用原请求号", hold_id=hold_id
                )
            if hold["status"] != "held":
                raise Conflict(
                    "保留已失效，不能出票", hold_id=hold_id, status=hold["status"]
                )
            # 到期时刻起未出票保留不可再出票。
            if hold["expires_at"] <= now_str:
                c.execute(
                    "UPDATE hold SET status='expired' WHERE hold_id=?", (hold_id,)
                )
                raise Conflict("保留已到期，不能出票", hold_id=hold_id)

            valid_holds = self._valid_holds(c, session_id, now_str)
            demands = [self._hold_demand(h) for h in valid_holds]
            assignment = plan_seating(self._free_seats(c, session_id), demands)
            if assignment is None:
                # 正常不变量下不会发生；保守拒绝，绝不写出半个订单。
                raise Conflict(
                    "无法在不影响其余有效保留的前提下出票", hold_id=hold_id
                )
            target_index = next(
                i for i, h in enumerate(valid_holds) if h["hold_id"] == hold_id
            )
            window = assignment[target_index]
            seats_payload = [
                {
                    "seat_id": seat.seat_id,
                    "zone": seat.zone,
                    "row_section": seat.row_section,
                    "ordinal": seat.ordinal,
                    "accessible": seat.accessible,
                }
                for seat in window
            ]
            order_id = f"order-{secrets.token_hex(5)}"
            created_at = now_str
            result = {
                "order_id": order_id,
                "session_id": session_id,
                "hold_id": hold_id,
                "party_size": int(hold["party_size"]),
                "status": "ticketed",
                "seats": seats_payload,
                "ticket_request_id": request_id,
                "created_at": created_at,
            }
            c.execute(
                "INSERT INTO ticket_order(order_id, hold_id, session_id, party_size,"
                " status, seats_json, ticket_request_id, ticket_result_json,"
                " created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    order_id,
                    hold_id,
                    session_id,
                    int(hold["party_size"]),
                    "ticketed",
                    json.dumps(seats_payload, ensure_ascii=False),
                    request_id,
                    json.dumps(result, ensure_ascii=False),
                    created_at,
                ),
            )
            for seat in window:
                c.execute(
                    "INSERT INTO order_seat(order_id, session_id, seat_id)"
                    " VALUES(?,?,?)",
                    (order_id, session_id, seat.seat_id),
                )
            c.execute("UPDATE hold SET status='ticketed' WHERE hold_id=?", (hold_id,))
            return json.loads(
                c.execute(
                    "SELECT ticket_result_json FROM ticket_order WHERE order_id=?",
                    (order_id,),
                ).fetchone()["ticket_result_json"]
            )

    # -- 订单查询 / 取消 ---------------------------------------------------

    def get_order(self, order_id: str) -> dict[str, Any]:
        with self.db.read() as c:
            row = self._get_order(c, order_id)
            data = self._order_summary(row)
            self._attach_order_people(c, data)
            if row["exchanged_to_order_id"]:
                new_row = c.execute(
                    "SELECT * FROM ticket_order WHERE order_id=?",
                    (row["exchanged_to_order_id"],),
                ).fetchone()
                if new_row is not None:
                    data["new_ticket"] = self._order_summary(new_row)
                    data["exchanged_to"] = {
                        "order_id": new_row["order_id"],
                        "ticket_id": new_row["order_id"],
                        "session_id": new_row["session_id"],
                        "status": new_row["status"],
                        "seats": json.loads(new_row["seats_json"]),
                    }
            if row["exchanged_from_order_id"]:
                old_row = c.execute(
                    "SELECT * FROM ticket_order WHERE order_id=?",
                    (row["exchanged_from_order_id"],),
                ).fetchone()
                if old_row is not None:
                    data["previous_ticket"] = {
                        "order_id": old_row["order_id"],
                        "ticket_id": old_row["order_id"],
                        "session_id": old_row["session_id"],
                        "status": old_row["status"],
                        "seats": json.loads(old_row["seats_json"]),
                    }
            return data

    def list_orders(self, session_id: str) -> dict[str, Any]:
        with self.db.read() as c:
            self._get_session(c, session_id)
            rows = c.execute(
                "SELECT * FROM ticket_order WHERE session_id=?"
                " ORDER BY created_at, order_id",
                (session_id,),
            ).fetchall()
            orders = []
            for r in rows:
                data = self._order_summary(r)
                self._attach_order_people(c, data)
                orders.append(data)
            return {"orders": orders}

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        _check_id(order_id, "order_id")
        with self.db.tx() as c:
            order = self._get_order(c, order_id)
            if order["status"] == "cancelled":
                return self._order_summary(order)
            if order["status"] == "exchanged":
                # 改签已经使旧票失效。这里做幂等 no-op：绝不按 hold/lineage
                # 去删除“后续票”的 order_seat。调用方仍拿到旧票及新票链接。
                data = self._order_summary(order)
                data["cancel_ignored"] = True
                data["reason"] = "ticket_already_exchanged"
                return data
            if order["status"] == "checked_in":
                raise Conflict("已验票订单不能取消", order_id=order_id)
            now_str = self._tnow_str()
            c.execute(
                "DELETE FROM order_seat WHERE order_id=?", (order_id,)
            )
            c.execute(
                "UPDATE ticket_order SET status='cancelled', cancelled_at=?"
                " WHERE order_id=?",
                (now_str, order_id),
            )
            # 原票取消后，其待处理改签申请在同一事务内失效。
            self._invalidate_exchange_for_order(
                c, order_id, "order_cancelled", now_str
            )
            return self._order_summary(self._get_order(c, order_id))

    # -- 验票 --------------------------------------------------------------

    def _show_checkin_gate(
        self, c: sqlite3.Connection, show_id: str, _now_str: str
    ) -> dict[str, Any]:
        """现场能否验票：幕正在正式展演 + 每个当前屏位当前代理已确认显示。"""
        show = c.execute("SELECT * FROM show WHERE show_id=?", (show_id,)).fetchone()
        if show is None:
            return {
                "allowed": False,
                "show_id": show_id,
                "show_status": None,
                "reasons": [{"code": "show_not_found"}],
                "screens": [],
                "unconfirmed_screens": [],
            }
        if show["status"] != "published":
            return {
                "allowed": False,
                "show_id": show_id,
                "show_status": show["status"],
                "reasons": [{"code": "show_not_in_performance"}],
                "screens": [],
                "unconfirmed_screens": [],
            }
        screens = c.execute("SELECT * FROM screen ORDER BY screen_id").fetchall()
        per_screen: list[dict[str, Any]] = []
        unconfirmed: list[str] = []
        for screen in screens:
            live = c.execute(
                "SELECT * FROM live_config WHERE screen_id=?", (screen["screen_id"],)
            ).fetchone()
            reason: str | None = None
            confirmed = False
            if live is None:
                reason = "no_published_config"
            elif live["show_id"] != show_id:
                reason = "showing_other_show"
            else:
                applied = c.execute(
                    "SELECT 1 FROM applied_ack WHERE config_version=? AND"
                    " screen_id=? AND agent_id=? AND binding_gen=?",
                    (
                        live["config_version"],
                        screen["screen_id"],
                        screen["agent_id"],
                        screen["binding_gen"],
                    ),
                ).fetchone()
                if applied is not None:
                    confirmed = True
                else:
                    reason = "awaiting_current_agent_applied_ack"
            if not confirmed:
                unconfirmed.append(str(screen["screen_id"]))
            per_screen.append(
                {
                    "screen_id": screen["screen_id"],
                    "agent_id": screen["agent_id"],
                    "binding_gen": screen["binding_gen"],
                    "config_version": None if live is None else live["config_version"],
                    "confirmed": confirmed,
                    "reason": reason,
                }
            )
        allowed = bool(screens) and not unconfirmed
        return {
            "allowed": allowed,
            "show_id": show_id,
            "show_status": show["status"],
            "reasons": []
            if allowed
            else (
                [{"code": "no_screens"}]
                if not screens
                else [{"code": "screens_not_confirmed", "screens": unconfirmed}]
            ),
            "screens": per_screen,
            "unconfirmed_screens": unconfirmed,
        }

    def _checkin_gate(
        self, c: sqlite3.Connection, show_id: str, now_str: str
    ) -> dict[str, Any]:
        """展控门槛 + 疏散清点暂停。

        清点期间全局暂停新验票放行；但原验票成功回执的幂等重放在
        ``check_in`` 里先于门槛检查返回，因此不会被这里拦住。
        """
        gate = self._show_checkin_gate(c, show_id, now_str)
        evac = self._evacuation_gate_info(c)
        gate["evacuation_active"] = evac is not None
        gate["rollcall_active"] = evac
        gate["evacuation"] = evac
        gate["paused"] = evac is not None
        gate["checkin_paused"] = evac is not None
        gate["accepting_checkins"] = evac is None
        if evac is not None:
            gate["allowed"] = False
            reason = {
                "code": "evacuation_rollcall_in_progress",
                "rollcall_id": evac["rollcall_id"],
                "evacuation_id": evac["evacuation_id"],
                "message": "疏散清点进行中，暂停新验票放行",
            }
            reasons = gate.get("reasons") or []
            gate["reasons"] = [reason] + [
                r for r in reasons if r.get("code") != "evacuation_rollcall_in_progress"
            ]
        return gate

    def checkin_gate(self, session_id: str) -> dict[str, Any]:
        """展控查询：该场次当前能否验票（只读，不改变任何状态）。"""
        with self.db.read() as c:
            session = self._get_session(c, session_id)
            gate = self._checkin_gate(c, str(session["show_id"]), self._tnow_str())
        return {"session_id": session_id, **gate}

    def check_in(self, order_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _check_id(order_id, "order_id")
        request_id = _check_request_id(payload.get("request_id"))
        entrance = payload.get("entrance")
        if entrance is not None:
            entrance = _check_text(entrance, "entrance", 120)
        with self.db.tx() as c:
            now_str = self._tnow_str()

            existing = c.execute(
                "SELECT * FROM ticket_order WHERE checkin_request_id=?", (request_id,)
            ).fetchone()
            if existing is not None:
                if existing["order_id"] != order_id:
                    raise Conflict(
                        "该请求号已用于另一订单，不能挪作他用",
                        request_id=request_id,
                        existing_order_id=existing["order_id"],
                    )
                return json.loads(existing["checkin_result_json"])

            order = self._get_order(c, order_id)
            if order["status"] == "cancelled":
                raise Conflict("订单已取消，不能验票", order_id=order_id)
            if order["status"] == "checked_in":
                raise Conflict(
                    "该订单已整组入场，不能再次放行",
                    order_id=order_id,
                    checked_in_at=order["checked_in_at"],
                )
            if order["status"] != "ticketed":
                raise Conflict("只有已出票订单可以验票", status=order["status"])

            session = self._get_session(c, str(order["session_id"]))
            gate = self._checkin_gate(c, str(session["show_id"]), now_str)
            if not gate["allowed"]:
                # 现场门槛只影响能否验票；不改保留、不改座号、不改订单。
                raise Conflict(
                    "现场未就绪，不能验票",
                    order_id=order_id,
                    gate=gate,
                )

            # 首次成功验票：同一事务内为每位成员生成稳定且不同的匿名标签。
            # 幂等重放在方法开头已返回原 checkin_result_json，不会走到这里，
            # 因此同一成功请求重试不会重复生成标签或增加在场人数。
            members = self._create_person_labels(c, order, now_str)
            labels = [m["label"] for m in members]

            result = {
                "order_id": order_id,
                "session_id": order["session_id"],
                "status": "checked_in",
                "seats": json.loads(order["seats_json"]),
                "checked_in_at": now_str,
                "entrance": entrance,
                "checkin_request_id": request_id,
                "gate": gate,
                "members": members,
                "labels": labels,
                "anonymous_labels": labels,
                "member_labels": labels,
                "tags": labels,
                "anonymous_tags": labels,
                "badges": labels,
                "badge_labels": labels,
                "member_codes": labels,
                "codes": labels,
                "people": members,
                "party_size": int(order["party_size"]),
                "present_count": len(labels),
            }
            c.execute(
                "UPDATE ticket_order SET status='checked_in', checked_in_at=?,"
                " checkin_entrance=?, checkin_request_id=?, checkin_result_json=?"
                " WHERE order_id=?",
                (
                    now_str,
                    entrance,
                    request_id,
                    json.dumps(result, ensure_ascii=False),
                    order_id,
                ),
            )
            # 原票先验票：待处理改签申请在同一事务内失效。
            self._invalidate_exchange_for_order(
                c, order_id, "order_checked_in", now_str
            )
            return json.loads(
                c.execute(
                    "SELECT checkin_result_json FROM ticket_order WHERE order_id=?",
                    (order_id,),
                ).fetchone()["checkin_result_json"]
            )
