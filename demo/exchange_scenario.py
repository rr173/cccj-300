"""本地可复跑演示：两场满座时的双向团体改签与批量结算。

运行：

    python3 -m demo.exchange_scenario
    HALL_DB=/tmp/hall-exchange.db HALL_PORT=8001 python3 -m demo.exchange_scenario

演示构造两个各只有 4 个座位、且都被一个 4 人团占满的场次：

* A 团申请去 B 场，B 团申请去 A 场；
* 只结算 A 团时，目的场没有空座，因此 0 团成交、申请仍待办；
* 把两份申请作为同一批结算时，两团分别腾出原段并换入对方腾出的整段，
  所以“没有空座”也能成对换成；
* 旧票保留原场/原座并链接到独立的新票；结算请求号可重放，重启后仍可查询。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path

import httpx
import uvicorn

from demo.scenario import Console, banner, free_port, wait_healthy
from hall import create_app
from hall.service import HallService

LAYOUT_FULL = [
    {
        "zone": "FULL",
        "row_sections": [{"row_section": "ROW", "seats": 4}],
    }
]
SETTLEMENT_REQUEST_ID = "demo-swap-20261126-01"


def publish_show(client: Console, token: str, title: str, asset_code: str) -> str:
    show_id = client.admin(
        "POST",
        "/api/admin/shows",
        json={
            "title": title,
            "selections": [
                {"screen_id": "screen-1", "asset_id": f"{asset_code}-1"},
                {"screen_id": "screen-2", "asset_id": f"{asset_code}-2"},
            ],
        },
    ).json()["show"]["show_id"]
    headers = {"Authorization": f"Bearer {token}"}
    mission = client.client.get(
        "/api/agent/mission", params={"show_id": show_id}, headers=headers
    ).json()
    for item in mission["prep"]["screens"]:
        response = client.admin(
            "POST",
            "/api/agent/prep-acks",
            headers=headers,
            json={
                "show_id": show_id,
                "screen_id": item["screen_id"],
                "asset_id": item["asset_id"],
                "binding_gen": item["binding_gen"],
                "selection_version": item["selection_version"],
            },
        )
        assert response.status_code == 200, response.text
    response = client.admin("POST", "/api/admin/cutovers", json={"show_id": show_id})
    assert response.status_code == 201, response.text
    # 演示不验票，但仍把当前展控回执补齐，方便工作人员之后直接验新票。
    display = client.client.get(
        "/api/agent/mission", headers=headers
    ).json()["display"]["screens"]
    for item in display:
        disp = item["display"]
        if disp is None:
            continue
        client.admin(
            "POST",
            "/api/agent/applied-acks",
            headers=headers,
            json={
                "screen_id": item["screen_id"],
                "asset_id": disp["asset_id"],
                "config_version": disp["config_version"],
                "binding_gen": item["binding_gen"],
            },
        )
    return show_id


def make_full_session(client: Console, token: str, title: str, asset_code: str, pay_request: str) -> tuple[str, dict]:
    show_id = publish_show(client, token, title, asset_code)
    response = client.admin(
        "POST",
        "/api/admin/ticket-sessions",
        json={"show_id": show_id, "title": f"{title}售票场", "zones": LAYOUT_FULL},
    )
    assert response.status_code == 201, response.text
    session = response.json()
    sid = session["session_id"]

    hold = client.admin(
        "POST",
        f"/api/admin/ticket-sessions/{sid}/holds",
        json={
            "party_size": 4,
            "zones": ["FULL"],
            "needs_accessible": False,
            "hold_seconds": 3600,
        },
    ).json()
    issued = client.admin(
        "POST",
        f"/api/tickets/holds/{hold['hold_id']}/issue",
        json={"request_id": pay_request},
    )
    assert issued.status_code == 201, issued.text
    return sid, issued.json()


def print_fullness(client: Console, label: str, sid_a: str, sid_b: str) -> None:
    rows = []
    for sid in (sid_a, sid_b):
        body = client.admin("GET", f"/api/admin/ticket-sessions/{sid}").json()
        rows.append(
            f"{sid}: 总座={body['seat_count']} 已售={body['counts']['ticketed']} "
            f"空座={body['counts']['free']} 封座={body['counts']['blocked']}"
        )
    print(f"· {label}\n  " + "\n  ".join(rows))


def start_server(db_path: Path, port: int):
    app = create_app(str(db_path))
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_healthy(f"http://127.0.0.1:{port}")
    return server, thread


def main() -> int:
    configured_db = os.environ.get("HALL_DB")
    if configured_db:
        db_path = Path(configured_db)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if db_path.exists():
            db_path.unlink()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db_path) + suffix)
            if sidecar.exists():
                sidecar.unlink()
    else:
        db_path = Path(tempfile.mkdtemp(prefix="hall-exchange-")) / "hall.db"

    port = int(os.environ.get("HALL_PORT", "0")) or free_port()
    base_url = f"http://127.0.0.1:{port}"
    server, thread = start_server(db_path, port)
    console = Console(base_url)
    try:
        banner("1. 建两个各 4 座且全部售满的场次")
        agent = console.admin(
            "POST",
            "/api/admin/agents",
            json={"agent_id": "agent-ex", "label": "改签演示代理"},
        ).json()
        token = agent["token"]
        for idx in (1, 2):
            response = console.admin(
                "POST",
                "/api/admin/screens",
                json={
                    "screen_id": f"screen-{idx}",
                    "label": f"{idx} 号屏",
                    "agent_id": "agent-ex",
                },
            )
            assert response.status_code == 201, response.text

        sid_a, order_a = make_full_session(console, token, "甲幕", "A", "pay-a")
        sid_b, order_b = make_full_session(console, token, "乙幕", "B", "pay-b")
        print_fullness(console, "结算前（两场都没有空座）", sid_a, sid_b)
        print("· A 团旧票：", order_a["order_id"], [s["seat_id"] for s in order_a["seats"]])
        print("· B 团旧票：", order_b["order_id"], [s["seat_id"] for s in order_b["seats"]])

        banner("2. 提交、查看并撤回一次申请，然后重新提交")
        first = console.admin(
            "POST",
            f"/api/orders/{order_a['order_id']}/exchange-requests",
            json={"target_session_id": sid_b},
        )
        assert first.status_code == 201, first.text
        first_req = first.json()
        listed = console.admin(
            "GET", f"/api/admin/ticket-sessions/{sid_a}/exchange-requests"
        ).json()
        print(f"· A 场相关申请 {listed['count']} 份；第一份状态={first_req['status']}")
        withdrawn = console.admin(
            "POST", f"/api/exchange-requests/{first_req['id']}/withdraw"
        )
        assert withdrawn.status_code == 200, withdrawn.text
        print("· 已撤回：", withdrawn.json()["id"], withdrawn.json()["status"])

        req_a = console.admin(
            "POST",
            f"/api/orders/{order_a['order_id']}/exchange-requests",
            json={"target_session_id": sid_b},
        ).json()
        req_b = console.admin(
            "POST",
            f"/api/orders/{order_b['order_id']}/exchange-requests",
            json={"target_session_id": sid_a},
        ).json()
        print("· 新申请：", req_a["id"], "A→B；", req_b["id"], "B→A")

        banner("3. 只结算 A→B：满座目的场无法单独换成，申请保留待办")
        alone = console.admin(
            "POST",
            "/api/exchanges/settle",
            json={
                "request_id": "demo-alone-0001",
                "session_ids": [sid_a, sid_b],
                "exchange_request_ids": [req_a["id"]],
            },
        )
        assert alone.status_code == 200, alone.text
        alone_body = alone.json()
        print(
            "· 单独结算成交团数 =",
            alone_body["exchanged_count"],
            "；原因 =",
            alone_body["results"][0]["reason"],
        )
        pending = console.admin("GET", f"/api/exchange-requests/{req_a['id']}").json()
        assert pending["status"] == "pending" and pending["valid"] is True

        banner("4. 同一批结算两份对向申请：无空座也能整团交换")
        settled = console.admin(
            "POST",
            "/api/exchange-settlements",
            json={
                "request_id": SETTLEMENT_REQUEST_ID,
                "session_ids": [sid_a, sid_b],
                "exchange_request_ids": [req_a["id"], req_b["id"]],
            },
        )
        assert settled.status_code == 201, settled.text
        result = settled.json()
        print("· settlement_id =", result["settlement_id"])
        print("· 成交团数 =", result["exchanged_count"])
        for item in result["exchanged"]:
            print(
                "  - "
                f"{item['old_order_id']} ({item['from_session_id']} "
                f"{[s['seat_id'] for s in item['old_seats']]})"
                f" → 新票 {item['new_ticket_id']} 在 {item['to_session_id']} "
                f"{[s['seat_id'] for s in item['new_seats']]}"
            )
        print_fullness(console, "结算后：座位总数/已售数不变，但旧座已释放并由对向团接入", sid_a, sid_b)

        banner("5. 查旧票：原场、原座仍在，并能看到独立新票")
        old_a = console.admin("GET", f"/api/orders/{order_a['order_id']}").json()
        print(
            json.dumps(
                {
                    "old_order_id": old_a["order_id"],
                    "status": old_a["status"],
                    "original_session_id": old_a["session_id"],
                    "original_seats": [s["seat_id"] for s in old_a["seats"]],
                    "new_ticket_id": old_a["new_ticket_id"],
                    "new_session_id": old_a["new_ticket"]["session_id"],
                    "new_seats": [s["seat_id"] for s in old_a["new_ticket"]["seats"]],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        replay = console.admin(
            "POST",
            "/api/exchange-settlements",
            json={"request_id": SETTLEMENT_REQUEST_ID},
        ).json()
        assert replay["settlement_id"] == result["settlement_id"]
        print("· 同结算请求号重放返回同一 settlement_id：", replay["settlement_id"])
    finally:
        console.close()
        server.should_exit = True
        thread.join(timeout=5)

    banner("6. 重启服务/进程后按结算请求号取回原结果")
    # 先直接用持久层验证；再起一个真实 HTTP 服务验证 GET。
    persisted = HallService(str(db_path)).get_exchange_settlement(SETTLEMENT_REQUEST_ID)
    assert persisted["settlement_id"] == result["settlement_id"]
    print("· 新 HallService 打开同一 SQLite：", persisted["settlement_id"],
          "成交", persisted["exchanged_count"], "团")

    port2 = free_port()
    server2, thread2 = start_server(db_path, port2)
    try:
        response = httpx.get(
            f"http://127.0.0.1:{port2}/api/exchange-settlements/{SETTLEMENT_REQUEST_ID}",
            timeout=10,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        print("· 重启后 HTTP GET：", body["request_id"], body["settlement_id"],
              "exchanged_count =", body["exchanged_count"])
    finally:
        server2.should_exit = True
        thread2.join(timeout=5)

    print("\n演示完成。数据库保留在：", db_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
