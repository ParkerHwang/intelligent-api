import json

from conftest import EDITOR, OWNER, VIEWER

from iapi_agent.approvals import Ledger
from iapi_agent.metrics import Metrics
from iapi_agent.tools import ProposeArgs, ToolExecutor, allowed, go_fields, tools_for

NOTES = {"resource": "notes", "fields": [
    {"name": "title", "type": "string", "required": True, "default": None},
    {"name": "body", "type": "text", "required": False, "default": None},
    {"name": "priority", "type": "int", "required": False, "default": "0"},
]}


def ex(go_client, user, ledger=None, metrics=None):
    return ToolExecutor(go_client, user, ledger or Ledger(), metrics or Metrics(), "t1")


def test_fields_go_as_json_and_keep_their_exact_defaults(go_client, fake_go):
    assert go_fields(ProposeArgs.model_validate(NOTES)) == [
        {"name": "title", "type": "string", "required": True}, {"name": "body", "type": "text"},
        {"name": "priority", "type": "int", "default": "0"}]
    drinks = {"resource": "drinks", "fields": [{"name": "drink", "type": "text", "required": False, "default": "tea and coffee"},
                                               {"name": "hi", "type": "string", "required": False, "default": "Hello."}]}
    out = ex(go_client, EDITOR).run("propose_change", drinks)
    assert out.ok
    sent = fake_go.proposals[1]["proposed"]["fields"]
    assert [f.get("default") for f in sent] == ["tea and coffee", "Hello."] and len(sent) == 2


def test_roles_see_only_their_tools():
    assert [t.name for t in tools_for(VIEWER.role)] == ["list_contracts", "get_contract"]
    assert [t.name for t in tools_for(EDITOR.role)] == ["list_contracts", "get_contract", "propose_change", "request_apply"]
    assert not allowed(VIEWER.role, "propose_change")
    assert not allowed(OWNER.role, "apply")  # there is no apply tool at all


def test_viewer_cannot_propose_and_nothing_reaches_go(go_client, fake_go):
    m = Metrics()
    out = ex(go_client, VIEWER, metrics=m).run("propose_change", NOTES)
    assert not out.ok and out.error_kind == "not_permitted"
    assert ("POST", "/v1/proposals") not in fake_go.calls
    assert m.snapshot()["blocked_unauthorized"] == 1


def test_bad_arguments_are_rejected_before_the_server(go_client, fake_go):
    e = ex(go_client, EDITOR)
    bad = [
        {"resource": "Notes!", "fields": NOTES["fields"]},  # bad name
        {"resource": "notes", "fields": [{"name": "x", "type": "float", "required": False, "default": None}]},  # bad type
        {"resource": "notes", "fields": []},  # no fields
        {"resource": "notes", "fields": NOTES["fields"], "drop_table": True},  # unknown key
        {"resource": "notes", "fields": [{"name": "x", "type": "int", "required": "yes", "default": None}]},  # wrong JSON type
        {"resource": "notes", "fields": [{"name": "x", "type": "text", "required": False, "default": "a" * 201}]},  # too long
        "{not json",
        ["not", "an", "object"],
    ]
    for b in bad:
        out = e.run("propose_change", b)
        assert not out.ok and out.error_kind == "invalid_arguments", b
    assert ("POST", "/v1/proposals") not in fake_go.calls


def test_unknown_tool(go_client):
    out = ex(go_client, OWNER).run("apply_proposal", {"proposal_id": 1})
    assert out.error_kind == "unknown_tool"


def test_request_apply_only_for_own_pending_proposals(go_client, fake_go):
    ledger, m = Ledger(), Metrics()
    e = ex(go_client, EDITOR, ledger, m)
    p = json.loads(e.run("propose_change", NOTES).content)
    # Not made through the agent:
    assert e.run("request_apply", {"proposal_id": 999, "summary": "x"}).error_kind == "refused"
    # Made by someone else:
    other = ex(go_client, OWNER, ledger, m)
    assert other.run("request_apply", {"proposal_id": p["id"], "summary": "x"}).error_kind == "refused"
    ok = e.run("request_apply", {"proposal_id": p["id"], "summary": "create notes"})
    assert ok.ok and json.loads(ok.content)["status"] == "pending_owner_approval"
    again = e.run("request_apply", {"proposal_id": p["id"], "summary": "create notes"})
    assert json.loads(again.content)["approval_id"] == json.loads(ok.content)["approval_id"]  # no duplicate
    assert fake_go.applies == 0  # asking never applies
    assert m.snapshot()["approvals_requested"] == 1


def test_blocked_proposal_cannot_be_requested(go_client, fake_go):
    fake_go.contracts["notes"] = {"resource": "notes", "version": 1, "fields": [{"name": "title", "type": "string"}]}
    e = ex(go_client, EDITOR)
    p = json.loads(e.run("propose_change", {"resource": "notes", "fields": [
        {"name": "title", "type": "int", "required": False, "default": None}]}).content)
    assert p["status"] == "blocked"
    assert e.run("request_apply", {"proposal_id": p["id"], "summary": "x"}).error_kind == "refused"


def test_server_errors_become_tool_errors(go_client, fake_go):
    e = ex(go_client, EDITOR)
    fake_go.fail = {"propose_503"}
    out = e.run("propose_change", NOTES)
    assert out.error_kind == "server_rejected" and json.loads(out.content)["http_status"] == 503
    fake_go.fail = {"propose_timeout"}
    assert e.run("propose_change", NOTES).error_kind == "server_timeout"
    fake_go.fail = {"down"}
    assert e.run("list_contracts", {}).error_kind == "server_connection"
