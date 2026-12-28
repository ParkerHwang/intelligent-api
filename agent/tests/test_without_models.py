"""The default install: no model SDK, no model key, no model loop.

Your own agent proposes over MCP and a person approves over HTTP. CI also runs
this file in a fresh environment where anthropic and openai are not installed;
here each test hides them, so it holds in the full install too.
"""

import os
import sys

import anyio
import pytest
from conftest import auth
from fastapi.testclient import TestClient
from mcp import Client
from test_tools import NOTES

from iapi_agent.app import NO_MODEL_LOOP, MissingExtra, build_provider, create_app
from iapi_agent.approvals import Ledger
from iapi_agent.audit import Audit
from iapi_agent.auth import Role, User
from iapi_agent.config import Settings
from iapi_agent.goclient import GoClient
from iapi_agent.mcp_server import build_server
from iapi_agent.metrics import Metrics

SDKS = ("anthropic", "openai")


@pytest.fixture
def no_sdks(monkeypatch):
    """Make `import anthropic` and `import openai` fail, as in an install without the extras."""
    for name in list(sys.modules):
        if name.split(".")[0] in SDKS or name.startswith("iapi_agent.providers."):
            monkeypatch.delitem(sys.modules, name)
    for name in SDKS:
        monkeypatch.setitem(sys.modules, name, None)


def propose_over_mcp(go, ledger, user=User("editor", Role.editor)):
    async def main():
        async with Client(build_server(go, user, ledger, Metrics(), Audit(None)), raise_exceptions=True) as c:
            import json
            p = json.loads((await c.call_tool("propose_change", NOTES)).content[0].text)
            a = json.loads((await c.call_tool("request_apply", {"proposal_id": p["id"], "summary": "notes"})).content[0].text)
            return p, a
    return anyio.run(main)


def test_package_does_not_import_a_model_sdk():
    import subprocess
    code = ("import sys, iapi_agent.app, iapi_agent.mcp_server, iapi_agent.cli; "
            "print(sorted(m for m in ('anthropic', 'openai') if m in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_approval_server_runs_without_a_model(no_sdks, settings, go_client, fake_go, users):
    ledger = Ledger()
    c = TestClient(create_app(settings, go=go_client, users=users, ledger=ledger))
    assert c.get("/healthz").json() == {"ok": True, "provider": "none", "model": None}

    # Asking this server for a task says what to do instead.
    r = c.post("/agent/tasks", json={"message": "make notes"}, headers=auth("editor"))
    assert r.status_code == 501 and r.json() == {"error": "no_model_loop", "message": NO_MODEL_LOOP}

    # Your own agent proposes over MCP; the owner sees the change, then approves it.
    p, a = propose_over_mcp(go_client, ledger)
    assert a["status"] == "pending_owner_approval" and fake_go.contracts == {}
    listed = c.get("/agent/approvals", headers=auth("owner")).json()
    assert [x["id"] for x in listed] == [a["approval_id"]] and listed[0]["status"] == "pending"
    assert c.post(f"/agent/approvals/{a['approval_id']}/approve", headers=auth("editor")).status_code == 403
    done = c.post(f"/agent/approvals/{a['approval_id']}/approve", headers=auth("owner")).json()
    assert done["status"] == "applied" and fake_go.contracts["notes"]["version"] == 1


@pytest.mark.parametrize("name", SDKS)
def test_a_provider_without_its_extra_gives_a_clear_message(no_sdks, name):
    s = Settings(provider=name, model="m", admin_token="t")
    with pytest.raises(MissingExtra) as e:
        build_provider(s)
    assert f"pip install 'iapi-agent[{name}]'" in str(e.value)


def test_serve_without_the_extra_exits_with_the_message(no_sdks, monkeypatch, tmp_path, capsys):
    from iapi_agent.cli import main
    monkeypatch.setenv("IAPI_ADMIN_TOKEN", "t")
    monkeypatch.setenv("IAPI_AGENT_PROVIDER", "anthropic")
    monkeypatch.setenv("IAPI_AGENT_DB", str(tmp_path / "agent.db"))
    monkeypatch.setenv("IAPI_AGENT_USERS_FILE", str(tmp_path / "users.json"))
    assert main(["serve"]) == 2
    assert "pip install 'iapi-agent[anthropic]'" in capsys.readouterr().err


DB = os.environ.get("IAPI_AGENT_IT_DATABASE_URL")


@pytest.mark.skipif(not DB and os.environ.get("IAPI_REQUIRE_DB") != "1", reason="IAPI_AGENT_IT_DATABASE_URL not set")
def test_mcp_then_approve_against_the_real_go_server(no_sdks, users, tmp_path):
    if not DB:
        raise RuntimeError("IAPI_AGENT_IT_DATABASE_URL is not set but IAPI_REQUIRE_DB=1")
    from goserver import GoServer
    srv = GoServer(DB).start()
    try:
        go = GoClient(srv.url, srv.token)
        ledger = Ledger(str(tmp_path / "agent.db"), scope=srv.url)
        c = TestClient(create_app(Settings(go_url=srv.url, admin_token=srv.token), go=go, users=users,
                                  ledger=Ledger(str(tmp_path / "agent.db"), scope=srv.url)))
        _, a = propose_over_mcp(go, ledger)
        assert go.contracts() == []  # nothing changes before the owner approves
        assert c.post(f"/agent/approvals/{a['approval_id']}/approve", headers=auth("owner")).json()["status"] == "applied"
        assert [x["version"] for x in go.contracts()] == [1]
        assert srv.data("POST", "/api/notes", {"title": "first"}).status_code == 201
    finally:
        srv.stop()
