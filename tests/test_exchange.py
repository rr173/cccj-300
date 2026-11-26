from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from hall import create_app


class Clock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, s):
        self.now += timedelta(seconds=s)


@pytest.fixture()
def env(tmp_path):
    clock = Clock()
    db = tmp_path / "hall.db"
    app = create_app(str(db), clock=clock)
    client = TestClient(app)
    client.post("/api/admin/agents", json={"agent_id": "a1", "label": "a1"})
    token = client.post("/api/admin/agents", json={"agent_id": "a2", "label": "a2"}).json()["token"]
    # Use a2 as bound agent? Simpler a1 token returned first but not captured token.
    token = client.post("/api/admin/agents", json={"agent_id": "a3", "label": "a3"}).json()["token"]
    for i in (1, 2):
        client.post("/api/admin/screens", json={"screen_id": f"s{i}", "label": str(i), "agent_id": "a3"})
    yield client, {"a3": token}, clock, db
    client.close()


def h(t): return {"Authorization": f"Bearer {t}"}


def publish(client, tokens, title):
    sid = client.post("/api/admin/shows", json={"title": title, "selections": [
        {"screen_id": "s1", "asset_id": title + "1"},
        {"screen_id": "s2", "asset_id": title + "2"},
    ]}).json()["show"]["show_id"]
    m = client.get("/api/agent/mission", params={"show_id": sid}, headers=h(tokens["a3"])).json()
    for x in m["prep"]["screens"]:
        r = client.post("/api/agent/prep-acks", headers=h(tokens["a3"]), json={
            "show_id": sid, "screen_id": x["screen_id"], "asset_id": x["asset_id"],
            "binding_gen": x["binding_gen"], "selection_version": x["selection_version"]})
        assert r.status_code == 200, r.text
    assert client.post("/api/admin/cutovers", json={"show_id": sid}).status_code == 201
    for x in client.get("/api/agent/mission", headers=h(tokens["a3"])).json()["display"]["screens"]:
        d = x["display"]
        if d:
            client.post("/api/agent/applied-acks", headers=h(tokens["a3"]), json={
                "screen_id": x["screen_id"], "asset_id": d["asset_id"],
                "config_version": d["config_version"], "binding_gen": x["binding_gen"]})
    return sid


LAYOUT4 = [{"zone": "Z", "row_sections": [{"row_section": "R", "seats": 4}]}]


def session_for(client, show):
    r = client.post("/api/admin/ticket-sessions", json={"show_id": show, "title": "S", "zones": LAYOUT4})
    assert r.status_code == 201, r.text
    return r.json()["session_id"]


def order(client, sid, size=4, req=None, acc=False):
    hid = client.post(f"/api/admin/ticket-sessions/{sid}/holds", json={
        "party_size": size, "zones": ["Z"], "needs_accessible": acc, "hold_seconds": 600
    }).json()["hold_id"]
    r = client.post(f"/api/tickets/holds/{hid}/issue", json={"request_id": req or f"pay-{hid}"})
    assert r.status_code == 201, r.text
    return r.json()


def request_exchange(client, oid, target):
    r = client.post(f"/api/orders/{oid}/exchange-requests", json={"target_session_id": target})
    assert r.status_code == 201, r.text
    return r.json()


def test_full_rooms_swap_only_works_as_batch(env):
    client, tokens, _, db = env
    s1 = session_for(client, publish(client, tokens, "A"))
    s2 = session_for(client, publish(client, tokens, "B"))
    o1 = order(client, s1, req="p1")
    o2 = order(client, s2, req="p2")
    x1 = request_exchange(client, o1["order_id"], s2)
    x2 = request_exchange(client, o2["order_id"], s1)

    alone = client.post("/api/exchange-settlements", json={
        "request_id": "alone", "session_ids": [s1, s2], "exchange_request_ids": [x1["id"]]})
    assert alone.status_code == 201, alone.text
    assert alone.json()["exchanged_count"] == 0
    assert client.get(f"/api/exchange-requests/{x1['id']}").json()["status"] == "pending"

    ok = client.post("/api/exchange-settlements", json={
        "request_id": "batch", "session_ids": [s1, s2],
        "exchange_request_ids": [x1["id"], x2["id"]]})
    assert ok.status_code == 201, ok.text
    body = ok.json()
    assert body["exchanged_count"] == 2
    old1 = client.get(f"/api/orders/{o1['order_id']}").json()
    assert old1["status"] == "exchanged"
    assert old1["session_id"] == s1
    assert len(old1["seats"]) == 4
    assert old1["new_ticket"]["session_id"] == s2
    new_id = old1["new_ticket_id"]
    assert client.get(f"/api/tickets/{new_id}").json()["seats"][0]["seat_id"] == "Z.R.1"

    # 原出票请求号重试仍返回当时的旧票结果，不返回改签后的新票。
    issue_retry = client.post(
        f"/api/tickets/holds/{o1['hold_id']}/issue", json={"request_id": "p1"}
    )
    assert issue_retry.status_code == 201
    assert issue_retry.json() == o1

    # 旧票的取消请求是幂等 no-op，不影响新票；新票有自己的待处理申请资格。
    old_cancel = client.post(f"/api/orders/{o1['order_id']}/cancel")
    assert old_cancel.status_code == 200
    assert old_cancel.json()["status"] == "exchanged"
    assert old_cancel.json()["cancel_ignored"] is True
    reapply = client.post(
        f"/api/orders/{new_id}/exchange-requests", json={"target_session_id": s1}
    )
    assert reapply.status_code == 201, reapply.text
    reapply_req = reapply.json()
    assert client.get(f"/api/orders/{new_id}").json()["status"] == "ticketed"
    checkin = client.post(
        f"/api/checkin/{new_id}", json={"request_id": "checkin-new-1"}
    )
    assert checkin.status_code == 200, checkin.text
    assert checkin.json()["status"] == "checked_in"
    assert client.get(f"/api/exchange-requests/{reapply_req['id']}").json()["status"] == "invalid"

    # Replay and conflict fingerprint.
    replay = client.post("/api/exchange-settlements", json={"request_id": "batch"})
    assert replay.status_code == 201
    assert replay.json()["settlement_id"] == body["settlement_id"]
    changed = client.post("/api/exchange-settlements", json={
        "request_id": "batch", "session_ids": [s1, s2], "exchange_request_ids": [x1["id"]]})
    assert changed.status_code == 409

    # Restart retrieves same result.
    client.close()
    client2 = TestClient(create_app(str(db)))
    got = client2.get("/api/exchange-settlements/batch")
    assert got.status_code == 200
    assert got.json()["settlement_id"] == body["settlement_id"]


def test_withdraw_and_one_pending_and_reapply(env):
    client, tokens, _, _ = env
    s1 = session_for(client, publish(client, tokens, "A"))
    s2 = session_for(client, publish(client, tokens, "B"))
    o = order(client, s1)
    x = request_exchange(client, o["order_id"], s2)
    again = client.post(f"/api/orders/{o['order_id']}/exchange-requests", json={"target_session_id": s2})
    assert again.status_code == 409
    w = client.post(f"/api/exchange-requests/{x['id']}/withdraw")
    assert w.status_code == 200
    assert w.json()["status"] == "withdrawn"
    x2 = request_exchange(client, o["order_id"], s2)
    assert x2["id"] != x["id"]


def test_checkin_or_cancel_invalidates_application(env):
    client, tokens, _, _ = env
    # Publish only one show/current gate. Need two sessions: second show draft? Our publish twice makes B current.
    show1 = publish(client, tokens, "A")
    s1 = session_for(client, show1)
    show2 = publish(client, tokens, "B")
    s2 = session_for(client, show2)
    o = order(client, s1, req="p")
    x = request_exchange(client, o["order_id"], s2)
    # s1's show A superseded, gate not allowed. Cancel path easier for another order.
    assert client.post(f"/api/orders/{o['order_id']}/cancel").status_code == 200
    got = client.get(f"/api/exchange-requests/{x['id']}").json()
    assert got["status"] == "invalid"
    settle = client.post("/api/exchange-settlements", json={
        "request_id": "set", "session_ids": [s1, s2], "exchange_request_ids": [x["id"]]})
    assert settle.json()["exchanged_count"] == 0
    assert settle.json()["results"][0]["status"] == "invalid"

    # 申请不妨碍原票使用：当前展演场 s2 的票可先验票，申请随之失效。
    checked_order = order(client, s2, req="checkin-origin")
    checkin_req = request_exchange(client, checked_order["order_id"], s1)
    checkin = client.post(
        f"/api/checkin/{checked_order['order_id']}",
        json={"request_id": "gate-checkin-origin"},
    )
    assert checkin.status_code == 200, checkin.text
    checkin_state = client.get(f"/api/exchange-requests/{checkin_req['id']}").json()
    assert checkin_state["status"] == "invalid"
    assert checkin_state["reason"] == "order_checked_in"


def test_ended_destination_is_rejected_or_invalidated(env):
    client, tokens, _, _ = env
    s1 = session_for(client, publish(client, tokens, "A"))
    show2 = publish(client, tokens, "B")
    s2 = session_for(client, show2)
    o = order(client, s1)
    x = request_exchange(client, o["order_id"], s2)
    ended = client.post(f"/api/admin/shows/{show2}/end")
    assert ended.status_code == 200, ended.text
    got = client.get(f"/api/exchange-requests/{x['id']}").json()
    assert got["valid"] is False
    assert got["status"] == "invalid"
    # 原票上的申请已失效；再次指定已结束场次仍应直接拒绝。
    r = client.post(
        f"/api/orders/{o['order_id']}/exchange-requests",
        json={"target_session_id": s2},
    )
    assert r.status_code == 409


def test_settlement_maximizes_count_then_acceptance_priority(env):
    client, tokens, _, _ = env
    layout_a = [{"zone": "Z", "row_sections": [{"row_section": "R", "seats": 8}]}]
    layout_b = [{"zone": "Z", "row_sections": [{"row_section": "R", "seats": 3}]}]
    show_a = publish(client, tokens, "A")
    sa = client.post("/api/admin/ticket-sessions", json={
        "show_id": show_a, "title": "A", "zones": layout_a}).json()["session_id"]
    show_b = publish(client, tokens, "B")
    sb = client.post("/api/admin/ticket-sessions", json={
        "show_id": show_b, "title": "B", "zones": layout_b}).json()["session_id"]
    app_ids = []
    for i, size in enumerate((2, 2, 1)):
        o = order(client, sa, size=size, req=f"priority-{i}")
        app_ids.append(request_exchange(client, o["order_id"], sb)["id"])
    body = client.post("/api/exchanges/settle", json={
        "request_id": "priority-settle",
        "session_ids": [sa, sb],
        "exchange_request_ids": app_ids,
    })
    assert body.status_code == 200, body.text
    settled = body.json()
    assert settled["exchanged_count"] == 2
    assert [x["exchange_request_id"] for x in settled["exchanged"]] == [
        app_ids[0], app_ids[2]
    ]
    assert client.get(f"/api/exchange-requests/{app_ids[1]}").json()["status"] == "pending"


def test_max_12(env):
    client, tokens, _, _ = env
    layout13 = [{"zone": "Z", "row_sections": [{"row_section": "R", "seats": 13}]}]
    show1 = publish(client, tokens, "A")
    r = client.post("/api/admin/ticket-sessions", json={"show_id": show1, "title": "A", "zones": layout13})
    s1 = r.json()["session_id"]
    show2 = publish(client, tokens, "B")
    r = client.post("/api/admin/ticket-sessions", json={"show_id": show2, "title": "B", "zones": layout13})
    s2 = r.json()["session_id"]
    ids = []
    for i in range(13):
        o = order(client, s1 if i % 2 == 0 else s2, size=1, req=f"p{i}")
        target = s2 if i % 2 == 0 else s1
        ids.append(request_exchange(client, o["order_id"], target)["id"])
    r = client.post("/api/exchange-settlements", json={
        "request_id": "too-many", "session_ids": [s1, s2], "exchange_request_ids": ids})
    assert r.status_code == 422
