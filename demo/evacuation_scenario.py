"""本地可复跑演示：匿名标签、个人离馆与疏散清点全流程。

运行方式（依赖见 README）：

    python3 -m demo.evacuation_scenario
    HALL_DB=/tmp/hall-evac.db HALL_PORT=8000 python3 -m demo.evacuation_scenario

脚本起一个真实 uvicorn 控台（127.0.0.1 随机端口、临时 SQLite），并自检：

1. 开场前“确认空馆”建立基线（不补录历史验票）。
2. 两团按订单整组验票：每位成员拿到稳定且不同的匿名标签；同一 request_id
   重试返回原标签，在场人数不增加。
3. 工作人员凭一个标签登记个人离馆：在场人数 -1，但订单仍是 checked_in。
4. 开启疏散清点并指定东/西两个集合点：名单恰好是开启当刻未离馆的 4 人；
   全馆不能再开第二个清点；验票门槛反映“清点暂停”，原成功回执仍可重放。
5. 断网集合点联网后分批、乱序回传“编号、标签”：
   - 东点 final=2，收到 1、2，完整；
   - 西点已声明 final=3，只收到 1（与东点同一人，冲突）和 3，缺第 2 条；
   - 此时结束清点被拒（任务要求的关键演示）。
6. 演示拒绝规则：同编号换标签、编号超出最终编号、含非法标签的整批上报，
   都被拒绝且不部分生效；重传相同记录不重复计数。
7. 补传西点第 2 条；查询显示未报到/冲突待核对/已确认三种状态。值班员按
   看见的点集合把冲突的人裁决到东点；旧点重复回传不会使裁决失效。
8. 结束清点：各点均声明完结且无缺号、人人已确认；结束后记录不可变，
   已确认人员不再算馆内，验票规则恢复，已用票不能重新入场。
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
            {"row_section": "L", "seats": 8},
            {"row_section": "R", "seats": 8},
        ],
    }
]


def must(cond: bool, message: str) -> None:
    if not cond:
        raise AssertionError(message)


def main() -> int:
    configured_db = os.environ.get("HALL_DB")
    if configured_db:
        db_path = Path(configured_db)
        if db_path.exists():
            db_path.unlink()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db_path) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        tmp = db_path.parent
    else:
        tmp = Path(tempfile.mkdtemp(prefix="hall-evac-"))
        db_path = tmp / "hall.db"
    port = int(os.environ.get("HALL_PORT") or free_port())
    base_url = f"http://127.0.0.1:{port}"

    app = create_app(str(db_path))
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_healthy(base_url)
    console = Console(base_url)

    def post(path: str, body: dict | None = None, expected: int | tuple[int, ...] = 200,
             headers: dict | None = None):
        resp = console.admin(
            "POST", path, json=body if body is not None else {}, headers=headers
        )
        if isinstance(expected, int):
            expected = (expected,)
        must(
            resp.status_code in expected,
            f"POST {path} -> {resp.status_code}, want {expected}: {resp.text}",
        )
        return resp

    try:
        # -- 0. 形成“正在展演 + 验票门槛放行”的现场 ------------------------
        banner("0. 注册代理/屏位，切场并由代理确认显示")
        token = post("/api/admin/agents", {"agent_id": "agent-1", "label": "代理"}, 201).json()["token"]
        agent_h = {"Authorization": f"Bearer {token}"}
        post("/api/admin/screens", {"screen_id": "s1", "label": "1号屏", "agent_id": "agent-1"}, 201)
        show = post(
            "/api/admin/shows",
            {"title": "开幕", "selections": [{"screen_id": "s1", "asset_id": "A1"}]},
            201,
        ).json()["show"]["show_id"]
        mission = console.client.get(
            "/api/agent/mission", params={"show_id": show}, headers=agent_h
        ).json()
        item = mission["prep"]["screens"][0]
        post(
            "/api/agent/prep-acks",
            {
                "show_id": show,
                "screen_id": "s1",
                "asset_id": "A1",
                "binding_gen": item["binding_gen"],
                "selection_version": item["selection_version"],
            },
            headers=agent_h,
        )
        cut = post("/api/admin/cutovers", {"show_id": show}, 201).json()
        post(
            "/api/agent/applied-acks",
            {
                "screen_id": "s1",
                "asset_id": "A1",
                "config_version": cut["config_version"],
                "binding_gen": 1,
            },
            headers=agent_h,
        )
        sid = post(
            "/api/admin/ticket-sessions",
            {"show_id": show, "title": "开幕售票", "zones": LAYOUT},
            201,
        ).json()["session_id"]
        print("· 现场就绪，验票门槛 allowed =",
              console.client.get(f"/api/admin/ticket-sessions/{sid}/checkin-gate").json()["allowed"])

        # -- 1. 空馆基线 ---------------------------------------------------
        banner("1. 开场前确认空馆（功能基线；不补录历史验票）")
        r = post("/api/admin/empty-hall/confirm", {"note": "开场前清场"}, (200, 201)).json()
        print("·", json.dumps(r, ensure_ascii=False))

        # -- 2. 整团验票 + 匿名标签 + 幂等重放 -----------------------------
        banner("2. 按订单整组验票：每人一个稳定且不同的匿名标签")

        def buy_and_checkin(party_size: int, req: str):
            hold = post(
                f"/api/admin/ticket-sessions/{sid}/holds",
                {"party_size": party_size, "zones": ["A"], "hold_seconds": 600},
                201,
            ).json()
            oid = post(
                f"/api/tickets/holds/{hold['hold_id']}/issue",
                {"request_id": f"pay-{req}"},
                201,
            ).json()["order_id"]
            ci = post(f"/api/checkin/{oid}", {"request_id": f"ci-{req}", "entrance": "东门"})
            return oid, ci.json()

        oid1, g1 = buy_and_checkin(3, "0001")
        oid2, g2 = buy_and_checkin(2, "0002")
        labels1, labels2 = g1["labels"], g2["labels"]
        print("· 3 人团标签：", labels1)
        print("· 2 人团标签：", labels2)
        must(len(set(labels1 + labels2)) == 5, "五个标签必须两两不同")

        replay = post(f"/api/checkin/{oid1}", {"request_id": "ci-0001"}).json()
        must(replay["labels"] == labels1, "同请求号重试必须返回原标签")
        inside = console.client.get("/api/presence").json()["inside_count"]
        must(inside == 5, f"重放不应增加人数，期望 5，实际 {inside}")
        print("· 同 request_id 重试返回原标签；当前在馆人数 =", inside)

        # -- 3. 个人离馆 ---------------------------------------------------
        banner("3. 凭标签登记个人离馆（不改订单已使用事实）")
        left_label = labels1[0]
        dep = post(f"/api/labels/{left_label}/leave", {}).json()
        must(dep["ticket_used"] is True, "原票必须仍是已使用")
        must(console.client.get("/api/presence").json()["inside_count"] == 4, "离馆后应为 4 人在馆")
        order = console.client.get(f"/api/orders/{oid1}").json()
        must(order["status"] == "checked_in", "订单状态必须保持 checked_in")
        print(f"· {left_label} 已离馆；订单 {oid1} 仍为 {order['status']}；在馆人数 = 4")

        # -- 4. 开启疏散清点 ----------------------------------------------
        banner("4. 开启疏散清点，指定东/西集合点；冻结应清点名单")
        rc = post(
            "/api/evacuations",
            {
                "title": "2026 冬季疏散",
                "assembly_points": [
                    {"point_id": "east", "name": "东门集合点"},
                    {"point_id": "west", "name": "西门集合点"},
                ],
            },
            201,
        ).json()
        rid = rc["rollcall_id"]
        roster = rc["roster_labels"]
        must(len(roster) == 4, f"名单应为未离馆 4 人，实际 {len(roster)}")
        must(left_label not in roster, "开启前已离馆者不能进名单")
        print("· rollcall_id =", rid)
        print("· 应清点名单（4）：", roster)

        post("/api/rollcalls", {"points": ["south"]}, 409)
        print("· 再开第二次清点 → 409（全馆同时只能一次）")

        gate = console.client.get(f"/api/admin/ticket-sessions/{sid}/checkin-gate").json()
        must(gate["allowed"] is False and gate["evacuation_active"] is True, "门槛必须反映清点暂停")
        print("· 验票门槛 allowed =", gate["allowed"], "原因 =", gate["reasons"][0]["code"])

        replay2 = post(f"/api/checkin/{oid1}", {"request_id": "ci-0001"}).json()
        must(replay2["labels"] == labels1, "清点中不得拦截原成功回执重放")
        print("· 原验票成功请求重放仍 200 且返回原标签")

        hold = post(
            f"/api/admin/ticket-sessions/{sid}/holds",
            {"party_size": 1, "zones": ["A"], "hold_seconds": 600},
            201,
        ).json()
        oid3 = post(
            f"/api/tickets/holds/{hold['hold_id']}/issue", {"request_id": "pay-0003"}, 201
        ).json()["order_id"]
        post(f"/api/checkin/{oid3}", {"request_id": "ci-0003"}, 409)
        print("· 清点期间新单验票 → 409（暂停放行）")

        a, b, c, d = roster

        # -- 5. 断网回传：最终编号 + 缺号 ----------------------------------
        banner("5. 集合点联网回传：已声明最终编号，但西点缺第 2 条")
        post(
            f"/api/evacuations/{rid}/points/east/reports",
            # 故意乱序：先 2 后 1。
            {"final_number": 2, "reports": [{"number": 2, "label": c}, {"number": 1, "label": a}]},
        )
        post(
            f"/api/evacuations/{rid}/points/west/reports",
            {"final_number": 3, "reports": [[1, a], [3, d]]},
        )
        detail = console.client.get(f"/api/evacuations/{rid}").json()
        west = next(p for p in detail["points"] if p["point_id"] == "west")
        must(west["missing_numbers"] == [2], f"西点应缺 2 号，实际 {west['missing_numbers']}")
        must(detail["can_finish"] is False, "缺号且有冲突时不能结束")
        post(f"/api/evacuations/{rid}/finish", {}, 409)
        print("· 东点：final=2，编号 1/2 已齐；西点：final=3，已收 1/3，缺", west["missing_numbers"])
        print("· 此时 POST /finish → 409（演示关键：已报最终编号但仍缺一条，不能结束）")

        # -- 6. 拒绝规则 ---------------------------------------------------
        banner("6. 非法上报整份拒绝、绝不部分生效；合法重传幂等")
        before = [p for p in console.client.get(f"/api/evacuations/{rid}").json()["points"]
                  if p["point_id"] == "west"][0]["received_numbers"]
        # 同编号换标签。
        post(f"/api/evacuations/{rid}/points/west/reports",
             {"reports": [{"number": 1, "label": b}]}, 409)
        # 编号 4 超过 final=3。
        post(f"/api/evacuations/{rid}/points/west/reports",
             {"reports": [{"number": 4, "label": b}]}, 409)
        # 一份里既有合法的 2 号，又有不在名单上的标签 -> 整份不生效。
        post(
            f"/api/evacuations/{rid}/points/west/reports",
            {"reports": [{"number": 2, "label": b}, {"number": 5, "label": labels1[0]}]},
            409,
        )
        after = [p for p in console.client.get(f"/api/evacuations/{rid}").json()["points"]
                 if p["point_id"] == "west"][0]["received_numbers"]
        must(before == after == [1, 3], f"拒绝前后编号应不变：{before} -> {after}")
        # 相同记录重传不重复计数。
        dup = post(
            f"/api/evacuations/{rid}/points/west/reports",
            {"reports": [[1, a]]},
        ).json()
        must(dup["duplicates"] >= 1, "相同编号+标签应记为重复")
        print("· 换标签 / 超 final / 含非名单标签的整批均 409；西点编号保持", after)

        # -- 7. 补传缺号 + 冲突核对 ----------------------------------------
        banner("7. 补传西点第 2 条；标出多点冲突，值班员核对后指定确认点")
        post(f"/api/reports",
             {"rollcall_id": rid, "point_id": "west", "reports": [{"seq_no": 2, "person_label": b}]})
        detail = console.client.get(f"/api/evacuations/{rid}").json()
        by_label = {p["label"]: p for p in detail["persons"]}
        pa = by_label[a]
        must(pa["status"] == "conflict", f"a 应冲突，实际 {pa['status']}")
        must(set(pa["conflict_point_ids"]) == {"east", "west"}, "a 应同时出现在东/西")
        must(by_label[c]["status"] == "confirmed" and by_label[c]["confirmed_point_id"] == "east",
             "只在一个点报到者应自动确认")
        print("· 状态分类：")
        for label in roster:
            p = by_label[label]
            print(f"  - {label}: {p['status']}"
                  + (f" @{p['confirmed_point_id']}" if p["confirmed_point_id"] else "")
                  + (f" 冲突点={p['conflict_point_ids']}" if p["status"] == "conflict" else ""))

        # 用过期/错误的所见集合裁决 -> 409。
        post(
            f"/api/evacuations/{rid}/persons/{a}/confirm-point",
            {"point_id": "east", "seen_point_ids": ["east"]},
            409,
        )
        # 按值班员实际看见的 [east, west] 裁决到 east。
        confirmed = post(
            f"/api/evacuations/{rid}/persons/{a}/adjudicate",
            {"point_id": "east", "seen_points": ["east", "west"]},
        ).json()
        must(confirmed["confirmed_point_id"] == "east", "裁决确认点应为 east")
        # 原点重复回传不让裁决失效。
        post(f"/api/evacuations/{rid}/points/west/reports", {"reports": [[1, a]]})
        pa2 = next(p for p in console.client.get(f"/api/evacuations/{rid}").json()["persons"]
                   if p["label"] == a)
        must(pa2["status"] == "confirmed" and pa2["confirmed_point_id"] == "east",
             "原点重复回传后裁决必须仍有效")
        print("· 已按所见点集合把", a, "确认到 east；西点重复回传后裁决仍有效")

        # -- 8. 结束 -------------------------------------------------------
        banner("8. 人人已确认、点点无缺号：结束清点并恢复原规则")
        detail = console.client.get(f"/api/evacuations/{rid}").json()
        must(detail["can_finish"] is True, f"应可结束：{detail['blockers']}")
        finished = post(f"/api/evacuations/{rid}/finish").json()
        must(finished["status"] == "finished", "结束状态应为 finished")
        print("·", json.dumps(finished["counts"], ensure_ascii=False))

        must(console.client.get("/api/presence").json()["inside_count"] == 0,
             "结束后已确认人员不再算馆内")
        gate2 = console.client.get(f"/api/admin/ticket-sessions/{sid}/checkin-gate").json()
        must(gate2["allowed"] is True and gate2["evacuation_active"] is False, "验票门槛应恢复")
        post(f"/api/checkin/{oid1}", {"request_id": "brand-new-request"}, 409)
        post(f"/api/evacuations/{rid}/points/east/reports",
             {"reports": [{"number": 9, "label": b}]}, 409)
        print("· 在馆人数 = 0；验票门槛恢复；已用票用新请求重入 → 409；清点记录已不可变")

        banner("完成：演示数据库与复跑方式")
        print(f"演示数据库：{db_path}")
        print("可随时重跑：python3 -m demo.evacuation_scenario")
        print("也可：HALL_DB=/tmp/hall-evac.db HALL_PORT=8000 python3 -m demo.evacuation_scenario")
        return 0
    finally:
        console.close()
        server.should_exit = True
        thread.join(timeout=5)


if __name__ == "__main__":
    sys.exit(main())
