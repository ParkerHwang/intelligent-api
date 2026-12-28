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


@pytest.mark.parametrize("env,want", [
    ({}, None),
    ({"IAPI_AGENT_PROVIDER": "none", "IAPI_AGENT_MODEL": "m"}, None),
    ({"IAPI_AGENT_PROVIDER": "anthropic", "IAPI_AGENT_MODEL": "m"}, None),
    ({"IAPI_AGENT_MODEL": "claude-opus-5-6"}, "refuse"),
    ({"IAPI_AGENT_EFFORT": "high"}, "refuse"),
    ({"ANTHROPIC_API_KEY": "k"}, "warn"),
    ({"OPENAI_API_KEY": "k"}, "warn"),
])
def test_an_old_setup_that_relied_on_the_anthropic_default_is_told(env, want):
    from iapi_agent.config import provider_setup_problem
    got = provider_setup_problem(env)
    assert (got[0] if got else None) == want
    if got:
        assert "IAPI_AGENT_PROVIDER=anthropic" in got[1] and "IAPI_AGENT_PROVIDER=none" in got[1]


def _serve_env(monkeypatch, tmp_path, **extra):
    for k in ("IAPI_AGENT_PROVIDER", "IAPI_AGENT_MODEL", "IAPI_AGENT_EFFORT", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("IAPI_ADMIN_TOKEN", "t")
    monkeypatch.setenv("IAPI_AGENT_DB", str(tmp_path / "agent.db"))
    monkeypatch.setenv("IAPI_AGENT_USERS_FILE", str(tmp_path / "users.json"))
    for k, v in extra.items():
        monkeypatch.setenv(k, v)


def test_serve_refuses_a_model_setting_without_a_provider(monkeypatch, tmp_path, capsys):
    from iapi_agent.cli import main
    _serve_env(monkeypatch, tmp_path, IAPI_AGENT_MODEL="claude-opus-5-6")
    assert main(["serve"]) == 2
    assert "no longer defaults to anthropic" in capsys.readouterr().err


def test_serve_warns_about_a_key_alone_and_starts_without_a_loop(no_sdks, monkeypatch, tmp_path, capsys):
    import uvicorn

    from iapi_agent.cli import main
    _serve_env(monkeypatch, tmp_path, ANTHROPIC_API_KEY="not-a-real-key")
    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(app))
    assert main(["serve"]) == 0 and len(started) == 1
    assert "no model loop runs here" in capsys.readouterr().err
    assert TestClient(started[0]).get("/healthz").json()["provider"] == "none"


DB = os.environ.get("IAPI_AGENT_IT_DATABASE_URL")


@pytest.mark.skipif(not DB and os.environ.get("IAPI_REQUIRE_DB") != "1", reason="IAPI_AGENT_IT_DATABASE_URL not set")
def test_mcp_subprocess_then_approve_against_the_real_go_server(no_sdks, tmp_path):
    """`iapi-agent mcp` as a real stdio subprocess (as an MCP client starts it), then the owner
    approves over HTTP, against the real Go server."""
    if not DB:
        raise RuntimeError("IAPI_AGENT_IT_DATABASE_URL is not set but IAPI_REQUIRE_DB=1")
    import json

    from goserver import GoServer
    from mcp import StdioServerParameters

    from iapi_agent.auth import UserStore, add_user
    srv = GoServer(DB).start()
    try:
        users, db = tmp_path / "users.json", tmp_path / "agent.db"
        codex, owner = add_user(users, "codex", Role.editor), add_user(users, "me", Role.owner)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "IAPI_URL": srv.url,
               "IAPI_ADMIN_TOKEN": srv.token, "IAPI_AGENT_KEY": codex, "IAPI_AGENT_USERS_FILE": str(users),
               "IAPI_AGENT_DB": str(db)}
        params = StdioServerParameters(command=sys.executable, args=["-m", "iapi_agent.cli", "mcp"], env=env)

        async def flow():
            async with Client(params) as c:
                p = json.loads((await c.call_tool("propose_change", NOTES)).content[0].text)
                return json.loads((await c.call_tool("request_apply", {"proposal_id": p["id"], "summary": "notes"})).content[0].text)
        a = anyio.run(flow)
        go = GoClient(srv.url, srv.token)
        assert a["status"] == "pending_owner_approval" and go.contracts() == []  # nothing changes before approval
        c = TestClient(create_app(Settings(go_url=srv.url, admin_token=srv.token, ledger_path=str(db)), go=go,
                                  users=UserStore.load(users)))
        h = {"Authorization": f"Bearer {owner}"}
        assert c.post(f"/agent/approvals/{a['approval_id']}/approve", headers=h).json()["status"] == "applied"
        assert [x["version"] for x in go.contracts()] == [1]
        assert srv.data("POST", "/api/notes", {"title": "first"}).status_code == 201
    finally:
        srv.stop()
