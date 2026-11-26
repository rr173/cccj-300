"""展馆多屏控台的领域服务。

概念与不变量
============

绑定 (binding)
    一个屏位由某个代理负责，构成一次绑定。每次换绑，包括"换走再换回同
    一个代理"，都会把 ``screen.binding_gen`` 加一。任何代理回执都必须携带
    它收到任务时的绑定代次；与当前值不符一律视为迟到回执，只登记取证。

素材选择 (selection) 与准备 (prep)
    草稿为每个屏位选一个素材。每次真正改变选择（包括甲→乙→甲）都会递增
    ``selection_version``。预载回执绑定四元组
    (show, screen, agent, binding_gen, selection_version)。

    因此：
    - 另一个屏位改选择不影响本屏位的准备；
    - 甲改乙再改回甲，selection_version 已变，旧回执不再算准备；
    - 换绑再换回，binding_gen 已变，旧回执不再算准备；
    - 预载回执只说明"已备好"，不改变任何已发布画面。

切场 (cutover)
    只有当前每个屏位的当前代理都准备好本幕的当前选择，才能发布。发布在
    同一个事务里完成：写 cutover、写 live_config、把 show 置为 published
    并取代旧的 published 幕。老幕的未完成切场进度被冻结。

    预载状态**不会**转成实际状态。切场后每个屏位的 applied 状态从零开始，
    必须由当前绑定代次的代理提交属于本次 config_version 的实际显示回执。

展示 (applied)
    现场是否到位只能由 applied_ack 证明。旧的切场回执因 config_version
    不符而被拒；错绑定的回执因 binding_gen 不符而被拒。

重连 (resync)
    代理重连只返回最新已发布配置。草稿、旧已发布幕、被取代的幕都不会
    出现在代理的 mission 里。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .db import Database, utc_now, utc_now_dt
from .errors import (
    Conflict,
    Forbidden,
    HallError,
    NotFound,
    Unauthorized,
    ValidationError,
)
from .evacuation import EvacuationMixin
from .exchange import ExchangeMixin
from .ticketing import TicketingMixin

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")
ASSET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_ASSET_BYTES = 4096
MAX_PAYLOAD_BYTES = 64 * 1024


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _check_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ValidationError(
            f"{field} 只能包含字母、数字、下划线、点和连字符，且以字母或数字开头（1-48 字符）",
            field=field,
        )
    return value


def _check_asset(value: Any) -> str:
    if not isinstance(value, str) or not ASSET_RE.fullmatch(value):
        raise ValidationError(
            "asset_id 只能包含字母、数字、下划线、点和连字符，且以字母或数字开头（1-64 字符）",
            field="asset_id",
        )
    return value


def _check_text(value: Any, field: str, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} 不能为空", field=field)
    if len(value) > max_len:
        raise ValidationError(f"{field} 最长 {max_len} 字符", field=field)
    return value


def _hash_token(salt: str, token: str) -> str:
    return hmac.new(
        bytes.fromhex(salt), token.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _assets_payload(asset_id: str) -> dict[str, Any]:
    """模拟本地素材清单。真实系统里由素材库提供，这里只做稳定映射。"""
    return {
        "asset_id": asset_id,
        "uri": f"local://assets/{asset_id}",
        "kind": "still",
        "duration_ms": 8000,
    }


# ---------------------------------------------------------------------------
# 查询结果的结构化输出
# ---------------------------------------------------------------------------


def _screen_summary(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "screen_id": row["screen_id"],
        "label": row["label"],
        "agent_id": row["agent_id"],
        "binding_gen": row["binding_gen"],
        "rebind_count": row["rebind_count"],
    }


def _show_summary(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "show_id": row["show_id"],
        "title": row["title"],
        "status": row["status"],
        "sequence_no": row["sequence_no"],
        "created_at": row["created_at"],
        "published_at": row["published_at"],
        "cutover_id": row["cutover_id"],
    }


class _Reject(Exception):
    """内部信号：事务回滚后，在独立事务里为被拒回执留下取证。"""

    def __init__(self, audit: dict[str, Any], error: HallError) -> None:
        super().__init__(error.message)
        self.audit = audit
        self.error = error


# ---------------------------------------------------------------------------
# 服务层
# ---------------------------------------------------------------------------


class HallService(EvacuationMixin, ExchangeMixin, TicketingMixin):
    """空展馆起步：屏位与代理都通过展控接口显式注册。

    售票（场次/座位/保留/订单）通过 ``TicketingMixin`` 并入，改签通过
    ``ExchangeMixin``，匿名标签/离馆/疏散清点通过 ``EvacuationMixin``；它们
    共用同一个数据库与串行化写入路径。``clock`` 可注入，测试可借此推进到期
    时间；默认取真实 UTC 时间。
    """

    def __init__(self, db_path: str | Path, clock: Callable[[], datetime] | None = None) -> None:
        self.db = Database(db_path)
        self._clock = clock or utc_now_dt

    def close(self) -> None:
        self.db.close()

    def _insert_agent(
        self, c: sqlite3.Connection, agent_id: str, label: str, token: str
    ) -> None:
        salt = secrets.token_hex(16)
        c.execute(
            "INSERT INTO agent(agent_id, label, token_salt, token_hash, revoked,"
            " created_at) VALUES(?,?,?,?,0,?)",
            (agent_id, label, salt, _hash_token(salt, token), utc_now()),
        )

    def _next_config_version(self, c: sqlite3.Connection) -> int:
        value = int(self.db.meta(c, "config_version")) + 1
        self.db.set_meta(c, "config_version", str(value))
        return value

    # -- 认证 --------------------------------------------------------------

    def authenticate(self, token: str | None) -> str:
        if not token:
            raise Unauthorized("缺少代理令牌")
        with self.db.read() as c:
            rows = c.execute(
                "SELECT agent_id, token_salt, token_hash, revoked FROM agent"
            ).fetchall()
        matched: str | None = None
        for row in rows:
            candidate = _hash_token(row["token_salt"], token)
            if hmac.compare_digest(candidate, row["token_hash"]):
                if row["revoked"]:
                    raise Unauthorized("代理令牌已吊销")
                matched = str(row["agent_id"])
        if matched is None:
            raise Unauthorized("代理令牌无效")
        with self.db.tx() as c:
            c.execute(
                "UPDATE agent SET last_seen_at=? WHERE agent_id=?", (utc_now(), matched)
            )
        return matched

    # -- 工作人员：代理与屏位 ----------------------------------------------

    def register_agent(self, payload: dict[str, Any]) -> dict[str, Any]:
        agent_id = _check_id(payload.get("agent_id"), "agent_id")
        label = _check_text(payload.get("label"), "label", 120)
        token = secrets.token_urlsafe(24)
        with self.db.tx() as c:
            exists = c.execute(
                "SELECT 1 FROM agent WHERE agent_id=?", (agent_id,)
            ).fetchone()
            if exists:
                raise Conflict("代理已存在", agent_id=agent_id)
            self._insert_agent(c, agent_id, label, token)
        return {
            "agent_id": agent_id,
            "label": label,
            "token": token,
            "note": "令牌只在此刻返回一次；演示脚本会将其保存到本地代理状态里。",
        }

    def list_agents(self) -> list[dict[str, Any]]:
        with self.db.read() as c:
            rows = c.execute(
                "SELECT agent_id, label, revoked, created_at, last_seen_at FROM agent"
                " ORDER BY agent_id"
            ).fetchall()
        return [dict(r) for r in rows]

    def list_screens(self) -> list[dict[str, Any]]:
        with self.db.read() as c:
            rows = c.execute("SELECT * FROM screen ORDER BY screen_id").fetchall()
        return [_screen_summary(r) for r in rows]

    def register_screen(self, payload: dict[str, Any]) -> dict[str, Any]:
        screen_id = _check_id(payload.get("screen_id"), "screen_id")
        label = _check_text(payload.get("label"), "label", 120)
        agent_id = _check_id(payload.get("agent_id"), "agent_id")
        with self.db.tx() as c:
            if c.execute("SELECT 1 FROM screen WHERE screen_id=?", (screen_id,)).fetchone():
                raise Conflict("屏位已存在", screen_id=screen_id)
            if not c.execute("SELECT 1 FROM agent WHERE agent_id=?", (agent_id,)).fetchone():
                raise NotFound("代理不存在", agent_id=agent_id)
            c.execute(
                "INSERT INTO screen(screen_id, label, agent_id, binding_gen,"
                " rebind_count, updated_at) VALUES(?,?,?,?,0,?)",
                (screen_id, label, agent_id, 1, utc_now()),
            )
            # 新屏位继承当前正式配置？没有历史，因此不写 live_config；
            # 直到下一次切场才会进入正式配置。查询里会显示为未发布。
            row = c.execute("SELECT * FROM screen WHERE screen_id=?", (screen_id,)).fetchone()
        return _screen_summary(row)

    def rebind_screen(self, screen_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _check_id(screen_id, "screen_id")
        agent_id = _check_id(payload.get("agent_id"), "agent_id")
        with self.db.tx() as c:
            row = c.execute("SELECT * FROM screen WHERE screen_id=?", (screen_id,)).fetchone()
            if row is None:
                raise NotFound("屏位不存在", screen_id=screen_id)
            if not c.execute("SELECT 1 FROM agent WHERE agent_id=?", (agent_id,)).fetchone():
                raise NotFound("代理不存在", agent_id=agent_id)
            # 换绑一律递增 binding_gen，即便换回原代理。
            c.execute(
                "UPDATE screen SET agent_id=?, binding_gen=binding_gen+1,"
                " rebind_count=rebind_count+1, updated_at=? WHERE screen_id=?",
                (agent_id, utc_now(), screen_id),
            )
            updated = c.execute(
                "SELECT * FROM screen WHERE screen_id=?", (screen_id,)
            ).fetchone()
        return _screen_summary(updated)

    # -- 工作人员：幕与素材选择 --------------------------------------------

    def _current_draft(self, c: sqlite3.Connection) -> sqlite3.Row | None:
        return c.execute("SELECT * FROM show WHERE status='draft'").fetchone()

    def _get_show(self, c: sqlite3.Connection, show_id: str) -> sqlite3.Row:
        row = c.execute("SELECT * FROM show WHERE show_id=?", (show_id,)).fetchone()
        if row is None:
            raise NotFound("幕不存在", show_id=show_id)
        return row

    def list_shows(self) -> list[dict[str, Any]]:
        with self.db.read() as c:
            rows = c.execute(
                "SELECT * FROM show ORDER BY sequence_no DESC, show_id"
            ).fetchall()
        return [_show_summary(r) for r in rows]

    def create_draft(self, payload: dict[str, Any]) -> dict[str, Any]:
        title = _check_text(payload.get("title"), "title", 200)
        selections = payload.get("selections")
        if selections is not None and not isinstance(selections, list):
            raise ValidationError("selections 必须是数组", field="selections")
        with self.db.tx() as c:
            if self._current_draft(c) is not None:
                raise Conflict("已有一幕处于准备中，请先完成或取消它")
            screen_ids = [
                r["screen_id"]
                for r in c.execute("SELECT screen_id FROM screen ORDER BY screen_id")
            ]
            if not screen_ids:
                raise Conflict("还没有注册任何屏位，无法新建幕")
            chosen: dict[str, str] = {}
            for item in selections or []:
                if not isinstance(item, dict):
                    raise ValidationError("selections 的元素必须是对象")
                screen_id = _check_id(item.get("screen_id"), "screen_id")
                asset_id = _check_asset(item.get("asset_id"))
                if screen_id not in screen_ids:
                    raise NotFound("屏位不存在", screen_id=screen_id)
                if screen_id in chosen:
                    raise ValidationError("同一屏位重复出现", screen_id=screen_id)
                chosen[screen_id] = asset_id
            now = utc_now()
            show_id = f"show-{secrets.token_hex(4)}"
            seq = int(self.db.meta(c, "next_show_sequence"))
            self.db.set_meta(c, "next_show_sequence", str(seq + 1))
            c.execute(
                "INSERT INTO show(show_id, title, status, sequence_no, created_at)"
                " VALUES(?,?,?,?,?)",
                (show_id, title, "draft", seq, now),
            )
            for screen_id in screen_ids:
                # 未指定的屏位沿用该屏位当前正式画面，省去重复输入。
                asset_id = chosen.get(screen_id) or self._live_asset(c, screen_id)
                if asset_id is None:
                    raise ValidationError(
                        "屏位没有当前正式画面，必须显式指定素材", screen_id=screen_id
                    )
                c.execute(
                    "INSERT INTO selection(show_id, screen_id, asset_id,"
                    " selection_version, updated_at) VALUES(?,?,?,?,?)",
                    (show_id, screen_id, asset_id, 1, now),
                )
            draft = self._get_show(c, show_id)
            board = self._draft_board(c, draft)
        return board

    def _live_asset(self, c: sqlite3.Connection, screen_id: str) -> str | None:
        row = c.execute(
            "SELECT asset_id FROM live_config WHERE screen_id=?", (screen_id,)
        ).fetchone()
        return None if row is None else str(row["asset_id"])

    def update_selection(
        self, show_id: str, screen_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        _check_id(show_id, "show_id")
        _check_id(screen_id, "screen_id")
        asset_id = _check_asset(payload.get("asset_id"))
        with self.db.tx() as c:
            show = self._get_show(c, show_id)
            if show["status"] != "draft":
                raise Conflict("只能修改准备中的幕", status=show["status"])
            if not c.execute("SELECT 1 FROM screen WHERE screen_id=?", (screen_id,)).fetchone():
                raise NotFound("屏位不存在", screen_id=screen_id)
            row = c.execute(
                "SELECT * FROM selection WHERE show_id=? AND screen_id=?",
                (show_id, screen_id),
            ).fetchone()
            current_version = 0 if row is None else int(row["selection_version"])
            # 即使与当前素材相同，也视为一次新的选择？不：只有真正改变才递增，
            # 但甲→乙→甲 过程中每次变化都递增，第三次已经是不同的版本。
            if row is not None and row["asset_id"] == asset_id:
                board = self._draft_board(c, show)
                return board
            next_version = current_version + 1
            if row is None:
                c.execute(
                    "INSERT INTO selection(show_id, screen_id, asset_id,"
                    " selection_version, updated_at) VALUES(?,?,?,?,?)",
                    (show_id, screen_id, asset_id, next_version, utc_now()),
                )
            else:
                c.execute(
                    "UPDATE selection SET asset_id=?, selection_version=?, updated_at=?"
                    " WHERE show_id=? AND screen_id=?",
                    (asset_id, next_version, utc_now(), show_id, screen_id),
                )
            board = self._draft_board(c, show)
        return board

    def cancel_draft(self, show_id: str) -> dict[str, Any]:
        _check_id(show_id, "show_id")
        with self.db.tx() as c:
            show = self._get_show(c, show_id)
            if show["status"] != "draft":
                raise Conflict("只能取消准备中的幕", status=show["status"])
            c.execute(
                "UPDATE show SET status='cancelled' WHERE show_id=?", (show_id,)
            )
            row = c.execute("SELECT * FROM show WHERE show_id=?", (show_id,)).fetchone()
        return _show_summary(row)

    # -- 准备状态计算 ------------------------------------------------------

    def _prep_state(
        self, c: sqlite3.Connection, show: sqlite3.Row, screen: sqlite3.Row
    ) -> dict[str, Any]:
        """计算单个屏位在给定草稿下的准备情况。"""
        sel = c.execute(
            "SELECT * FROM selection WHERE show_id=? AND screen_id=?",
            (show["show_id"], screen["screen_id"]),
        ).fetchone()
        base = {
            "screen_id": screen["screen_id"],
            "label": screen["label"],
            "agent_id": screen["agent_id"],
            "binding_gen": screen["binding_gen"],
            "asset_id": None if sel is None else sel["asset_id"],
            "selection_version": None if sel is None else sel["selection_version"],
            "prepared": False,
            "prepared_at": None,
            "reason": None,
        }
        if sel is None:
            base["reason"] = "missing_selection"
            return base
        ack = c.execute(
            "SELECT * FROM prep_ack WHERE show_id=? AND screen_id=? AND agent_id=?"
            " AND binding_gen=? AND selection_version=?",
            (
                show["show_id"],
                screen["screen_id"],
                screen["agent_id"],
                screen["binding_gen"],
                sel["selection_version"],
            ),
        ).fetchone()
        if ack is not None:
            base["prepared"] = True
            base["prepared_at"] = ack["acked_at"]
            return base
        # 找出为何没准备好：便于展控查询的一行解释。
        other = c.execute(
            "SELECT * FROM prep_ack WHERE show_id=? AND screen_id=?"
            " ORDER BY acked_at DESC LIMIT 1",
            (show["show_id"], screen["screen_id"]),
        ).fetchone()
        if other is None:
            base["reason"] = "awaiting_prep"
        elif other["binding_gen"] != screen["binding_gen"]:
            base["reason"] = "binding_changed"
        elif other["selection_version"] != sel["selection_version"]:
            base["reason"] = "selection_changed"
        elif other["agent_id"] != screen["agent_id"]:
            base["reason"] = "agent_changed"
        else:
            base["reason"] = "awaiting_prep"
        base["stale_ack"] = (
            None
            if other is None
            else {
                "agent_id": other["agent_id"],
                "binding_gen": other["binding_gen"],
                "selection_version": other["selection_version"],
                "asset_id": other["asset_id"],
                "acked_at": other["acked_at"],
            }
        )
        return base

    def _draft_board(
        self, c: sqlite3.Connection, show: sqlite3.Row
    ) -> dict[str, Any]:
        screens = c.execute("SELECT * FROM screen ORDER BY screen_id").fetchall()
        rows = [self._prep_state(c, show, s) for s in screens]
        ready = all(r["prepared"] for r in rows)
        return {
            "show": _show_summary(show),
            "screens": rows,
            "ready_to_cut": ready,
            "not_ready": [r["screen_id"] for r in rows if not r["prepared"]],
        }

    def draft_board(self, show_id: str) -> dict[str, Any]:
        _check_id(show_id, "show_id")
        with self.db.read() as c:
            show = self._get_show(c, show_id)
            if show["status"] != "draft":
                raise Conflict("该幕不是准备中的幕", status=show["status"])
            return self._draft_board(c, show)

    def current_draft_board(self) -> dict[str, Any] | None:
        with self.db.read() as c:
            show = self._current_draft(c)
            return None if show is None else self._draft_board(c, show)

    # -- 代理：mission ------------------------------------------------------

    def _agent_screens(self, c: sqlite3.Connection, agent_id: str) -> list[sqlite3.Row]:
        return c.execute(
            "SELECT * FROM screen WHERE agent_id=? ORDER BY screen_id", (agent_id,)
        ).fetchall()

    def agent_mission(
        self,
        agent_id: str,
        *,
        show_id: str | None = None,
    ) -> dict[str, Any]:
        """代理查询自己该预载什么、正式该显示什么。

        只暴露最新已发布配置给 display 部分；prep 部分只对指定草稿提供。
        """
        with self.db.read() as c:
            screens = self._agent_screens(c, agent_id)
            mission_screens = []
            for screen in screens:
                live = c.execute(
                    "SELECT * FROM live_config WHERE screen_id=?",
                    (screen["screen_id"],),
                ).fetchone()
                mission_screens.append(
                    {
                        "screen_id": screen["screen_id"],
                        "label": screen["label"],
                        "binding_gen": screen["binding_gen"],
                        "display": None
                        if live is None
                        else {
                            "asset_id": live["asset_id"],
                            "show_id": live["show_id"],
                            "config_version": live["config_version"],
                            "cutover_id": live["cutover_id"],
                            "payload": _assets_payload(live["asset_id"]),
                        },
                    }
                )

            prep = None
            if show_id is not None:
                show = self._get_show(c, show_id)
                if show["status"] != "draft":
                    raise Conflict(
                        "预载只能针对准备中的幕（不能排练已发布或被取代的幕）",
                        status=show["status"],
                    )
                prep_screens = []
                for screen in screens:
                    sel = c.execute(
                        "SELECT * FROM selection WHERE show_id=? AND screen_id=?",
                        (show_id, screen["screen_id"]),
                    ).fetchone()
                    if sel is None:
                        continue
                    prep_screens.append(
                        {
                            "screen_id": screen["screen_id"],
                            "label": screen["label"],
                            "binding_gen": screen["binding_gen"],
                            "asset_id": sel["asset_id"],
                            "selection_version": sel["selection_version"],
                            "payload": _assets_payload(sel["asset_id"]),
                        }
                    )
                prep = {
                    "show": _show_summary(show),
                    "screens": prep_screens,
                }
        return {
            "agent_id": agent_id,
            "server_time": utc_now(),
            # display 永远是最新已发布配置：重连的代理只会看到最新正式场景。
            "display": {"screens": mission_screens},
            # prep 仅在显式 requesting 某幕草稿时出现；不代表已上屏。
            "prep": prep,
        }

    # -- 代理：预载回执 ----------------------------------------------------

    def record_prep(
        self,
        agent_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            return self._record_prep_inner(agent_id, payload)
        except _Reject as reject:
            self._record_stale(**reject.audit)
            raise reject.error from None

    def _record_prep_inner(
        self,
        agent_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        show_id = _check_id(payload.get("show_id"), "show_id")
        screen_id = _check_id(payload.get("screen_id"), "screen_id")
        asset_id = _check_asset(payload.get("asset_id"))
        binding_gen = payload.get("binding_gen")
        selection_version = payload.get("selection_version")
        if not isinstance(binding_gen, int) or isinstance(binding_gen, bool):
            raise ValidationError("binding_gen 必须是整数", field="binding_gen")
        if not isinstance(selection_version, int) or isinstance(selection_version, bool):
            raise ValidationError(
                "selection_version 必须是整数", field="selection_version"
            )
        with self.db.tx() as c:
            screen = c.execute(
                "SELECT * FROM screen WHERE screen_id=?", (screen_id,)
            ).fetchone()
            if screen is None:
                raise NotFound("屏位不存在", screen_id=screen_id)
            if screen["agent_id"] != agent_id:
                # 换绑后旧代理仍可能持有旧令牌发回执：取证，但绝不生效。
                raise _Reject(
                    dict(
                        kind="prep",
                        screen_id=screen_id,
                        agent_id=agent_id,
                        binding_gen=binding_gen,
                        reference=f"{show_id}/sel={selection_version}",
                        reason="agent_no_longer_bound",
                    ),
                    Forbidden("该屏位当前不属于此代理", screen_id=screen_id),
                )
            if screen["binding_gen"] != binding_gen:
                # 迟到回执：可能来自换绑前的旧代理。写取证，不改状态。
                raise _Reject(
                    dict(
                        kind="prep",
                        screen_id=screen_id,
                        agent_id=agent_id,
                        binding_gen=binding_gen,
                        reference=f"{show_id}/sel={selection_version}",
                        reason="binding_generation_mismatch",
                    ),
                    Conflict(
                        "回执的绑定代次已过期（屏位可能换绑过）",
                        current_binding_gen=screen["binding_gen"],
                    ),
                )
            show = c.execute(
                "SELECT * FROM show WHERE show_id=?", (show_id,)
            ).fetchone()
            if show is None:
                raise NotFound("幕不存在", show_id=show_id)
            if show["status"] != "draft":
                raise Conflict(
                    "只能为准备中的幕登记预载；已发布/已被取代的幕不接受预载",
                    status=show["status"],
                )
            sel = c.execute(
                "SELECT * FROM selection WHERE show_id=? AND screen_id=?",
                (show_id, screen_id),
            ).fetchone()
            if sel is None:
                raise NotFound("该幕没有此屏位的选择", screen_id=screen_id)
            if sel["selection_version"] != selection_version:
                # 选择改过（含改回原素材）：旧回执只作废此屏。
                raise _Reject(
                    dict(
                        kind="prep",
                        screen_id=screen_id,
                        agent_id=agent_id,
                        binding_gen=binding_gen,
                        reference=f"{show_id}/sel={selection_version}",
                        reason="selection_version_mismatch",
                    ),
                    Conflict(
                        "选择已被修改（含改回原素材），请按新版本重新预载",
                        current_selection_version=sel["selection_version"],
                    ),
                )
            if sel["asset_id"] != asset_id:
                raise Conflict(
                    "回执素材与当前选择不符",
                    expected_asset_id=sel["asset_id"],
                    got_asset_id=asset_id,
                )
            c.execute(
                "INSERT INTO prep_ack(show_id, screen_id, agent_id, binding_gen,"
                " selection_version, asset_id, acked_at) VALUES(?,?,?,?,?,?,?)"
                " ON CONFLICT(show_id, screen_id, binding_gen, selection_version)"
                " DO UPDATE SET agent_id=excluded.agent_id, asset_id=excluded.asset_id,"
                " acked_at=excluded.acked_at",
                (
                    show_id,
                    screen_id,
                    agent_id,
                    binding_gen,
                    selection_version,
                    asset_id,
                    utc_now(),
                ),
            )
            state = self._prep_state(c, show, screen)
            board_ready = all(
                r["prepared"]
                for r in (
                    self._prep_state(c, show, s)
                    for s in c.execute("SELECT * FROM screen ORDER BY screen_id")
                )
            )
        return {
            "screen": state,
            "ready_to_cut": board_ready,
            "note": "预载回执不改变正式画面；需工作人员显式切场。",
        }

    def _record_stale(
        self,
        *,
        kind: str,
        screen_id: str,
        agent_id: str,
        binding_gen: int,
        reference: str,
        reason: str,
    ) -> None:
        """登记被拒绝的回执。每次独立事务，绝不随业务拒绝一起回滚。"""
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO stale_ack(kind, screen_id, agent_id, binding_gen,"
                " reference, reason, received_at) VALUES(?,?,?,?,?,?,?)",
                (kind, screen_id, agent_id, binding_gen, reference, reason, utc_now()),
            )

    def list_stale_acks(self) -> list[dict[str, Any]]:
        with self.db.read() as c:
            rows = c.execute(
                "SELECT * FROM stale_ack ORDER BY id DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    # -- 工作人员：切场 ----------------------------------------------------

    def cutover(self, payload: dict[str, Any]) -> dict[str, Any]:
        show_id = _check_id(payload.get("show_id"), "show_id")
        actor = _check_text(payload.get("actor", "operator"), "actor", 120)
        with self.db.tx() as c:
            show = self._get_show(c, show_id)
            if show["status"] == "published":
                raise Conflict("该幕已切场", show_id=show_id)
            if show["status"] != "draft":
                raise Conflict("只能对准备中的幕切场", status=show["status"])
            screens = c.execute("SELECT * FROM screen ORDER BY screen_id").fetchall()
            if not screens:
                raise Conflict("还没有注册任何屏位，无法切场")
            states = [self._prep_state(c, show, s) for s in screens]
            not_ready = [s for s in states if not s["prepared"]]
            if not_ready:
                raise Conflict(
                    "并非每个当前屏位的当前代理都已准备好本幕，不能切场",
                    not_ready=[
                        {"screen_id": s["screen_id"], "reason": s["reason"]}
                        for s in not_ready
                    ],
                )
            now = utc_now()
            config_version = self._next_config_version(c)
            plan = [
                {"screen_id": s["screen_id"], "asset_id": s["asset_id"]}
                for s in states
            ]
            cur = c.execute(
                "INSERT INTO cutover(show_id, config_version, created_at, actor,"
                " plan_json) VALUES(?,?,?,?,?)",
                (show_id, config_version, now, actor, json.dumps(plan)),
            )
            cutover_id = int(cur.lastrowid)
            # 正式配置在同一事务里一次更新完全场。
            for item in plan:
                c.execute(
                    "INSERT INTO live_config(screen_id, asset_id, show_id, cutover_id,"
                    " config_version, published_at) VALUES(?,?,?,?,?,?)"
                    " ON CONFLICT(screen_id) DO UPDATE SET asset_id=excluded.asset_id,"
                    " show_id=excluded.show_id, cutover_id=excluded.cutover_id,"
                    " config_version=excluded.config_version,"
                    " published_at=excluded.published_at",
                    (
                        item["screen_id"],
                        item["asset_id"],
                        show_id,
                        cutover_id,
                        config_version,
                        now,
                    ),
                )
            # 上一幕的被取代只影响其自身的状态机，不影响任何回执。
            c.execute(
                "UPDATE show SET status='superseded' WHERE status='published'"
                " AND show_id<>?",
                (show_id,),
            )
            c.execute(
                "UPDATE show SET status='published', published_at=?, cutover_id=?"
                " WHERE show_id=?",
                (now, cutover_id, show_id),
            )
            result = self._cutover_detail(c, cutover_id)
        return result

    def _cutover_detail(
        self, c: sqlite3.Connection, cutover_id: int
    ) -> dict[str, Any]:
        cut = c.execute(
            "SELECT * FROM cutover WHERE cutover_id=?", (cutover_id,)
        ).fetchone()
        if cut is None:
            raise NotFound("切场记录不存在", cutover_id=cutover_id)
        plan = json.loads(cut["plan_json"])
        screens = c.execute("SELECT * FROM screen ORDER BY screen_id").fetchall()
        statuses = []
        for screen in screens:
            applied = c.execute(
                "SELECT * FROM applied_ack WHERE config_version=? AND screen_id=?"
                " AND agent_id=? AND binding_gen=?",
                (
                    cut["config_version"],
                    screen["screen_id"],
                    screen["agent_id"],
                    screen["binding_gen"],
                ),
            ).fetchone()
            statuses.append(
                {
                    "screen_id": screen["screen_id"],
                    "agent_id": screen["agent_id"],
                    "binding_gen": screen["binding_gen"],
                    "asset_id": self._asset_for_plan(plan, screen["screen_id"]),
                    "applied": applied is not None,
                    "applied_at": None if applied is None else applied["acked_at"],
                }
            )
        applied_ids = {s["screen_id"] for s in statuses if s["applied"]}
        return {
            "cutover_id": cut["cutover_id"],
            "show_id": cut["show_id"],
            "config_version": cut["config_version"],
            "created_at": cut["created_at"],
            "actor": cut["actor"],
            "plan": plan,
            "screens": statuses,
            "pending_applied": [s["screen_id"] for s in statuses if not s["applied"]],
            "all_applied": len(applied_ids) == len(statuses),
        }

    @staticmethod
    def _asset_for_plan(plan: list[dict[str, Any]], screen_id: str) -> str | None:
        for item in plan:
            if item["screen_id"] == screen_id:
                return item["asset_id"]
        return None

    def latest_cutover(self) -> dict[str, Any] | None:
        with self.db.read() as c:
            row = c.execute(
                "SELECT * FROM cutover ORDER BY cutover_id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            return self._cutover_detail(c, int(row["cutover_id"]))

    def get_cutover(self, cutover_id: int) -> dict[str, Any]:
        with self.db.read() as c:
            return self._cutover_detail(c, cutover_id)

    # -- 代理：实际显示回执 ------------------------------------------------

    def record_applied(
        self, agent_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            return self._record_applied_inner(agent_id, payload)
        except _Reject as reject:
            self._record_stale(**reject.audit)
            raise reject.error from None

    def _record_applied_inner(
        self, agent_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        screen_id = _check_id(payload.get("screen_id"), "screen_id")
        config_version = payload.get("config_version")
        binding_gen = payload.get("binding_gen")
        asset_id = _check_asset(payload.get("asset_id"))
        if not isinstance(config_version, int) or isinstance(config_version, bool):
            raise ValidationError("config_version 必须是整数", field="config_version")
        if not isinstance(binding_gen, int) or isinstance(binding_gen, bool):
            raise ValidationError("binding_gen 必须是整数", field="binding_gen")
        with self.db.tx() as c:
            screen = c.execute(
                "SELECT * FROM screen WHERE screen_id=?", (screen_id,)
            ).fetchone()
            if screen is None:
                raise NotFound("屏位不存在", screen_id=screen_id)
            if screen["agent_id"] != agent_id:
                # 旧代理的迟到回执：记录取证，绝不标记新代理到位。
                raise _Reject(
                    dict(
                        kind="applied",
                        screen_id=screen_id,
                        agent_id=agent_id,
                        binding_gen=binding_gen,
                        reference=f"config_version={config_version}",
                        reason="agent_no_longer_bound",
                    ),
                    Forbidden("该屏位当前不属于此代理", screen_id=screen_id),
                )
            if screen["binding_gen"] != binding_gen:
                # 旧代理的迟到回执：绝不标记新代理到位。
                raise _Reject(
                    dict(
                        kind="applied",
                        screen_id=screen_id,
                        agent_id=agent_id,
                        binding_gen=binding_gen,
                        reference=f"config_version={config_version}",
                        reason="binding_generation_mismatch",
                    ),
                    Conflict(
                        "回执的绑定代次已过期；新绑定必须自行确认显示",
                        current_binding_gen=screen["binding_gen"],
                    ),
                )
            live = c.execute(
                "SELECT * FROM live_config WHERE screen_id=?", (screen_id,)
            ).fetchone()
            if live is None or live["config_version"] != config_version:
                raise _Reject(
                    dict(
                        kind="applied",
                        screen_id=screen_id,
                        agent_id=agent_id,
                        binding_gen=binding_gen,
                        reference=f"config_version={config_version}",
                        reason="config_version_mismatch",
                    ),
                    Conflict(
                        "这不是当前正式配置；上一次切场的回执不能当本次完成",
                        current_config_version=None
                        if live is None
                        else live["config_version"],
                    ),
                )
            if live["asset_id"] != asset_id:
                raise Conflict(
                    "实际显示的素材与当前正式配置不符",
                    expected_asset_id=live["asset_id"],
                    got_asset_id=asset_id,
                )
            c.execute(
                "INSERT INTO applied_ack(config_version, screen_id, agent_id,"
                " binding_gen, asset_id, acked_at) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(config_version, screen_id) DO UPDATE SET"
                " agent_id=excluded.agent_id, binding_gen=excluded.binding_gen,"
                " asset_id=excluded.asset_id, acked_at=excluded.acked_at",
                (config_version, screen_id, agent_id, binding_gen, asset_id, utc_now()),
            )
            applied = c.execute(
                "SELECT * FROM applied_ack WHERE config_version=? AND screen_id=?",
                (config_version, screen_id),
            ).fetchone()
            cut = c.execute(
                "SELECT * FROM cutover WHERE config_version=?", (config_version,)
            ).fetchone()
            detail = (
                None if cut is None else self._cutover_detail(c, int(cut["cutover_id"]))
            )
        return {
            "config_version": config_version,
            "screen_id": screen_id,
            "applied_at": applied["acked_at"],
            "cutover": detail,
        }

    # -- 展控总览 ----------------------------------------------------------

    def operator_view(self) -> dict[str, Any]:
        """明确分开：已发布配置 vs 已证实现场状态。"""
        with self.db.read() as c:
            screens = c.execute("SELECT * FROM screen ORDER BY screen_id").fetchall()
            published = []
            for s in screens:
                live = c.execute(
                    "SELECT * FROM live_config WHERE screen_id=?", (s["screen_id"],)
                ).fetchone()
                applied = None
                if live is not None:
                    applied = c.execute(
                        "SELECT * FROM applied_ack WHERE config_version=? AND"
                        " screen_id=? AND agent_id=? AND binding_gen=?",
                        (
                            live["config_version"],
                            s["screen_id"],
                            s["agent_id"],
                            s["binding_gen"],
                        ),
                    ).fetchone()
                published.append(
                    {
                        "screen_id": s["screen_id"],
                        "label": s["label"],
                        "agent_id": s["agent_id"],
                        "binding_gen": s["binding_gen"],
                        "agent_last_seen_at": c.execute(
                            "SELECT last_seen_at FROM agent WHERE agent_id=?",
                            (s["agent_id"],),
                        ).fetchone()["last_seen_at"],
                        "published": None
                        if live is None
                        else {
                            "asset_id": live["asset_id"],
                            "show_id": live["show_id"],
                            "config_version": live["config_version"],
                            "cutover_id": live["cutover_id"],
                            "published_at": live["published_at"],
                        },
                        "verified_on_screen": applied is not None,
                        "verified_at": None if applied is None else applied["acked_at"],
                        "unverified_reason": self._unverified_reason(
                            c, s, live, applied
                        ),
                    }
                )
            latest = c.execute(
                "SELECT * FROM cutover ORDER BY cutover_id DESC LIMIT 1"
            ).fetchone()
            cutover_detail = (
                None
                if latest is None
                else self._cutover_detail(c, int(latest["cutover_id"]))
            )
            draft = self._current_draft(c)
            draft_board = None if draft is None else self._draft_board(c, draft)
            recent_stale = [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM stale_ack ORDER BY id DESC LIMIT 20"
                ).fetchall()
            ]
            pending = []
            if cutover_detail is not None:
                pending = cutover_detail["pending_applied"]
            active_rc = self._open_rollcall_row(c)
            evacuation = (
                None if active_rc is None else self._rollcall_summary(c, active_rc)
            )
            inside_count = c.execute(
                "SELECT COUNT(*) AS n FROM person WHERE status='inside'"
            ).fetchone()["n"]
        return {
            "published_config": {
                "note": "已发布 = 系统已决定全场正式应显示什么；不代表已在现场显示。",
                "screens": published,
            },
            "verified_state": {
                "note": "只有在当前绑定代次下收到匹配当前 config_version 的实际显示回执，"
                "才计为已证实现场状态。断网屏会一直显示为未证实。",
                "latest_cutover_id": None
                if cutover_detail is None
                else cutover_detail["cutover_id"],
                "latest_config_version": None
                if cutover_detail is None
                else cutover_detail["config_version"],
                "pending_applied": pending,
                "all_applied": None
                if cutover_detail is None
                else cutover_detail["all_applied"],
            },
            "current_draft": draft_board,
            "recent_stale_acks": recent_stale,
            "evacuation": evacuation,
            "active_rollcall": evacuation,
            "presence": {"inside_count": int(inside_count), "present_count": int(inside_count)},
            "server_time": utc_now(),
        }

    def _unverified_reason(
        self,
        c: sqlite3.Connection,
        screen: sqlite3.Row,
        live: sqlite3.Row | None,
        applied: sqlite3.Row | None,
    ) -> str | None:
        if applied is not None:
            return None
        if live is None:
            return "no_published_config"
        # 是否存在该屏位、同一 config_version 但被拒的迟到实际回执？
        reference = f"config_version={live['config_version']}"
        other = c.execute(
            "SELECT 1 FROM stale_ack WHERE kind='applied' AND screen_id=?"
            " AND reference=? LIMIT 1",
            (screen["screen_id"], reference),
        ).fetchone()
        if other is not None:
            return "stale_ack_ignored"
        return "awaiting_applied_ack"
