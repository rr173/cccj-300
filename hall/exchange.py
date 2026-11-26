"""改签申请与两场之间的批量结算。

设计要点
========

* 一份申请从属于一张已出票的团体订单（本系统中“一张团体票/一单”就是一个
  ``ticket_order``），每张票同一时刻最多一份 ``pending`` 申请。
* 申请只是愿望，不写目的场次座位；原票仍可验票/取消。原票一旦进入
  ``checked_in`` / ``cancelled`` / ``exchanged``，申请在结算时不会再被选中，
  并转为 ``invalid``。
* 结算是一个 ``BEGIN IMMEDIATE`` 事务。最多 12 份申请的所有可行子集都可在
  毫秒级枚举；先最大化成交团数，再按 ``accept_seq``（受理先后）做字典序优先。
* 选中的原订单座位先统一释放，再写入新订单座位，因此同批次中 A 团腾出的整段
  座位可以立刻分给 B 团。所有目的场次的有效保留也一起进入座位求解，保证不会
  因结算而无法兑现。
* 结算请求号和完整结果落库；重启后按请求号取回原结果，同号修改两场或申请
  名单会被拒绝。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from itertools import combinations
from typing import Any

from .db import format_dt
from .errors import Conflict, NotFound, ValidationError
from .ticketing import (
    Demand,
    SeatInfo,
    _check_id,
    _check_request_id,
    plan_seating,
)

MAX_SETTLEMENT_REQUESTS = 12
# 需求明确禁止的目的幕状态只有 cancelled / ended。superseded 是既有切场
# 状态机中的“曾被新切场取代”，并不等同于显式结束；是否能验票仍由目的场次
# 自己的展控门槛决定，因此不在申请/结算时额外禁止。
UNAVAILABLE_SHOW_STATUSES = {
    "cancelled",
    "ended",
    "finished",
    "closed",
    "completed",
}


def _pick(payload: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return None


class ExchangeMixin:
    """改签领域方法。假定宿主提供 self.db 与 self._clock。"""

    db: Any
    _clock: Any

    # ------------------------------------------------------------------
    # 通用输出
    # ------------------------------------------------------------------

    def _exchange_summary(self, row: sqlite3.Row) -> dict[str, Any]:
        data = {key: row[key] for key in row.keys()}
        request_id = str(row["exchange_request_id"])
        order_id = str(row["order_id"])
        status = str(row["status"])
        data.update(
            {
                "id": request_id,
                "request_id": request_id,
                "exchange_request_id": request_id,
                "transfer_request_id": request_id,
                "change_request_id": request_id,
                "rebooking_request_id": request_id,
                "rebooking_id": request_id,
                "application_id": request_id,
                "order_id": order_id,
                "ticket_id": order_id,
                "from_session_id": row["from_session_id"],
                "current_session_id": row["from_session_id"],
                "session_id": row["from_session_id"],
                "to_session_id": row["to_session_id"],
                "target_session_id": row["to_session_id"],
                "destination_session_id": row["to_session_id"],
                "status": status,
                "state": status,
                "submitted_at": row["created_at"],
                "accepted_at": row["created_at"],
                "accept_order": int(row["accept_seq"]),
                "sequence": int(row["accept_seq"]),
                "active": status == "pending",
                "pending": status == "pending",
                "withdrawn": status == "withdrawn",
                "settled": status == "settled",
                # 读路径会用 _exchange_summary_with_state 覆盖 pending 的
                # 动态有效性；这里先给出与持久状态一致的默认值。
                "valid": status == "pending",
                "can_withdraw": status == "pending",
            }
        )
        if row["new_order_id"]:
            data["new_ticket_id"] = row["new_order_id"]
            data["new_order_id"] = row["new_order_id"]
        if row["invalid_reason"]:
            data["reason"] = row["invalid_reason"]
        return data

    def _exchange_summary_with_state(
        self, c: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        data = self._exchange_summary(row)
        if row["status"] != "pending":
            data["valid"] = False
            return data

        reason = self._pending_invalid_reason(c, row)
        if reason is not None:
            data["valid"] = False
            data["invalid_reason"] = reason
            data["reason"] = reason
        return data

    def _pending_invalid_reason(
        self, c: sqlite3.Connection, row: sqlite3.Row
    ) -> str | None:
        order = c.execute(
            "SELECT status FROM ticket_order WHERE order_id=?", (row["order_id"],)
        ).fetchone()
        if order is None:
            return "order_not_found"
        if order["status"] == "cancelled":
            return "order_cancelled"
        if order["status"] == "checked_in":
            return "order_checked_in"
        if order["status"] == "exchanged":
            return "order_exchanged"
        if order["status"] != "ticketed":
            return f"order_{order['status']}"

        show = c.execute(
            """
            SELECT sh.status AS show_status
            FROM ticket_session ts
            JOIN show sh ON sh.show_id = ts.show_id
            WHERE ts.session_id=?
            """,
            (row["to_session_id"],),
        ).fetchone()
        if show is None:
            return "destination_session_not_found"
        if show["show_status"] in UNAVAILABLE_SHOW_STATUSES:
            return f"destination_show_{show['show_status']}"
        return None

    def _invalidate_exchange_for_order(
        self,
        c: sqlite3.Connection,
        order_id: str,
        reason: str,
        now_str: str,
    ) -> None:
        """验票/取消同一事务内调用：让该票的待处理申请失效。"""
        c.execute(
            """
            UPDATE exchange_request
               SET status='invalid',
                   invalid_reason=?,
                   updated_at=?,
                   processed_at=?
             WHERE order_id=? AND status='pending'
            """,
            (reason, now_str, now_str, order_id),
        )

    # ------------------------------------------------------------------
    # 幕结束（便于落实“已结束幕不能作为目的场次”）
    # ------------------------------------------------------------------

    def end_show(
        self, show_id: str, payload: dict[str, Any] | str | None = None
    ) -> dict[str, Any]:
        _check_id(show_id, "show_id")
        if isinstance(payload, str):
            terminal_status = payload
            payload = {}
        else:
            payload = payload or {}
            terminal_status = str(
                payload.get("terminal_status")
                or payload.get("status")
                or payload.get("end_status")
                or "ended"
            )
        if terminal_status not in {"ended", "finished", "closed", "completed"}:
            raise ValidationError(
                "结束状态必须是 ended/finished/closed/completed",
                status=terminal_status,
            )
        with self.db.tx() as c:
            show = c.execute("SELECT * FROM show WHERE show_id=?", (show_id,)).fetchone()
            if show is None:
                raise NotFound("幕不存在", show_id=show_id)
            if show["status"] in UNAVAILABLE_SHOW_STATUSES:
                from .service import _show_summary

                return _show_summary(show)
            now_str = self._tnow_str()
            c.execute(
                "UPDATE show SET status=? WHERE show_id=?",
                (terminal_status, show_id),
            )
            # 目的幕已结束：尚未处理的申请确定无法按原愿望成交，置为 invalid。
            c.execute(
                """
                UPDATE exchange_request
                   SET status='invalid',
                       invalid_reason=?,
                       updated_at=?,
                       processed_at=?
                 WHERE status='pending'
                   AND to_session_id IN (
                       SELECT session_id FROM ticket_session WHERE show_id=?
                   )
                """,
                (f"destination_show_{terminal_status}", now_str, now_str, show_id),
            )
            updated = c.execute("SELECT * FROM show WHERE show_id=?", (show_id,)).fetchone()
            from .service import _show_summary

            return _show_summary(updated)

    def finish_show(
        self, show_id: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        body = dict(payload or {})
        body.setdefault("status", "finished")
        return self.end_show(show_id, body)

    def update_show_status(
        self, show_id: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        payload = payload or {}
        status = payload.get("status")
        if status in {"ended", "finished", "closed", "completed"}:
            return self.end_show(show_id, payload)
        if status == "cancelled":
            return self.cancel_draft(show_id)  # type: ignore[attr-defined]
        raise ValidationError(
            "目前可通过状态接口将幕置为 ended/finished/closed/completed 或 cancelled",
            allowed_statuses=[
                "ended",
                "finished",
                "closed",
                "completed",
                "cancelled",
            ],
            status=status,
        )

    # ------------------------------------------------------------------
    # 提交 / 撤回 / 查询申请
    # ------------------------------------------------------------------

    def create_exchange_request(
        self,
        order_id: str | None = None,
        payload: dict[str, Any] | str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        # 兼容 create_exchange_request({...}) 的集合式调用。
        if isinstance(order_id, dict) and payload is None:
            payload = order_id
            order_id = None
        if isinstance(payload, str):
            data: dict[str, Any] = {"target_session_id": payload}
            data.update(kwargs)
        else:
            data = {**(payload or {}), **kwargs}
        payload = data
        if order_id is None:
            order_id = _pick(payload, "order_id", "ticket_id", "old_order_id")
        order_id = _check_id(order_id, "order_id")

        target_session_id = _pick(
            payload,
            "target_session_id",
            "to_session_id",
            "target_session",
            "to_session",
            "destination_session_id",
            "destination_session",
            "new_session_id",
            "new_session",
            "session_id",
        )
        if target_session_id is None:
            raise ValidationError(
                "必须指定 target_session_id（想换去的场次）",
                field="target_session_id",
            )
        target_session_id = _check_id(target_session_id, "target_session_id")

        client_request_id = _pick(
            payload,
            "exchange_request_id",
            "transfer_request_id",
            "change_request_id",
            "rebooking_request_id",
            "application_id",
            "id",
            # request_id 在提交申请时也可作为客户端指定的申请号/幂等号。
            "request_id",
        )
        if client_request_id is not None:
            client_request_id = _check_request_id(client_request_id)

        with self.db.tx() as c:
            now = self._tnow()
            now_str = format_dt(now)
            order = c.execute(
                "SELECT * FROM ticket_order WHERE order_id=?", (order_id,)
            ).fetchone()
            if order is None:
                raise NotFound("订单/票不存在", order_id=order_id)
            if order["status"] == "checked_in":
                raise Conflict("该票已验票，不能申请改签", order_id=order_id)
            if order["status"] == "cancelled":
                raise Conflict("该票已取消，不能申请改签", order_id=order_id)
            if order["status"] == "exchanged":
                raise Conflict(
                    "该旧票已经改签；请使用改签后的新票再次申请",
                    order_id=order_id,
                    new_order_id=order["exchanged_to_order_id"],
                )
            if order["status"] != "ticketed":
                raise Conflict("只有已出票且未验票、未取消的票可以申请改签",
                                order_id=order_id, status=order["status"])

            target = c.execute(
                "SELECT * FROM ticket_session WHERE session_id=?",
                (target_session_id,),
            ).fetchone()
            if target is None:
                raise NotFound("目的售票场次不存在",
                               target_session_id=target_session_id)
            from_session_id = str(order["session_id"])
            if target_session_id == from_session_id:
                raise ValidationError(
                    "改签目的场次必须不同于当前场次",
                    from_session_id=from_session_id,
                    target_session_id=target_session_id,
                )
            show = c.execute(
                "SELECT * FROM show WHERE show_id=?", (target["show_id"],)
            ).fetchone()
            if show is None:
                raise NotFound("目的场次关联的幕不存在", show_id=target["show_id"])
            if show["status"] in UNAVAILABLE_SHOW_STATUSES:
                raise Conflict(
                    "已取消或已结束的幕不能作为改签目的场次",
                    show_id=show["show_id"],
                    show_status=show["status"],
                )

            if client_request_id is not None:
                existing_client = c.execute(
                    "SELECT * FROM exchange_request WHERE exchange_request_id=?",
                    (client_request_id,),
                ).fetchone()
                if existing_client is not None:
                    if (
                        existing_client["order_id"] != order_id
                        or existing_client["to_session_id"] != target_session_id
                    ):
                        raise Conflict(
                            "该改签申请号已用于其他票或其他目的场次",
                            exchange_request_id=client_request_id,
                        )
                    return self._exchange_summary_with_state(c, existing_client)

            # 兼容直接改库/其它路径造成的状态变化：若旧 pending 申请按当前
            # 状态已失效，先在本事务落为 invalid，不再阻挡新的待处理申请。
            stale_pending = c.execute(
                "SELECT * FROM exchange_request WHERE order_id=? AND status='pending'",
                (order_id,),
            ).fetchall()
            for stale in stale_pending:
                stale_reason = self._pending_invalid_reason(c, stale)
                if stale_reason is not None:
                    self._invalidate_exchange_for_order(
                        c, order_id, stale_reason, now_str
                    )

            pending = c.execute(
                "SELECT * FROM exchange_request WHERE order_id=? AND status='pending'",
                (order_id,),
            ).fetchone()
            if pending is not None:
                raise Conflict(
                    "每张票最多只能有一份待处理改签申请；可先撤回原申请",
                    order_id=order_id,
                    exchange_request_id=pending["exchange_request_id"],
                )

            hold = c.execute(
                "SELECT needs_accessible FROM hold WHERE hold_id=?",
                (order["hold_id"],),
            ).fetchone()
            needs_accessible = bool(hold and hold["needs_accessible"])
            accept_seq = self.db.next_serial(c, "exchange_request_serial")
            exchange_request_id = client_request_id or f"exreq-{secrets.token_hex(5)}"
            try:
                c.execute(
                    """
                    INSERT INTO exchange_request(
                        exchange_request_id, order_id, from_session_id,
                        to_session_id, party_size, needs_accessible, status,
                        accept_seq, client_request_id, created_at, updated_at
                    ) VALUES (?,?,?,?,?,?, 'pending', ?, ?, ?, ?)
                    """,
                    (
                        exchange_request_id,
                        order_id,
                        from_session_id,
                        target_session_id,
                        int(order["party_size"]),
                        int(needs_accessible),
                        accept_seq,
                        client_request_id,
                        now_str,
                        now_str,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict(
                    "每张票最多只能有一份待处理改签申请；可先撤回原申请",
                    order_id=order_id,
                ) from exc
            row = c.execute(
                "SELECT * FROM exchange_request WHERE exchange_request_id=?",
                (exchange_request_id,),
            ).fetchone()
            return self._exchange_summary_with_state(c, row)

    def withdraw_exchange_request(
        self,
        request_id: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request_id = _check_request_id(request_id)
        with self.db.tx() as c:
            row = c.execute(
                "SELECT * FROM exchange_request WHERE exchange_request_id=?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise NotFound("改签申请不存在", exchange_request_id=request_id)
            if row["status"] == "withdrawn":
                return self._exchange_summary(row)
            if row["status"] != "pending":
                raise Conflict(
                    "只有待处理申请可以撤回",
                    exchange_request_id=request_id,
                    status=row["status"],
                )
            now_str = self._tnow_str()
            c.execute(
                """
                UPDATE exchange_request
                   SET status='withdrawn', withdrawn_at=?, updated_at=?
                 WHERE exchange_request_id=?
                """,
                (now_str, now_str, request_id),
            )
            row = c.execute(
                "SELECT * FROM exchange_request WHERE exchange_request_id=?",
                (request_id,),
            ).fetchone()
            return self._exchange_summary(row)

    def withdraw_exchange_for_order(
        self, order_id: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """按票/订单撤回其当前待处理申请；也兼容撤最近一份申请。"""
        order_id = _check_id(order_id, "order_id")
        with self.db.read() as c:
            row = c.execute(
                """
                SELECT exchange_request_id FROM exchange_request
                 WHERE order_id=?
                 ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END,
                          accept_seq DESC
                 LIMIT 1
                """,
                (order_id,),
            ).fetchone()
        if row is None:
            raise NotFound("该票没有改签申请", order_id=order_id)
        return self.withdraw_exchange_request(
            str(row["exchange_request_id"]), payload
        )

    def get_exchange_request(self, request_id: str) -> dict[str, Any]:
        request_id = _check_request_id(request_id)
        with self.db.read() as c:
            row = c.execute(
                "SELECT * FROM exchange_request WHERE exchange_request_id=?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise NotFound("改签申请不存在", exchange_request_id=request_id)
            return self._exchange_summary_with_state(c, row)

    def list_exchange_requests(
        self,
        session_id: str | None = None,
        status: str | None = None,
        order_id: str | None = None,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            _check_id(session_id, "session_id")
            clauses.append("(from_session_id=? OR to_session_id=?)")
            params.extend([session_id, session_id])
        if order_id is not None:
            _check_id(order_id, "order_id")
            clauses.append("order_id=?")
            params.append(order_id)
        if status is not None:
            status = "pending" if status == "active" else status
            clauses.append("status=?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.db.read() as c:
            rows = c.execute(
                f"SELECT * FROM exchange_request{where} ORDER BY accept_seq, exchange_request_id",
                params,
            ).fetchall()
            items = [self._exchange_summary_with_state(c, row) for row in rows]
        pending_items = [item for item in items if item.get("status") == "pending"]
        current = pending_items[0] if pending_items else (items[-1] if items else None)
        return {
            "exchange_requests": items,
            "transfer_requests": items,
            "change_requests": items,
            "items": items,
            "current": current,
            "exchange_request": current,
            "count": len(items),
        }

    # ------------------------------------------------------------------
    # 批量结算
    # ------------------------------------------------------------------

    def _parse_settlement_payload(
        self, payload: dict[str, Any], idempotency_key_header: str | None = None
    ) -> tuple[str, tuple[str, str] | None, bool, list[str], bool]:
        key = _pick(
            payload,
            "request_id",
            "settlement_request_id",
            "idempotency_key",
            "settlement_key",
        )
        if key is None:
            key = idempotency_key_header
        if key is not None:
            key = _check_request_id(key)
        else:
            key = f"set-{secrets.token_hex(6)}"

        raw_pair = _pick(
            payload,
            "sessions",
            "session_ids",
            "ticket_session_ids",
            "session_pair",
        )
        pair: tuple[str, str] | None = None
        pair_provided = raw_pair is not None
        if raw_pair is not None:
            if not isinstance(raw_pair, (list, tuple)) or len(raw_pair) != 2:
                raise ValidationError(
                    "sessions/session_ids 必须恰好包含两个场次",
                    field="session_ids",
                )
            pair_values = []
            for item in raw_pair:
                if isinstance(item, dict):
                    item = _pick(item, "session_id", "id", "ticket_session_id")
                pair_values.append(_check_id(item, "session_id"))
            pair = tuple(sorted(pair_values))  # type: ignore[assignment]
        else:
            a = _pick(
                payload,
                "session_a_id",
                "session_id_a",
                "session_a",
                "a_session_id",
                "left_session_id",
                "first_session_id",
                "session1_id",
                "source_session_id",
                "from_session_id",
                "session_id",
            )
            b = _pick(
                payload,
                "session_b_id",
                "session_id_b",
                "session_b",
                "b_session_id",
                "right_session_id",
                "second_session_id",
                "session2_id",
                "destination_session_id",
                "target_session_id",
                "to_session_id",
                "other_session_id",
            )
            if a is not None and b is not None:
                pair = tuple(
                    sorted(
                        [
                            _check_id(a, "session_a_id"),
                            _check_id(b, "session_b_id"),
                        ]
                    )
                )  # type: ignore[assignment]
                pair_provided = True

        raw_ids = _pick(
            payload,
            "exchange_request_ids",
            "transfer_request_ids",
            "change_request_ids",
            "rebooking_request_ids",
            "rebooking_ids",
            "application_ids",
            "exchange_ids",
            "settlement_request_ids",
            "exchange_requests",
            "transfer_requests",
            "change_requests",
            "rebooking_requests",
            "applications",
            "request_ids",
            "requests",
            "ids",
        )
        ids_provided = raw_ids is not None
        if raw_ids is None:
            single = _pick(
                payload,
                "exchange_request_id",
                "transfer_request_id",
                "change_request_id",
                "rebooking_request_id",
                "application_id",
            )
            raw_ids = [] if single is None else [single]
            ids_provided = single is not None or ids_provided
        if not isinstance(raw_ids, list):
            raise ValidationError(
                "exchange_request_ids 必须是数组", field="exchange_request_ids"
            )
        normalized_raw_ids: list[Any] = []
        for item in raw_ids:
            if isinstance(item, dict):
                item = _pick(
                    item,
                    "exchange_request_id",
                    "transfer_request_id",
                    "change_request_id",
                    "rebooking_request_id",
                    "application_id",
                    "id",
                )
            normalized_raw_ids.append(item)
        raw_ids = normalized_raw_ids
        if len(raw_ids) > MAX_SETTLEMENT_REQUESTS:
            raise ValidationError(
                f"一次结算最多包含 {MAX_SETTLEMENT_REQUESTS} 份申请",
                field="exchange_request_ids",
                limit=MAX_SETTLEMENT_REQUESTS,
            )
        request_ids = [_check_request_id(x) for x in raw_ids]
        if len(set(request_ids)) != len(request_ids):
            raise ValidationError("申请名单中存在重复项", field="exchange_request_ids")
        return key, pair, pair_provided, request_ids, ids_provided

    def _exchange_free_seats(
        self,
        c: sqlite3.Connection,
        session_id: str,
        released_order_ids: set[str],
    ) -> list[SeatInfo]:
        occupied = self._ticketed_seat_ids(c, session_id)
        if released_order_ids:
            placeholders = ",".join("?" for _ in released_order_ids)
            released_rows = c.execute(
                f"""
                SELECT seat_id FROM order_seat
                 WHERE session_id=? AND order_id IN ({placeholders})
                """,
                [session_id, *released_order_ids],
            ).fetchall()
            occupied.difference_update(str(r["seat_id"]) for r in released_rows)
        return [
            SeatInfo(
                seat_id=str(r["seat_id"]),
                zone=str(r["zone"]),
                row_section=str(r["row_section"]),
                ordinal=int(r["ordinal"]),
                accessible=bool(r["accessible"]),
            )
            for r in self._seat_rows(c, session_id)
            if not r["blocked"] and str(r["seat_id"]) not in occupied
        ]

    def _plan_exchange_session(
        self,
        c: sqlite3.Connection,
        session_id: str,
        incoming: list[sqlite3.Row],
        released_order_ids: set[str],
        now_str: str,
    ) -> list[list[SeatInfo]] | None:
        """返回 incoming 申请对应的座位窗口；不可行返回 None。"""
        holds = self._valid_holds(c, session_id, now_str)
        all_zones = frozenset(self._session_zones(c, session_id))
        demands = [self._hold_demand(h) for h in holds]
        demands.extend(
            Demand(
                size=int(app["party_size"]),
                # 改签目的场次不限制区域。
                zones=all_zones,
                needs_accessible=bool(app["needs_accessible"]),
            )
            for app in incoming
        )
        free_seats = self._exchange_free_seats(c, session_id, released_order_ids)
        assignment = plan_seating(free_seats, demands)
        if assignment is None:
            return None
        return assignment[len(holds) :]

    def settle_exchanges(
        self,
        payload: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        merged = {**(payload or {}), **kwargs}
        header_key = merged.pop("idempotency_key", None)
        if idempotency_key is None:
            idempotency_key = header_key
        payload = merged
        key, pair, pair_provided, input_ids, ids_provided = (
            self._parse_settlement_payload(payload, idempotency_key)
        )

        with self.db.tx() as c:
            existing = c.execute(
                "SELECT * FROM exchange_settlement WHERE request_id=?", (key,)
            ).fetchone()
            if existing is not None:
                fingerprint = json.loads(existing["fingerprint_json"])
                stored_pair = tuple(
                    sorted([existing["session_a_id"], existing["session_b_id"]])
                )
                if pair_provided and pair is not None and pair != stored_pair:
                    raise Conflict(
                        "结算请求号已用于另外两个场次，不能复用",
                        request_id=key,
                        stored_session_ids=list(stored_pair),
                        provided_session_ids=list(pair),
                    )
                stored_ids = set(json.loads(existing["request_ids_json"]))
                if ids_provided and set(input_ids) != stored_ids:
                    raise Conflict(
                        "结算请求号已用于另一份申请名单，不能复用",
                        request_id=key,
                        stored_exchange_request_ids=sorted(stored_ids),
                        provided_exchange_request_ids=sorted(set(input_ids)),
                    )
                return json.loads(existing["result_json"])

            # 允许调用方只给两个场次而不显式列申请：自动取这两场之间最早的
            # pending 申请。显式传空数组仍表示空名单，不会自动扩大范围。
            if pair is not None and not input_ids and not ids_provided:
                for sid in pair:
                    self._get_session(c, sid)
                session_a0, session_b0 = pair
                auto_rows = c.execute(
                    """
                    SELECT exchange_request_id FROM exchange_request
                     WHERE status='pending'
                       AND (
                            (from_session_id=? AND to_session_id=?)
                         OR (from_session_id=? AND to_session_id=?)
                       )
                     ORDER BY accept_seq, exchange_request_id
                     LIMIT ?
                    """,
                    (
                        session_a0,
                        session_b0,
                        session_b0,
                        session_a0,
                        MAX_SETTLEMENT_REQUESTS + 1,
                    ),
                ).fetchall()
                if len(auto_rows) > MAX_SETTLEMENT_REQUESTS:
                    raise ValidationError(
                        "两场之间待处理申请超过 12 份，请在请求中明确指定至多 12 份",
                        limit=MAX_SETTLEMENT_REQUESTS,
                    )
                input_ids = [str(r["exchange_request_id"]) for r in auto_rows]

            # 允许调用方只给申请号：从申请本身恢复“两个场次”。
            rows_by_id: dict[str, sqlite3.Row] = {}
            if input_ids:
                rows = c.execute(
                    "SELECT * FROM exchange_request WHERE exchange_request_id IN "
                    f"({','.join('?' for _ in input_ids)})",
                    input_ids,
                ).fetchall()
                rows_by_id = {str(r["exchange_request_id"]): r for r in rows}
                missing = [rid for rid in input_ids if rid not in rows_by_id]
                if missing:
                    raise NotFound(
                        "改签申请不存在", exchange_request_ids=missing
                    )
                inferred_pair_set = {
                    str(r["from_session_id"]) for r in rows_by_id.values()
                } | {str(r["to_session_id"]) for r in rows_by_id.values()}
                if pair is None:
                    if len(inferred_pair_set) != 2:
                        raise ValidationError(
                            "无法从申请名单确定恰好两个场次，请显式提供两个 session_id",
                            session_ids=sorted(inferred_pair_set),
                        )
                    pair = tuple(sorted(inferred_pair_set))  # type: ignore[assignment]
                    pair_provided = False
                else:
                    bad_sessions = inferred_pair_set - set(pair)
                    if bad_sessions:
                        raise Conflict(
                            "申请不属于指定的两个场次",
                            session_ids=list(pair),
                            unexpected_session_ids=sorted(bad_sessions),
                        )
            elif pair is None:
                raise ValidationError(
                    "必须指定两个场次或提供至少一份改签申请",
                    field="session_ids",
                )

            assert pair is not None
            session_a, session_b = pair
            if session_a == session_b:
                raise ValidationError("结算必须指定两个不同场次")
            for sid in pair:
                self._get_session(c, sid)

            now = self._tnow()
            now_str = format_dt(now)
            for sid in pair:
                self._expire_holds(c, sid, now_str)

            # 按输入顺序构造结果基底，同时把此刻已失效的 pending 申请落定。
            outcomes: dict[str, dict[str, Any]] = {}
            candidates: list[sqlite3.Row] = []
            ordered_input_rows = [rows_by_id[rid] for rid in input_ids]
            for row in ordered_input_rows:
                rid = str(row["exchange_request_id"])
                base = self._exchange_summary(row)
                if row["status"] == "pending":
                    reason = self._pending_invalid_reason(c, row)
                    if reason is not None:
                        self._invalidate_exchange_for_order(
                            c, str(row["order_id"]), reason, now_str
                        )
                        c.execute(
                            """
                            UPDATE exchange_request
                               SET status='invalid', invalid_reason=?,
                                   updated_at=?, processed_at=?
                             WHERE exchange_request_id=? AND status='pending'
                            """,
                            (reason, now_str, now_str, rid),
                        )
                        row = c.execute(
                            "SELECT * FROM exchange_request WHERE exchange_request_id=?",
                            (rid,),
                        ).fetchone()
                        base = self._exchange_summary(row)
                        base.update({"settled": False, "reason": reason})
                        outcomes[rid] = base
                        continue
                    candidates.append(row)
                    base.update({"settled": False, "reason": None})
                else:
                    reason = (
                        row["invalid_reason"]
                        or {
                            "withdrawn": "request_withdrawn",
                            "settled": "request_already_settled",
                            "invalid": "request_invalid",
                        }.get(str(row["status"]), f"request_{row['status']}")
                    )
                    base.update({"settled": False, "reason": reason})
                outcomes[rid] = base

            candidates.sort(key=lambda r: (int(r["accept_seq"]), str(r["exchange_request_id"])))

            # 按成交数从大到小；同数量时 combinations 的字典序正好优先保留
            # accept_seq 更早的申请。第一个可行方案即全局最优。
            best_selected: list[sqlite3.Row] = []
            best_windows: dict[str, list[list[SeatInfo]]] = {}
            found = len(candidates) == 0
            for count in range(len(candidates), 0, -1):
                for index_tuple in combinations(range(len(candidates)), count):
                    selected = [candidates[i] for i in index_tuple]
                    windows_by_app: dict[str, list[SeatInfo]] = {}
                    feasible = True
                    for sid in pair:
                        incoming = [
                            app for app in selected if app["to_session_id"] == sid
                        ]
                        released = {
                            str(app["order_id"])
                            for app in selected
                            if app["from_session_id"] == sid
                        }
                        windows = self._plan_exchange_session(
                            c, sid, incoming, released, now_str
                        )
                        if windows is None:
                            feasible = False
                            break
                        for app, window in zip(incoming, windows):
                            windows_by_app[str(app["exchange_request_id"])] = window
                    if feasible:
                        best_selected = selected
                        best_windows = windows_by_app
                        found = True
                        break
                if found:
                    break

            success_items: list[dict[str, Any]] = []
            new_order_by_app: dict[str, str] = {}
            settlement_id = f"exset-{secrets.token_hex(5)}"

            if best_selected:
                # 预生成新订单号，便于旧订单记录链接。
                for app in best_selected:
                    rid = str(app["exchange_request_id"])
                    new_order_by_app[rid] = f"order-{secrets.token_hex(5)}"

                # 先统一释放本批成交团的旧座，避免对换时 order_seat 主键冲突。
                for app in best_selected:
                    old_order_id = str(app["order_id"])
                    c.execute(
                        "DELETE FROM order_seat WHERE order_id=?", (old_order_id,)
                    )
                    c.execute(
                        """
                        UPDATE ticket_order
                           SET status='exchanged', exchanged_at=?,
                               exchanged_to_order_id=?
                         WHERE order_id=? AND status='ticketed'
                        """,
                        (
                            now_str,
                            new_order_by_app[str(app["exchange_request_id"])],
                            old_order_id,
                        ),
                    )

                for app in best_selected:
                    rid = str(app["exchange_request_id"])
                    old_order_id = str(app["order_id"])
                    new_order_id = new_order_by_app[rid]
                    window = best_windows[rid]
                    to_session_id = str(app["to_session_id"])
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
                    all_zones = sorted(self._session_zones(c, to_session_id))
                    new_hold_id = f"hold-{secrets.token_hex(5)}"
                    c.execute(
                        """
                        INSERT INTO hold(
                            hold_id, session_id, party_size, zones_json,
                            needs_accessible, status, created_at, expires_at
                        ) VALUES (?,?,?,?,?, 'ticketed', ?, ?)
                        """,
                        (
                            new_hold_id,
                            to_session_id,
                            int(app["party_size"]),
                            json.dumps(all_zones, ensure_ascii=False),
                            int(app["needs_accessible"]),
                            now_str,
                            now_str,
                        ),
                    )
                    root_row = c.execute(
                        "SELECT exchange_root_order_id FROM ticket_order WHERE order_id=?",
                        (old_order_id,),
                    ).fetchone()
                    root_order_id = (
                        root_row["exchange_root_order_id"]
                        if root_row and root_row["exchange_root_order_id"]
                        else old_order_id
                    )
                    preliminary = {
                        "order_id": new_order_id,
                        "session_id": to_session_id,
                        "hold_id": new_hold_id,
                        "party_size": int(app["party_size"]),
                        "status": "ticketed",
                        "seats": seats_payload,
                        "created_at": now_str,
                        "exchanged_from_order_id": old_order_id,
                        "exchange_root_order_id": root_order_id,
                        "origin_exchange_request_id": rid,
                        "settlement_request_id": key,
                    }
                    c.execute(
                        """
                        INSERT INTO ticket_order(
                            order_id, hold_id, session_id, party_size, status,
                            seats_json, ticket_request_id, ticket_result_json,
                            created_at, exchanged_from_order_id,
                            exchange_root_order_id, origin_exchange_request_id
                        ) VALUES (?,?,?,?, 'ticketed', ?, NULL, ?, ?, ?, ?, ?)
                        """,
                        (
                            new_order_id,
                            new_hold_id,
                            to_session_id,
                            int(app["party_size"]),
                            json.dumps(seats_payload, ensure_ascii=False),
                            json.dumps(preliminary, ensure_ascii=False),
                            now_str,
                            old_order_id,
                            root_order_id,
                            rid,
                        ),
                    )
                    for seat in window:
                        c.execute(
                            "INSERT INTO order_seat(order_id, session_id, seat_id)"
                            " VALUES(?,?,?)",
                            (new_order_id, to_session_id, seat.seat_id),
                        )

                    c.execute(
                        """
                        UPDATE exchange_request
                           SET status='settled', processed_at=?,
                               settlement_id=?, settlement_request_id=?,
                               new_order_id=?, updated_at=?
                         WHERE exchange_request_id=?
                        """,
                        (
                            now_str,
                            settlement_id,
                            key,
                            new_order_id,
                            now_str,
                            rid,
                        ),
                    )

                    old_order = c.execute(
                        "SELECT * FROM ticket_order WHERE order_id=?",
                        (old_order_id,),
                    ).fetchone()
                    new_order = c.execute(
                        "SELECT * FROM ticket_order WHERE order_id=?",
                        (new_order_id,),
                    ).fetchone()
                    new_ticket = self._order_summary(new_order)
                    old_seats = json.loads(old_order["seats_json"])
                    item = {
                        "exchange_request_id": rid,
                        "id": rid,
                        "request_id": rid,
                        "transfer_request_id": rid,
                        "status": "exchanged",
                        "settled": True,
                        "order_id": old_order_id,
                        "old_order_id": old_order_id,
                        "ticket_id": old_order_id,
                        "old_ticket_id": old_order_id,
                        "from_session_id": str(app["from_session_id"]),
                        "to_session_id": to_session_id,
                        "target_session_id": to_session_id,
                        "party_size": int(app["party_size"]),
                        "needs_accessible": bool(app["needs_accessible"]),
                        "old_seats": old_seats,
                        "seats": seats_payload,
                        "new_seats": seats_payload,
                        "new_order_id": new_order_id,
                        "new_ticket_id": new_order_id,
                        "new_ticket": new_ticket,
                        "settlement_id": settlement_id,
                        "settlement_request_id": key,
                        "reason": None,
                    }
                    success_items.append(item)
                    outcomes[rid] = item

                # 提交前用落库后的真实占用再校验一次有效保留仍可兑现。
                for sid in pair:
                    active_holds = self._valid_holds(c, sid, now_str)
                    hold_plan = plan_seating(
                        self._free_seats(c, sid),
                        [self._hold_demand(h) for h in active_holds],
                    )
                    if hold_plan is None:
                        raise Conflict(
                            "结算方案会使有效保留无法兑现，整批已回滚",
                            session_id=sid,
                        )

            # 未成交且仍 pending 的申请保留待办；给出确定性原因。
            failure_items: list[dict[str, Any]] = []
            for app in candidates:
                rid = str(app["exchange_request_id"])
                if rid in outcomes and outcomes[rid].get("settled"):
                    continue
                reason = "not_selected_in_optimal_settlement"
                item = self._exchange_summary(app)
                item.update({"settled": False, "status": "pending", "valid": True,
                             "can_withdraw": True, "reason": reason})
                outcomes[rid] = item
                failure_items.append(item)

            # 所有提交 ID 的顺序输出，便于调用方逐单核对。
            result_items = [outcomes[rid] for rid in input_ids]
            # success_items 当前按组合索引顺序；统一按受理顺序输出。
            success_order = {
                str(app["exchange_request_id"]): i
                for i, app in enumerate(sorted(best_selected, key=lambda r: r["accept_seq"]))
            }
            success_items.sort(key=lambda x: success_order[x["exchange_request_id"]])

            result = {
                "settlement_id": settlement_id,
                "id": settlement_id,
                "batch_id": settlement_id,
                "request_id": key,
                "settlement_request_id": key,
                "idempotency_key": key,
                "session_a_id": session_a,
                "session_b_id": session_b,
                "session_ids": [session_a, session_b],
                "sessions": [session_a, session_b],
                "exchange_request_ids": input_ids,
                "submitted_exchange_request_ids": input_ids,
                "request_ids": input_ids,
                "created_at": now_str,
                "settled_at": now_str,
                "maximization": "max_count_then_earliest_accept_seq",
                "payment_required": False,
                "additional_payment_collected": False,
                "limit": MAX_SETTLEMENT_REQUESTS,
                "exchanged_count": len(success_items),
                "succeeded_count": len(success_items),
                "success_count": len(success_items),
                "failure_count": len(
                    [x for x in result_items if not x.get("settled")]
                ),
                "exchanged": success_items,
                "succeeded": success_items,
                "successes": success_items,
                "successful": success_items,
                "completed": success_items,
                "approved": success_items,
                "selected": success_items,
                "exchanged_request_ids": [
                    item["exchange_request_id"] for item in success_items
                ],
                "succeeded_ids": [
                    item["exchange_request_id"] for item in success_items
                ],
                "new_order_ids": [item["new_order_id"] for item in success_items],
                "new_ticket_ids": [item["new_ticket_id"] for item in success_items],
                "new_tickets": [item["new_ticket"] for item in success_items],
                "pending_requests": failure_items,
                "not_exchanged": [x for x in result_items if not x.get("settled")],
                "failed": [x for x in result_items if not x.get("settled")],
                "skipped": [x for x in result_items if not x.get("settled")],
                "results": result_items,
                "exchange_results": result_items,
                "settlement_results": result_items,
                "items": result_items,
                "requests": result_items,
                "results_by_id": {
                    str(item["exchange_request_id"]): item for item in result_items
                },
                "by_id": {
                    str(item["exchange_request_id"]): item for item in result_items
                },
            }
            fingerprint = json.dumps(
                {
                    "session_ids": [session_a, session_b],
                    "exchange_request_ids": sorted(input_ids),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            c.execute(
                """
                INSERT INTO exchange_settlement(
                    settlement_id, request_id, session_a_id, session_b_id,
                    request_ids_json, fingerprint_json, result_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    settlement_id,
                    key,
                    session_a,
                    session_b,
                    json.dumps(sorted(input_ids)),
                    fingerprint,
                    json.dumps(result, ensure_ascii=False),
                    now_str,
                ),
            )
            return result

    def get_exchange_settlement(self, key: str) -> dict[str, Any]:
        # key 可能是服务端 settlement_id，也可能是允许冒号/较长字符的结算请求号。
        key = _check_request_id(key)
        with self.db.read() as c:
            row = c.execute(
                """
                SELECT * FROM exchange_settlement
                 WHERE request_id=? OR settlement_id=?
                """,
                (key, key),
            ).fetchone()
            if row is None:
                raise NotFound("结算记录不存在", settlement_id=key)
            return json.loads(row["result_json"])

    def list_exchange_settlements(
        self, session_id: str | None = None
    ) -> dict[str, Any]:
        params: list[Any] = []
        where = ""
        if session_id is not None:
            _check_id(session_id, "session_id")
            where = " WHERE session_a_id=? OR session_b_id=?"
            params = [session_id, session_id]
        with self.db.read() as c:
            rows = c.execute(
                f"SELECT * FROM exchange_settlement{where} ORDER BY created_at, request_id",
                params,
            ).fetchall()
            items = [json.loads(r["result_json"]) for r in rows]
        return {"settlements": items, "items": items, "count": len(items)}


# 兼容可能的 transfer / change 命名。
for _source, _aliases in {
    "create_exchange_request": [
        "submit_exchange_request",
        "apply_exchange",
        "apply_for_exchange",
        "request_exchange",
        "create_transfer_request",
        "submit_transfer_request",
        "request_transfer",
        "create_change_request",
        "create_rebooking_request",
        "request_rebooking",
        "create_ticket_exchange",
        "apply_ticket_exchange",
        "request_ticket_change",
    ],
    "withdraw_exchange_request": [
        "cancel_exchange_request",
        "withdraw_transfer_request",
        "cancel_transfer_request",
    ],
    "withdraw_exchange_for_order": [
        "cancel_exchange_for_order",
        "withdraw_ticket_exchange",
    ],
    "get_exchange_request": ["get_transfer_request", "get_change_request"],
    "list_exchange_requests": ["list_transfer_requests", "list_change_requests"],
    "settle_exchanges": [
        "settle_exchange_requests",
        "create_exchange_settlement",
        "batch_settle_exchanges",
        "batch_settle_exchange_requests",
        "settle_between_sessions",
        "settle_transfers",
        "settle_transfer_requests",
        "batch_settle",
        "batch_settle_exchange",
        "settle_batch",
        "create_settlement",
    ],
    "get_exchange_settlement": [
        "get_transfer_settlement",
        "get_exchange_settlement_by_request_id",
    ],
}.items():
    _fn = getattr(ExchangeMixin, _source)
    for _alias in _aliases:
        setattr(ExchangeMixin, _alias, _fn)
