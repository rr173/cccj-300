"""本地可复跑演示：一屏离线、准备期间改单屏、正式切场、旧代理迟到回执。

运行方式（先装好依赖，见 README）：

    python3 -m demo.scenario                     # 临时目录里的新库
    HALL_DB=/tmp/hall-demo.db python3 -m demo.scenario

脚本会：
1. 起一个真实的 uvicorn 控台（127.0.0.1 随机端口，临时 SQLite）。
2. 注册 3 个代理 + 3 个屏位，用首幕 A 切场一次作为"当前正在展演"。
3. 新建下一幕 B：1 号屏离线（不预载），2、3 号屏预载并回执。
4. 尝试切场 —— 被拒绝，并显示未准备好的屏。
5. 准备期间把 2 号屏素材改甲→乙→甲 —— 其预载回执作废，需要重新准备。
6. 把 3 号屏换绑到新代理 —— 旧代理的迟到回执被拒，新代理继承正式画面。
7. 全部准备好后切场 —— 一次事务发布全场正式配置；现场状态逐个等待。
8. 1 号屏上线同步、2 号屏实际回执、旧代理迟到回执 —— 展示已发布配置
   与已证实现场状态的区分。

每一步都打印控台的判定，便于核对规则。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn

from hall import create_app
from hall.agent import LocalAgent

SEP = "=" * 78


def banner(text: str) -> None:
    print()
    print(SEP)
    print(text)
    print(SEP)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Console:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.client = httpx.Client(base_url=base_url, timeout=10.0)

    def close(self) -> None:
        self.client.close()

    def admin(self, method: str, path: str, **kwargs) -> httpx.Response:
        return self.client.request(method, path, **kwargs)

    def show(self, response: httpx.Response, title: str) -> dict | list:
        print(f"\n· {title}  →  HTTP {response.status_code}")
        body = response.json()
        print(json.dumps(body, ensure_ascii=False, indent=2)[:4000])
        return body

    def state_brief(self) -> None:
        state = self.client.get("/api/admin/state").json()
        print("\n展控总览（已发布配置 / 已证实现场状态）:")
        for row in state["published_config"]["screens"]:
            pub = row["published"]
            pub_txt = (
                "-"
                if pub is None
                else f"{pub['asset_id']} (v{pub['config_version']})"
            )
            verified = "已证实" if row["verified_on_screen"] else "未证实"
            reason = "" if row["verified_on_screen"] else f" [{row['unverified_reason']}]"
            print(
                f"  {row['screen_id']}/{row['agent_id']} gen={row['binding_gen']}"
                f"  发布={pub_txt}  现场={verified}{reason}"
            )
        vs = state["verified_state"]
        print(
            f"  最近切场 #{vs['latest_cutover_id']} (config v{vs['latest_config_version']})"
            f"  未到位={vs['pending_applied']}  all_applied={vs['all_applied']}"
        )


def wait_healthy(base_url: str, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(base_url + "/healthz", timeout=1.0).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.05)
    raise RuntimeError("控台未在预期时间内就绪")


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
        tmp = Path(tempfile.mkdtemp(prefix="hall-demo-"))
        db_path = tmp / "hall.db"
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"

    app = create_app(str(db_path))
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_healthy(base_url)

    console = Console(base_url)
    agents: dict[str, LocalAgent] = {}
    try:
        # -- 1. 注册 -------------------------------------------------------
        banner("1. 注册代理与屏位")
        tokens = {}
        for idx in (1, 2, 3):
            body = console.admin(
                "POST",
                "/api/admin/agents",
                json={"agent_id": f"agent-{idx}", "label": f"{idx} 号屏代理"},
            ).json()
            tokens[f"agent-{idx}"] = body["token"]
        # 3 号屏稍后换绑用的新代理。
        body = console.admin(
            "POST",
            "/api/admin/agents",
            json={"agent_id": "agent-3b", "label": "3 号屏新代理"},
        ).json()
        tokens["agent-3b"] = body["token"]

        for idx in (1, 2, 3):
            console.admin(
                "POST",
                "/api/admin/screens",
                json={
                    "screen_id": f"screen-{idx}",
                    "label": f"{idx} 号屏",
                    "agent_id": f"agent-{idx}",
                },
            )
        console.show(console.admin("GET", "/api/admin/screens"), "屏位清单")

        for agent_id in ("agent-1", "agent-2", "agent-3", "agent-3b"):
            agents[agent_id] = LocalAgent(
                agent_id=agent_id,
                token=tokens[agent_id],
                base_url=base_url,
                state_path=tmp / "agent-state" / f"{agent_id}.json",
            )

        # -- 2. 首幕 A：当前正在展演 --------------------------------------
        banner("2. 首幕 A：全屏预载后切场，形成'正在展演'的基线")
        draft_a = console.admin(
            "POST",
            "/api/admin/shows",
            json={
                "title": "开幕 A",
                "selections": [
                    {"screen_id": f"screen-{i}", "asset_id": f"A-{i}"}
                    for i in (1, 2, 3)
                ],
            },
        )
        show_a = draft_a.json()["show"]["show_id"]
        for agent_id in ("agent-1", "agent-2", "agent-3"):
            agents[agent_id].prepare(show_a)
        cut_a = console.admin(
            "POST", "/api/admin/cutovers", json={"show_id": show_a, "actor": "演示"}
        ).json()
        for agent_id in ("agent-1", "agent-2", "agent-3"):
            agents[agent_id].sync_display()
        console.state_brief()

        # -- 3. 下一幕 B：一屏离线 -----------------------------------------
        banner("3. 新建下一幕 B；1 号屏离线，不预载")
        draft_b = console.admin(
            "POST",
            "/api/admin/shows",
            json={
                "title": "第二幕 B",
                "selections": [
                    {"screen_id": f"screen-{i}", "asset_id": f"B-{i}"}
                    for i in (1, 2, 3)
                ],
            },
        ).json()
        show_b = draft_b["show"]["show_id"]
        agents["agent-1"].online = False
        print("· agent-1 已置为离线（模拟断网，不轮询、不回执）")

        for agent_id in ("agent-2", "agent-3"):
            results = agents[agent_id].prepare(show_b)
            for r in results:
                print(
                    f"· {agent_id} 预载 {r['asset_id']} → HTTP {r['status']}"
                    f" prepared={r['body'].get('screen', {}).get('prepared')}"
                )

        console.state_brief()

        # -- 4. 此时切场应被拒绝 -------------------------------------------
        banner("4. 尝试切场：1 号屏未准备，必须被拒绝")
        console.show(
            console.admin(
                "POST", "/api/admin/cutovers", json={"show_id": show_b, "actor": "演示"}
            ),
            "切场请求",
        )

        # -- 5. 准备期间改单屏：甲→乙→甲 -----------------------------------
        banner("5. 准备期间把 2 号屏素材甲→乙→甲：旧回执作废，必须重新准备")
        steps = [
            ("B-2-take2", "先改成乙"),
            ("B-2", "再改回甲(原素材，但仍是新选择版本)"),
        ]
        for asset, note in steps:
            board = console.admin(
                "PATCH",
                f"/api/admin/shows/{show_b}/screens/screen-2",
                json={"asset_id": asset},
            ).json()
            row = next(r for r in board["screens"] if r["screen_id"] == "screen-2")
            print(
                f"· {note}: asset={row['asset_id']} selection_version="
                f"{row['selection_version']} prepared={row['prepared']}"
                f" reason={row['reason']}"
            )
        print(
            "· 注意：3 号屏的准备没有因此作废 → "
            + str(
                next(
                    r
                    for r in console.admin("GET", f"/api/admin/shows/{show_b}").json()[
                        "screens"
                    ]
                    if r["screen_id"] == "screen-3"
                )["prepared"]
            )
        )
        # 2 号屏按当前版本重新预载
        agents["agent-2"].prepare(show_b)
        board = console.admin("GET", f"/api/admin/shows/{show_b}").json()
        print(
            "· 2 号屏重新预载后 prepared="
            + str(
                next(r for r in board["screens"] if r["screen_id"] == "screen-2")[
                    "prepared"
                ]
            )
        )

        # -- 6. 换绑 3 号屏；旧代理的迟到回执 --------------------------------
        banner("6. 把 3 号屏换绑到 agent-3b；旧代理 agent-3 的迟到回执不得生效")
        console.show(
            console.admin(
                "POST",
                "/api/admin/screens/screen-3/rebind",
                json={"agent_id": "agent-3b"},
            ),
            "换绑结果",
        )
        board = console.admin("GET", f"/api/admin/shows/{show_b}").json()
        row3 = next(r for r in board["screens"] if r["screen_id"] == "screen-3")
        print(
            f"· 换绑后 3 号屏 prepared={row3['prepared']} reason={row3['reason']}"
            f"（旧代理在旧绑定下的预载不算）"
        )

        # 旧代理此时才发出它的预载回执：迟到了，且绑定已变。
        stale_prep = agents["agent-3"].send_prep_ack_raw(
            {
                "show_id": show_b,
                "screen_id": "screen-3",
                "asset_id": "B-3",
                "binding_gen": 1,  # 旧绑定代次
                "selection_version": 1,
            }
        )
        print(
            f"· 旧代理 agent-3 迟到预载回执 → HTTP {stale_prep['status']}"
            f" {stale_prep['body'].get('error', {}).get('code')}"
        )
        # 即便旧代理猜中了新代次，也因不再是该屏位代理而被拒。
        stale_prep2 = agents["agent-3"].send_prep_ack_raw(
            {
                "show_id": show_b,
                "screen_id": "screen-3",
                "asset_id": "B-3",
                "binding_gen": 2,
                "selection_version": 1,
            }
        )
        print(
            f"· agent-3 再猜新代次 → HTTP {stale_prep2['status']}"
            f" {stale_prep2['body'].get('error', {}).get('code')}"
        )

        # 新代理重连：只应拿到最新正式配置 A-3，不包含排练内容。
        print(
            "\n· 新代理 agent-3b 重连查询（应只看到最新正式配置 A-3，没有草稿）:"
        )
        inherited = agents["agent-3b"].fetch_mission()
        print(json.dumps(inherited["display"], ensure_ascii=False, indent=2))
        assert inherited["prep"] is None, "重连不应收到排练草稿"
        first = inherited["display"]["screens"][0]
        assert first["display"]["show_id"] != show_b, "重连不应看到尚未发布的幕"
        print(
            f"· agent-3b 继承正式画面 {first['display']['asset_id']}"
            f"（show={first['display']['show_id']}，config_version="
            f"{first['display']['config_version']}）"
        )

        # 换绑导致新代理必须为幕 B 自行预载。
        agents["agent-3b"].prepare(show_b)
        board = console.admin("GET", f"/api/admin/shows/{show_b}").json()
        row3 = next(r for r in board["screens"] if r["screen_id"] == "screen-3")
        print(f"· agent-3b 自己预载后 3 号屏 prepared={row3['prepared']}")

        # 旧代理在其"实际显示"上也会迟到。它现在仍显示着老画面，
        # 即便它拿对了 config_version，也会因绑定不符被拒。
        stale_now = agents["agent-3"].send_applied_ack_raw(
            {
                "screen_id": "screen-3",
                "asset_id": "A-3",
                "config_version": 1,
                "binding_gen": 1,
            }
        )
        print(
            f"· 旧代理迟到的实际显示回执 → HTTP {stale_now['status']}"
            f" {stale_now['body'].get('error', {}).get('code')}"
        )

        console.state_brief()

        # -- 7. 1 号屏仍离线 → 切场仍被拒 --------------------------------
        banner("7. 1 号屏仍离线，切场仍应被拒绝")
        console.show(
            console.admin(
                "POST", "/api/admin/cutovers", json={"show_id": show_b, "actor": "演示"}
            ),
            "切场请求",
        )

        # -- 8. 1 号屏上线并准备 → 切场成功 --------------------------------
        banner("8. 1 号屏上线、预载，然后正式切场")
        agents["agent-1"].online = True
        agents["agent-1"].prepare(show_b)
        cut_b = console.show(
            console.admin(
                "POST", "/api/admin/cutovers", json={"show_id": show_b, "actor": "演示"}
            ),
            "切场结果（已发布，但现场尚未证实）",
        )
        console.state_brief()

        # -- 9. 渐进式实际回执 ---------------------------------------------
        banner("9. 代理实际显示并回执；观察 pending_applied 逐个减少")
        print("· agent-1 重连并同步（断网恢复后只拿到最新正式场景）:")
        agents["agent-1"].sync_display()
        console.state_brief()

        print("\n· 旧代理 agent-3 此刻才把老画面'确认显示'发上来（迟到实际回执）:")
        late = agents["agent-3"].send_applied_ack_raw(
            {
                "screen_id": "screen-3",
                "asset_id": "A-3",
                "config_version": 1,
                "binding_gen": 1,
            }
        )
        print(
            f"  → HTTP {late['status']} {late['body'].get('error', {}).get('code')}"
            f"：不得把 agent-3b 标为到位"
        )
        console.state_brief()

        print("\n· 上一次切场的实际回执不能当本次完成：")
        stale_applied = agents["agent-1"].send_applied_ack_raw(
            {
                "screen_id": "screen-1",
                "asset_id": "A-1",
                "config_version": cut_a["config_version"],
                "binding_gen": 1,
            }
        )
        print(
            f"  agent-1 重放 config v{cut_a['config_version']} 的回执 → HTTP"
            f" {stale_applied['status']}"
            f" {stale_applied['body'].get('error', {}).get('code')}"
        )
        # screen-2 在第 5 步被改过又改回，已按新版本重新预载。
        print("\n· 2、3 号屏随后实际显示并回执:")
        agents["agent-2"].sync_display()
        agents["agent-3b"].sync_display()
        console.state_brief()

        banner("10. 最终：已发布配置 vs 已证实现场状态 与 取证清单")
        console.state_brief()
        print("\n· 被拒绝的迟到回执记录:")
        print(
            json.dumps(
                console.admin("GET", "/api/admin/stale-acks").json(),
                ensure_ascii=False,
                indent=2,
            )
        )

        # 把每个代理的最终本地画面打印出来，便于核对
        print("\n· 各代理本地实际画面:")
        for agent in agents.values():
            print("  " + json.dumps(agent.snapshot(), ensure_ascii=False))

        print(f"\n演示数据库：{db_path}")
        print("可用 HALL_DB=/path/hall.db 指定库路径以复跑或检查。")
        return 0
    finally:
        for agent in agents.values():
            agent.close()
        console.close()
        server.should_exit = True
        thread.join(timeout=5)


if __name__ == "__main__":
    sys.exit(main())
