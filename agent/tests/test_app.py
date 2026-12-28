"""HTTP surface: keys, roles, rate limit, approvals, metrics."""

from conftest import auth
from fastapi.testclient import TestClient
from test_tools import NOTES

from iapi_agent.app import create_app
from iapi_agent.fakemodel import FakeModel, Ref, call, make_provider, say


def client(settings, go_client, users, script, wire="anthropic", **kw):
    fm = FakeModel(script)
    app = create_app(settings, provider=make_provider(wire, fm), go=go_client, users=users, **kw)
    return TestClient(app), app, fm


CREATE = [call("propose_change", NOTES), call("request_apply", {"proposal_id": Ref("id"), "summary": "create notes"}), say("waiting")]


def test_keys_and_roles(settings, go_client, users):
    c, app, _ = client(settings, go_client, users, [])
    assert c.post("/agent/tasks", json={"message": "hi"}).status_code == 401
    assert c.post("/agent/tasks", json={"message": "hi"}, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert c.get("/agent/metrics", headers=auth("editor")).status_code == 403
    assert c.post("/agent/approvals/1/approve", headers=auth("editor")).status_code == 403
    assert c.get("/agent/approvals", headers=auth("viewer")).status_code == 403
    s = c.get("/agent/metrics", headers=auth("owner")).json()
    assert s["blocked_unauthorized"] == 5
    assert s["blocked_unauthorized_by_kind"] == {"approve_changes": 1, "list_approvals": 1, "missing_or_bad_key": 2, "read_metrics": 1}


def test_bad_body(settings, go_client, users):
    c, _, _ = client(settings, go_client, users, [])
    assert c.post("/agent/tasks", json={"message": ""}, headers=auth("editor")).status_code == 422
    assert c.post("/agent/tasks", json={"message": "x" * 4001}, headers=auth("editor")).status_code == 422
    assert c.post("/agent/tasks", json={"message": "x", "role": "owner"}, headers=auth("editor")).status_code == 422


def test_full_approval_flow(settings, go_client, fake_go, users, wire):
    c, _, _ = client(settings, go_client, users, CREATE, wire)
    r = c.post("/agent/tasks", json={"message": "make notes"}, headers=auth("editor")).json()
    assert r["status"] == "succeeded" and r["approvals_requested"] == [1]
    assert c.get("/agent/approvals", headers=auth("editor2")).json() == []  # other editors don't see it
    assert c.get("/agent/approvals", headers=auth("editor")).json()[0]["status"] == "pending"
    assert fake_go.contracts == {}
    ap = c.post("/agent/approvals/1/approve", headers=auth("owner")).json()
    assert ap["status"] == "applied" and fake_go.contracts["notes"]["version"] == 1
    assert c.post("/agent/approvals/1/approve", headers=auth("owner")).status_code == 409


def test_reject_by_requester_only(settings, go_client, fake_go, users):
    c, _, _ = client(settings, go_client, users, CREATE)
    c.post("/agent/tasks", json={"message": "make notes"}, headers=auth("editor"))
    assert c.post("/agent/approvals/1/reject", headers=auth("editor2")).status_code == 403
    assert c.post("/agent/approvals/1/reject", headers=auth("editor")).json()["status"] == "rejected"
    assert c.post("/agent/approvals/1/approve", headers=auth("owner")).status_code == 409
    assert fake_go.applies == 0


def test_stale_approval_fails_and_data_is_unchanged(settings, go_client, fake_go, users):
    two = [call("propose_change", NOTES), call("request_apply", {"proposal_id": Ref("id"), "summary": "a"}),
           call("propose_change", NOTES), call("request_apply", {"proposal_id": Ref("id"), "summary": "b"}), say("two waiting")]
    c, _, _ = client(settings, go_client, users, two)
    c.post("/agent/tasks", json={"message": "make notes twice"}, headers=auth("editor"))
    assert c.post("/agent/approvals/1/approve", headers=auth("owner")).json()["status"] == "applied"
    second = c.post("/agent/approvals/2/approve", headers=auth("owner")).json()
    assert second["status"] == "failed" and "changed since" in second["result"]["error"]
    s = c.get("/agent/metrics", headers=auth("owner")).json()
    assert s["approvals_apply_failed"] == 1 and s["failures_that_changed_data"] == 0
    assert s["failures_checked_for_data_change"] == 1


def test_rate_limit(settings, go_client, users):
    from dataclasses import replace
    t = [0.0]
    c, _, _ = client(replace(settings, rate_limit_per_minute=2), go_client, users, [say("a"), say("b"), say("c")],
                     clock=lambda: t[0])
    h = auth("viewer")
    assert c.post("/agent/tasks", json={"message": "1"}, headers=h).status_code == 200
    assert c.post("/agent/tasks", json={"message": "2"}, headers=h).status_code == 200
    r = c.post("/agent/tasks", json={"message": "3"}, headers=h)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    t[0] = 61.0
    assert c.post("/agent/tasks", json={"message": "4"}, headers=h).status_code == 200
