"""The MCP front door, through a real MCP client connected in-process."""

import json

import anyio
from conftest import EDITOR, OWNER, VIEWER
from mcp import Client
from test_tools import NOTES

from iapi_agent.approvals import Ledger, apply_approved
from iapi_agent.audit import Audit
from iapi_agent.mcp_server import build_server
from iapi_agent.metrics import Metrics


def run(go_client, user, ledger, fn):
    m, audit = Metrics(), Audit(None)

    async def main():
        async with Client(build_server(go_client, user, ledger, m, audit), raise_exceptions=True) as c:
            return await fn(c)
    return anyio.run(main), m, audit


def text(result) -> dict:
    return json.loads(result.content[0].text)


def test_tools_offered_by_role(go_client):
    for user, want in [(VIEWER, ["get_contract", "list_contracts"]),
                       (EDITOR, ["get_contract", "list_contracts", "propose_change", "request_apply"]),
                       (OWNER, ["get_contract", "list_contracts", "propose_change", "request_apply"])]:
        async def names(c):
            return sorted(t.name for t in (await c.list_tools()).tools)
        got, _, _ = run(go_client, user, Ledger(), names)
        assert got == want  # no approve tool, even for an owner


def test_request_over_mcp_waits_for_owner_over_http_record(tmp_path, go_client, fake_go):
    path = tmp_path / "agent.db"

    async def flow(c):
        p = text(await c.call_tool("propose_change", NOTES))
        a = text(await c.call_tool("request_apply", {"proposal_id": p["id"], "summary": "notes"}))
        return p, a
    (p, a), m, audit = run(go_client, EDITOR, Ledger(path), flow)
    assert p["status"] == "needs_confirmation" and a["status"] == "pending_owner_approval"
    assert fake_go.contracts == {}
    # The HTTP server's ledger (another process in real use) sees and applies it.
    http_side = Ledger(path)
    assert apply_approved(http_side, go_client, Metrics(), a["approval_id"], "owner").status == "applied"
    assert fake_go.contracts["notes"]["version"] == 1
    assert [e["tool"] for e in audit.events] == ["propose_change", "request_apply"]


def test_viewer_blocked_and_bad_arguments_over_mcp(go_client, fake_go):
    async def tries(c):
        blocked = await c.call_tool("propose_change", NOTES)
        listed = await c.call_tool("list_contracts", {})
        return blocked, listed
    (blocked, listed), m, _ = run(go_client, VIEWER, Ledger(), tries)
    assert blocked.is_error and text(blocked)["error"] == "not_permitted"
    assert not listed.is_error
    assert m.snapshot()["blocked_unauthorized"] == 1

    async def bad(c):
        return [await c.call_tool("propose_change", {"resource": "x; drop", "fields": []}),
                await c.call_tool("apply_proposal", {"proposal_id": 1})]
    outs, _, _ = run(go_client, EDITOR, Ledger(), bad)
    assert [text(o)["error"] for o in outs] == ["invalid_arguments", "unknown_tool"]
    assert ("POST", "/v1/requests") not in fake_go.calls
