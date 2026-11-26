"""并发安全测试：直接用线程打 HallService，验证串行化写入下仍守住承诺。

这些测试不经过 HTTP 层（TestClient 是同步的），而是把服务端的每个请求
当作独立线程调用，模拟真实控台在并发保留 / 封座 / 出票 / 取消 / 验票下的行为。
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

from hall.errors import Conflict
from hall.service import HallService


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        self._lock = threading.Lock()

    def __call__(self) -> datetime:
        with self._lock:
            return self.now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.now = self.now + timedelta(seconds=seconds)


def run_concurrently(functions):
    """同时启动多个线程，返回 (结果, 异常) 列表。"""
    barrier = threading.Barrier(len(functions))
    results: list = [None] * len(functions)
    errors: list = [None] * len(functions)

    def wrap(index, fn):
        def target():
            barrier.wait()
            try:
                results[index] = fn()
            except Exception as exc:  # noqa: BLE001 - 收集后统一断言
                errors[index] = exc

        return target

    threads = [
        threading.Thread(target=wrap(i, fn)) for i, fn in enumerate(functions)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results, errors


def setup_service(tmp_path, layout_zones=None):
    clock = Clock()
    svc = HallService(str(tmp_path / "hall.db"), clock=clock)
    svc.register_agent({"agent_id": "a1", "label": "a1"})
    svc.register_screen({"screen_id": "s1", "label": "1", "agent_id": "a1"})
    show = svc.create_draft(
        {"title": "开幕", "selections": [{"screen_id": "s1", "asset_id": "A"}]}
    )["show"]["show_id"]
    # 预载并切场
    mission = svc.agent_mission("a1", show_id=show)
    item = mission["prep"]["screens"][0]
    svc.record_prep(
        "a1",
        {
            "show_id": show,
            "screen_id": "s1",
            "asset_id": "A",
            "binding_gen": item["binding_gen"],
            "selection_version": item["selection_version"],
        },
    )
    cut = svc.cutover({"show_id": show})
    svc.record_applied(
        "a1",
        {
            "screen_id": "s1",
            "asset_id": "A",
            "config_version": cut["config_version"],
            "binding_gen": 1,
        },
    )
    session = svc.create_ticket_session(
        {
            "show_id": show,
            "title": "售票",
            "zones": layout_zones
            or [
                {
                    "zone": "A",
                    "row_sections": [
                        {"row_section": "L", "seats": 4, "accessible_ordinals": [1]},
                        {"row_section": "R", "seats": 4},
                    ],
                },
                {"zone": "B", "row_sections": [{"row_section": "M", "seats": 3}]},
            ],
        }
    )
    return svc, clock, session["session_id"], show


def test_concurrent_holds_never_oversubscribe(tmp_path):
    svc, _clock, sid, _show = setup_service(tmp_path)
    # 10 个团各要 4 人，只有 8 个座位分布在一个区域的两个排段（各 4）。
    # 最多接受 2 个团（每段一个），其余必须被拒。
    def make_hold(_i):
        return svc.create_hold(
            sid, {"party_size": 4, "zones": ["A"], "hold_seconds": 600}
        )

    results, errors = run_concurrently([lambda i=i: make_hold(i) for i in range(10)])
    accepted = [r for r in results if r is not None]
    rejected = [e for e in errors if e is not None]
    assert len(accepted) == 2, f"accepted={len(accepted)}"
    assert all(isinstance(e, Conflict) for e in rejected)
    holds = svc.list_holds(sid)["holds"]
    assert len([h for h in holds if h["valid"]]) == 2


def test_concurrent_issue_of_same_hold_only_once(tmp_path):
    svc, _clock, sid, _show = setup_service(tmp_path)
    hold = svc.create_hold(
        sid, {"party_size": 2, "zones": ["A"], "hold_seconds": 600}
    )
    # 多个入口用不同请求号抢同一保留：只能出一个订单。
    def issue(i):
        return svc.issue_tickets(hold["hold_id"], {"request_id": f"req-{i}"})

    results, errors = run_concurrently([lambda i=i: issue(i) for i in range(8)])
    orders = [r for r in results if r is not None]
    assert len(orders) == 1
    assert all(isinstance(e, Conflict) for e in errors if e is not None)
    ticketed = [s for s in svc.get_ticket_session(sid)["seats"] if s["state"] == "ticketed"]
    assert len(ticketed) == 2


def test_concurrent_block_and_holds_keep_holds_feasible(tmp_path):
    svc, _clock, sid, _show = setup_service(tmp_path)
    # 两个 4 人保留占满 A 区两段。
    assert svc.create_hold(sid, {"party_size": 4, "zones": ["A"], "hold_seconds": 600})
    assert svc.create_hold(sid, {"party_size": 4, "zones": ["A"], "hold_seconds": 600})

    def block():
        return svc.change_seats(sid, {"seat_ids": ["A.L.1"]}, block=True)

    def new_hold():
        return svc.create_hold(
            sid, {"party_size": 2, "zones": ["A"], "hold_seconds": 600}
        )

    results, errors = run_concurrently([block, new_hold])
    # 封座可能成功（只要不拆散保留），新保留可能被拒——但两者都不能同时破坏不变量。
    # 断言：无论结果如何，所有有效保留仍可兑现。
    holds = [h for h in svc.list_holds(sid)["holds"] if h["valid"]]
    for h in holds:
        assert svc.issue_tickets(
            h["hold_id"], {"request_id": f"issue-{h['hold_id']}"}
        )["order_id"]
    # 封闭的座位没有被任何订单占用
    detail = svc.get_ticket_session(sid)
    seat_state = {s["seat_id"]: s["state"] for s in detail["seats"]}
    if seat_state["A.L.1"] == "blocked":
        assert "A.L.1" not in {
            s["seat_id"] for o in detail["orders"] for s in o["seats"]
        }


def test_concurrent_cancel_and_checkin(tmp_path):
    svc, _clock, sid, _show = setup_service(tmp_path)
    hold = svc.create_hold(
        sid, {"party_size": 2, "zones": ["A"], "hold_seconds": 600}
    )
    order = svc.issue_tickets(hold["hold_id"], {"request_id": "pay"})

    def cancel():
        return svc.cancel_order(order["order_id"])

    def checkin():
        return svc.check_in(order["order_id"], {"request_id": "gate-1"})

    results, errors = run_concurrently([cancel, checkin])
    # 二者互斥：要么取消成功、验票被拒；要么验票成功、取消失败。
    outcomes = {
        "cancel_ok": results[0] is not None,
        "checkin_ok": results[1] is not None,
    }
    assert outcomes["cancel_ok"] != outcomes["checkin_ok"], outcomes
    final = svc.get_order(order["order_id"])
    if outcomes["cancel_ok"]:
        assert final["status"] == "cancelled"
    else:
        assert final["status"] == "checked_in"
    # 已出票座位状态与最终订单一致：取消则释放，验票则占用。
    ticketed = [s for s in svc.get_ticket_session(sid)["seats"] if s["state"] == "ticketed"]
    assert len(ticketed) == (2 if outcomes["checkin_ok"] else 0)


def test_two_entrances_race_same_order(tmp_path):
    svc, _clock, sid, _show = setup_service(tmp_path)
    hold = svc.create_hold(
        sid, {"party_size": 2, "zones": ["A"], "hold_seconds": 600}
    )
    order = svc.issue_tickets(hold["hold_id"], {"request_id": "pay"})

    def gate(req):
        return svc.check_in(order["order_id"], {"request_id": req})

    results, errors = run_concurrently([lambda: gate("east"), lambda: gate("west")])
    ok = [r for r in results if r is not None]
    assert len(ok) == 1
    assert all(isinstance(e, Conflict) for e in errors if e is not None)
    assert svc.get_order(order["order_id"])["status"] == "checked_in"


def test_two_connections_race_holds(tmp_path):
    """两个独立连接（相当于两个进程/重启后的两个实例）争抢同一场次座位。"""
    svc, _clock, sid, _show = setup_service(tmp_path)
    db_path = str(tmp_path / "hall.db")
    svc2 = HallService(db_path, clock=_clock)

    def make_hold(service, i):
        return service.create_hold(
            sid, {"party_size": 4, "zones": ["A"], "hold_seconds": 600}
        )

    funcs = [
        lambda i=i: make_hold(svc if i % 2 == 0 else svc2, i) for i in range(10)
    ]
    results, errors = run_concurrently(funcs)
    accepted = [r for r in results if r is not None]
    # A 区只有两排段可容纳 4 人团：最多 2 个成功，其余是冲突（也可能因 SQLite
    # 忙而抛 OperationalError，但那意味着本次未生效，不破坏不变量）。
    assert len(accepted) == 2, f"accepted={len(accepted)}"
    holds = svc.list_holds(sid)["holds"]
    assert len([h for h in holds if h["valid"]]) == 2
    # 所有有效保留都能出票且座位不重叠
    used = set()
    for index, h in enumerate([h for h in holds if h["valid"]]):
        order = svc2.issue_tickets(h["hold_id"], {"request_id": f"i{index}"})
        ids = {s["seat_id"] for s in order["seats"]}
        assert used.isdisjoint(ids)
        used |= ids
    svc2.close()


def test_block_last_accessible_seat_rejected(tmp_path):
    svc, _clock, sid, _show = setup_service(tmp_path)
    # 无障碍保留会占用 A.L.1（唯一无障碍位）。
    hold = svc.create_hold(
        sid,
        {"party_size": 1, "zones": ["A"], "needs_accessible": True, "hold_seconds": 600},
    )
    # 尝试封闭唯一无障碍位 -> 保留将无法兑现 -> 整案失败。
    try:
        svc.change_seats(sid, {"seat_ids": ["A.L.1"]}, block=True)
        blocked = True
    except Conflict:
        blocked = False
    assert blocked is False
    # 座位仍可用，保留可出票
    order = svc.issue_tickets(hold["hold_id"], {"request_id": "p"})
    assert any(s["accessible"] for s in order["seats"])


def test_concurrent_issue_of_different_holds_no_seat_collision(tmp_path):
    svc, _clock, sid, _show = setup_service(tmp_path)
    # 四个 2 人团分布在 A 区两排段，可同时兑现。
    holds = [
        svc.create_hold(sid, {"party_size": 2, "zones": ["A"], "hold_seconds": 600})
        for _ in range(4)
    ]

    def issue(hold_id):
        return svc.issue_tickets(hold_id, {"request_id": f"pay-{hold_id}"})

    results, errors = run_concurrently(
        [lambda h=h["hold_id"]: issue(h) for h in holds]
    )
    orders = [r for r in results if r is not None]
    assert len(orders) == 4
    assert not [e for e in errors if e is not None]
    used: set[str] = set()
    for order in orders:
        ids = {s["seat_id"] for s in order["seats"]}
        assert used.isdisjoint(ids), "两单占用了同一座位"
        used |= ids
    # 每单仍各自连续且同排段
    for order in orders:
        seats = order["seats"]
        assert len({(s["zone"], s["row_section"]) for s in seats}) == 1
        ordinals = [s["ordinal"] for s in seats]
        assert ordinals == list(range(ordinals[0], ordinals[0] + len(seats)))


def test_issue_and_new_hold_race_keep_feasibility(tmp_path):
    svc, _clock, sid, _show = setup_service(tmp_path)
    # A 区两排段各 4 座。一个 4 人保留几乎占满一段，再一个 3 人保留占另一段 3 座。
    big = svc.create_hold(sid, {"party_size": 4, "zones": ["A"], "hold_seconds": 600})
    small = svc.create_hold(sid, {"party_size": 3, "zones": ["A"], "hold_seconds": 600})

    def issue_big():
        return svc.issue_tickets(big["hold_id"], {"request_id": "pay-big"})

    def new_hold():
        return svc.create_hold(
            sid, {"party_size": 1, "zones": ["A"], "hold_seconds": 600}
        )

    results, errors = run_concurrently([issue_big, new_hold])
    # 无论谁先，所有有效保留都必须仍能兑现。
    holds = [h for h in svc.list_holds(sid)["holds"] if h["valid"]]
    used: set[str] = set()
    for h in holds:
        order = svc.issue_tickets(h["hold_id"], {"request_id": f"i-{h['hold_id']}"})
        ids = {s["seat_id"] for s in order["seats"]}
        assert used.isdisjoint(ids)
        used |= ids


def test_solver_handles_max_size_and_fails_fast_when_infeasible():
    """求解器：最大规模可行实例瞬间求解；本质无解实例亚秒级返回 none。"""
    import time

    from hall.ticketing import Demand, SeatInfo, plan_seating

    def build(layout):
        seats = []
        for zone, sections in layout.items():
            for row_section, count in sections:
                for ordinal in range(1, count + 1):
                    seats.append(
                        SeatInfo(
                            f"{zone}.{row_section}.{ordinal}",
                            zone,
                            row_section,
                            ordinal,
                            ordinal == 1,
                        )
                    )
        return seats

    # 60 座：6 区 × 2 排段 × 5 座。12 个 5 人团恰好填满，应瞬间求解。
    seats = build({f"Z{z}": [("SA", 5), ("SB", 5)] for z in range(6)})
    all_zones = frozenset(f"Z{z}" for z in range(6))
    feasible = [Demand(5, all_zones, False) for _ in range(12)]
    started = time.time()
    result = plan_seating(seats, feasible)
    assert result is not None
    assert time.time() - started < 1.0
    # 每团连续且同排段，互不重叠
    used: set[str] = set()
    for window in result:
        assert len({(s.zone, s.row_section) for s in window}) == 1
        ordinals = [s.ordinal for s in window]
        assert ordinals == list(range(ordinals[0], ordinals[0] + 5))
        ids = {s.seat_id for s in window}
        assert used.isdisjoint(ids)
        used |= ids

    # 本质无解（每步都有错配可能）的输入也必须快速返回 None。
    trick = [Demand(2, all_zones, False) for _ in range(30)]  # 60 座正好 30 团 x2
    started = time.time()
    result = plan_seating(seats, trick)
    assert result is None
    assert time.time() - started < 2.0

    # 面积上就放不下：Z0 仅 10 座，6 个 2 人团共 12 座 -> 立即返回 None。
    started = time.time()
    assert plan_seating(seats, [Demand(2, frozenset({"Z0"}), False) for _ in range(6)]) is None
    assert time.time() - started < 0.1
