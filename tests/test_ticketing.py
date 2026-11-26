"""团体售票规则测试：座位连续性、保留、封座、出票、取消、验票与幂等。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from hall import create_app


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


@pytest.fixture()
def env(tmp_path):
    from fastapi.testclient import TestClient

    clock = Clock()
    app = create_app(str(tmp_path / "hall.db"), clock=clock)
    client = TestClient(app)
    tokens: dict[str, str] = {}
    for name in ("a1", "a2"):
        r = client.post("/api/admin/agents", json={"agent_id": name, "label": name})
        assert r.status_code == 201
        tokens[name] = r.json()["token"]
    # 两个屏位，都用 a1。
    for idx in (1, 2):
        assert (
            client.post(
                "/api/admin/screens",
                json={"screen_id": f"s{idx}", "label": str(idx), "agent_id": "a1"},
            ).status_code
            == 201
        )
    yield client, tokens, clock
    client.close()


def hdr(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def publish_show(client, tokens, *, apply=True, title="开幕"):
    """建一幕并切场；apply=True 时让当前代理提交实际回执，形成'正在展演'。"""
    show_id = client.post(
        "/api/admin/shows",
        json={
            "title": title,
            "selections": [
                {"screen_id": "s1", "asset_id": "A1"},
                {"screen_id": "s2", "asset_id": "A2"},
            ],
        },
    ).json()["show"]["show_id"]
    mission = client.get(
        "/api/agent/mission", params={"show_id": show_id}, headers=hdr(tokens["a1"])
    ).json()
    for item in mission["prep"]["screens"]:
        assert (
            client.post(
                "/api/agent/prep-acks",
                headers=hdr(tokens["a1"]),
                json={
                    "show_id": show_id,
                    "screen_id": item["screen_id"],
                    "asset_id": item["asset_id"],
                    "binding_gen": item["binding_gen"],
                    "selection_version": item["selection_version"],
                },
            ).status_code
            == 200
        )
    cut = client.post("/api/admin/cutovers", json={"show_id": show_id})
    assert cut.status_code == 201, cut.text
    if apply:
        apply_all(client, tokens)
    return show_id


def apply_all(client, tokens):
    mission = client.get("/api/agent/mission", headers=hdr(tokens["a1"])).json()
    for item in mission["display"]["screens"]:
        disp = item["display"]
        if disp is None:
            continue
        client.post(
            "/api/agent/applied-acks",
            headers=hdr(tokens["a1"]),
            json={
                "screen_id": item["screen_id"],
                "asset_id": disp["asset_id"],
                "config_version": disp["config_version"],
                "binding_gen": item["binding_gen"],
            },
        )


LAYOUT = [
    {
        "zone": "A",
        "row_sections": [
            {"row_section": "L", "seats": 4, "accessible_ordinals": [1]},
            {"row_section": "R", "seats": 4},
        ],
    },
    {"zone": "B", "row_sections": [{"row_section": "M", "seats": 3}]},
]


def make_session(client, show_id, layout=None):
    r = client.post(
        "/api/admin/ticket-sessions",
        json={"show_id": show_id, "title": "售票", "zones": layout or LAYOUT},
    )
    assert r.status_code == 201, r.text
    return r.json()["session_id"]


def hold(client, sid, party_size, zones, *, accessible=False, seconds=600):
    return client.post(
        f"/api/admin/ticket-sessions/{sid}/holds",
        json={
            "party_size": party_size,
            "zones": zones,
            "needs_accessible": accessible,
            "hold_seconds": seconds,
        },
    )


# ---------------------------------------------------------------------------
# 布局与保留
# ---------------------------------------------------------------------------


def test_session_created_from_show_and_caps_seats(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    detail = client.post(
        "/api/admin/ticket-sessions",
        json={"show_id": show, "title": "售票", "zones": LAYOUT},
    )
    assert detail.status_code == 201
    body = detail.json()
    assert body["seat_count"] == 11
    assert {s["seat_id"] for s in body["seats"]} == {
        "A.L.1", "A.L.2", "A.L.3", "A.L.4",
        "A.R.1", "A.R.2", "A.R.3", "A.R.4",
        "B.M.1", "B.M.2", "B.M.3",
    }
    accessible = [s["seat_id"] for s in body["seats"] if s["accessible"]]
    assert accessible == ["A.L.1"]

    # 超过 60 座被拒。
    big = [{"zone": "C", "row_sections": [{"row_section": "X", "seats": 61}]}]
    r = client.post(
        "/api/admin/ticket-sessions",
        json={"show_id": show, "title": "x", "zones": big},
    )
    assert r.status_code == 422


def test_one_session_per_show(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    make_session(client, show)
    r = client.post(
        "/api/admin/ticket-sessions",
        json={"show_id": show, "title": "再来", "zones": LAYOUT},
    )
    assert r.status_code == 409


def test_hold_requires_contiguous_same_row_section(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)

    # 区域 A 每个排段各 4 座：6 人无法在同一排段落座。
    r = hold(client, sid, 6, ["A"])
    assert r.status_code == 409
    err = r.json()["error"]
    assert "无法" in err["message"]
    # 3 人 OK。
    assert hold(client, sid, 3, ["A"]).status_code == 201
    # 人数上限 8。
    assert hold(client, sid, 9, ["A"]).status_code == 422


def test_hold_does_not_promise_seat_numbers_and_no_double_commit(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    h1 = hold(client, sid, 3, ["A"]).json()
    assert "seats" not in h1
    # 剩：被占排段 1 座 + 另一排段 4 座。6 人无法在同一排段落座。
    assert hold(client, sid, 6, ["A"]).status_code == 409
    # A 区还能接受 4 人（占满另一排段）
    assert hold(client, sid, 4, ["A"]).status_code == 201
    # 此时 A 区只剩被占排段的 1 座，最多再 1 人，2 人放不下
    assert hold(client, sid, 2, ["A"]).status_code == 409
    assert hold(client, sid, 1, ["A"]).status_code == 201
    # B 区仍可
    assert hold(client, sid, 3, ["B"]).status_code == 201


def test_hold_respects_accessible(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    # B 区没有无障碍位 -> 拒绝
    assert hold(client, sid, 2, ["B"], accessible=True).status_code == 409
    # A 区有 -> 接受
    assert hold(client, sid, 2, ["A"], accessible=True).status_code == 201


def test_hold_rejects_unknown_zone(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    assert hold(client, sid, 1, ["Z"]).status_code == 422


# ---------------------------------------------------------------------------
# 到期
# ---------------------------------------------------------------------------


def test_expired_hold_not_ticketable_and_frees_seats(env):
    client, tokens, clock = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    h = hold(client, sid, 4, ["A"], seconds=60).json()
    # 占满 A 区两段中的一段，A 区另一段仍空；再要 4 人还能占另一段。
    assert hold(client, sid, 4, ["A"], seconds=60).status_code == 201
    assert hold(client, sid, 1, ["A"]).status_code == 409

    clock.advance(61)  # 两个保留都到期
    # 到期保留不再占座：现在可以再安排 4 人
    assert hold(client, sid, 4, ["A"]).status_code == 201
    # 到期保留不能再出票
    r = client.post(f"/api/tickets/holds/{h['hold_id']}/issue", json={"request_id": "r1"})
    assert r.status_code == 409
    holds = client.get(f"/api/admin/ticket-sessions/{sid}/holds").json()["holds"]
    expired = next(x for x in holds if x["hold_id"] == h["hold_id"])
    assert expired["status"] == "expired"
    assert expired["valid"] is False


# ---------------------------------------------------------------------------
# 出票
# ---------------------------------------------------------------------------


def test_issue_assigns_contiguous_seats_and_freezes_them(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    h = hold(client, sid, 3, ["A"]).json()
    order = client.post(
        f"/api/tickets/holds/{h['hold_id']}/issue", json={"request_id": "pay-1"}
    )
    assert order.status_code == 201
    body = order.json()
    seats = body["seats"]
    assert len(seats) == 3
    keys = {(s["zone"], s["row_section"]) for s in seats}
    assert len(keys) == 1
    ordinals = [s["ordinal"] for s in seats]
    assert ordinals == list(range(ordinals[0], ordinals[0] + 3))
    # 订单可查、座号可见
    fetched = client.get(f"/api/orders/{body['order_id']}").json()
    assert fetched["seats"] == seats
    # 保留已出票
    holds = client.get(f"/api/admin/ticket-sessions/{sid}/holds").json()["holds"]
    row = next(x for x in holds if x["hold_id"] == h["hold_id"])
    assert row["status"] == "ticketed"


def test_issue_preserves_other_holds_feasibility(env):
    """出票不得让其它有效保留失去兑现可能。"""
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    # A 区两段各 4 座。两个 4 人保留几乎占满 A；再出票第一个必须各占一段。
    h1 = hold(client, sid, 4, ["A"]).json()
    h2 = hold(client, sid, 4, ["A"]).json()
    o1 = client.post(
        f"/api/tickets/holds/{h1['hold_id']}/issue", json={"request_id": "p1"}
    )
    assert o1.status_code == 201
    sec1 = {s["row_section"] for s in o1.json()["seats"]}
    # 第二个保留仍能出票，且落在另一排段
    o2 = client.post(
        f"/api/tickets/holds/{h2['hold_id']}/issue", json={"request_id": "p2"}
    )
    assert o2.status_code == 201
    sec2 = {s["row_section"] for s in o2.json()["seats"]}
    assert sec1.isdisjoint(sec2)
    # 两单座号互不重叠
    ids1 = {s["seat_id"] for s in o1.json()["seats"]}
    ids2 = {s["seat_id"] for s in o2.json()["seats"]}
    assert ids1.isdisjoint(ids2)


def test_issue_idempotent_and_request_id_scoped(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    h = hold(client, sid, 2, ["A"]).json()
    first = client.post(
        f"/api/tickets/holds/{h['hold_id']}/issue", json={"request_id": "pay-X"}
    )
    assert first.status_code == 201
    retry = client.post(
        f"/api/tickets/holds/{h['hold_id']}/issue", json={"request_id": "pay-X"}
    )
    assert retry.status_code == 201
    assert retry.json() == first.json()
    # 同一保留用新请求号不能再次出票
    again = client.post(
        f"/api/tickets/holds/{h['hold_id']}/issue", json={"request_id": "pay-Y"}
    )
    assert again.status_code == 409
    # 成功请求号不能用于另一保留
    h2 = hold(client, sid, 1, ["A"]).json()
    cross = client.post(
        f"/api/tickets/holds/{h2['hold_id']}/issue", json={"request_id": "pay-X"}
    )
    assert cross.status_code == 409


def test_rejected_issue_does_not_consume_request_id(env):
    client, tokens, clock = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    h = hold(client, sid, 2, ["A"], seconds=30).json()
    # 出票请求先被拒（保留被取消）
    client.post(f"/api/orders/nonexistent/cancel")  # 无关操作，确保接口正常
    # 到期后出票被拒
    clock.advance(31)
    rejected = client.post(
        f"/api/tickets/holds/{h['hold_id']}/issue", json={"request_id": "pay-Z"}
    )
    assert rejected.status_code == 409
    # 同一个请求号换到新保留上仍然可用
    h2 = hold(client, sid, 2, ["A"]).json()
    ok = client.post(
        f"/api/tickets/holds/{h2['hold_id']}/issue", json={"request_id": "pay-Z"}
    )
    assert ok.status_code == 201


# ---------------------------------------------------------------------------
# 封座 / 恢复
# ---------------------------------------------------------------------------


def test_block_and_restore_seats(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    r = client.post(
        f"/api/admin/ticket-sessions/{sid}/seats/block",
        json={"seat_ids": ["B.M.1", "B.M.2"]},
    )
    assert r.status_code == 200
    assert r.json()["action"] == "blocked"
    # B 区只剩 1 座，2 人放不下
    assert hold(client, sid, 2, ["B"]).status_code == 409
    assert hold(client, sid, 1, ["B"]).status_code == 201
    # 恢复后可再安排 2 人
    assert (
        client.post(
            f"/api/admin/ticket-sessions/{sid}/seats/restore",
            json={"seat_ids": ["B.M.1", "B.M.2"]},
        ).status_code
        == 200
    )
    assert hold(client, sid, 2, ["B"]).status_code == 201


def test_cannot_block_ticketed_seat(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    h = hold(client, sid, 2, ["B"]).json()
    order = client.post(
        f"/api/tickets/holds/{h['hold_id']}/issue", json={"request_id": "p1"}
    ).json()
    seat_id = order["seats"][0]["seat_id"]
    r = client.post(
        f"/api/admin/ticket-sessions/{sid}/seats/block", json={"seat_ids": [seat_id]}
    )
    assert r.status_code == 409
    # 座位未被封闭
    seats = {s["seat_id"]: s for s in client.get(f"/api/admin/ticket-sessions/{sid}").json()["seats"]}
    assert seats[seat_id]["blocked"] is False


def test_block_that_strands_a_hold_fails_atomically(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    # A 区：两段各 4 座。一个 4 人保留占满一段；再一个 3 人保留占另一段三座。
    h1 = hold(client, sid, 4, ["A"]).json()
    h2 = hold(client, sid, 3, ["A"]).json()
    before = client.get(f"/api/admin/ticket-sessions/{sid}").json()["seats"]
    before_blocked = {s["seat_id"]: s["blocked"] for s in before}

    # 尝试封闭 A 区的多座，使某保留无法兑现：整案失败，状态不变。
    target = ["A.L.1", "A.L.2", "A.L.3", "A.L.4", "A.R.1", "A.R.2", "A.R.3", "A.R.4"]
    r = client.post(
        f"/api/admin/ticket-sessions/{sid}/seats/block", json={"seat_ids": target}
    )
    assert r.status_code == 409
    after = client.get(f"/api/admin/ticket-sessions/{sid}").json()["seats"]
    after_blocked = {s["seat_id"]: s["blocked"] for s in after}
    assert before_blocked == after_blocked
    # 两个保留仍可出票
    assert (
        client.post(
            f"/api/tickets/holds/{h1['hold_id']}/issue", json={"request_id": "p1"}
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"/api/tickets/holds/{h2['hold_id']}/issue", json={"request_id": "p2"}
        ).status_code
        == 201
    )


# ---------------------------------------------------------------------------
# 取消
# ---------------------------------------------------------------------------


def test_cancel_ticketed_order_frees_seats(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    # A 区两段各 4 座：两个 4 人保留占满 A。
    h = hold(client, sid, 4, ["A"]).json()
    other = hold(client, sid, 4, ["A"]).json()
    order = client.post(
        f"/api/tickets/holds/{h['hold_id']}/issue", json={"request_id": "p1"}
    ).json()
    # 取消后释放 4 座：A 区又能接受 4 人
    r = client.post(f"/api/orders/{order['order_id']}/cancel")
    assert r.status_code == 200
    assert r.json()["status"] == "cancelled"
    assert hold(client, sid, 4, ["A"]).status_code == 201
    # 取消后不能验票，且座位不再属于该订单
    assert (
        client.post(
            f"/api/checkin/{order['order_id']}", json={"request_id": "c1"}
        ).status_code
        == 409
    )


# ---------------------------------------------------------------------------
# 验票现场门槛
# ---------------------------------------------------------------------------


def _ticket(client, sid, zones=("A",), n=2):
    h = hold(client, sid, n, list(zones)).json()
    order = client.post(
        f"/api/tickets/holds/{h['hold_id']}/issue", json={"request_id": h["hold_id"]}
    ).json()
    return order


def test_checkin_requires_live_show_and_all_applied(env):
    client, tokens, _ = env
    show = publish_show(client, tokens, apply=False)  # 已切场但未确认显示
    sid = make_session(client, show)
    order = _ticket(client, sid)
    gate = client.get(f"/api/admin/ticket-sessions/{sid}/checkin-gate").json()
    assert gate["allowed"] is False
    assert set(gate["unconfirmed_screens"]) == {"s1", "s2"}
    r = client.post(f"/api/checkin/{order['order_id']}", json={"request_id": "c1"})
    assert r.status_code == 409

    # 每个屏位都确认后才放行
    apply_all(client, tokens)
    assert (
        client.post(f"/api/checkin/{order['order_id']}", json={"request_id": "c1"})
        .status_code
        == 200
    )


def test_checkin_blocked_when_show_not_published(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    order = _ticket(client, sid)
    # 建下一幕但尚未切场：当前正式展演仍是 show，可以验票。
    client.post(
        "/api/admin/shows",
        json={"title": "下一幕", "selections": [{"screen_id": "s1", "asset_id": "B1"}]},
    )
    assert (
        client.post(f"/api/checkin/{order['order_id']}", json={"request_id": "c1"})
        .status_code
        == 200
    )


def test_rebind_without_new_ack_blocks_checkin(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    order = _ticket(client, sid)
    # 换绑 s1 到 a2：新代理没有实际回执 -> 不放行
    client.post("/api/admin/screens/s1/rebind", json={"agent_id": "a2"})
    gate = client.get(f"/api/admin/ticket-sessions/{sid}/checkin-gate").json()
    assert gate["allowed"] is False
    assert gate["unconfirmed_screens"] == ["s1"]
    assert (
        client.post(f"/api/checkin/{order['order_id']}", json={"request_id": "c1"})
        .status_code
        == 409
    )
    # 新代理重新确认显示后可验票
    apply_all(client, tokens)  # a1 只确认 s2；s1 属于 a2
    tokens2 = dict(tokens)
    mission = client.get("/api/agent/mission", headers=hdr(tokens["a2"])).json()
    for item in mission["display"]["screens"]:
        disp = item["display"]
        client.post(
            "/api/agent/applied-acks",
            headers=hdr(tokens["a2"]),
            json={
                "screen_id": item["screen_id"],
                "asset_id": disp["asset_id"],
                "config_version": disp["config_version"],
                "binding_gen": item["binding_gen"],
            },
        )
    assert (
        client.post(f"/api/checkin/{order['order_id']}", json={"request_id": "c1"})
        .status_code
        == 200
    )


def test_checkin_blocked_after_cutover_to_other_show(env):
    client, tokens, _ = env
    old = publish_show(client, tokens, title="旧幕")
    sid = make_session(client, old)
    order = _ticket(client, sid)
    # 准备并切到另一幕（新幕不确认显示）
    new = client.post(
        "/api/admin/shows",
        json={
            "title": "新幕",
            "selections": [
                {"screen_id": "s1", "asset_id": "B1"},
                {"screen_id": "s2", "asset_id": "B2"},
            ],
        },
    ).json()["show"]["show_id"]
    mission = client.get(
        "/api/agent/mission", params={"show_id": new}, headers=hdr(tokens["a1"])
    ).json()
    for item in mission["prep"]["screens"]:
        client.post(
            "/api/agent/prep-acks",
            headers=hdr(tokens["a1"]),
            json={
                "show_id": new,
                "screen_id": item["screen_id"],
                "asset_id": item["asset_id"],
                "binding_gen": item["binding_gen"],
                "selection_version": item["selection_version"],
            },
        )
    assert client.post("/api/admin/cutovers", json={"show_id": new}).status_code == 201
    apply_all(client, tokens)  # 新幕屏都确认了，但订单属于旧幕
    gate = client.get(f"/api/admin/ticket-sessions/{sid}/checkin-gate").json()
    assert gate["allowed"] is False
    assert (
        client.post(f"/api/checkin/{order['order_id']}", json={"request_id": "c1"})
        .status_code
        == 409
    )
    # 现场门槛不影响保留与已出票座号
    fetched = client.get(f"/api/orders/{order['order_id']}").json()
    assert fetched["status"] == "ticketed"
    assert fetched["seats"] == order["seats"]


# ---------------------------------------------------------------------------
# 验票幂等 / 一次性 / 请求号作用域
# ---------------------------------------------------------------------------


def test_checkin_once_and_idempotent(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    order = _ticket(client, sid)
    first = client.post(
        f"/api/checkin/{order['order_id']}", json={"request_id": "gate-A", "entrance": "东门"}
    )
    assert first.status_code == 200
    retry = client.post(
        f"/api/checkin/{order['order_id']}", json={"request_id": "gate-A", "entrance": "东门"}
    )
    assert retry.status_code == 200
    assert retry.json() == first.json()
    # 换号再验票 -> 拒绝，每单最多一次
    again = client.post(f"/api/checkin/{order['order_id']}", json={"request_id": "gate-B"})
    assert again.status_code == 409
    # 已验票不能取消
    assert client.post(f"/api/orders/{order['order_id']}/cancel").status_code == 409


def test_checkin_request_id_not_reusable_on_other_order(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    o1 = _ticket(client, sid, n=1)
    o2 = _ticket(client, sid, n=1)
    assert (
        client.post(f"/api/checkin/{o1['order_id']}", json={"request_id": "same"})
        .status_code
        == 200
    )
    r = client.post(f"/api/checkin/{o2['order_id']}", json={"request_id": "same"})
    assert r.status_code == 409


def test_rejected_checkin_does_not_consume_request_id(env):
    client, tokens, _ = env
    show = publish_show(client, tokens, apply=False)  # 门槛未满足
    sid = make_session(client, show)
    order = _ticket(client, sid)
    rejected = client.post(
        f"/api/checkin/{order['order_id']}", json={"request_id": "gate-Z"}
    )
    assert rejected.status_code == 409
    # 同一请求号在门槛满足后仍可用（被拒不消耗）
    apply_all(client, tokens)
    ok = client.post(
        f"/api/checkin/{order['order_id']}", json={"request_id": "gate-Z"}
    )
    assert ok.status_code == 200


# ---------------------------------------------------------------------------
# 两处入口争抢同一单
# ---------------------------------------------------------------------------


def test_two_entrances_racing_same_order(env):
    client, tokens, _ = env
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    order = _ticket(client, sid)
    r1 = client.post(
        f"/api/checkin/{order['order_id']}", json={"request_id": "east", "entrance": "东门"}
    )
    r2 = client.post(
        f"/api/checkin/{order['order_id']}", json={"request_id": "west", "entrance": "西门"}
    )
    assert [r1.status_code, r2.status_code] == [200, 409]
    checked = client.get(f"/api/orders/{order['order_id']}").json()
    assert checked["status"] == "checked_in"
    assert checked["checkin_entrance"] == "东门"


# ---------------------------------------------------------------------------
# 重启持久化
# ---------------------------------------------------------------------------


def test_state_survives_restart(tmp_path):
    from fastapi.testclient import TestClient

    clock = Clock()
    db = str(tmp_path / "hall.db")
    app = create_app(db, clock=clock)
    client = TestClient(app)
    token = client.post(
        "/api/admin/agents", json={"agent_id": "a1", "label": "a1"}
    ).json()["token"]
    for idx in (1, 2):
        client.post(
            "/api/admin/screens",
            json={"screen_id": f"s{idx}", "label": str(idx), "agent_id": "a1"},
        )
    tokens = {"a1": token}
    show = publish_show(client, tokens)
    sid = make_session(client, show)
    order = _ticket(client, sid)
    client.close()

    # 重启：新 app 同一数据库
    app2 = create_app(db, clock=clock)
    client2 = TestClient(app2)
    fetched = client2.get(f"/api/orders/{order['order_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["seats"] == order["seats"]
    # 重启后原请求号仍取回原结果，不会再次出票
    seats_before = len(
        [
            s
            for s in client2.get(
                f"/api/admin/ticket-sessions/{sid}"
            ).json()["seats"]
            if s["state"] == "ticketed"
        ]
    )
    retry = client2.post(
        f"/api/tickets/holds/{order['hold_id']}/issue",
        json={"request_id": order["ticket_request_id"]},
    )
    assert retry.status_code == 201
    assert retry.json()["order_id"] == order["order_id"]
    seats_after = len(
        [
            s
            for s in client2.get(
                f"/api/admin/ticket-sessions/{sid}"
            ).json()["seats"]
            if s["state"] == "ticketed"
        ]
    )
    assert seats_before == seats_after
    # 验票结果也可跨重启重放
    first = client2.post(
        f"/api/checkin/{order['order_id']}", json={"request_id": "g1"}
    )
    assert first.status_code == 200
    client2.close()
    app3 = create_app(db, clock=clock)
    client3 = TestClient(app3)
    retry_ci = client3.post(
        f"/api/checkin/{order['order_id']}", json={"request_id": "g1"}
    )
    assert retry_ci.status_code == 200
    assert retry_ci.json() == first.json()
    client3.close()
