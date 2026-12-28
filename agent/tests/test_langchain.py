import json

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
