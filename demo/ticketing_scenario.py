"""本地可复跑演示：团体售票的保留、临时封座、团体兑现与两处入口争抢。

运行方式（依赖见 README）：

    python3 -m demo.ticketing_scenario
    HALL_DB=/tmp/hall-tickets.db python3 -m demo.ticketing_scenario

脚本起一个真实 uvicorn 控台（127.0.0.1 随机端口、临时 SQLite），然后：

1. 注册 1 个代理 + 2 个屏位，切上一幕并让代理确认显示——形成"正在正式展演"。
2. 为该幕建立唯一售票场次：区域 A 两个排段（过道两侧）各 4 座、含 1 个无障碍位；
   区域 B 一个排段 4 座。
3. 演练保留规则：整团须同区同排段连续、无障碍位、人数上限、区域上限。
4. 临时封座：封闭后新团放不下被拒；恢复后可以；封闭已出票座位被拒；
   一次封闭拆散已有保留会让整案失败且座位状态不变。
5. 团体兑现：确认付款为保留出票，给出确切座号；订单可查状态与座号；
   整组验票（现场门槛通过后）。
6. 两处入口并发争抢同一单：一个成功、另一个被拒，且只放行一次。

每一步打印控台的判定，便于核对规则。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from pathlib import Path

import uvicorn

from demo.scenario import Console, banner, free_port, wait_healthy
from hall import create_app

LAYOUT = [
    {
        "zone": "A",
        "row_sections": [
            {"row_section": "L", "seats": 4, "accessible_ordinals": [1]},
            {"row_section": "R", "seats": 4},
        ],
    },
    {"zone": "B", "row_sections": [{"row_section": "M", "seats": 4}]},
]


def brief(label: str, body: dict, keys: tuple[str, ...]) -> None:
    subset = {k: body.get(k) for k in keys}
    print(f"· {label}: " + json.dumps(subset, ensure_ascii=False))


def main() -> int:
    configured_db = os.environ.get("HALL_DB")
    if configured_db:
        db_path = Path(configured_db)
        tmp = db_path.parent
        if db_path.exists():
            db_path.unlink()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db_path) + suffix)
            if sidecar.exists():
                sidecar.unlink()
    else:
        tmp = Path(tempfile.mkdtemp(prefix="hall-tickets-"))
        db_path = tmp / "hall.db"
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"

    app = create_app(str(db_path))
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_healthy(base_url)

    console = Console(base_url)
    try:
        # -- 1. 起一幕正在展演 ---------------------------------------------
        banner("1. 注册代理/屏位，切上一幕并由代理确认显示（正在正式展演）")
        token = console.admin(
            "POST", "/api/admin/agents", json={"agent_id": "agent-1", "label": "屏幕代理"}
        ).json()["token"]
        agent_h = {"Authorization": f"Bearer {token}"}
        for idx in (1, 2):
            console.admin(
                "POST",
                "/api/admin/screens",
                json={"screen_id": f"screen-{idx}", "label": f"{idx} 号屏", "agent_id": "agent-1"},
            )
        show = console.admin(
            "POST",
            "/api/admin/shows",
            json={
                "title": "开幕",
                "selections": [
                    {"screen_id": "screen-1", "asset_id": "A-1"},
                    {"screen_id": "screen-2", "asset_id": "A-2"},
                ],
            },
        ).json()["show"]["show_id"]
        mission = console.client.get(
            "/api/agent/mission", params={"show_id": show}, headers=agent_h
        ).json()
        for item in mission["prep"]["screens"]:
            console.admin(
                "POST",
                "/api/agent/prep-acks",
                headers=agent_h,
                json={
                    "show_id": show,
                    "screen_id": item["screen_id"],
                    "asset_id": item["asset_id"],
                    "binding_gen": item["binding_gen"],
                    "selection_version": item["selection_version"],
                },
            )
        cut = console.admin(
            "POST", "/api/admin/cutovers", json={"show_id": show}
        ).json()
        for item in console.client.get(
            "/api/agent/mission", headers=agent_h
        ).json()["display"]["screens"]:
            console.admin(
                "POST",
                "/api/agent/applied-acks",
                headers=agent_h,
                json={
                    "screen_id": item["screen_id"],
                    "asset_id": item["display"]["asset_id"],
                    "config_version": item["display"]["config_version"],
                    "binding_gen": item["binding_gen"],
                },
            )
        print(f"· 已切场 config v{cut['config_version']}，两个屏位均实际显示确认")

        # -- 2. 建售票场次 --------------------------------------------------
        banner("2. 为这一幕建立唯一售票场次（区域/排段/段内顺序/无障碍位）")
        session = console.admin(
            "POST",
            "/api/admin/ticket-sessions",
            json={"show_id": show, "title": "开幕售票", "zones": LAYOUT},
        ).json()
        sid = session["session_id"]
        brief(
            "场次",
            session,
            ("session_id", "seat_count", "counts"),
        )
        print("· 布局：", json.dumps(session["zones"], ensure_ascii=False))
        # 同一幕不能再建第二个场次
        dup = console.admin(
            "POST",
            "/api/admin/ticket-sessions",
            json={"show_id": show, "title": "重复", "zones": LAYOUT},
        )
        print(f"· 同一幕再建场次 → HTTP {dup.status_code}（一幕只对应一个场次）")

        # -- 3. 保留规则 ----------------------------------------------------
        banner("3. 团体保留：连续落座、无障碍位、人数/容量上限")
        too_big = console.admin(
            "POST",
            f"/api/admin/ticket-sessions/{sid}/holds",
            json={"party_size": 9, "zones": ["A"], "hold_seconds": 600},
        )
        print(f"· 9 人团 → HTTP {too_big.status_code}（每团最多 8 人）")

        straddle = console.admin(
            "POST",
            f"/api/admin/ticket-sessions/{sid}/holds",
            json={"party_size": 5, "zones": ["A"], "hold_seconds": 600},
        )
        print(
            f"· A 区每排段仅 4 座，5 人团无法在同一排段落座 → HTTP {straddle.status_code}"
        )

        need_acc = console.admin(
            "POST",
            f"/api/admin/ticket-sessions/{sid}/holds",
            json={"party_size": 2, "zones": ["B"], "needs_accessible": True, "hold_seconds": 600},
        )
        print(f"· B 区无无障碍位、要求无障碍 → HTTP {need_acc.status_code}")

        group = console.admin(
            "POST",
            f"/api/admin/ticket-sessions/{sid}/holds",
            json={"party_size": 4, "zones": ["A"], "needs_accessible": True, "hold_seconds": 600},
        ).json()
        brief("4 人团（需无障碍，A 区）保留成功", group, ("hold_id", "status", "expires_at"))
        print("· 保留只承诺'可安排'，响应里没有座号：", "seats" not in group)

        # -- 4. 临时封座 ----------------------------------------------------
        banner("4. 临时封座：封闭/恢复、原子失败、不能封已出票座位")
        block = console.admin(
            "POST",
            f"/api/admin/ticket-sessions/{sid}/seats/block",
            json={"seat_ids": ["B.M.1", "B.M.2"]},
        )
        print(f"· 封闭 B.M.1、B.M.2 → HTTP {block.status_code} action={block.json().get('action')}")
        b_hold = console.admin(
            "POST",
            f"/api/admin/ticket-sessions/{sid}/holds",
            json={"party_size": 3, "zones": ["B"], "hold_seconds": 600},
        )
        print(f"· 封闭后 B 区仅剩 2 座，3 人团 → HTTP {b_hold.status_code}")
        console.admin(
            "POST",
            f"/api/admin/ticket-sessions/{sid}/seats/restore",
            json={"seat_ids": ["B.M.1", "B.M.2"]},
        )
        b_hold2 = console.admin(
            "POST",
            f"/api/admin/ticket-sessions/{sid}/holds",
            json={"party_size": 3, "zones": ["B"], "hold_seconds": 600},
        )
        print(f"· 恢复座位后同一 3 人团 → HTTP {b_hold2.status_code}")

        # 让 A 区两个排段都被 4 人团占满，再尝试封闭以拆散保留
        console.admin(
            "POST",
            f"/api/admin/ticket-sessions/{sid}/holds",
            json={"party_size": 4, "zones": ["A"], "hold_seconds": 600},
        )
        seats_before = {
            s["seat_id"]: s["blocked"]
            for s in console.admin("GET", f"/api/admin/ticket-sessions/{sid}").json()["seats"]
        }
        atomic = console.admin(
            "POST",
            f"/api/admin/ticket-sessions/{sid}/seats/block",
            json={"seat_ids": ["A.L.1", "A.R.1"]},
        )
        seats_after = {
            s["seat_id"]: s["blocked"]
            for s in console.admin("GET", f"/api/admin/ticket-sessions/{sid}").json()["seats"]
        }
        print(
            f"· 封闭会拆散已有保留 → HTTP {atomic.status_code}"
            f"，座位状态未改变={seats_before == seats_after}"
        )

        # -- 5. 团体兑现 ----------------------------------------------------
        banner("5. 确认付款出票：给出确切座号；整组验票")
        order = console.admin(
            "POST",
            f"/api/tickets/holds/{group['hold_id']}/issue",
            json={"request_id": "pay-0001"},
        )
        brief("出票结果", order.json(), ("order_id", "status", "party_size"))
        print("· 已出票座号：", json.dumps(order.json()["seats"], ensure_ascii=False))
        oid = order.json()["order_id"]
        retry = console.admin(
            "POST",
            f"/api/tickets/holds/{group['hold_id']}/issue",
            json={"request_id": "pay-0001"},
        )
        print(
            f"· 用同一请求号重试出票 → HTTP {retry.status_code}"
            f"，返回原订单={retry.json()['order_id'] == oid}"
        )
        again = console.admin(
            "POST",
            f"/api/tickets/holds/{group['hold_id']}/issue",
            json={"request_id": "pay-0002"},
        )
        print(f"· 换新请求号再次出票同一保留 → HTTP {again.status_code}（不能再次出票）")

        # 封闭已出票座位被拒
        ticketed_seat = order.json()["seats"][0]["seat_id"]
        bad_block = console.admin(
            "POST",
            f"/api/admin/ticket-sessions/{sid}/seats/block",
            json={"seat_ids": [ticketed_seat]},
        )
        print(f"· 封闭已出票座位 {ticketed_seat} → HTTP {bad_block.status_code}")

        gate = console.admin("GET", f"/api/admin/ticket-sessions/{sid}/checkin-gate").json()
        print(
            f"· 验票门槛 allowed={gate['allowed']}"
            f" 未确认屏位={gate['unconfirmed_screens']}"
        )

        # -- 6. 两处入口并发争抢同一单 -------------------------------------
        banner("6. 两处入口并发争抢同一单：只放行一次")
        results: list[dict] = []
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def entrance(req_id: str, label: str) -> None:
            barrier.wait()
            resp = console.client.post(
                f"/api/checkin/{oid}",
                json={"request_id": req_id, "entrance": label},
            )
            with lock:
                results.append(
                    {"label": label, "status": resp.status_code, "body": resp.json()}
                )

        threads = [
            threading.Thread(target=entrance, args=("gate-east", "东门")),
            threading.Thread(target=entrance, args=("gate-west", "西门")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        results.sort(key=lambda r: r["status"])
        for r in results:
            verdict = (
                "放行"
                if r["status"] == 200
                else "被拒：" + r["body"].get("error", {}).get("message", "")
            )
            print(f"· {r['label']} → HTTP {r['status']} {verdict}")
        final = console.admin("GET", f"/api/orders/{oid}").json()
        brief("订单最终状态", final, ("order_id", "status", "seats", "checked_in_at", "checkin_entrance"))
        print(
            "· 已验票订单再取消 → HTTP",
            console.admin("POST", f"/api/orders/{oid}/cancel").status_code,
        )

        # 现场门槛：换绑未确认则不能验票，但座号不变
        banner("7. 现场门槛只影响验票：换绑后新代理未确认 -> 不放行，座号不变")
        old_seats = final["seats"]
        console.admin("POST", "/api/admin/screens/screen-1/rebind", json={"agent_id": "agent-1"})
        gate2 = console.admin("GET", f"/api/admin/ticket-sessions/{sid}/checkin-gate").json()
        print(f"· 换绑（binding_gen+1）后 gate allowed={gate2['allowed']} 未确认={gate2['unconfirmed_screens']}")

        other = None
        for size in (2, 1):
            for zone in ("B", "A"):
                candidate = console.admin(
                    "POST",
                    f"/api/admin/ticket-sessions/{sid}/holds",
                    json={"party_size": size, "zones": [zone], "hold_seconds": 600},
                )
                if candidate.status_code == 201:
                    other = candidate
                    break
            if other is not None:
                break
        if other is not None:
            o2 = console.admin(
                "POST",
                f"/api/tickets/holds/{other.json()['hold_id']}/issue",
                json={"request_id": "pay-0003"},
            ).json()["order_id"]
            blocked_ci = console.admin(
                "POST", f"/api/checkin/{o2}", json={"request_id": "gate-x"}
            )
            print(f"· 换绑未确认时验票 → HTTP {blocked_ci.status_code}")
            print(
                "· 该单座号仍已出票：",
                json.dumps(
                    console.admin("GET", f"/api/orders/{o2}").json()["seats"],
                    ensure_ascii=False,
                ),
            )
            print(
                "· 新代理重新确认显示后可验票：",
                "见下方最终状态（本演示不自动回执，可由 /api/agent/applied-acks 补齐）",
            )

        banner("8. 最终场次状态")
        detail = console.admin("GET", f"/api/admin/ticket-sessions/{sid}").json()
        brief("座位统计", detail, ("seat_count", "counts"))
        print("· 订单:")
        for o in detail["orders"]:
            print(
                f"  {o['order_id']} status={o['status']}"
                f" seats={[s['seat_id'] for s in o['seats']]}"
            )
        print(f"\n演示数据库：{db_path}")
        return 0
    finally:
        console.close()
        server.should_exit = True
        thread.join(timeout=5)


if __name__ == "__main__":
    sys.exit(main())
