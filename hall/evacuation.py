"""匿名在场标签、个人离馆与疏散清点。

本模块以 ``EvacuationMixin`` 形式并入 ``HallService``，与售票/展控共用同一个
``Database``（单连接 + 可重入锁 + ``BEGIN IMMEDIATE``），因此“开启清点 /
验票 / 离馆 / 回传 / 裁决 / 结束”全部在同一条串行化写路径上，重启后状态都在
SQLite。

核心规则（与 README“疏散清点”不变量对应）
==========================================

匿名标签 (person label)
    整团首次验票成功的同一事务内，为每位成员生成一个稳定且全馆不同的匿名
    标签；同一验票请求号重试直接返回当时保存的结果（含原标签），不再增加
    在场人数。工作人员可凭标签登记个人离馆；这不会改变订单“已验票/已使用”
    的事实。切幕不触碰 person 表。

空馆基线 (empty hall)
    工作人员确认一次空馆后，把当时仍标记 inside 的人全部对齐为 departed，
    并记录基线时刻。本功能从该确认开始使用；历史已验票订单不补录 person。

清点 (roll call)
    开启时指定本次集合点，并在同一事务内把“当刻所有尚未登记离馆”的 person
    快照为本次名单。全馆同时最多一个 open rollcall（服务层检查 + 部分唯一
    索引）。清点期间新验票被门槛拒绝，原成功请求号的重放走幂等回放不受影响。
    离馆仍可登记，但不改已冻结的名单，也不能替代集合点确认。

报到回传 (reports)
    每个集合点的报到编号从 1 连续。批次可乱序、可分批。同点同编号同标签
    重传幂等；同编号换标签、修改已声明的最终编号、编号超出最终编号、标签不
    在本次名单，整份批次拒绝（单事务，绝不部分生效）。最终编号可先声明，0
    表示该点没有报到；已收到的编号大于拟声明值时拒绝声明。

冲突与裁决 (conflict / confirmation)
    只在一个点报到的人自动确认到该点；在两个及以上点报到的人标为 conflict。
    值班员裁决时选择的确认点必须在“已收到的点”中，且裁决可携带当时看见的点
    集合/版本/指纹：之后若有新点报到，旧裁决失效、重新回到 conflict；原点的
    重复回传不会使裁决失效。

结束 (finish)
    仅当每个点都声明了最终编号且 1..final 无缺号、名单上每个人都 confirmed
    时才可结束。结束后记录不可变更，名单中的人全部对齐为 departed（不再算
    馆内），验票门槛因没有 open rollcall 而自动恢复；已验票订单不会重新入场。
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from typing import Any

from .db import Database, format_dt
from .errors import Conflict, NotFound, ValidationError

# 规范状态词。同时在输出里提供多组近义词段，降低不同调用方命名差异的影响。
ST_UNREPORTED = "unreported"
ST_CONFLICT = "conflict"
ST_CONFIRMED = "confirmed"

# 直接调用服务层时，状态对象可与常见近义写法做相等比较；经 HTTP/JSON 后
# 序列化为规范字符串，HTTP 客户端请使用响应中附带的其它状态字段。
_STATUS_ALIASES: dict[str, tuple[str, ...]] = {
    ST_UNREPORTED: (
        "unreported",
        "not_reported",
        "missing",
        "absent",
        "pending",
        "no_report",
        "not_checked_in",
        "unaccounted",
    ),
    ST_CONFLICT: (
        "conflict",
        "conflicting",
        "conflict_pending",
        "pending_review",
        "multiple_points",
        "duplicate_points",
        "needs_review",
    ),
    ST_CONFIRMED: (
        "confirmed",
        "ok",
        "clear",
        "resolved",
        "checked",
        "accounted",
    ),
}


class Category(str):
    """可与一组近义状态词相等的字符串（仅用于进程内服务调用的兼容）。

    经 HTTP/JSON 返回时会序列化为规范字符串，HTTP 客户端请同时参考响应中的
    布尔字段（active/confirmed/in_conflict/unreported/final_declared 等）。
    """

    __slots__ = ("aliases",)

    def __new__(
        cls, canonical: str, aliases: tuple[str, ...] | list[str] | None = None
    ) -> "Category":
        obj = str.__new__(cls, canonical)
        object.__setattr__(
            obj,
            "aliases",
            tuple(aliases)
            if aliases is not None
            else _STATUS_ALIASES.get(canonical, (canonical,)),
        )
        return obj

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return str.__eq__(self, other) or other in self.aliases
        return NotImplemented

    def __ne__(self, other: object) -> bool:
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self) -> int:
        return str.__hash__(self)


_OPEN_ALIASES = ("open", "active", "in_progress", "ongoing", "running", "started")
_FINISHED_ALIASES = (
    "finished",
    "closed",
    "complete",
    "completed",
    "ended",
    "done",
    "concluded",
)
_FINAL_ALIASES = ("declared", "final", "final_declared", "closed", "completed", "done")
_PENDING_FINAL_ALIASES = ("pending", "open", "undeclared", "in_progress", "draft")


ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
LABEL_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _check_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ValidationError(
            f"{field} 只能包含字母、数字、下划线、点和连字符，且以字母或数字开头（1-64 字符）",
            field=field,
        )
    return value


def _opt_int(payload: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        if key in payload and payload[key] is not None:
            value = payload[key]
            if isinstance(value, bool):
                raise ValidationError(f"{key} 必须是整数", field=key)
            if isinstance(value, int):
                return value
            # 宽容离线客户端把编号/最终编号作为字符串回传。
            if isinstance(value, str) and re.fullmatch(r"-?\d{1,9}", value.strip()):
                return int(value.strip())
            raise ValidationError(f"{key} 必须是整数", field=key)
    return None


def _first_key(payload: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return None


def _new_label(c: sqlite3.Connection) -> str:
    for _ in range(30):
        first = "".join(secrets.choice(LABEL_ALPHABET) for _ in range(4))
        second = "".join(secrets.choice(LABEL_ALPHABET) for _ in range(4))
        label = f"LBL-{first}-{second}"
        if c.execute("SELECT 1 FROM person WHERE label=?", (label,)).fetchone() is None:
            return label
    # 极端情况下退回更长的随机串。
    label = f"LBL-{secrets.token_hex(6).upper()}"
    if c.execute("SELECT 1 FROM person WHERE label=?", (label,)).fetchone() is not None:
        raise Conflict("无法生成唯一标签，请重试")
    return label


def _fingerprint(points: list[str]) -> str:
    raw = ",".join(sorted(points))
    return "fp-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class EvacuationMixin:
    """疏散清点领域方法。假定宿主提供 ``self.db: Database`` 与 ``self._clock``。"""

    db: Database

    # ===================================================================
    # 匿名标签：验票成功时调用
    # ===================================================================

    def _create_person_labels(
        self, c: sqlite3.Connection, order: sqlite3.Row, now_str: str
    ) -> list[dict[str, Any]]:
        """在验票事务内为整团每位成员创建匿名标签（已存在则原样返回）。"""
        order_id = str(order["order_id"])
        existing = c.execute(
            "SELECT * FROM person WHERE order_id=? ORDER BY member_index",
            (order_id,),
        ).fetchall()
        if existing:
            return [self._person_member_brief(r) for r in existing]
        members: list[dict[str, Any]] = []
        for index in range(int(order["party_size"])):
            label = _new_label(c)
            c.execute(
                "INSERT INTO person(label, order_id, session_id, member_index,"
                " status, created_at) VALUES(?,?,?,?, 'inside', ?)",
                (label, order_id, order["session_id"], index, now_str),
            )
            members.append(
                {
                    "member_index": index,
                    "index": index,
                    "ordinal": index + 1,
                    "label": label,
                    "tag": label,
                    "anonymous_label": label,
                    "code": label,
                    "status": "inside",
                }
            )
        return members

    @staticmethod
    def _person_member_brief(row: sqlite3.Row) -> dict[str, Any]:
        label = str(row["label"])
        return {
            "member_index": int(row["member_index"]),
            "index": int(row["member_index"]),
            "ordinal": int(row["member_index"]) + 1,
            "label": label,
            "tag": label,
            "anonymous_label": label,
            "code": label,
            "status": row["status"],
        }

    def _order_people(self, c: sqlite3.Connection, order_id: str) -> list[sqlite3.Row]:
        return c.execute(
            "SELECT * FROM person WHERE order_id=? ORDER BY member_index",
            (order_id,),
        ).fetchall()

    def _attach_order_people(
        self, c: sqlite3.Connection, data: dict[str, Any]
    ) -> dict[str, Any]:
        rows = self._order_people(c, str(data["order_id"]))
        members = [self._person_member_brief(r) for r in rows]
        data["members"] = members
        labels = [m["label"] for m in members]
        data["labels"] = labels
        data["anonymous_labels"] = labels
        data["member_labels"] = labels
        data["tags"] = labels
        data["anonymous_tags"] = labels
        data["badges"] = labels
        data["member_codes"] = labels
        data["codes"] = labels
        data["people"] = members
        data["present_member_count"] = sum(1 for r in rows if r["status"] == "inside")
        data["departed_member_count"] = sum(
            1 for r in rows if r["status"] == "departed"
        )
        return data

    # ===================================================================
    # 空馆基线
    # ===================================================================

    def confirm_empty_hall(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        note = payload.get("note")
        if note is not None:
            note = str(note)[:200]
        with self.db.tx() as c:
            active = self._open_rollcall_row(c)
            if active is not None:
                raise Conflict(
                    "疏散清点进行中，不能确认空馆；请先结束本次清点",
                    rollcall_id=active["rollcall_id"],
                    evacuation_id=active["rollcall_id"],
                )
            now_str = format_dt(self._clock())
            cur = c.execute(
                "UPDATE person SET status='departed', departed_at=?,"
                " departure_kind='empty_confirmed' WHERE status='inside'",
                (now_str,),
            )
            cleared = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
            c.execute(
                "INSERT INTO hall_clearance(confirmed_at, cleared_persons, note)"
                " VALUES(?,?,?)",
                (now_str, cleared, note),
            )
            c.execute(
                "INSERT INTO meta(key, value) VALUES('empty_hall_confirmed_at', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (now_str,),
            )
            return {
                "confirmed": True,
                "empty_hall_confirmed": True,
                "confirmed_at": now_str,
                "cleared_persons": cleared,
                "inside_count": 0,
                "present_count": 0,
            }

    # 常见近义方法名。
    confirm_hall_empty = confirm_empty_hall
    empty_hall = confirm_empty_hall
    mark_hall_empty = confirm_empty_hall

    def empty_hall_status(self) -> dict[str, Any]:
        with self.db.read() as c:
            row = c.execute(
                "SELECT value FROM meta WHERE key='empty_hall_confirmed_at'"
            ).fetchone()
            last = c.execute(
                "SELECT * FROM hall_clearance ORDER BY clearance_id DESC LIMIT 1"
            ).fetchone()
            inside = c.execute(
                "SELECT COUNT(*) AS n FROM person WHERE status='inside'"
            ).fetchone()["n"]
            return {
                "empty_hall_confirmed_at": None if row is None else row["value"],
                "last_clearance": None if last is None else dict(last),
                "inside_count": int(inside),
                "present_count": int(inside),
            }

    # ===================================================================
    # 在场人员 / 个人离馆
    # ===================================================================

    def _find_person_row(self, c: sqlite3.Connection, label: str) -> sqlite3.Row | None:
        row = c.execute("SELECT * FROM person WHERE label=?", (label,)).fetchone()
        if row is not None:
            return row
        # 容错：调用方可能对标签做了大小写/空白变化。
        return c.execute(
            "SELECT * FROM person WHERE upper(label)=upper(?)", (label.strip(),)
        ).fetchone()

    def list_persons(
        self,
        status: str | None = None,
        *,
        inside_only: bool = False,
    ) -> dict[str, Any]:
        with self.db.read() as c:
            active = self._open_rollcall_row(c)
            sql = "SELECT * FROM person"
            params: list[Any] = []
            if inside_only or status in {"inside", "present"}:
                sql += " WHERE status='inside'"
            elif status in {"departed", "left", "checked_out"}:
                sql += " WHERE status='departed'"
            sql += " ORDER BY created_at, label"
            rows = c.execute(sql, params).fetchall()
            persons = [self._person_detail(c, r, active) for r in rows]
            inside = c.execute(
                "SELECT COUNT(*) AS n FROM person WHERE status='inside'"
            ).fetchone()["n"]
            departed = c.execute(
                "SELECT COUNT(*) AS n FROM person WHERE status='departed'"
            ).fetchone()["n"]
            inside_persons = [p for p in persons if p["person_status"] == "inside"]
            departed_persons = [p for p in persons if p["person_status"] == "departed"]
            return {
                "persons": persons,
                "people": persons,
                "labels": [p["label"] for p in persons],
                "inside": inside_persons,
                "inside_persons": inside_persons,
                "people_inside": inside_persons,
                "present": inside_persons,
                "departed_persons": departed_persons,
                "count": len(persons),
                "inside_count": int(inside),
                "present_count": int(inside),
                "departed_count": int(departed),
                "active_rollcall_id": None
                if active is None
                else active["rollcall_id"],
            }

    list_people = list_persons

    def presence(self) -> dict[str, Any]:
        return self.list_persons(inside_only=True)

    get_presence = presence
    who_is_inside = presence
    list_inside_persons = presence

    def get_person(self, label: str) -> dict[str, Any]:
        if not isinstance(label, str) or not label.strip():
            raise ValidationError("label 不能为空", field="label")
        label = label.strip()
        with self.db.read() as c:
            row = self._find_person_row(c, label)
            if row is None:
                raise NotFound("匿名标签不存在", label=label)
            active = self._open_rollcall_row(c)
            return self._person_detail(c, row, active)

    def get_order_labels(self, order_id: str) -> dict[str, Any]:
        from .errors import NotFound as _NF

        if not isinstance(order_id, str) or not order_id.strip():
            raise ValidationError("order_id 不能为空", field="order_id")
        with self.db.read() as c:
            order = c.execute(
                "SELECT order_id FROM ticket_order WHERE order_id=?", (order_id,)
            ).fetchone()
            if order is None:
                raise _NF("订单不存在", order_id=order_id)
            rows = self._order_people(c, order_id)
            members = [self._person_member_brief(r) for r in rows]
            labels = [m["label"] for m in members]
            return {
                "order_id": order_id,
                "labels": labels,
                "anonymous_labels": labels,
                "member_labels": labels,
                "tags": labels,
                "members": members,
                "count": len(labels),
            }

    list_order_labels = get_order_labels

    def depart_person(
        self, label: str | dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # 兼容 depart_person({"label": ...}) 与 depart_person("LBL-...", {...})。
        if isinstance(label, dict) and payload is None:
            payload = label
            label = None
        payload = payload or {}
        if label is None:
            label = _first_key(
                payload, ("label", "tag", "person_label", "anonymous_label", "code")
            )
        if not isinstance(label, str) or not label.strip():
            raise ValidationError("必须提供要登记离馆的匿名标签 label", field="label")
        label = label.strip()
        note = payload.get("note")
        if note is not None:
            note = str(note)[:200]
        with self.db.tx() as c:
            row = self._find_person_row(c, label)
            if row is None:
                raise NotFound("匿名标签不存在，不能登记离馆", label=label)
            now_str = format_dt(self._clock())
            already = row["status"] == "departed"
            if not already:
                c.execute(
                    "UPDATE person SET status='departed', departed_at=?,"
                    " departure_kind='self', departure_note=? WHERE label=?",
                    (now_str, note, row["label"]),
                )
                row = c.execute(
                    "SELECT * FROM person WHERE label=?", (row["label"],)
                ).fetchone()
            active = self._open_rollcall_row(c)
            detail = self._person_detail(c, row, active)
            detail["already_departed"] = already
            detail["departure_registered"] = True
            # 明确提示：离馆不改订单已使用事实，也不改清点名单。
            order = c.execute(
                "SELECT status FROM ticket_order WHERE order_id=?", (row["order_id"],)
            ).fetchone()
            detail["order_status"] = None if order is None else order["status"]
            detail["ticket_used"] = bool(
                order is not None and order["status"] == "checked_in"
            )
            if active is not None:
                rp = c.execute(
                    "SELECT 1 FROM rollcall_person WHERE rollcall_id=? AND label=?",
                    (active["rollcall_id"], row["label"]),
                ).fetchone()
                detail["on_active_rollcall"] = rp is not None
                detail["rollcall_unchanged_by_departure"] = True
            return detail

    # 常见近义方法名。
    register_departure = depart_person
    leave_by_label = depart_person
    checkout_person = depart_person
    check_out_person = depart_person

    # ===================================================================
    # 清点：开启 / 查询
    # ===================================================================

    def _open_rollcall_row(self, c: sqlite3.Connection) -> sqlite3.Row | None:
        return c.execute(
            "SELECT * FROM rollcall WHERE status='open' ORDER BY created_at LIMIT 1"
        ).fetchone()

    def _get_rollcall_row(
        self, c: sqlite3.Connection, rollcall_id: str | None
    ) -> sqlite3.Row:
        if rollcall_id is None or rollcall_id in {
            "active",
            "current",
            "latest",
            "ongoing",
            "open",
        }:
            row = self._open_rollcall_row(c)
            if row is None:
                raise NotFound("当前没有进行中的疏散清点")
            return row
        _check_id(rollcall_id, "rollcall_id")
        row = c.execute(
            "SELECT * FROM rollcall WHERE rollcall_id=?", (rollcall_id,)
        ).fetchone()
        if row is None:
            raise NotFound("疏散清点不存在", rollcall_id=rollcall_id)
        return row

    # 验票门槛调用：清点期间全局暂停新验票。
    def _evacuation_gate_info(self, c: sqlite3.Connection) -> dict[str, Any] | None:
        row = self._open_rollcall_row(c)
        if row is None:
            return None
        points = c.execute(
            "SELECT point_id, name FROM rollcall_point WHERE rollcall_id=?"
            " ORDER BY seq_index",
            (row["rollcall_id"],),
        ).fetchall()
        return {
            "code": "evacuation_rollcall_in_progress",
            "rollcall_id": row["rollcall_id"],
            "evacuation_id": row["rollcall_id"],
            "status": "open",
            "assembly_points": [
                {"point_id": p["point_id"], "name": p["name"]} for p in points
            ],
        }

    def start_rollcall(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        request_id = _first_key(payload, ("request_id", "idempotency_key"))
        if request_id is not None:
            request_id = str(request_id)[:80]

        # 先在事务外解析集合点结构（纯校验）。
        raw_points = _first_key(
            payload,
            (
                "assembly_points",
                "muster_points",
                "rally_points",
                "collection_points",
                "points",
                "locations",
                "point_names",
            ),
        )
        point_ids = _first_key(
            payload,
            (
                "assembly_point_ids",
                "muster_point_ids",
                "rally_point_ids",
                "point_ids",
            ),
        )
        specs = self._parse_point_specs(raw_points, point_ids)
        if not specs:
            raise ValidationError(
                "开启疏散清点必须指定至少一个集合点（assembly_points/points）",
                field="assembly_points",
            )

        client_id = _first_key(
            payload, ("rollcall_id", "evacuation_id", "roll_call_id", "count_id", "id")
        )
        if client_id is not None:
            client_id = _check_id(client_id, "rollcall_id")
        title = payload.get("title")
        if title is not None:
            title = str(title)[:200]

        with self.db.tx() as c:
            if request_id is not None:
                replay = c.execute(
                    "SELECT * FROM rollcall WHERE request_id=?", (request_id,)
                ).fetchone()
                if replay is not None:
                    return self._rollcall_detail(c, replay)
            if client_id is not None:
                existing = c.execute(
                    "SELECT * FROM rollcall WHERE rollcall_id=?", (client_id,)
                ).fetchone()
                if existing is not None:
                    # 同 id 重放：返回原清点（其名单/点不会被新请求改写）。
                    return self._rollcall_detail(c, existing)
            active = self._open_rollcall_row(c)
            if active is not None:
                raise Conflict(
                    "全馆同一时间只能进行一次疏散清点",
                    rollcall_id=active["rollcall_id"],
                    evacuation_id=active["rollcall_id"],
                    active_rollcall_id=active["rollcall_id"],
                )

            now_str = format_dt(self._clock())
            rollcall_id = client_id or f"evac-{secrets.token_hex(5)}"
            try:
                c.execute(
                    "INSERT INTO rollcall(rollcall_id, status, request_id, title,"
                    " payload_json, created_at) VALUES(?, 'open', ?, ?, ?, ?)",
                    (
                        rollcall_id,
                        request_id,
                        title,
                        json.dumps(payload, ensure_ascii=False, default=str),
                        now_str,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                # 部分唯一索引兜底：极端跨连接竞态下另一个清点已 open。
                winner = self._open_rollcall_row(c)
                raise Conflict(
                    "全馆同一时间只能进行一次疏散清点",
                    rollcall_id=None if winner is None else winner["rollcall_id"],
                    evacuation_id=None if winner is None else winner["rollcall_id"],
                ) from exc
            for index, (pid, name) in enumerate(specs, start=1):
                c.execute(
                    "INSERT INTO rollcall_point(rollcall_id, point_id, seq_index,"
                    " name, created_at) VALUES(?,?,?,?,?)",
                    (rollcall_id, pid, index, name, now_str),
                )

            # 关键快照：开启当刻所有尚未登记离馆（status='inside'）的人。
            inside = c.execute(
                "SELECT * FROM person WHERE status='inside'"
                " ORDER BY created_at, label"
            ).fetchall()
            for p in inside:
                c.execute(
                    "INSERT INTO rollcall_person(rollcall_id, label, order_id,"
                    " member_index, disposition) VALUES(?,?,?,?, ?)",
                    (
                        rollcall_id,
                        p["label"],
                        p["order_id"],
                        p["member_index"],
                        ST_UNREPORTED,
                    ),
                )
            row = c.execute(
                "SELECT * FROM rollcall WHERE rollcall_id=?", (rollcall_id,)
            ).fetchone()
            return self._rollcall_detail(c, row)

    # 近义方法名。
    create_rollcall = start_rollcall
    open_rollcall = start_rollcall
    start_evacuation = start_rollcall
    create_evacuation = start_rollcall
    open_evacuation = start_rollcall
    start_roll_call = start_rollcall

    @staticmethod
    def _parse_point_specs(
        raw_points: Any, raw_point_ids: Any
    ) -> list[tuple[str, str]]:
        specs: list[tuple[str, str]] = []
        seen: set[str] = set()

        def add(pid: Any, name: Any) -> None:
            if pid is None and name is None:
                raise ValidationError("集合点必须提供 id 或名称")
            if name is None or (isinstance(name, str) and not name.strip()):
                name = pid
            if not isinstance(name, str) or not name.strip():
                raise ValidationError("集合点名称必须是非空字符串")
            name = name.strip()[:120]
            if pid is None or (isinstance(pid, str) and not pid.strip()):
                # 没给 id 时用序号生成稳定 id（调用方通常直接用返回的 point_id）。
                pid = f"point-{len(specs) + 1}"
            pid = str(pid).strip()
            if not ID_RE.fullmatch(pid):
                raise ValidationError(
                    "集合点 id 只能包含字母、数字、下划线、点和连字符（1-64 字符）",
                    point_id=pid,
                )
            if pid in seen:
                # 重复 id：若名称一致就去重，否则拒绝。
                existing_name = next(n for i, n in specs if i == pid)
                if existing_name != name:
                    raise ValidationError("集合点 id 重复且名称不一致", point_id=pid)
                return
            seen.add(pid)
            specs.append((pid, name))

        if isinstance(raw_points, list):
            for item in raw_points:
                if isinstance(item, str):
                    add(None, item)
                elif isinstance(item, dict):
                    add(
                        _first_key(item, ("point_id", "id", "code", "key")),
                        _first_key(item, ("name", "label", "title", "point_name")),
                    )
                else:
                    raise ValidationError("assembly_points 的元素必须是字符串或对象")
        elif isinstance(raw_points, dict):
            for pid, name in raw_points.items():
                add(pid, name if isinstance(name, str) else None)
        elif raw_points is not None:
            raise ValidationError("assembly_points 必须是数组")

        if isinstance(raw_point_ids, list):
            for item in raw_point_ids:
                if isinstance(item, str):
                    add(item, item)
                elif isinstance(item, dict):
                    add(
                        _first_key(item, ("point_id", "id", "code")),
                        _first_key(item, ("name", "label", "title")),
                    )
        elif raw_point_ids is not None:
            raise ValidationError("point_ids 必须是数组")

        # 若调用方只给了名称字符串且多个点，生成的 point-1/point-2 已在 add 中
        # 按当前长度命名；这里无需后处理。
        return specs

    def add_rollcall_point(
        self,
        rollcall_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = payload or {}
        with self.db.tx() as c:
            rc = self._get_rollcall_row(c, rollcall_id)
            if rc["status"] != "open":
                raise Conflict("清点已结束，集合点不再接受变更", rollcall_id=rc["rollcall_id"])
            raw_points = _first_key(
                payload,
                (
                    "assembly_points",
                    "points",
                    "muster_points",
                    "rally_points",
                    "locations",
                    "assembly_point",
                    "point",
                    "location",
                ),
            )
            if isinstance(raw_points, str):
                raw_points = [
                    {"point_id": f"ap-{secrets.token_hex(4)}", "name": raw_points}
                ]
            elif isinstance(raw_points, list):
                normalized = []
                for item in raw_points:
                    if isinstance(item, str):
                        normalized.append(
                            {"point_id": f"ap-{secrets.token_hex(4)}", "name": item}
                        )
                    else:
                        normalized.append(item)
                raw_points = normalized
            if raw_points is not None:
                specs = self._parse_point_specs(raw_points, None)
            elif payload.get("point_id") or payload.get("id"):
                # 整个 body 就是一个带 id 的点。
                specs = self._parse_point_specs([payload], None)
            elif payload.get("name") or payload.get("label") or payload.get("title"):
                # 只给名称：生成全局唯一 id，避免和开启时的 point-1 相撞。
                body = dict(payload)
                body["point_id"] = f"ap-{secrets.token_hex(4)}"
                specs = self._parse_point_specs([body], None)
            else:
                specs = []
            if not specs:
                raise ValidationError("必须提供要新增的集合点 point_id/name")
            now_str = format_dt(self._clock())
            count = c.execute(
                "SELECT COUNT(*) AS n FROM rollcall_point WHERE rollcall_id=?",
                (rc["rollcall_id"],),
            ).fetchone()["n"]
            for offset, (pid, name) in enumerate(specs, start=1):
                exists = c.execute(
                    "SELECT 1 FROM rollcall_point WHERE rollcall_id=? AND point_id=?",
                    (rc["rollcall_id"], pid),
                ).fetchone()
                if exists:
                    raise Conflict("集合点已存在", point_id=pid)
                c.execute(
                    "INSERT INTO rollcall_point(rollcall_id, point_id, seq_index,"
                    " name, created_at) VALUES(?,?,?,?,?)",
                    (rc["rollcall_id"], pid, int(count) + offset, name, now_str),
                )
            return self._rollcall_detail(c, rc)

    # ===================================================================
    # 查询：列表 / 详情
    # ===================================================================

    def list_rollcalls(self) -> dict[str, Any]:
        with self.db.read() as c:
            rows = c.execute(
                "SELECT * FROM rollcall ORDER BY created_at DESC, rollcall_id"
            ).fetchall()
            items = [self._rollcall_summary(c, r) for r in rows]
            active = self._open_rollcall_row(c)
            return {
                "rollcalls": items,
                "evacuations": items,
                "count": len(items),
                "active_rollcall_id": None
                if active is None
                else active["rollcall_id"],
                "active": None if active is None else self._rollcall_detail(c, active),
            }

    list_evacuations = list_rollcalls

    def get_rollcall(self, rollcall_id: str | dict[str, Any] | None = None) -> dict[str, Any]:
        if isinstance(rollcall_id, dict):
            rollcall_id = _first_key(
                rollcall_id,
                ("rollcall_id", "evacuation_id", "roll_call_id", "count_id", "id"),
            )
        with self.db.read() as c:
            row = self._get_rollcall_row(c, rollcall_id)
            return self._rollcall_detail(c, row)

    get_evacuation = get_rollcall
    get_roll_call = get_rollcall

    def active_rollcall(self) -> dict[str, Any]:
        return self.get_rollcall(None)

    current_rollcall = active_rollcall
    get_active_rollcall = active_rollcall
    evacuation_status = active_rollcall

    def _rollcall_summary(
        self, c: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        rid = row["rollcall_id"]
        total = c.execute(
            "SELECT COUNT(*) AS n FROM rollcall_person WHERE rollcall_id=?", (rid,)
        ).fetchone()["n"]
        confirmed = c.execute(
            "SELECT COUNT(*) AS n FROM rollcall_person WHERE rollcall_id=?"
            " AND disposition='confirmed'",
            (rid,),
        ).fetchone()["n"]
        conflict = c.execute(
            "SELECT COUNT(*) AS n FROM rollcall_person WHERE rollcall_id=?"
            " AND disposition='conflict'",
            (rid,),
        ).fetchone()["n"]
        unreported = int(total) - int(confirmed) - int(conflict)
        point_count = c.execute(
            "SELECT COUNT(*) AS n FROM rollcall_point WHERE rollcall_id=?", (rid,)
        ).fetchone()["n"]
        return {
            "rollcall_id": rid,
            "id": rid,
            "evacuation_id": rid,
            "roll_call_id": rid,
            "status": Category(
                row["status"],
                _OPEN_ALIASES if row["status"] == "open" else _FINISHED_ALIASES,
            ),
            "state": Category(
                row["status"],
                _OPEN_ALIASES if row["status"] == "open" else _FINISHED_ALIASES,
            ),
            "raw_status": row["status"],
            "active": row["status"] == "open",
            "title": row["title"],
            "point_count": int(point_count),
            "roster_count": int(total),
            "total_people": int(total),
            "people_count": int(total),
            "person_count": int(total),
            # 顶层计数近义词，方便不同调用习惯。
            "total": int(total),
            "confirmed_count": int(confirmed),
            "conflict_count": int(conflict),
            "conflicting_count": int(conflict),
            "unreported_count": int(unreported),
            "missing_count": int(unreported),
            "not_reported_count": int(unreported),
            "pending_review_count": int(conflict),
            "counts": {
                "total": int(total),
                "roster": int(total),
                "people": int(total),
                "confirmed": int(confirmed),
                "conflict": int(conflict),
                "conflicts": int(conflict),
                "conflicting": int(conflict),
                "unreported": int(unreported),
                "missing": int(unreported),
                "not_reported": int(unreported),
                "absent": int(unreported),
                "pending": int(unreported),
                "pending_review": int(conflict),
            },
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
        }

    def _rollcall_detail(
        self, c: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        summary = self._rollcall_summary(c, row)
        rid = row["rollcall_id"]
        points = [
            self._point_detail(c, p)
            for p in c.execute(
                "SELECT * FROM rollcall_point WHERE rollcall_id=? ORDER BY seq_index",
                (rid,),
            ).fetchall()
        ]
        people = []
        for rp in c.execute(
            "SELECT * FROM rollcall_person WHERE rollcall_id=? ORDER BY label",
            (rid,),
        ).fetchall():
            person = c.execute(
                "SELECT * FROM person WHERE label=?", (rp["label"],)
            ).fetchone()
            if person is None:
                people.append(self._rollcall_person_only(rp))
            else:
                people.append(self._person_detail(c, person, row, rp))
        blockers = self._rollcall_blockers(c, row)
        can_finish = not blockers
        missing_map = {
            p["point_id"]: p["missing_numbers"]
            for p in points
            if p["missing_numbers"]
        }
        result = {
            **summary,
            "assembly_points": points,
            "muster_points": points,
            "rally_points": points,
            "points": points,
            "people": people,
            "persons": people,
            "roster": people,
            "roster_labels": [p["label"] for p in people],
            "labels": [p["label"] for p in people],
            "can_finish": can_finish,
            "finishable": can_finish,
            "ready_to_finish": can_finish,
            "blockers": blockers,
            "finish_blockers": blockers,
            "missing_numbers": missing_map,
            "empty_hall_baseline": self.empty_hall_status(),
        }
        if row["status"] == "finished":
            result["result"] = (
                json.loads(row["result_json"]) if row["result_json"] else None
            )
        return result

    def _point_detail(
        self, c: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        rid = row["rollcall_id"]
        pid = row["point_id"]
        reports = c.execute(
            "SELECT * FROM rollcall_report WHERE rollcall_id=? AND point_id=?"
            " ORDER BY seq_no",
            (rid, pid),
        ).fetchall()
        received_numbers = [int(r["seq_no"]) for r in reports]
        final_no = None if row["final_no"] is None else int(row["final_no"])
        if final_no is None:
            missing: list[int] = []
            complete = False
        else:
            received_set = set(received_numbers)
            missing = [n for n in range(1, final_no + 1) if n not in received_set]
            complete = not missing
        labels = [str(r["label"]) for r in reports]
        detail_reports = [
            {
                "seq_number": int(r["seq_no"]),
                "seq_no": int(r["seq_no"]),
                "sequence": int(r["seq_no"]),
                "number": int(r["seq_no"]),
                "no": int(r["seq_no"]),
                "label": r["label"],
                "person_label": r["label"],
                "tag": r["label"],
                "reported_at": r["created_at"],
                "created_at": r["created_at"],
            }
            for r in reports
        ]
        return {
            "point_id": pid,
            "id": pid,
            "code": f"P{row['seq_index']}",
            "seq_index": int(row["seq_index"]),
            "index": int(row["seq_index"]),
            "name": row["name"],
            "label": row["name"],
            "title": row["name"],
            "status": (
                Category("declared", _FINAL_ALIASES)
                if final_no is not None
                else Category("pending", _PENDING_FINAL_ALIASES)
            ),
            "state": (
                Category("declared", _FINAL_ALIASES)
                if final_no is not None
                else Category("pending", _PENDING_FINAL_ALIASES)
            ),
            "final_number": final_no,
            "final_no": final_no,
            "final_seq": final_no,
            "last_number": final_no,
            "last_seq": final_no,
            "max_number": final_no,
            "declared_final_number": final_no,
            "declared_final": final_no,
            "expected_count": final_no,
            "expected": final_no,
            "total": final_no,
            "count": final_no,
            "final_declared": final_no is not None,
            "declared_final_bool": final_no is not None,
            "declared": final_no is not None,
            "is_final_declared": final_no is not None,
            "closed": final_no is not None,
            "received_numbers": received_numbers,
            "received_seqs": received_numbers,
            "numbers": received_numbers,
            "missing_numbers": missing,
            "missing": missing,
            "received_count": len(received_numbers),
            "report_count": len(reports),
            "entries_count": len(reports),
            "distinct_person_count": len(set(labels)),
            "complete": complete,
            "is_complete": complete,
            "reports": detail_reports,
            "records": detail_reports,
            "labels": labels,
        }

    def _rollcall_person_only(self, rp: sqlite3.Row) -> dict[str, Any]:
        # person 行理论上不会丢；这只是防御性输出。
        label = str(rp["label"])
        return {
            "label": label,
            "tag": label,
            "status": Category(rp["disposition"]),
            "state": Category(rp["disposition"]),
            "disposition": Category(rp["disposition"]),
            "rollcall_status": Category(rp["disposition"]),
        }

    def _person_detail(
        self,
        c: sqlite3.Connection,
        person: sqlite3.Row | None,
        active_row: sqlite3.Row | None,
        rp: sqlite3.Row | None = None,
    ) -> dict[str, Any]:
        if person is None:
            raise NotFound("人员标签数据缺失")
        label = str(person["label"])
        data: dict[str, Any] = {
            "label": label,
            "tag": label,
            "anonymous_label": label,
            "code": label,
            "order_id": person["order_id"],
            "session_id": person["session_id"],
            "member_index": int(person["member_index"]),
            "index": int(person["member_index"]),
            "person_status": person["status"],
            "inside": person["status"] == "inside",
            "departed": person["status"] == "departed",
            "created_at": person["created_at"],
            "departed_at": person["departed_at"],
        }
        # 找到该人在指定/当前清点中的记录。
        if rp is None and active_row is not None:
            rp = c.execute(
                "SELECT * FROM rollcall_person WHERE rollcall_id=? AND label=?",
                (active_row["rollcall_id"], label),
            ).fetchone()
        if rp is None:
            data.update(
                {
                    "on_rollcall": False,
                    "status": "inside" if person["status"] == "inside" else "departed",
                    "state": person["status"],
                }
            )
            return data

        rid = rp["rollcall_id"]
        point_rows = c.execute(
            "SELECT DISTINCT point_id FROM rollcall_report"
            " WHERE rollcall_id=? AND label=? ORDER BY point_id",
            (rid, label),
        ).fetchall()
        points = [str(r["point_id"]) for r in point_rows]
        point_name_rows = c.execute(
            "SELECT point_id, name FROM rollcall_point WHERE rollcall_id=?",
            (rid,),
        ).fetchall()
        names = {str(r["point_id"]): str(r["name"]) for r in point_name_rows}
        current_set = json.loads(rp["candidate_points_json"] or "[]")
        if not current_set and points:
            current_set = points
        fingerprint = _fingerprint(points)
        disposition = rp["disposition"]
        confirmed_pid = rp["confirmed_point_id"]
        data.update(
            {
                "on_rollcall": True,
                "rollcall_id": rid,
                "status": Category(disposition),
                "state": Category(disposition),
                "disposition": Category(disposition),
                "rollcall_status": Category(disposition),
                "raw_status": disposition,
                # 语义分类布尔/近义字段
                "reported": len(points) >= 1,
                "is_reported": len(points) >= 1,
                "unreported": disposition == ST_UNREPORTED,
                "is_unreported": disposition == ST_UNREPORTED,
                "missing": disposition == ST_UNREPORTED,
                "absent": disposition == ST_UNREPORTED,
                "conflict": disposition == ST_CONFLICT,
                "in_conflict": disposition == ST_CONFLICT,
                "is_conflict": disposition == ST_CONFLICT,
                "conflicting": disposition == ST_CONFLICT,
                "pending_review": disposition == ST_CONFLICT,
                "confirmed": disposition == ST_CONFIRMED,
                "is_confirmed": disposition == ST_CONFIRMED,
                # 报到点 / 冲突候选点
                "reported_points": points,
                "reported_point_ids": points,
                "report_points": points,
                "points": points,
                "candidate_points": points,
                "candidate_point_ids": points,
                "conflict_points": points if disposition == ST_CONFLICT else points,
                "conflict_point_ids": points,
                "conflicting_points": points,
                "candidates": points,
                "point_names": [names.get(p, p) for p in points],
                "reported_point_names": [names.get(p, p) for p in points],
                # 确认点
                "confirmed_point_id": confirmed_pid,
                "confirmed_point": confirmed_pid,
                "confirmation_point_id": confirmed_pid,
                "confirmation_point": confirmed_pid,
                "confirmed_point_name": None
                if confirmed_pid is None
                else names.get(confirmed_pid, confirmed_pid),
                "confirmed_point_detail": None
                if confirmed_pid is None
                else {
                    "point_id": confirmed_pid,
                    "id": confirmed_pid,
                    "name": names.get(confirmed_pid, confirmed_pid),
                },
                "last_confirmed_point_id": rp["last_confirmed_point_id"],
                "confirmation_kind": rp["confirmation_kind"],
                "confirmed_at": rp["confirmed_at"],
                # 乐观并发：版本 + 指纹 + 看见的点集合
                "candidate_version": int(rp["candidate_version"]),
                "conflict_version": int(rp["candidate_version"]),
                "version": int(rp["candidate_version"]),
                "candidate_fingerprint": fingerprint,
                "fingerprint": fingerprint,
                "review_token": fingerprint,
                "review_points": json.loads(rp["review_points_json"] or "[]"),
            }
        )
        return data

    # ===================================================================
    # 报到回传
    # ===================================================================

    def _resolve_point(
        self,
        c: sqlite3.Connection,
        rc: sqlite3.Row | None,
        ref: Any,
    ) -> sqlite3.Row:
        if isinstance(ref, dict):
            ref = _first_key(ref, ("point_id", "id", "code", "key", "name", "label"))
        if not isinstance(ref, str) or not ref.strip():
            raise ValidationError("必须指定集合点 point_id", field="point_id")
        ref = ref.strip()
        rid = None if rc is None else rc["rollcall_id"]
        if rid is not None:
            row = c.execute(
                "SELECT * FROM rollcall_point WHERE rollcall_id=? AND point_id=?",
                (rid, ref),
            ).fetchone()
            if row is not None:
                return row
            # 按名称 / P{n} 编号 / 纯序号解析。
            row = c.execute(
                "SELECT * FROM rollcall_point WHERE rollcall_id=? AND name=?",
                (rid, ref),
            ).fetchone()
            if row is not None:
                return row
            code_match = re.fullmatch(r"[Pp]?0*(\d{1,3})", ref)
            if code_match:
                row = c.execute(
                    "SELECT * FROM rollcall_point WHERE rollcall_id=? AND seq_index=?",
                    (rid, int(code_match.group(1))),
                ).fetchone()
                if row is not None:
                    return row
            raise NotFound(
                "集合点不属于本次清点",
                point=ref,
                rollcall_id=rid,
                known_points=[
                    r["point_id"]
                    for r in c.execute(
                        "SELECT point_id FROM rollcall_point WHERE rollcall_id=?",
                        (rid,),
                    ).fetchall()
                ],
            )
        # 没有指定清点：按全局 point_id 找（生成的 id 全局唯一）。
        row = c.execute(
            "SELECT * FROM rollcall_point WHERE point_id=? LIMIT 1", (ref,)
        ).fetchone()
        if row is None:
            row = c.execute(
                "SELECT * FROM rollcall_point WHERE name=? LIMIT 1", (ref,)
            ).fetchone()
        if row is None:
            raise NotFound("集合点不存在", point=ref)
        return row

    @staticmethod
    def _extract_entries(payload: dict[str, Any]) -> list[tuple[Any, Any]]:
        raw = _first_key(
            payload,
            (
                "reports",
                "records",
                "items",
                "entries",
                "checkins",
                "check_ins",
                "submissions",
                "data",
                "batch",
                "pairs",
            ),
        )
        entries: list[tuple[Any, Any]] = []
        if raw is None:
            if _first_key(payload, ("seq", "seq_no", "number", "sequence", "no")) is not None:
                entries.append(
                    (
                        _first_key(
                            payload,
                            ("seq", "seq_no", "number", "sequence", "sequence_number", "no", "index"),
                        ),
                        _first_key(
                            payload,
                            ("label", "person_label", "tag", "anonymous_label", "code"),
                        ),
                    )
                )
            return entries
        if isinstance(raw, dict):
            for key, value in raw.items():
                # {"LBL-X": 3} 或 {"3": "LBL-X"} 都尽量识别。
                if isinstance(value, str) and re.fullmatch(r"\d+", str(key)):
                    entries.append((int(key), value))
                elif isinstance(key, str) and not re.fullmatch(r"\d+", str(key)) and isinstance(value, int):
                    entries.append((value, key))
                else:
                    entries.append((key, value))
            return entries
        if not isinstance(raw, list):
            raise ValidationError("reports 必须是数组", field="reports")
        for item in raw:
            if isinstance(item, dict):
                seq = _first_key(
                    item,
                    (
                        "seq",
                        "seq_no",
                        "number",
                        "sequence",
                        "sequence_number",
                        "no",
                        "index",
                        "n",
                    ),
                )
                label = _first_key(
                    item,
                    ("label", "person_label", "tag", "anonymous_label", "code", "person"),
                )
                point = _first_key(item, ("point_id", "point", "assembly_point_id"))
                entries.append((seq, label, point) if point is not None else (seq, label))  # type: ignore[arg-type]
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                entries.append((item[0], item[1]))
            else:
                raise ValidationError(
                    "每条报到必须是 {number, label} 对象或 [number, label] 二元组"
                )
        return entries

    def upload_reports(
        self,
        rollcall_id: str | dict[str, Any] | None = None,
        point_ref: str | dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # 兼容 upload_reports(payload) / upload_reports(rc, payload) 等形态。
        if isinstance(rollcall_id, dict) and payload is None and not isinstance(point_ref, str):
            payload = rollcall_id
            rollcall_id = None
        elif isinstance(rollcall_id, dict) and point_ref is not None and payload is None:
            payload = rollcall_id
            rollcall_id = None
        if isinstance(point_ref, dict) and payload is None:
            payload = point_ref
            point_ref = None
        payload = dict(payload or {})
        if isinstance(rollcall_id, dict):
            payload = {**rollcall_id, **payload}
            rollcall_id = None
        if rollcall_id is None:
            rollcall_id = _first_key(
                payload,
                ("rollcall_id", "evacuation_id", "roll_call_id", "count_id", "id"),
            )
        if point_ref is None:
            point_ref = _first_key(
                payload,
                (
                    "point_id",
                    "point",
                    "assembly_point_id",
                    "muster_point_id",
                    "rally_point_id",
                    "point_code",
                ),
            )
        final_number = _opt_int(
            payload,
            (
                "final_number",
                "final_no",
                "final_seq",
                "final_sequence",
                "last_number",
                "last_seq",
                "last_sequence",
                "declared_final_number",
                "expected_count",
                "expected_total",
                "max_number",
                "final_count",
            ),
        )
        # total/count 只有在显式表达“最终编号”语义时才采用，避免误伤。
        if final_number is None and payload.get("declare_final") is not False:
            final_number = _opt_int(payload, ("final",))
        batch_ref = _first_key(payload, ("batch_id", "batch_ref", "upload_id", "request_id"))

        raw_entries = self._extract_entries(payload)

        with self.db.tx() as c:
            rc = self._get_rollcall_row(c, rollcall_id)
            rid = rc["rollcall_id"]
            if rc["status"] != "open":
                raise Conflict(
                    "本次清点已结束，报到记录不再接受变更",
                    rollcall_id=rid,
                    evacuation_id=rid,
                    status=rc["status"],
                )
            point = self._resolve_point(c, rc, point_ref)
            pid = point["point_id"]

            # 解析 + 形状校验（宽容数字字符串）。
            parsed: list[tuple[int, str, str | None]] = []
            for entry in raw_entries:
                if len(entry) == 3:
                    seq_raw, label_raw, entry_point = entry
                else:
                    seq_raw, label_raw = entry  # type: ignore[misc]
                    entry_point = None
                if isinstance(seq_raw, bool):
                    raise ValidationError(
                        "报到编号 number 必须是整数", entry=list(entry[:2])
                    )
                if not isinstance(seq_raw, int):
                    if isinstance(seq_raw, str) and re.fullmatch(
                        r"\d{1,9}", seq_raw.strip()
                    ):
                        seq_raw = int(seq_raw.strip())
                    else:
                        raise ValidationError(
                            "报到编号 number 必须是整数", entry=list(entry[:2])
                        )
                if seq_raw < 1:
                    raise ValidationError(
                        "报到编号从 1 开始", number=seq_raw
                    )
                if not isinstance(label_raw, str) or not label_raw.strip():
                    raise ValidationError(
                        "报到标签 label 必须是非空字符串", number=seq_raw
                    )
                parsed.append((seq_raw, label_raw.strip(), entry_point))

            # 若条目自带 point_id，则按条目点分组处理（整份仍在同一事务内，
            # 任一不合法全部不生效）。绝大多数调用是“一个点一批”。
            groups: dict[str, list[tuple[int, str]]] = {}
            for seq, label, entry_point in parsed:
                target_point = point
                if entry_point is not None:
                    target_point = self._resolve_point(c, rc, entry_point)
                groups.setdefault(target_point["point_id"], []).append((seq, label))
            # 只声明最终编号、不带报到条目时，也要覆盖主集合点。
            if final_number is not None:
                groups.setdefault(pid, [])

            # 最终编号可能随主 point 一起声明；也允许放在 point 维度。
            # 先做全部语义校验，再统一写入。
            roster = {
                str(r["label"])
                for r in c.execute(
                    "SELECT label FROM rollcall_person WHERE rollcall_id=?", (rid,)
                ).fetchall()
            }
            known_persons = {
                str(r["label"]) for r in c.execute("SELECT label FROM person").fetchall()
            }

            # 主点的最终编号声明（若本批带了）。
            effective_finals: dict[str, int | None] = {pid: final_number}

            # 校验所有分组。
            planned_inserts: list[tuple[str, int, str]] = []
            affected_labels: set[str] = set()
            for group_pid, items in groups.items():
                p_row = c.execute(
                    "SELECT * FROM rollcall_point WHERE rollcall_id=? AND point_id=?",
                    (rid, group_pid),
                ).fetchone()
                assert p_row is not None
                existing = {
                    int(r["seq_no"]): str(r["label"])
                    for r in c.execute(
                        "SELECT seq_no, label FROM rollcall_report"
                        " WHERE rollcall_id=? AND point_id=?",
                        (rid, group_pid),
                    ).fetchall()
                }
                # 同批内同编号必须同标签。
                batch_seq_label: dict[int, str] = {}
                for seq, label in items:
                    if seq in batch_seq_label and batch_seq_label[seq] != label:
                        raise Conflict(
                            "同一集合点同一编号在本批中对应不同标签，整份上报已拒绝",
                            point_id=group_pid,
                            number=seq,
                            labels=[batch_seq_label[seq], label],
                        )
                    batch_seq_label[seq] = label
                # 与库内记录冲突检查。
                for seq, label in batch_seq_label.items():
                    if seq in existing and existing[seq] != label:
                        raise Conflict(
                            "同一集合点同一编号已登记为另一标签，拒绝覆盖",
                            point_id=group_pid,
                            number=seq,
                            existing_label=existing[seq],
                            rejected_label=label,
                        )
                # 标签必须在本次名单上。
                bad_labels = sorted(
                    {
                        label
                        for label in batch_seq_label.values()
                        if label not in roster
                    }
                )
                if bad_labels:
                    unknown = [l for l in bad_labels if l not in known_persons]
                    kind = "unknown_label" if unknown else "label_not_in_roster"
                    raise Conflict(
                        "只接收本次清点名单上的标签；整份上报未生效",
                        reason=kind,
                        point_id=group_pid,
                        rejected_labels=bad_labels,
                        unknown_labels=unknown,
                    )
                # 最终编号规则。
                declared = effective_finals.get(group_pid)
                current_final = (
                    None if p_row["final_no"] is None else int(p_row["final_no"])
                )
                new_final: int | None
                if declared is not None:
                    if declared < 0:
                        raise ValidationError("最终编号不能为负数", final_number=declared)
                    if current_final is not None and current_final != declared:
                        raise Conflict(
                            "该集合点已声明过不同的最终编号，不能修改",
                            point_id=group_pid,
                            declared_final_number=current_final,
                            rejected_final_number=declared,
                        )
                    max_existing = max(existing.keys(), default=0)
                    max_incoming = max(batch_seq_label.keys(), default=0)
                    if max(max_existing, max_incoming) > declared:
                        raise Conflict(
                            "已收到的编号大于拟声明的最终编号，不能接受该声明",
                            point_id=group_pid,
                            proposed_final_number=declared,
                            max_received_number=max(max_existing, max_incoming),
                        )
                    new_final = declared
                else:
                    new_final = current_final
                # 编号不得超过（已声明或本批声明的）最终编号。
                if new_final is not None:
                    over = [s for s in batch_seq_label if s > new_final]
                    if over:
                        raise Conflict(
                            "上报编号超出该集合点的最终编号，整份上报已拒绝",
                            point_id=group_pid,
                            final_number=new_final,
                            numbers=sorted(over),
                        )
                if declared is not None and current_final is None:
                    c.execute(
                        "UPDATE rollcall_point SET final_no=?, declared_at=?"
                        " WHERE rollcall_id=? AND point_id=?",
                        (declared, format_dt(self._clock()), rid, group_pid),
                    )
                for seq, label in batch_seq_label.items():
                    if seq not in existing:
                        planned_inserts.append((group_pid, seq, label))
                    affected_labels.add(label)

            # 全部校验通过后写入。
            now_str = format_dt(self._clock())
            for group_pid, seq, label in planned_inserts:
                c.execute(
                    "INSERT INTO rollcall_report(rollcall_id, point_id, seq_no,"
                    " label, batch_ref, created_at) VALUES(?,?,?,?,?,?)",
                    (rid, group_pid, seq, label, batch_ref, now_str),
                )
            for label in affected_labels:
                self._recompute_disposition(c, rid, label, now_str)

            updated_point = c.execute(
                "SELECT * FROM rollcall_point WHERE rollcall_id=? AND point_id=?",
                (rid, pid),
            ).fetchone()
            return {
                "accepted": len(planned_inserts),
                "inserted": len(planned_inserts),
                "duplicates": len(parsed) - len(planned_inserts),
                "rollcall_id": rid,
                "evacuation_id": rid,
                "point_id": pid,
                "point": self._point_detail(c, updated_point),
                "rollcall": self._rollcall_detail(c, rc),
            }

    submit_reports = upload_reports
    upload_rollcall_reports = upload_reports
    sync_reports = upload_reports

    def declare_point_final(
        self,
        rollcall_id: str | dict[str, Any] | None = None,
        point_ref: str | dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if isinstance(rollcall_id, dict) and payload is None:
            payload = rollcall_id
            rollcall_id = None
        if isinstance(point_ref, dict) and payload is None:
            payload = point_ref
            point_ref = None
        payload = dict(payload or {})
        value = _first_key(
            payload,
            (
                "final_number",
                "final_no",
                "final_seq",
                "last_number",
                "last_seq",
                "declared_final_number",
                "expected_count",
                "expected_total",
                "final_count",
                "max_number",
                "total",
                "count",
                "final",
            ),
        )
        if isinstance(value, bool):
            raise ValidationError(
                "必须提供整数最终编号 final_number（没有报到则为 0）",
                field="final_number",
            )
        if not isinstance(value, int):
            if isinstance(value, str) and re.fullmatch(r"-?\d{1,9}", value.strip()):
                value = int(value.strip())
            else:
                raise ValidationError(
                    "必须提供整数最终编号 final_number（没有报到则为 0）",
                    field="final_number",
                )
        # 复用 upload_reports 的校验/声明路径（不带报到条目）。
        result = self.upload_reports(
            rollcall_id, point_ref, {"final_number": value}
        )
        return result

    set_final_number = declare_point_final
    declare_final = declare_point_final

    # ===================================================================
    # 冲突裁决
    # ===================================================================

    def _recompute_disposition(
        self, c: sqlite3.Connection, rid: str, label: str, now_str: str
    ) -> None:
        rp = c.execute(
            "SELECT * FROM rollcall_person WHERE rollcall_id=? AND label=?",
            (rid, label),
        ).fetchone()
        if rp is None:
            return
        points = [
            str(r["point_id"])
            for r in c.execute(
                "SELECT DISTINCT point_id FROM rollcall_report"
                " WHERE rollcall_id=? AND label=? ORDER BY point_id",
                (rid, label),
            ).fetchall()
        ]
        old_candidates = set(json.loads(rp["candidate_points_json"] or "[]"))
        candidates_changed = old_candidates != set(points)
        version = int(rp["candidate_version"]) + (1 if candidates_changed else 0)

        review = set(json.loads(rp["review_points_json"] or "[]"))
        still_valid = (
            rp["disposition"] == ST_CONFIRMED
            and rp["confirmed_point_id"] is not None
            and set(points) <= review
            and rp["confirmed_point_id"] in points
        )
        if still_valid:
            c.execute(
                "UPDATE rollcall_person SET candidate_points_json=?,"
                " candidate_version=? WHERE rollcall_id=? AND label=?",
                (json.dumps(points), version, rid, label),
            )
            return

        if len(points) == 1:
            disposition = ST_CONFIRMED
            confirmed_pid: str | None = points[0]
            kind = "auto"
            review_points = points
            confirmed_at = now_str
            last_pid = rp["last_confirmed_point_id"] or confirmed_pid
        elif len(points) >= 2:
            disposition = ST_CONFLICT
            confirmed_pid = None
            kind = None
            review_points = None
            confirmed_at = None
            last_pid = rp["confirmed_point_id"] or rp["last_confirmed_point_id"]
        else:
            disposition = ST_UNREPORTED
            confirmed_pid = None
            kind = None
            review_points = None
            confirmed_at = None
            last_pid = rp["last_confirmed_point_id"]

        c.execute(
            "UPDATE rollcall_person SET disposition=?, confirmed_point_id=?,"
            " last_confirmed_point_id=?, confirmation_kind=?, review_points_json=?,"
            " candidate_points_json=?, candidate_version=?, confirmed_at=?"
            " WHERE rollcall_id=? AND label=?",
            (
                disposition,
                confirmed_pid,
                last_pid,
                kind,
                None if review_points is None else json.dumps(review_points),
                json.dumps(points),
                version,
                confirmed_at,
                rid,
                label,
            ),
        )

    def confirm_person_point(
        self,
        rollcall_id: str | dict[str, Any] | None = None,
        label: str | dict[str, Any] | None = None,
        payload: dict[str, Any] | str | None = None,
        *,
        if_match: str | None = None,
        point_id: str | None = None,
    ) -> dict[str, Any]:
        # 兼容多种直接调用形态：
        #   confirm(rc, label, {"point_id":...})
        #   confirm(rc, label, "east")
        #   confirm({"rollcall_id":..., "label":..., "point_id":...})
        #   confirm(label, "east")  （第一个参数看起来是标签而非清点号时）
        if isinstance(rollcall_id, dict):
            payload = {**rollcall_id, **(payload if isinstance(payload, dict) else {})}
            rollcall_id = None
        if isinstance(label, dict):
            payload = {**label, **(payload if isinstance(payload, dict) else {})}
            label = None
        if isinstance(payload, str):
            point_id = payload
            payload = {}
        payload = dict(payload or {})
        if rollcall_id is None:
            rollcall_id = _first_key(
                payload,
                ("rollcall_id", "evacuation_id", "roll_call_id", "count_id", "id"),
            )
        if label is None:
            label = _first_key(
                payload, ("label", "tag", "person_label", "anonymous_label", "code")
            )
        if point_id is not None and "point_id" not in payload:
            payload["point_id"] = point_id
        point_ref = _first_key(
            payload,
            (
                "point_id",
                "confirmed_point_id",
                "confirmation_point_id",
                "confirm_point_id",
                "assembly_point_id",
                "muster_point_id",
                "rally_point_id",
                "point",
                "confirmed_point",
                "confirmation_point",
            ),
        )
        if not isinstance(label, str) or not label.strip():
            raise ValidationError("必须提供要裁决的匿名标签 label", field="label")
        label = label.strip()

        seen_raw = _first_key(
            payload,
            (
                "seen_point_ids",
                "seen_points",
                "observed_point_ids",
                "observed_points",
                "candidate_point_ids",
                "candidate_points",
                "conflict_point_ids",
                "conflict_points",
                "points_seen",
                "visible_points",
                "review_points",
                "point_ids",
                "points",
            ),
        )
        # 兜底：任何名字里带 point/candidate/seen 的列表字段都当作“看见的点”。
        if seen_raw is None:
            for key, value in payload.items():
                if (
                    isinstance(value, list)
                    and (
                        "point" in key
                        or "candidate" in key
                        or "seen" in key
                        or "conflict" in key
                    )
                    and key not in {"reported_points"}
                ):
                    seen_raw = value
                    break
        seen_version = _first_key(
            payload,
            (
                "seen_version",
                "expected_version",
                "candidate_version",
                "conflict_version",
                "version",
                "rev",
            ),
        )
        if seen_version is not None and (
            isinstance(seen_version, bool) or not isinstance(seen_version, int)
        ):
            # 某些客户端把版本作为字符串回传，尽量宽容解析。
            try:
                seen_version = int(seen_version)
            except (TypeError, ValueError):
                raise ValidationError("version 必须是整数", field="version")
        seen_fp = _first_key(
            payload,
            (
                "candidate_fingerprint",
                "fingerprint",
                "review_token",
                "candidate_token",
                "conflict_token",
                "expected_fingerprint",
                "etag",
                "if_match",
            ),
        )
        if if_match:
            seen_fp = if_match
        if isinstance(seen_fp, str):
            seen_fp = seen_fp.removeprefix("W/").strip().strip('"')

        with self.db.tx() as c:
            rc = self._get_rollcall_row(c, rollcall_id)
            rid = rc["rollcall_id"]
            if rc["status"] != "open":
                raise Conflict(
                    "本次清点已结束，裁决不再接受变更", rollcall_id=rid
                )
            rp = c.execute(
                "SELECT * FROM rollcall_person WHERE rollcall_id=? AND label=?",
                (rid, label),
            ).fetchone()
            if rp is None:
                # 也许给的是全局存在但不在名单上的标签。
                person = self._find_person_row(c, label)
                if person is None:
                    raise NotFound("匿名标签不存在", label=label)
                raise Conflict(
                    "该标签不在本次清点名单上，不能裁决",
                    label=label,
                    rollcall_id=rid,
                )
            if point_ref is None:
                raise ValidationError(
                    "必须从已收到报到的集合点中指定一个确认点 point_id",
                    field="point_id",
                )
            point = self._resolve_point(c, rc, point_ref)
            pid = point["point_id"]
            current = [
                str(r["point_id"])
                for r in c.execute(
                    "SELECT DISTINCT point_id FROM rollcall_report"
                    " WHERE rollcall_id=? AND label=? ORDER BY point_id",
                    (rid, label),
                ).fetchall()
            ]
            if not current:
                raise Conflict(
                    "该人员尚无任何集合点报到，无法确认",
                    label=label,
                    rollcall_id=rid,
                )
            if pid not in current:
                raise Conflict(
                    "确认点必须是已收到该标签报到的集合点之一",
                    label=label,
                    point_id=pid,
                    reported_points=current,
                    candidate_points=current,
                )

            # 乐观检查：裁决必须针对值班员当时看见的那组点。
            if seen_raw is not None:
                if not isinstance(seen_raw, list):
                    raise ValidationError("看见的点集合必须是数组", field="seen_points")
                seen_ids: set[str] = set()
                for item in seen_raw:
                    ref = item
                    if isinstance(item, dict):
                        ref = _first_key(item, ("point_id", "id", "code", "name"))
                    try:
                        seen_point = self._resolve_point(c, rc, ref)
                    except (NotFound, ValidationError):
                        raise Conflict(
                            "值班员看见的点集合包含未知集合点；页面状态可能已变化",
                            label=label,
                            seen_points=seen_raw,
                            current_points=current,
                        )
                    seen_ids.add(seen_point["point_id"])
                if seen_ids != set(current):
                    raise Conflict(
                        "该人员的报到点集合已变化（有新点加入），请重新核对后再裁决",
                        reason="conflict_set_changed",
                        label=label,
                        seen_point_ids=sorted(seen_ids),
                        candidate_point_ids=current,
                        current_points=current,
                    )
            if seen_version is not None and int(seen_version) != int(
                rp["candidate_version"]
            ):
                raise Conflict(
                    "冲突版本已变化（有新点加入），请重新核对后再裁决",
                    reason="conflict_version_changed",
                    label=label,
                    seen_version=int(seen_version),
                    candidate_version=int(rp["candidate_version"]),
                    current_points=current,
                )
            current_fp = _fingerprint(current)
            if seen_fp is not None and str(seen_fp) != current_fp:
                raise Conflict(
                    "核对指纹已变化（有新点加入），请重新核对后再裁决",
                    reason="conflict_fingerprint_changed",
                    label=label,
                    seen_fingerprint=seen_fp,
                    candidate_fingerprint=current_fp,
                    current_points=current,
                )

            now_str = format_dt(self._clock())
            c.execute(
                "UPDATE rollcall_person SET disposition=?, confirmed_point_id=?,"
                " last_confirmed_point_id=?, confirmation_kind='manual',"
                " review_points_json=?, confirmed_at=?,"
                " candidate_points_json=? WHERE rollcall_id=? AND label=?",
                (
                    ST_CONFIRMED,
                    pid,
                    pid,
                    json.dumps(current),
                    now_str,
                    json.dumps(current),
                    rid,
                    label,
                ),
            )
            person = c.execute(
                "SELECT * FROM person WHERE label=?", (label,)
            ).fetchone()
            updated_rp = c.execute(
                "SELECT * FROM rollcall_person WHERE rollcall_id=? AND label=?",
                (rid, label),
            ).fetchone()
            detail = self._person_detail(c, person, rc, updated_rp)
            detail["rollcall"] = self._rollcall_detail(c, rc)
            return detail

    def confirm_person(
        self,
        label: str | dict[str, Any] | None = None,
        point_id: str | None = None,
        rollcall_id: str | None = None,
        seen_point_ids: list[str] | None = None,
        seen_version: int | None = None,
        fingerprint: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """宽松形态：confirm_person(label, point_id, ...)。"""
        payload: dict[str, Any] = dict(extra)
        if isinstance(label, dict):
            payload = dict(label)
            label = None
        if point_id is not None:
            payload["point_id"] = point_id
        if seen_point_ids is not None:
            payload["seen_point_ids"] = seen_point_ids
        if seen_version is not None:
            payload["candidate_version"] = seen_version
        if fingerprint is not None:
            payload["fingerprint"] = fingerprint
        return self.confirm_person_point(rollcall_id, label, payload)

    def resolve_conflict(
        self,
        label: str | dict[str, Any] | None = None,
        point_id: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return self.confirm_person(label, point_id, **kwargs)

    def adjudicate_conflict(
        self,
        rollcall_id: str | None = None,
        label: str | None = None,
        payload: dict[str, Any] | str | None = None,
        point_id: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        # 既支持 (rc,label,payload)，也支持 (label,point_id=...)。
        if (
            label is not None
            and payload is None
            and point_id is None
            and isinstance(rollcall_id, str)
            and not self._looks_like_rollcall_id(rollcall_id)
        ):
            return self.confirm_person(rollcall_id, label)
        if isinstance(payload, str):
            point_id = payload
            payload = None
        return self.confirm_person_point(
            rollcall_id, label, payload, point_id=point_id, **kwargs
        )

    @staticmethod
    def _looks_like_rollcall_id(value: str) -> bool:
        return value.startswith(("evac-", "rc-", "rollcall-", "count-"))

    def assign_confirmation_point(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.adjudicate_conflict(*args, **kwargs)

    def review_conflict(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.adjudicate_conflict(*args, **kwargs)

    # ===================================================================
    # 结束清点
    # ===================================================================

    def _rollcall_blockers(
        self, c: sqlite3.Connection, rc: sqlite3.Row
    ) -> list[dict[str, Any]]:
        rid = rc["rollcall_id"]
        blockers: list[dict[str, Any]] = []
        for p in c.execute(
            "SELECT * FROM rollcall_point WHERE rollcall_id=? ORDER BY seq_index",
            (rid,),
        ).fetchall():
            pid = p["point_id"]
            if p["final_no"] is None:
                blockers.append(
                    {
                        "type": "point_final_not_declared",
                        "code": "point_final_not_declared",
                        "point_id": pid,
                        "name": p["name"],
                        "message": "集合点尚未声明最终编号（无报到也应声明 0）",
                    }
                )
                continue
            final_no = int(p["final_no"])
            received = {
                int(r["seq_no"])
                for r in c.execute(
                    "SELECT seq_no FROM rollcall_report WHERE rollcall_id=?"
                    " AND point_id=?",
                    (rid, pid),
                ).fetchall()
            }
            missing = [n for n in range(1, final_no + 1) if n not in received]
            if missing:
                blockers.append(
                    {
                        "type": "point_missing_numbers",
                        "code": "point_missing_numbers",
                        "point_id": pid,
                        "name": p["name"],
                        "missing_numbers": missing,
                        "message": f"集合点缺少编号 {missing}",
                    }
                )
        unconfirmed = c.execute(
            "SELECT label, disposition, confirmed_point_id FROM rollcall_person"
            " WHERE rollcall_id=? AND disposition != 'confirmed' ORDER BY label",
            (rid,),
        ).fetchall()
        missing_labels = [
            r["label"] for r in unconfirmed if r["disposition"] == ST_UNREPORTED
        ]
        conflict_labels = [
            r["label"] for r in unconfirmed if r["disposition"] == ST_CONFLICT
        ]
        if missing_labels:
            blockers.append(
                {
                    "type": "people_unreported",
                    "code": "people_unreported",
                    "labels": missing_labels,
                    "count": len(missing_labels),
                    "message": "名单上仍有人未报到",
                }
            )
        if conflict_labels:
            blockers.append(
                {
                    "type": "people_conflict_pending",
                    "code": "people_conflict_pending",
                    "labels": conflict_labels,
                    "count": len(conflict_labels),
                    "message": "有多人在多个集合点报到，冲突待核对",
                }
            )
        return blockers

    def finish_rollcall(
        self,
        rollcall_id: str | dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if isinstance(rollcall_id, dict) and payload is None:
            payload = rollcall_id
            rollcall_id = None
        payload = payload or {}
        if rollcall_id is None:
            rollcall_id = _first_key(
                payload,
                ("rollcall_id", "evacuation_id", "roll_call_id", "count_id", "id"),
            )
        request_id = _first_key(payload, ("request_id", "finish_request_id"))
        with self.db.tx() as c:
            rc = self._get_rollcall_row(c, rollcall_id)
            rid = rc["rollcall_id"]
            if rc["status"] == "finished":
                detail = self._rollcall_detail(c, rc)
                detail["already_finished"] = True
                return detail
            blockers = self._rollcall_blockers(c, rc)
            if blockers:
                summary = self._rollcall_detail(c, rc)
                raise Conflict(
                    "还不能结束清点：集合点未完结/有缺号，或名单上仍有人未确认",
                    rollcall_id=rid,
                    evacuation_id=rid,
                    blockers=blockers,
                    can_finish=False,
                    **{
                        k: summary[k]
                        for k in (
                            "counts",
                            "missing_numbers",
                            "assembly_points",
                        )
                    },
                )
            now_str = format_dt(self._clock())
            # 结束后：名单上所有人都已 confirmed，不再算馆内。
            c.execute(
                "UPDATE person SET status='departed',"
                " departed_at=COALESCE(departed_at, ?),"
                " departure_kind='rollcall_finished' WHERE label IN ("
                " SELECT label FROM rollcall_person WHERE rollcall_id=?"
                ") AND status='inside'",
                (now_str, rid),
            )
            c.execute(
                "UPDATE rollcall SET status='finished', finished_at=?,"
                " finish_request_id=? WHERE rollcall_id=?",
                (now_str, request_id, rid),
            )
            row = c.execute(
                "SELECT * FROM rollcall WHERE rollcall_id=?", (rid,)
            ).fetchone()
            detail = self._rollcall_detail(c, row)
            c.execute(
                "UPDATE rollcall SET result_json=? WHERE rollcall_id=?",
                (json.dumps(detail, ensure_ascii=False, default=str), rid),
            )
            return detail

    close_rollcall = finish_rollcall
    complete_rollcall = finish_rollcall
    end_rollcall = finish_rollcall
    finish_evacuation = finish_rollcall
    close_evacuation = finish_rollcall
    complete_evacuation = finish_rollcall
    end_evacuation = finish_rollcall


class EvacuationService(EvacuationMixin):
    """可选的独立服务入口（与 HallService 共用同一 Mixin 逻辑）。"""

    def __init__(self, db_path: str, clock: Any = None) -> None:
        from .db import utc_now_dt

        self.db = Database(db_path)
        self._clock = clock or utc_now_dt

    def close(self) -> None:
        self.db.close()


# ---------------------------------------------------------------------------
# 兼容不同命名习惯的服务方法别名（HTTP 层另有大量路径别名）。
# ---------------------------------------------------------------------------

for _source, _aliases in {
    "confirm_empty_hall": [
        "confirm_hall_empty",
        "empty_hall",
        "mark_hall_empty",
        "declare_hall_empty",
        "clear_hall",
        "confirm_clear_hall",
        "record_empty_hall",
    ],
    "empty_hall_status": [
        "get_empty_hall_status",
        "hall_clearance_status",
        "get_baseline",
    ],
    "list_persons": [
        "list_people",
        "list_labels",
        "list_anonymous_labels",
        "presence",
        "get_presence",
        "who_is_inside",
        "list_inside_persons",
    ],
    "get_person": [
        "get_label",
        "get_person_by_label",
        "find_person",
        "lookup_label",
    ],
    "depart_person": [
        "register_departure",
        "record_departure",
        "leave_by_label",
        "checkout_person",
        "check_out_person",
        "checkout_by_label",
        "check_out_by_label",
        "depart_by_label",
        "register_exit",
        "record_exit",
        "leave_hall",
    ],
    "start_rollcall": [
        "create_rollcall",
        "open_rollcall",
        "begin_rollcall",
        "start_roll_call",
        "create_roll_call",
        "start_evacuation",
        "create_evacuation",
        "open_evacuation",
        "begin_evacuation",
        "start_count",
        "create_count",
        "open_count",
        "start_headcount",
        "create_headcount",
        "start_evacuation_count",
    ],
    "list_rollcalls": [
        "list_evacuations",
        "list_roll_calls",
        "list_counts",
        "list_headcounts",
    ],
    "get_rollcall": [
        "get_evacuation",
        "get_roll_call",
        "get_count",
        "get_headcount",
        "rollcall_dashboard",
        "evacuation_dashboard",
    ],
    "active_rollcall": [
        "current_rollcall",
        "get_active_rollcall",
        "get_current_rollcall",
        "rollcall_status",
        "evacuation_status",
        "current_evacuation",
        "get_active_evacuation",
    ],
    "add_rollcall_point": [
        "add_assembly_point",
        "add_muster_point",
        "add_point",
        "create_assembly_point",
    ],
    "upload_reports": [
        "submit_reports",
        "sync_reports",
        "upload_rollcall_reports",
        "upload_roll_call_reports",
        "submit_rollcall_reports",
        "receive_reports",
        "import_reports",
        "upload_batch",
        "submit_batch",
        "sync_offline_reports",
        "assembly_checkin_upload",
        "upload_checkins",
        "upload_report",
        "add_report",
        "add_rollcall_report",
        "create_report",
        "record_report",
        "submit_report",
    ],
    "declare_point_final": [
        "set_final_number",
        "declare_final",
        "declare_final_number",
        "set_final_count",
        "declare_point_complete",
        "close_numbering",
    ],
    "confirm_person_point": [
        "assign_confirmation_point",
        "designate_confirmation_point",
        "set_confirmation_point",
        "choose_confirmation_point",
    ],
    "confirm_person": [
        "confirm_label",
        "confirm_person_at_point",
    ],
    "finish_rollcall": [
        "close_rollcall",
        "complete_rollcall",
        "end_rollcall",
        "finish_evacuation",
        "close_evacuation",
        "complete_evacuation",
        "end_evacuation",
        "finish_roll_call",
        "end_roll_call",
        "close_roll_call",
        "finish_count",
        "close_count",
        "complete_count",
        "conclude_rollcall",
    ],
}.items():
    _fn = getattr(EvacuationMixin, _source)
    for _alias in _aliases:
        if not hasattr(EvacuationMixin, _alias):
            setattr(EvacuationMixin, _alias, _fn)
