"""Astra round 1 findings, each as a test: lost or odd apply answers, stale approvals,
the owner's view, half-done tasks, repeated failing calls, late answers, the strict fake."""

from dataclasses import replace

from conftest import EDITOR, auth
from fastapi.testclient import TestClient
from test_tools import NOTES

from iapi_agent.app import create_app
from iapi_agent.approvals import Ledger, Tracked
from iapi_agent.audit import Audit
from iapi_agent.fakemodel import FakeModel, Ref, Step, call, make_provider, say
from iapi_agent.loop import AgentRunner
from iapi_agent.metrics import Metrics

CREATE = [call("propose_change", NOTES), call("request_apply", {"proposal_id": Ref("id"), "summary": "notes"}), say("waiting")]


def app_client(settings, go_client, users, script, **kw):
    fm = FakeModel(script)
    app = create_app(settings, provider=make_provider("anthropic", fm), go=go_client, users=users, **kw)
    return TestClient(app), fm


def requested(c):
    r = c.post("/agent/tasks", json={"message": "make notes"}, headers=auth("editor")).json()
    assert r["status"] == "succeeded", r
    return r["approvals_requested"][0]


def test_empty_200_from_apply_is_not_recorded_as_applied(settings, go_client, fake_go, users):
    c, _ = app_client(settings, go_client, users, CREATE)
    aid = requested(c)
    fake_go.fail = {"apply_empty_200"}
    a = c.post(f"/agent/approvals/{aid}/approve", headers=auth("owner")).json()
    # Go still shows needs_confirmation, which is not final: undecided, not "failed".
    assert a["status"] == "unknown" and fake_go.contracts == {}
    # Reconcile sends the approved apply again; Go now answers properly.
    fake_go.fail = set()
    r = c.post(f"/agent/approvals/{aid}/reconcile", headers=auth("owner")).json()
    assert r["status"] == "applied" and fake_go.applies == 1


def test_lost_answer_after_a_real_apply_is_reconciled_as_applied(settings, go_client, fake_go, users):
    c, _ = app_client(settings, go_client, users, CREATE)
    aid = requested(c)
    fake_go.fail = {"apply_lost"}
    a = c.post(f"/agent/approvals/{aid}/approve", headers=auth("owner")).json()
    assert a["status"] == "applied" and a["result"]["reconciled"] and fake_go.applies == 1


def test_unknown_until_the_server_can_be_read_then_reconcile(settings, go_client, fake_go, users):
    c, _ = app_client(settings, go_client, users, CREATE)
    aid = requested(c)
    fake_go.fail = {"apply_lost", "read_down_after_apply"}  # reading back fails only after the apply ran
    a = c.post(f"/agent/approvals/{aid}/approve", headers=auth("owner")).json()
    assert a["status"] == "unknown"
    assert c.post(f"/agent/approvals/{aid}/approve", headers=auth("owner")).status_code == 409
    assert c.post(f"/agent/approvals/{aid}/reconcile", headers=auth("editor")).status_code == 403
    fake_go.fail = set()
    r = c.post(f"/agent/approvals/{aid}/reconcile", headers=auth("owner")).json()
    assert r["status"] == "applied"
    s = c.get("/agent/metrics", headers=auth("owner")).json()
    assert s["approvals_unknown"] == 1 and s["approvals_reconciled"] == 1


def test_owner_sees_the_validated_change_and_it_is_checked_at_approval(settings, go_client, fake_go, users):
    c, _ = app_client(settings, go_client, users, CREATE)
    aid = requested(c)
    shown = c.get("/agent/approvals", headers=auth("owner")).json()[0]["change"]
    assert shown["kind"] == "create"
    assert [f["name"] for f in shown["proposed"]["fields"]] == ["title", "body", "priority"]
    # The server's proposal no longer matches what was shown: refuse, apply nothing.
    fake_go.proposals[1]["proposed"]["fields"].append({"name": "sneaky", "type": "text"})
    a = c.post(f"/agent/approvals/{aid}/approve", headers=auth("owner")).json()
    assert a["status"] == "failed" and "not the one shown" in a["result"]["error"] and fake_go.applies == 0


def test_decided_proposals_cannot_be_asked_again(settings, go_client, fake_go, users):
    again = [call("request_apply", {"proposal_id": 1, "summary": "again"}), say("no")]
    c, fm = app_client(settings, go_client, users, CREATE)
    aid = requested(c)
    c.post(f"/agent/approvals/{aid}/reject", headers=auth("editor"))
    fm.script += again
    r = c.post("/agent/tasks", json={"message": "ask again"}, headers=auth("editor")).json()
    assert [t["error"] for t in r["tool_calls"]] == ["refused"]
    # and after an apply
    c2, fm2 = app_client(settings, go_client, users, list(CREATE))
    fake_go.proposals.clear()
    aid = requested(c2)
    assert c2.post(f"/agent/approvals/{aid}/approve", headers=auth("owner")).json()["status"] == "applied"
    fm2.script += [call("request_apply", {"proposal_id": 1, "summary": "again"}), say("no")]
    r = c2.post("/agent/tasks", json={"message": "ask again"}, headers=auth("editor")).json()
    assert [t["error"] for t in r["tool_calls"]] == ["refused"]


def test_failed_task_withdraws_its_approvals(settings, go_client, fake_go, users):
    script = [call("propose_change", NOTES), call("request_apply", {"proposal_id": Ref("id"), "summary": "notes"}),
              Step(error="timeout")]
    c, _ = app_client(replace(settings, model_max_retries=0), go_client, users, script)
    r = c.post("/agent/tasks", json={"message": "make notes"}, headers=auth("editor")).json()
    assert r["failure"] == "model_timeout" and r["approvals_cancelled"] == r["approvals_requested"] == [1]
    assert c.post("/agent/approvals/1/approve", headers=auth("owner")).status_code == 409
    assert fake_go.applies == 0


def test_repeating_a_failing_call_stops_the_task(settings, go_client, fake_go):
    fake_go.fail = {"propose_503"}
    fm = FakeModel([call("propose_change", NOTES), call("propose_change", NOTES), say("done")])
    r = AgentRunner(settings, make_provider("openai", fm), go_client, Ledger(), Metrics(), Audit(None))
    res = r.run(EDITOR, "notes")
    assert res.failure == "repeated_failing_call"
    assert fake_go.calls.count(("POST", "/v1/proposals")) == 1


def test_a_late_answer_is_neither_accepted_nor_acted_on(settings, go_client, fake_go):
    t = [0.0]
    fm = FakeModel([call("propose_change", NOTES)])
    r = AgentRunner(replace(settings, task_deadline_s=5), make_provider("anthropic", fm), go_client, Ledger(),
                    Metrics(), Audit(None), clock=lambda: t[0])
    orig = r.provider.start

    def start(*a, **k):
        conv = orig(*a, **k)
        step = conv.step

        def slow(timeout_s=None):
            out = step(timeout_s=timeout_s)
            t[0] += 6
            return out
        conv.step = slow
        return conv
    r.provider.start = start
    res = r.run(EDITOR, "x")
    assert res.failure == "deadline" and res.tool_calls == [] and ("POST", "/v1/proposals") not in fake_go.calls


def test_audit_write_failure_does_not_fail_an_applied_change(settings, go_client, fake_go, users, tmp_path):
    c, _ = app_client(replace(settings, audit_log=tmp_path), go_client, users, CREATE)  # a directory: writes fail
    aid = requested(c)
    r = c.post(f"/agent/approvals/{aid}/approve", headers=auth("owner"))
    assert r.status_code == 200 and r.json()["status"] == "applied"
    assert c.get("/agent/metrics", headers=auth("owner")).json()["audit_write_failures"] >= 1


def test_records_of_another_server_are_not_used(tmp_path):
    a, b = Ledger(tmp_path / "x.db", scope="http://127.0.0.1:8787"), Ledger(tmp_path / "x.db", scope="http://127.0.0.1:9999")
    a.track(Tracked(1, "notes", "needs_confirmation", "editor"))
    appr, _, _ = a.request(1, "editor", "x")
    assert b.proposal(1) is None and b.get(appr.id) is None and b.list() == []


def test_the_fake_fails_when_tool_results_are_dropped(settings, go_client, wire):
    fm = FakeModel(CREATE)
    p = make_provider(wire, fm)
    orig = p.start

    def start(*a, **k):
        conv = orig(*a, **k)
        conv.add_tool_results = lambda results: None  # an agent loop that forgets the results
        return conv
    p.start = start
    res = AgentRunner(settings, p, go_client, Ledger(), Metrics(), Audit(None)).run(EDITOR, "x")
    assert res.failure == "model_bad_request" and fm.violations


def test_the_fake_fails_on_a_ref_to_a_result_never_sent(settings, go_client, wire):
    fm = FakeModel([call("request_apply", {"proposal_id": Ref("id"), "summary": "x"})])
    res = AgentRunner(settings, make_provider(wire, fm), go_client, Ledger(), Metrics(), Audit(None)).run(EDITOR, "x")
    assert res.failure == "model_bad_request" and "only 0 tool results" in fm.violations[0]


def test_status_read_during_a_running_apply_is_not_taken_as_failed(settings, go_client, fake_go, users):
    """Astra round 3: Go changes the status only when its apply commits, so a read in between
    says needs_confirmation. That must stay undecided; reconcile against the still-running
    approve must end applied, with one apply."""
    import threading
    c, _ = app_client(settings, go_client, users, CREATE)
    aid = requested(c)
    fake_go.slow_apply = threading.Event()  # the apply runs (holds Go's row lock) until set
    results = {}
    t = threading.Thread(target=lambda: results.update(
        approve=c.post(f"/agent/approvals/{aid}/approve", headers=auth("owner")).json()))
    t.start()
    assert fake_go.apply_started.wait(5)
    # Meanwhile the owner presses reconcile (as after a lost answer or a crash).
    rt = threading.Thread(target=lambda: results.update(
        reconcile=c.post(f"/agent/approvals/{aid}/reconcile", headers=auth("owner")).json()))
    rt.start()
    rt.join(0.5)  # it reads needs_confirmation and sends the apply again, which waits for the lock
    fake_go.slow_apply.set()
    t.join(5)
    rt.join(5)
    statuses = {results["approve"]["status"], results["reconcile"]["status"]}
    assert "failed" not in statuses and "applied" in statuses, results
    assert fake_go.applies == 1
    final = [x for x in c.get("/agent/approvals", headers=auth("owner")).json() if x["id"] == aid][0]
    assert final["status"] == "applied"
    # One real apply is counted once, though two callers saw it succeed (Astra round 4).
    assert c.get("/agent/metrics", headers=auth("owner")).json()["approvals_applied"] == 1


def test_reconcile_does_not_reapply_a_changed_proposal(settings, go_client, fake_go, users):
    """Astra round 4: a re-apply is held to the same check as the first apply."""
    c, _ = app_client(settings, go_client, users, CREATE)
    aid = requested(c)
    fake_go.fail = {"apply_empty_200"}
    assert c.post(f"/agent/approvals/{aid}/approve", headers=auth("owner")).json()["status"] == "unknown"
    fake_go.fail = set()
    applies = fake_go.applies
    fake_go.proposals[1]["proposed"]["fields"].append({"name": "sneaky", "type": "text"})
    r = c.post(f"/agent/approvals/{aid}/reconcile", headers=auth("owner")).json()
    assert r["status"] == "failed" and "not the one shown" in r["result"]["error"]
    assert fake_go.applies == applies and "sneaky" not in str(fake_go.contracts)


def test_reconcile_before_the_first_check_still_checks(settings, go_client, fake_go, users):
    """Astra round 4: approve claims the approval (applying) before it compares the content,
    so a reconcile can come in between. That reconcile must compare too."""
    c, _ = app_client(settings, go_client, users, CREATE)
    aid = requested(c)
    ledger = c.app.state.ledger
    assert ledger.transition(aid, "pending", "applying", "owner")  # approve has claimed it, not yet checked
    fake_go.proposals[1]["proposed"]["fields"].append({"name": "sneaky", "type": "text"})
    r = c.post(f"/agent/approvals/{aid}/reconcile", headers=auth("owner")).json()
    assert r["status"] == "failed" and fake_go.applies == 0
    m = c.get("/agent/metrics", headers=auth("owner")).json()
    assert m["approvals_apply_failed"] == 1 and m.get("approvals_reapplied", 0) == 0


def test_record_without_a_content_hash_is_never_applied_and_says_what_to_do(settings, go_client, fake_go, users):
    """An approval written by a version before content hashes fails safely, with a next step."""
    c, _ = app_client(settings, go_client, users, CREATE)
    aid = requested(c)
    led = c.app.state.ledger
    led._exec("UPDATE approvals SET change=json_remove(change, '$.content_sha256') WHERE id=?", (aid,))
    a = c.post(f"/agent/approvals/{aid}/approve", headers=auth("owner")).json()
    assert a["status"] == "failed" and "Make a new proposal" in a["result"]["error"] and fake_go.applies == 0


def test_record_without_a_hash_follows_go_when_go_already_applied_it(settings, go_client, fake_go, users):
    """The README's condition: an old record is never applied BY THE AGENT, but if Go already
    applied the proposal another way, the record follows Go, with a warning."""
    c, _ = app_client(settings, go_client, users, CREATE)
    aid = requested(c)
    c.app.state.ledger._exec("UPDATE approvals SET change=json_remove(change, '$.content_sha256') WHERE id=?", (aid,))
    go_client.apply(1)  # applied directly on the Go admin API
    a = c.post(f"/agent/approvals/{aid}/approve", headers=auth("owner")).json()
    assert a["status"] == "applied" and "not the one shown" in a["result"]["warning"] and fake_go.applies == 1
