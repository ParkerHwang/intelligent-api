import json
from dataclasses import replace

from conftest import EDITOR, VIEWER
from test_tools import NOTES

from iapi_agent.approvals import Ledger
from iapi_agent.langchain_tools import langchain_tools
from iapi_agent.metrics import Metrics


def by_name(tools):
    return {t.name: t for t in tools}


def test_role_decides_the_tools(go_client):
    assert sorted(by_name(langchain_tools(go_client, VIEWER, Ledger()))) == ["get_contract", "list_contracts"]


def test_propose_and_request_through_langchain(go_client, fake_go):
    t = by_name(langchain_tools(go_client, EDITOR, Ledger()))
    p = json.loads(t["propose_change"].invoke(NOTES))
    a = json.loads(t["request_apply"].invoke({"proposal_id": p["id"], "summary": "notes"}))
    assert a["status"] == "pending_owner_approval" and fake_go.contracts == {}


def test_bad_arguments_reach_the_executor_not_coerced(go_client, fake_go):
    m = Metrics()
    t = by_name(langchain_tools(go_client, EDITOR, Ledger(), m))
    bad = t["propose_change"].invoke({"resource": "notes", "fields": [
        {"name": "x", "type": "int", "required": "true", "default": None}]})
    assert json.loads(bad)["error"] == "invalid_arguments"  # a string "true" is not a boolean
    assert m.snapshot()["tool_errors_by_kind"] == {"invalid_arguments": 1}
    assert ("POST", "/v1/proposals") not in fake_go.calls


# --- Astra round 3 on #6: the LangChain path carries the loop's rules ---------------------

from fastapi.testclient import TestClient  # noqa: E402

from conftest import auth  # noqa: E402
from iapi_agent.app import create_app  # noqa: E402
from iapi_agent.audit import Audit  # noqa: E402
from iapi_agent.fakemodel import FakeModel, make_provider  # noqa: E402
from iapi_agent.langchain_tools import LangChainTask, langchain_task  # noqa: E402


def test_each_task_has_its_own_id_and_an_audit_trail(go_client):
    audit = Audit(None)
    a, b = LangChainTask(go_client, EDITOR, Ledger(), audit=audit), LangChainTask(go_client, EDITOR, Ledger())
    assert a.task_id != b.task_id and a.task_id.startswith("langchain-")
    by_name(a.tools)["list_contracts"].invoke({})
    assert [e["event"] for e in audit.events] == ["langchain_tool"] and audit.events[0]["task"] == a.task_id


def test_call_limit_and_deadline(go_client):
    t = LangChainTask(go_client, EDITOR, Ledger(), max_calls=2)
    tools = by_name(t.tools)
    tools["list_contracts"].invoke({})
    tools["list_contracts"].invoke({})
    assert "2 tool calls" in tools["list_contracts"].invoke({})
    now = [0.0]
    t2 = LangChainTask(go_client, EDITOR, Ledger(), deadline_s=10, clock=lambda: now[0])
    now[0] = 11
    assert "deadline" in by_name(t2.tools)["list_contracts"].invoke({})


def test_repeated_failing_call_stops_the_task(go_client, fake_go):
    fake_go.fail = {"propose_503"}
    m = Metrics()
    t = LangChainTask(go_client, EDITOR, Ledger(), m)
    p = by_name(t.tools)["propose_change"]
    p.invoke(NOTES)
    p.invoke(NOTES)
    assert t.stopped == "repeated_failing_call" and m.snapshot()["repeated_failing_calls"] == 1
    fake_go.fail = set()
    assert "stopped" in by_name(t.tools)["list_contracts"].invoke({})


def test_key_is_checked_on_every_call(go_client, fake_go):
    who = [EDITOR]
    t = LangChainTask(go_client, lambda: who[0], Ledger())
    tools = by_name(t.tools)
    who[0] = None  # key removed
    assert "no longer valid" in tools["propose_change"].invoke(NOTES)
    who[0] = VIEWER  # role lowered
    assert "may not call" in tools["propose_change"].invoke(NOTES)
    assert ("POST", "/v1/proposals") not in fake_go.calls


def test_a_failed_task_withdraws_its_approvals(go_client):
    led = Ledger()
    try:
        with langchain_task(go_client, EDITOR, led) as t:
            tools = by_name(t.tools)
            p = json.loads(tools["propose_change"].invoke(NOTES))
            tools["request_apply"].invoke({"proposal_id": p["id"], "summary": "notes"})
            raise RuntimeError("the LangChain agent crashed")
    except RuntimeError:
        pass
    assert [a["status"] for a in led.list()] == ["cancelled"]


def test_owner_approves_a_langchain_request_on_the_http_server(tmp_path, settings, go_client, fake_go, users):
    """Same SQLite file and the same scope (the Go URL) as the HTTP server. Go here is the
    FAKE server from conftest.py, not the real one."""
    db = str(tmp_path / "agent.db")
    with langchain_task(go_client, EDITOR, Ledger(db, scope=settings.go_url)) as t:
        tools = by_name(t.tools)
        p = json.loads(tools["propose_change"].invoke(NOTES))
        a = json.loads(tools["request_apply"].invoke({"proposal_id": p["id"], "summary": "notes"}))
    c = TestClient(create_app(replace(settings, ledger_path=db), provider=make_provider("anthropic", FakeModel([])),
                              go=go_client, users=users))
    shown = c.get("/agent/approvals", headers=auth("owner")).json()
    assert [x["id"] for x in shown] == [a["approval_id"]] and shown[0]["task_id"] == t.task_id
    r = c.post(f"/agent/approvals/{a['approval_id']}/approve", headers=auth("owner")).json()
    assert r["status"] == "applied" and fake_go.applies == 1


def test_finish_waits_for_a_running_request_and_withdraws_it(go_client):
    """Astra on #6 4404b85: a request_apply still recording its approval when the task fails
    must not leave that approval pending. finish() waits for running calls first."""
    import threading

    led = Ledger()
    t = LangChainTask(go_client, EDITOR, led)
    tools = by_name(t.tools)
    p = json.loads(tools["propose_change"].invoke(NOTES))
    entered, release = threading.Event(), threading.Event()
    real_request = led.request

    def slow_request(*a, **kw):
        res = real_request(*a, **kw)  # the approval row exists now ...
        entered.set()
        release.wait(5)               # ... but the task has not recorded its id yet
        return res
    led.request = slow_request
    th = threading.Thread(target=lambda: tools["request_apply"].invoke({"proposal_id": p["id"], "summary": "notes"}))
    th.start()
    assert entered.wait(5)
    done = {}
    fin = threading.Thread(target=lambda: done.update(ids=t.finish(ok=False)))
    fin.start()
    fin.join(0.3)
    assert fin.is_alive()  # finish waits for the running call
    release.set()
    th.join(5)
    fin.join(5)
    assert done["ids"] == [1] and [a["status"] for a in led.list()] == ["cancelled"]
    assert "stopped" in tools["list_contracts"].invoke({})  # no new call after finish


def test_finish_withdraws_known_approvals_at_once_while_waiting(go_client, settings, users):
    """Astra on #6 dd174cf: approval asked, then a slow call, then finish(False). The known
    approval must be withdrawn before finish waits, so the owner cannot approve it meanwhile."""
    import threading

    from iapi_agent.approvals import ApprovalError, apply_approved

    led = Ledger()
    t = LangChainTask(go_client, EDITOR, led)
    tools = by_name(t.tools)
    p = json.loads(tools["propose_change"].invoke(NOTES))
    a = json.loads(tools["request_apply"].invoke({"proposal_id": p["id"], "summary": "notes"}))
    entered, release = threading.Event(), threading.Event()
    real = go_client.contracts

    def slow_contracts(*args, **kw):
        entered.set()
        release.wait(5)
        return real(*args, **kw)
    go_client.contracts = slow_contracts
    th = threading.Thread(target=lambda: tools["list_contracts"].invoke({}))
    th.start()
    assert entered.wait(5)
    done = {}
    fin = threading.Thread(target=lambda: done.update(ids=t.finish(ok=False)))
    fin.start()
    fin.join(0.3)
    assert fin.is_alive()  # still waiting for the slow call
    assert [x["status"] for x in led.list()] == ["cancelled"]  # but already withdrawn
    try:
        apply_approved(led, go_client, Metrics(), a["approval_id"], "owner")
        raise AssertionError("an owner approved a withdrawn approval")
    except ApprovalError as e:
        assert e.status == 409
    release.set()
    th.join(5)
    fin.join(5)
    assert done["ids"] == [a["approval_id"]]


def test_odd_arguments_from_a_direct_call_never_block_finish(go_client):
    """Astra on #6: mixed int and str keys made the failure note raise, leaving a call counted
    as running, so finish() waited forever."""
    import threading

    t = LangChainTask(go_client, EDITOR, Ledger())
    out = t.run("propose_change", {1: "x", "resource": "notes"})
    assert not out.ok
    fin = threading.Thread(target=lambda: t.finish(ok=False))
    fin.start()
    fin.join(2)
    assert not fin.is_alive() and t._inflight == 0


def test_late_request_after_finish_is_refused_by_the_record(go_client):
    """Astra on #6 c4316ec: request_apply and a slow read in parallel, finish(False), the
    approval registered late, then the owner approves. The record itself now refuses the late
    request (the task is recorded as failed), so there is nothing to approve."""
    import threading

    from iapi_agent.approvals import ApprovalError, apply_approved

    led = Ledger()
    t = LangChainTask(go_client, EDITOR, led)
    tools = by_name(t.tools)
    p = json.loads(tools["propose_change"].invoke(NOTES))
    entered, release = threading.Event(), threading.Event()
    real_request = led.request

    def late_request(*a, **kw):
        entered.set()
        release.wait(5)  # the task fails before this request reaches the record
        return real_request(*a, **kw)
    led.request = late_request
    out = {}
    th = threading.Thread(target=lambda: out.update(r=tools["request_apply"].invoke(
        {"proposal_id": p["id"], "summary": "notes"})))
    th.start()
    assert entered.wait(5)
    fin = threading.Thread(target=lambda: t.finish(ok=False))
    fin.start()
    fin.join(0.3)
    release.set()
    th.join(5)
    fin.join(5)
    assert "has failed" in out["r"] and led.list() == []
    led.request = real_request
    # and an approval made before the failure cannot be claimed after it
    led2 = Ledger()
    t2 = LangChainTask(go_client, EDITOR, led2)
    tools2 = by_name(t2.tools)
    p2 = json.loads(tools2["propose_change"].invoke({"resource": "tags", "fields": NOTES["fields"]}))
    a2 = json.loads(tools2["request_apply"].invoke({"proposal_id": p2["id"], "summary": "tags"}))
    t2.finish(ok=False)
    try:
        apply_approved(led2, go_client, Metrics(), a2["approval_id"], "owner")
        raise AssertionError("an owner approved a failed task's approval")
    except ApprovalError as e:
        assert e.status == 409
