"""规则级测试：直接通过 HTTP 层验证每条业务不变量。"""
from __future__ import annotations


import pytest

from hall import create_app


@pytest.fixture()
def api(tmp_path):
    from fastapi.testclient import TestClient

    app = create_app(str(tmp_path / "hall.db"))
    client = TestClient(app)
    tokens: dict[str, str] = {}
    for name in ("a1", "a2", "a3", "a4"):
        r = client.post(
            "/api/admin/agents", json={"agent_id": name, "label": name}
        )
        assert r.status_code == 201
        tokens[name] = r.json()["token"]
    for idx, name in enumerate(("a1", "a2", "a3"), start=1):
        r = client.post(
            "/api/admin/screens",
            json={"screen_id": f"s{idx}", "label": f"{idx}", "agent_id": name},
        )
        assert r.status_code == 201
    yield TestClient(app), tokens
    client.close()


def agent(client: TestClient, token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def mission(client, token, show_id=None):
    params = {"show_id": show_id} if show_id else {}
    r = client.get("/api/agent/mission", params=params, headers=agent(client, token))
    assert r.status_code == 200, r.text
    return r.json()


def prepare_all(client, tokens, show_id, agents=("a1", "a2", "a3")):
    for name in agents:
        m = mission(client, tokens[name], show_id)
        for item in m["prep"]["screens"]:
            r = client.post(
                "/api/agent/prep-acks",
                headers=agent(client, tokens[name]),
                json={
                    "show_id": show_id,
                    "screen_id": item["screen_id"],
                    "asset_id": item["asset_id"],
                    "binding_gen": item["binding_gen"],
                    "selection_version": item["selection_version"],
                },
            )
            assert r.status_code == 200, r.text


def new_show(client, selections, title="t"):
    r = client.post(
        "/api/admin/shows",
        json={
            "title": title,
            "selections": [
                {"screen_id": s, "asset_id": a} for s, a in selections.items()
            ],
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["show"]["show_id"]


def first_show(client, tokens):
    """先把首幕切上去，形成'正在展演'基线。"""
    show = new_show(client, {"s1": "A1", "s2": "A2", "s3": "A3"}, "首幕")
    prepare_all(client, tokens, show)
    r = client.post("/api/admin/cutovers", json={"show_id": show})
    assert r.status_code == 201, r.text
    for name in ("a1", "a2", "a3"):
        m = mission(client, tokens[name])
        for item in m["display"]["screens"]:
            if item["display"] is None:
                continue
            client.post(
                "/api/agent/applied-acks",
                headers=agent(client, tokens[name]),
                json={
                    "screen_id": item["screen_id"],
                    "asset_id": item["display"]["asset_id"],
                    "config_version": item["display"]["config_version"],
                    "binding_gen": item["binding_gen"],
                },
            )
    return show


def test_prep_does_not_change_live_display(api):
    client, tokens = api
    first_show(client, tokens)
    before = client.get("/api/admin/state").json()["published_config"]["screens"]
    show = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, show)
    after = client.get("/api/admin/state").json()["published_config"]["screens"]
    assert [s["published"] for s in before] == [s["published"] for s in after]
    # 预载后现场仍是首幕，且没有因预载被标记为"已切场"。
    assert all(s["published"]["asset_id"].startswith("A") for s in after)


def test_cutover_requires_every_current_agent_prepared(api):
    client, tokens = api
    first_show(client, tokens)
    show = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, show, agents=("a1", "a2"))
    r = client.post("/api/admin/cutovers", json={"show_id": show})
    assert r.status_code == 409
    assert r.json()["error"]["not_ready"] == [
        {"screen_id": "s3", "reason": "awaiting_prep"}
    ]
    prepare_all(client, tokens, show, agents=("a3",))
    r = client.post("/api/admin/cutovers", json={"show_id": show})
    assert r.status_code == 201
    assert r.json()["config_version"] == 2


def test_other_screen_edit_does_not_invalidate(api):
    client, tokens = api
    first_show(client, tokens)
    show = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, show)
    client.patch(f"/api/admin/shows/{show}/screens/s2", json={"asset_id": "B2x"})
    board = client.get(f"/api/admin/shows/{show}").json()
    by_id = {r["screen_id"]: r for r in board["screens"]}
    assert by_id["s1"]["prepared"] is True
    assert by_id["s3"]["prepared"] is True
    assert by_id["s2"]["prepared"] is False
    assert board["not_ready"] == ["s2"]


def test_a_to_b_to_a_requires_new_prep(api):
    client, tokens = api
    first_show(client, tokens)
    show = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, show)
    client.patch(f"/api/admin/shows/{show}/screens/s1", json={"asset_id": "X"})
    client.patch(f"/api/admin/shows/{show}/screens/s1", json={"asset_id": "B1"})
    board = client.get(f"/api/admin/shows/{show}").json()
    row = next(r for r in board["screens"] if r["screen_id"] == "s1")
    assert row["asset_id"] == "B1"
    assert row["prepared"] is False
    assert row["reason"] == "selection_changed"
    # 旧版本回执被拒，不再算数
    stale = client.post(
        "/api/agent/prep-acks",
        headers=agent(client, tokens["a1"]),
        json={
            "show_id": show,
            "screen_id": "s1",
            "asset_id": "B1",
            "binding_gen": 1,
            "selection_version": 1,
        },
    )
    assert stale.status_code == 409
    # 按当前版本重新预载后才可以切
    prepare_all(client, tokens, show, agents=("a1",))
    assert client.post("/api/admin/cutovers", json={"show_id": show}).status_code == 201


def test_rebind_revokes_old_prep_and_inherits_live(api):
    client, tokens = api
    first_show(client, tokens)
    show = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, show)
    r = client.post(
        "/api/admin/screens/s3/rebind", json={"agent_id": "a4"}
    )
    assert r.status_code == 200
    assert r.json()["binding_gen"] == 2
    board = client.get(f"/api/admin/shows/{show}").json()
    row = next(x for x in board["screens"] if x["screen_id"] == "s3")
    assert row["prepared"] is False
    assert row["reason"] == "binding_changed"

    # 新代理继承的是"当前正式画面"，不是排练内容。
    m = mission(client, tokens["a4"])
    assert m["prep"] is None
    disp = m["display"]["screens"][0]["display"]
    assert disp["asset_id"] == "A3"
    # 新代理能拿到 s3 的预载任务，因为屏幕已绑定它。
    m2 = mission(client, tokens["a4"], show)
    assert {x["screen_id"] for x in m2["prep"]["screens"]} == {"s3"}


def test_rebind_away_and_back_is_new_binding(api):
    client, tokens = api
    first_show(client, tokens)
    show = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, show)
    client.post("/api/admin/screens/s1/rebind", json={"agent_id": "a4"})
    client.post("/api/admin/screens/s1/rebind", json={"agent_id": "a1"})
    board = client.get(f"/api/admin/shows/{show}").json()
    row = next(x for x in board["screens"] if x["screen_id"] == "s1")
    assert row["binding_gen"] == 3
    assert row["prepared"] is False
    assert row["reason"] == "binding_changed"


def test_old_agent_late_ack_never_marks_new_agent_applied(api):
    client, tokens = api
    first_show(client, tokens)
    show = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, show)
    client.post("/api/admin/screens/s3/rebind", json={"agent_id": "a4"})
    prepare_all(client, tokens, show, agents=("a4",))
    cut = client.post("/api/admin/cutovers", json={"show_id": show}).json()

    # 新代理尚未确认；旧代理迟到回执即便 config_version 对也不生效。
    late = client.post(
        "/api/agent/applied-acks",
        headers=agent(client, tokens["a3"]),
        json={
            "screen_id": "s3",
            "asset_id": "B3",
            "config_version": cut["config_version"],
            "binding_gen": 1,
        },
    )
    assert late.status_code == 403
    state = client.get("/api/admin/state").json()
    screen3 = next(
        s for s in state["published_config"]["screens"] if s["screen_id"] == "s3"
    )
    assert screen3["verified_on_screen"] is False
    assert screen3["unverified_reason"] == "stale_ack_ignored"

    # 新代理确认后才到位。
    client.post(
        "/api/agent/applied-acks",
        headers=agent(client, tokens["a4"]),
        json={
            "screen_id": "s3",
            "asset_id": "B3",
            "config_version": cut["config_version"],
            "binding_gen": 2,
        },
    )
    state = client.get("/api/admin/state").json()
    screen3 = next(
        s for s in state["published_config"]["screens"] if s["screen_id"] == "s3"
    )
    assert screen3["verified_on_screen"] is True


def test_previous_cutover_ack_does_not_count(api):
    client, tokens = api
    first = first_show(client, tokens)
    state = client.get("/api/admin/state").json()
    v1 = state["verified_state"]["latest_config_version"]

    show = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, show)
    cut = client.post("/api/admin/cutovers", json={"show_id": show}).json()
    assert cut["config_version"] != v1
    # 重放上一场的回执
    late = client.post(
        "/api/agent/applied-acks",
        headers=agent(client, tokens["a1"]),
        json={
            "screen_id": "s1",
            "asset_id": "A1",
            "config_version": v1,
            "binding_gen": 1,
        },
    )
    assert late.status_code == 409
    assert cut["pending_applied"] == ["s1", "s2", "s3"]


def test_cutover_reports_pending_and_does_not_assume(api):
    client, tokens = api
    first_show(client, tokens)
    show = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, show)
    cut = client.post("/api/admin/cutovers", json={"show_id": show}).json()
    assert cut["all_applied"] is False
    assert cut["pending_applied"] == ["s1", "s2", "s3"]

    # 只让 s1 确认
    client.post(
        "/api/agent/applied-acks",
        headers=agent(client, tokens["a1"]),
        json={
            "screen_id": "s1",
            "asset_id": "B1",
            "config_version": cut["config_version"],
            "binding_gen": 1,
        },
    )
    latest = client.get("/api/admin/cutovers/latest").json()["cutover"]
    assert latest["pending_applied"] == ["s2", "s3"]
    assert latest["screens"][0]["applied"] is True


def test_next_show_can_be_prepared_without_waiting_for_applied(api):
    client, tokens = api
    first_show(client, tokens)
    b = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, b)
    client.post("/api/admin/cutovers", json={"show_id": b})
    # 没有任何实际回执，仍可建并预载下一幕。
    c = new_show(client, {"s1": "C1", "s2": "C2", "s3": "C3"})
    prepare_all(client, tokens, c)
    assert client.get("/api/admin/shows/current").json()["draft"]["ready_to_cut"]


def test_reconnect_only_sees_latest_published(api):
    client, tokens = api
    first_show(client, tokens)
    b = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, b)
    client.post("/api/admin/cutovers", json={"show_id": b})
    c = new_show(client, {"s1": "C1", "s2": "C2", "s3": "C3"})
    prepare_all(client, tokens, c)

    m = mission(client, tokens["a1"])
    assert m["prep"] is None
    assert m["display"]["screens"][0]["display"]["asset_id"] == "B1"
    assert m["display"]["screens"][0]["display"]["show_id"] == b


def test_prep_rejected_for_published_or_superseded_show(api):
    client, tokens = api
    first = first_show(client, tokens)
    m = client.get(
        "/api/agent/mission",
        params={"show_id": first},
        headers=agent(client, tokens["a1"]),
    )
    assert m.status_code == 409


def test_one_draft_at_a_time(api):
    client, tokens = api
    first_show(client, tokens)
    new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    r = client.post("/api/admin/shows", json={"title": "第二个"})
    assert r.status_code == 409


def test_stale_prep_recorded_for_forensics(api):
    client, tokens = api
    first_show(client, tokens)
    show = new_show(client, {"s1": "B1", "s2": "B2", "s3": "B3"})
    prepare_all(client, tokens, show)
    client.patch(f"/api/admin/shows/{show}/screens/s1", json={"asset_id": "B1x"})
    bad = client.post(
        "/api/agent/prep-acks",
        headers=agent(client, tokens["a1"]),
        json={
            "show_id": show,
            "screen_id": "s1",
            "asset_id": "B1",
            "binding_gen": 1,
            "selection_version": 1,
        },
    )
    assert bad.status_code == 409
    acks = client.get("/api/admin/stale-acks").json()["stale_acks"]
    assert any(
        a["reason"] == "selection_version_mismatch" and a["kind"] == "prep"
        for a in acks
    )
