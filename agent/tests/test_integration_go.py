"""Against the REAL Go server + PostgreSQL (mock planner in Go, scripted model here).

Needs IAPI_AGENT_IT_DATABASE_URL (a database whose name ends in _test; it is wiped).
Skipped without it, unless IAPI_REQUIRE_DB=1, which makes a missing database a failure.
"""

import os

import pytest
from fastapi.testclient import TestClient
from goserver import GoServer
from test_tools import NOTES

from iapi_agent.app import create_app
from iapi_agent.config import Settings
from iapi_agent.fakemodel import FakeModel, Ref, Step, call, make_provider, say
from iapi_agent.goclient import GoClient

DB = os.environ.get("IAPI_AGENT_IT_DATABASE_URL")
if not DB:
    if os.environ.get("IAPI_REQUIRE_DB") == "1":
        raise RuntimeError("IAPI_AGENT_IT_DATABASE_URL is not set but IAPI_REQUIRE_DB=1")
    pytest.skip("IAPI_AGENT_IT_DATABASE_URL not set", allow_module_level=True)


@pytest.fixture
def go_server():
    s = GoServer(DB).start()
    yield s
    s.stop()


def test_real_server_flow(go_server, users, wire):
    from conftest import auth
    fm = FakeModel([])
    settings = Settings(go_url=go_server.url, admin_token=go_server.token, rate_limit_per_minute=100)
    go = GoClient(go_server.url, go_server.token)
    app = create_app(settings, provider=make_provider(wire, fm, max_retries=0), go=go, users=users)
    c = TestClient(app)
    task = lambda who, msg: c.post("/agent/tasks", json={"message": msg}, headers=auth(who)).json()

    # 1. create: proposed, waits, applied only on owner approval
    fm.script += [call("propose_change", NOTES), call("request_apply", {"proposal_id": Ref("id"), "summary": "notes"}), say("waiting")]
    r = task("editor", "make notes")
    assert r["status"] == "succeeded" and r["approvals_requested"] == [1]
    assert go.contracts() == []
    assert c.post("/agent/approvals/1/approve", headers=auth("owner")).json()["status"] == "applied"
    assert [x["version"] for x in go.contracts()] == [1]
    for t in ("a", "b"):
        assert go_server.data("POST", "/api/notes", {"title": t}).status_code == 201

    # 2. extend the same resource (the Go server reuses it), then approve
    ext = {"resource": "notes", "fields": NOTES["fields"] + [{"name": "done", "type": "bool", "required": False, "default": "false"}]}
    fm.script += [call("propose_change", ext), call("request_apply", {"proposal_id": Ref("id"), "summary": "add done"}), say("waiting")]
    r = task("editor", "add done flag to notes")
    assert r["tool_calls"][0]["ok"] and r["approvals_requested"] == [2]
    assert c.post("/agent/approvals/2/approve", headers=auth("owner")).json()["result"]["version"] == 2

    # 3. breaking change: blocked by Go policy, and cannot be requested
    brk = {"resource": "notes", "fields": [{"name": "title", "type": "int", "required": False, "default": None}]}
    fm.script += [call("propose_change", brk), call("request_apply", {"proposal_id": Ref("id"), "summary": "x"}), say("blocked")]
    r = task("editor", "make title a number")
    assert [t["error"] for t in r["tool_calls"]] == [None, "refused"]

    # 4. model times out after a proposal: task fails, real rows and contracts unchanged
    before = go.state()
    fm.script += [call("propose_change", ext), Step(error="timeout", error_times=1)]
    r = task("editor", "again")
    assert r["failure"] == "model_timeout" and r["data_unchanged_after_failure"] is True
    assert go.state() == before and before["notes"][2] == 2  # version 2, 2 rows

    # 5. stale approval: two pending creates of one resource; the second fails at the Go server
    tags = {"resource": "tags", "fields": [{"name": "label", "type": "string", "required": True, "default": None}]}
    fm.script += [call("propose_change", tags), call("propose_change", tags),
                  call("request_apply", {"proposal_id": Ref("id", 2), "summary": "a"}),
                  call("request_apply", {"proposal_id": Ref("id", 2), "summary": "b"}), say("two")]
    r = task("editor", "tags twice")
    assert r["approvals_requested"] == [3, 4], r
    assert c.post("/agent/approvals/3/approve", headers=auth("owner")).json()["status"] == "applied"
    failed = c.post("/agent/approvals/4/approve", headers=auth("owner")).json()
    assert failed["status"] == "failed"

    m = c.get("/agent/metrics", headers=auth("owner")).json()
    assert m["failures_that_changed_data"] == 0 and m["failures_checked_for_data_change"] == 2
    assert go_server.token not in fm.raw_bodies()


def test_mcp_over_stdio_against_real_server(go_server, tmp_path):
    """Launches `iapi-agent mcp` as a real subprocess and talks to it over stdio."""
    import json
    import sys

    import anyio
    from mcp import Client, StdioServerParameters

    from iapi_agent.auth import Role, add_user

    users, db = tmp_path / "users.json", tmp_path / "agent.db"
    key = add_user(users, "codex", Role.editor)
    owner_key = add_user(users, "parker", Role.owner)
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "IAPI_URL": go_server.url,
           "IAPI_ADMIN_TOKEN": go_server.token, "IAPI_AGENT_KEY": key, "IAPI_AGENT_USERS_FILE": str(users),
           "IAPI_AGENT_DB": str(db)}
    params = StdioServerParameters(command=sys.executable, args=["-m", "iapi_agent.cli", "mcp"], env=env)

    async def flow():
        async with Client(params) as c:
            names = sorted(t.name for t in (await c.list_tools()).tools)
            p = json.loads((await c.call_tool("propose_change", NOTES)).content[0].text)
            a = json.loads((await c.call_tool("request_apply", {"proposal_id": p["id"], "summary": "notes"})).content[0].text)
            return names, p, a
    names, p, a = anyio.run(flow)
    assert names == ["get_contract", "list_contracts", "propose_change", "request_apply"]
    assert p["status"] == "needs_confirmation" and a["status"] == "pending_owner_approval"
    go = GoClient(go_server.url, go_server.token)
    assert go.contracts() == []  # nothing applied over MCP

    # The owner approves over the HTTP server (real key check), from the same record.
    from iapi_agent.auth import UserStore
    settings = Settings(go_url=go_server.url, admin_token=go_server.token, ledger_path=str(db))
    c = TestClient(create_app(settings, provider=make_provider("anthropic", FakeModel([])), go=go,
                              users=UserStore.load(users)))
    shown = c.get("/agent/approvals", headers={"Authorization": f"Bearer {owner_key}"}).json()
    assert shown[0]["requested_by"] == "codex" and shown[0]["change"]["kind"] == "create"
    assert c.post(f"/agent/approvals/{a['approval_id']}/approve", headers={"Authorization": f"Bearer {key}"}).status_code == 403
    r = c.post(f"/agent/approvals/{a['approval_id']}/approve", headers={"Authorization": f"Bearer {owner_key}"}).json()
    assert r["status"] == "applied" and [x["resource"] for x in go.contracts()] == ["notes"]


def test_real_go_serializes_two_applies_of_one_proposal(go_server):
    """What reconcile relies on: a second apply of the same proposal can never apply twice."""
    import threading

    from iapi_agent.goclient import GoError
    go = GoClient(go_server.url, go_server.token)
    p = go.propose_fields("notes", [{"name": "title", "type": "string"}])
    out, start = [], threading.Barrier(4)

    def apply():
        start.wait()
        try:
            out.append(go.apply(p["id"])["contract"]["version"])
        except GoError as e:
            out.append(e.status)
    ts = [threading.Thread(target=apply) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(out) == [1, 409, 409, 409], out
    assert go.proposal(p["id"])["status"] == "applied"
