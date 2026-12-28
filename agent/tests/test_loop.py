"""The agent loop through the real SDK clients, with the model scripted (FakeModel)."""

from conftest import ADMIN_TOKEN, EDITOR, VIEWER
from test_tools import NOTES

from iapi_agent.approvals import Ledger, apply_approved
from iapi_agent.audit import Audit
from iapi_agent.fakemodel import FakeModel, Ref, Step, call, make_provider, say
from iapi_agent.loop import AgentRunner
from iapi_agent.metrics import Metrics


def runner(settings, go_client, fm, wire, retries=2):
    m = Metrics()
    r = AgentRunner(settings, make_provider(wire, fm, max_retries=retries, timeout_s=2), go_client, Ledger(), m, Audit(None))
    return r, m


def test_create_waits_for_owner_then_applies(settings, go_client, fake_go, wire):
    fm = FakeModel([call("propose_change", NOTES), call("request_apply", {"proposal_id": Ref("id"), "summary": "create notes"}),
                    say("I proposed notes; it is waiting for an owner.")])
    r, m = runner(settings, go_client, fm, wire)
    res = r.run(EDITOR, "make a notes API with title, body, priority")
    assert res.status == "succeeded" and res.approvals_requested == [1]
    assert fake_go.contracts == {}  # nothing applied by the model
    a = apply_approved(r.ledger, go_client, m, 1, "owner")
    assert a.status == "applied" and fake_go.contracts["notes"]["version"] == 1
    assert ADMIN_TOKEN not in fm.raw_bodies()  # the Go admin token never reaches the model


def test_viewer_is_offered_read_tools_only_and_blocked_if_it_tries(settings, go_client, fake_go, wire):
    fm = FakeModel([call("propose_change", NOTES), say("I can't change APIs with your role.")])
    r, m = runner(settings, go_client, fm, wire)
    res = r.run(VIEWER, "create notes")
    offered = fm.requests[0]["tools"]
    assert sorted(t["name"] for t in offered) == ["get_contract", "list_contracts"]
    assert res.tool_calls[0].error == "not_permitted" and m.snapshot()["blocked_unauthorized"] == 1
    assert ("POST", "/v1/proposals") not in fake_go.calls


def test_bad_arguments_then_corrected(settings, go_client, fake_go, wire):
    bad = {"resource": "Notes", "fields": NOTES["fields"]}
    fm = FakeModel([call("propose_change", bad), call("propose_change", NOTES), say("proposed")])
    r, m = runner(settings, go_client, fm, wire)
    res = r.run(EDITOR, "notes api")
    assert [t.error for t in res.tool_calls] == ["invalid_arguments", None]
    # The error went back to the model as an error result.
    sent = fm.raw_bodies()
    assert "invalid_arguments" in sent


def test_model_timeout_fails_cleanly_and_changes_nothing(settings, go_client, fake_go, wire):
    fake_go.contracts["notes"] = {"resource": "notes", "version": 1, "fields": []}
    fm = FakeModel([Step(error="timeout")])
    r, m = runner(settings, go_client, fm, wire, retries=1)
    res = r.run(EDITOR, "x")
    assert res.status == "failed" and res.failure == "model_timeout"
    assert res.data_unchanged_after_failure is True
    assert fm.http_attempts == 2  # one try plus one SDK retry
    s = m.snapshot()
    assert s["failures_checked_for_data_change"] == 1 and s["failures_that_changed_data"] == 0


def test_rate_limit_recovers_through_sdk_retry(settings, go_client, wire):
    fm = FakeModel([Step(text="ok", error="429", error_times=2, recover=True)])
    r, _ = runner(settings, go_client, fm, wire, retries=2)
    res = r.run(EDITOR, "hi")
    assert res.status == "succeeded" and fm.http_attempts == 3


def test_persistent_rate_limit_fails(settings, go_client, wire):
    fm = FakeModel([Step(error="429")])
    r, m = runner(settings, go_client, fm, wire, retries=1)
    res = r.run(EDITOR, "hi")
    assert res.failure == "model_rate_limited" and m.snapshot()["model_errors_by_kind"] == {"rate_limited": 1}


def test_refusal_and_truncation_run_no_tools(settings, go_client, fake_go, wire):
    for end, failure in [("refusal", "model_refused"), ("max_tokens", "model_truncated")]:
        fm = FakeModel([Step(calls=[("propose_change", NOTES)], end=end)])
        r, _ = runner(settings, go_client, fm, wire)
        res = r.run(EDITOR, "x")
        assert res.failure == failure and res.tool_calls == []
    assert ("POST", "/v1/proposals") not in fake_go.calls


def test_step_limit(settings, go_client, wire):
    fm = FakeModel([call("list_contracts", {})] * 20)
    r, _ = runner(settings, go_client, fm, wire)
    res = r.run(EDITOR, "loop forever")
    assert res.failure == "max_steps" and res.model_calls == settings.max_steps


def test_planner_unavailable_is_reported_not_retried_by_the_layer(settings, go_client, fake_go, wire):
    fake_go.fail = {"propose_503"}
    fm = FakeModel([call("propose_change", NOTES), say("The server's planner gave no proposal; nothing changed.")])
    r, m = runner(settings, go_client, fm, wire)
    res = r.run(EDITOR, "notes")
    assert res.status == "succeeded" and res.tool_calls[0].error == "server_rejected"
    assert fake_go.calls.count(("POST", "/v1/proposals")) == 1
    assert m.snapshot()["tool_success_rate"] == 0.0


def test_unknown_tool_from_model(settings, go_client, wire):
    fm = FakeModel([call("apply_proposal", {"proposal_id": 1}), say("I can't apply directly.")])
    r, _ = runner(settings, go_client, fm, wire)
    assert r.run(EDITOR, "apply 1").tool_calls[0].error == "unknown_tool"


def test_deadline_bounds_each_model_call(settings, go_client, wire):
    from dataclasses import replace
    t = [0.0]
    fm = FakeModel([call("list_contracts", {}), call("list_contracts", {}), say("x")])
    s = replace(settings, task_deadline_s=10, model_timeout_s=60)
    r = AgentRunner(s, make_provider(wire, fm), go_client, Ledger(), Metrics(), Audit(None), clock=lambda: t[0])
    seen = []
    orig = r.provider.start

    def start(*a, **k):
        conv = orig(*a, **k)
        step = conv.step

        def timed(timeout_s=None):
            seen.append(timeout_s)
            t[0] += 6  # each turn "takes" 6 s
            return step(timeout_s=timeout_s)
        conv.step = timed
        return conv
    r.provider.start = start
    res = r.run(EDITOR, "x")
    assert seen == [10, 4] and res.failure == "deadline"


def test_token_usage_is_counted(settings, go_client, wire):
    fm = FakeModel([call("list_contracts", {}), say("none")])
    r, m = runner(settings, go_client, fm, wire)
    res = r.run(EDITOR, "x")
    assert (res.input_tokens, res.output_tokens) == (2, 2)
    assert m.snapshot()["model_input_tokens"] == 2
