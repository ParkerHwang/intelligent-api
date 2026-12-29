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


def test_key_revoked_or_role_changed_takes_effect_at_once(go_client, fake_go):
    from iapi_agent.auth import Role, User
    current = {"u": EDITOR}

    async def flow(c):
        first = sorted(t.name for t in (await c.list_tools()).tools)
        current["u"] = User("editor", Role.viewer)  # role lowered while the session is open
        lowered = await c.call_tool("propose_change", NOTES)
        current["u"] = None  # key removed
        gone = await c.call_tool("list_contracts", {})
        return first, lowered, gone, (await c.list_tools()).tools
    m, audit = Metrics(), Audit(None)

    async def main():
        async with Client(build_server(go_client, lambda: current["u"], Ledger(), m, audit), raise_exceptions=True) as c:
            return await flow(c)
    first, lowered, gone, tools_after = anyio.run(main)
    assert "propose_change" in first
    assert text(lowered)["error"] == "not_permitted" and text(gone)["error"] == "not_permitted"
    assert tools_after == []
    assert m.snapshot()["blocked_unauthorized_by_kind"] == {"mcp_key_revoked": 1, "tool_not_permitted_for_role": 1}


def test_mcp_calls_are_rate_limited(go_client):
    t = [0.0]
    m = Metrics()

    async def main():
        async with Client(build_server(go_client, EDITOR, Ledger(), m, Audit(None), calls_per_minute=2,
                                       clock=lambda: t[0]), raise_exceptions=True) as c:
            outs = [await c.call_tool("list_contracts", {}) for _ in range(3)]
            t[0] = 61
            outs.append(await c.call_tool("list_contracts", {}))
            return outs
    outs = anyio.run(main)
    assert [o.is_error for o in outs] == [False, False, True, False]
    assert text(outs[2])["error"] == "rate_limited" and m.snapshot()["rate_limited_requests"] == 1


# --- what an MCP client sees: it decides by these, so they must say what each tool really does ---

def test_tools_carry_true_annotations_and_plain_descriptions(go_client):
    async def listed(c):
        return {t.name: t for t in (await c.list_tools()).tools}, c.instructions
    (tools, instructions), _, _ = run(go_client, EDITOR, Ledger(), listed)
    want = {"list_contracts": (True, True), "get_contract": (True, True),
            "propose_change": (False, False), "request_apply": (False, True)}
    for name, (read_only, idempotent) in want.items():
        a = tools[name].annotations
        assert (a.read_only_hint, a.idempotent_hint) == (read_only, idempotent), name
        assert a.destructive_hint is False and a.open_world_hint is False, name  # nothing here deletes or leaves this computer
        assert tools[name].title and a.title == tools[name].title
    ra = tools["request_apply"].description
    assert "approval list on this computer" in ra and "contacts nobody" in ra and "changes no API or data" in ra
    assert "Ask an owner" not in ra  # read as "contact a person" by a real client
    pc = tools["propose_change"].description
    assert "NOT yet in the owner's approval list" in pc and "request_apply" in pc
    assert "request_apply" in instructions and "contacts nobody" in instructions
    assert "only after request_apply succeeded" in instructions


def test_propose_result_says_the_next_step_and_request_result_says_it_is_listed(tmp_path, go_client, fake_go):
    async def flow(c):
        p = text(await c.call_tool("propose_change", NOTES))
        a = text(await c.call_tool("request_apply", {"proposal_id": p["id"], "summary": "notes"}))
        again = text(await c.call_tool("request_apply", {"proposal_id": p["id"], "summary": "notes"}))
        return p, a, again
    (p, a, again), _, _ = run(go_client, EDITOR, Ledger(tmp_path / "a.db"), flow)
    assert p["status"] == "needs_confirmation" and p["in_approval_list"] is False
    assert f"call request_apply with proposal_id {p['id']}" in p["next_step"] and "Not in the approval list yet" in p["next_step"]
    assert a["in_approval_list"] is True and f"approval {a['approval_id']}" in a["next_step"]
    assert again["approval_id"] == a["approval_id"]  # idempotent, as annotated
    assert fake_go.contracts == {}  # neither tool applied anything


def test_noop_and_blocked_results_say_not_to_request(go_client, fake_go):
    fake_go.contracts["notes"] = {"resource": "notes", "version": 1, "fields": NOTES["fields"]}
    breaking = {"resource": "notes", "fields": [{"name": "title", "type": "int", "required": True, "default": None}]}

    async def flow(c):
        return text(await c.call_tool("propose_change", NOTES)), text(await c.call_tool("propose_change", breaking))
    (noop, blocked), _, _ = run(go_client, EDITOR, Ledger(), flow)
    assert noop["status"] == "noop" and "Do not call request_apply" in noop["next_step"]
    assert blocked["status"] == "blocked" and "Do not call request_apply" in blocked["next_step"]
    assert noop["in_approval_list"] is False and blocked["in_approval_list"] is False
