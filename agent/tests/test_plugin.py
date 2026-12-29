"""The bundled plugin: its files, the connection it uses, and what a person sees when something is not running."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import anyio
import pytest
from conftest import ADMIN_TOKEN
from fastapi.testclient import TestClient
from mcp import Client, StdioServerParameters
from test_tools import NOTES

from iapi_agent import cli, connection
from iapi_agent.app import create_app
from iapi_agent.approvals import Ledger
from iapi_agent.approve_cli import approve, describe
from iapi_agent.audit import Audit
from iapi_agent.auth import Role, UserStore, add_user, hash_key, remove_user
from iapi_agent.connection import PLUGIN_USER, Backend, SavedBackend, SetupProblem, connect, disconnect
from iapi_agent.goclient import GoClient, GoError
from iapi_agent.mcp_server import build, build_server
from iapi_agent.metrics import Metrics
from iapi_agent.tools import TELL_PERSON

REPO = Path(__file__).resolve().parents[2]
PLUGIN = REPO / "plugins" / "intelligent-api"
SETTINGS = ("IAPI_URL", "IAPI_TOKEN_FILE", "IAPI_ADMIN_TOKEN", "IAPI_AGENT_KEY", "IAPI_AGENT_USERS_FILE", "IAPI_AGENT_DB",
            "IAPI_AGENT_AUDIT_LOG", "IAPI_AGENT_APPROVAL_URL")


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    for k in SETTINGS:
        monkeypatch.delenv(k, raising=False)
    return h


@pytest.fixture
def said():
    return []


def users_file(home):
    return home / ".intelligent-api" / "agent-users.json"


def saved(home):
    return json.loads((home / ".intelligent-api" / "plugin-connection.json").read_text())


def token(home, value=ADMIN_TOKEN):
    p = home / ".intelligent-api" / "admin-token"
    p.parent.mkdir(exist_ok=True)
    p.write_text(value + "\n")


# --- the package -----------------------------------------------------------

def test_the_package_points_only_at_files_inside_itself():
    market = json.loads((REPO / ".agents/plugins/marketplace.json").read_text())
    entry = market["plugins"][0]
    assert (REPO / entry["source"]["path"]).resolve() == PLUGIN
    manifest, mcp = json.loads((PLUGIN / "plugin.json").read_text()), json.loads((PLUGIN / "mcp.json").read_text())
    assert entry["name"] == manifest["name"] == PLUGIN.name
    assert (PLUGIN / manifest["extensions"]["com.openai"]["onboardingSkill"]).is_file()
    server = mcp["mcpServers"]["intelligent-api"]
    assert server == {"type": "stdio", "command": "./bin/iapi-mcp"}  # nothing to fill in, no key, no env
    assert os.access(PLUGIN / server["command"], os.X_OK)
    for skill in (PLUGIN / "skills").iterdir():
        head = (skill / "SKILL.md").read_text().split("---")[1]
        assert f"name: {skill.name}\n" in head and "description: " in head
    # Codex 0.176+ offers a skill by name alone, so the name has to say what it is for.
    assert {s.name for s in (PLUGIN / "skills").iterdir()} == {"make-or-extend-backend-api", "setup"}
    for f in PLUGIN.rglob("*"):
        assert not f.is_symlink() and (f.is_dir() or not re.search(r"iak_[\w-]{20,}", f.read_text()))  # no real key


def test_the_first_lines_of_the_server_instructions_say_what_the_tools_are_for():
    """Codex shows a model only about the first 240 characters before it opens a tool."""
    from iapi_agent.mcp_server import INSTRUCTIONS
    assert "asks for a backend API" in INSTRUCTIONS[:120] and "propose_change" in INSTRUCTIONS[:240]


def test_the_setup_skill_and_the_readme_give_the_same_commands():
    skill, readme = (PLUGIN / "skills/setup/SKILL.md").read_text(), (REPO / "README.md").read_text()
    for line in ("eval \"$(./scripts/local-postgres.sh | grep ^export)\"", "go run ./cmd/intelligent-api",
                 "iapi-agent add-user me owner", "iapi-agent connect-plugin", "~/.intelligent-api/bin/iapi-agent serve",
                 "~/.intelligent-api/bin/iapi-agent new-key me",
                 "Start it again after a restart"):
        assert line in skill and line in readme, line


def test_people_are_told_to_use_codex_mode_before_they_ask():
    ui = json.loads((PLUGIN / "plugin.json").read_text())["extensions"]["com.openai"]["interface"]
    setup, readme = (PLUGIN / "skills/setup/SKILL.md").read_text(), (REPO / "README.md").read_text()
    assert "Codex mode" in ui["shortDescription"] and "Codex mode" in setup and "Switch the app to Codex mode" in readme


def test_the_launcher_says_what_to_do_when_this_computer_is_not_connected(home):
    out = subprocess.run([PLUGIN / "bin/iapi-mcp"], env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                         capture_output=True, text=True)
    assert out.returncode == 1 and out.stdout == "" and "iapi-agent connect-plugin" in out.stderr


# --- connect and disconnect ------------------------------------------------

def test_connect_makes_an_editor_key_and_never_prints_or_loosens_it(home, said):
    assert connect({}, said.append) == 0
    file, key = home / ".intelligent-api/plugin-connection.json", saved(home)["key"]
    user = UserStore.load(users_file(home)).authenticate(f"Bearer {key}")
    assert (user.name, user.role) == (PLUGIN_USER, Role.editor)
    assert stat.S_IMODE(file.stat().st_mode) == stat.S_IMODE(users_file(home).stat().st_mode) == 0o600
    assert key not in "\n".join(said) and key not in users_file(home).read_text()
    link = home / ".intelligent-api/bin/iapi-agent"
    assert link.is_symlink() and os.readlink(link) == str(Path(sys.executable).parent / "iapi-agent")
    assert any("start the Go server" in s for s in said) and any("add-user me owner" in s for s in said)

    # Again: same key, and no more hints once both are there.
    token(home)
    add_user(users_file(home), "me", Role.owner)
    said.clear()
    assert connect({}, said.append) == 0
    assert saved(home)["key"] == key and not any(s.startswith("next:") for s in said)


def test_connect_replaces_a_lost_or_revoked_key(home, said):
    connect({}, said.append)
    old = saved(home)["key"]
    connection.connection_file().write_text("not json")
    assert connect({}, said.append) == 0
    store = UserStore.load(users_file(home))
    assert store.authenticate(f"Bearer {old}") is None and store.authenticate(f"Bearer {saved(home)['key']}")
    remove_user(users_file(home), PLUGIN_USER)
    assert connect({}, said.append) == 0
    assert UserStore.load(users_file(home)).authenticate(f"Bearer {saved(home)['key']}").role is Role.editor


def test_connect_saves_the_settings_in_use_but_not_the_admin_token(home, said, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    env = {"IAPI_URL": "http://127.0.0.1:9999", "IAPI_AGENT_DB": "rel/agent.db", "IAPI_ADMIN_TOKEN": "very-secret",
           "IAPI_AGENT_USERS_FILE": str(tmp_path / "u.json"), "PATH": "/x"}
    assert connect(env, said.append) == 0
    assert saved(home)["env"] == {"IAPI_URL": "http://127.0.0.1:9999", "IAPI_AGENT_DB": str(tmp_path / "rel/agent.db"),
                                  "IAPI_AGENT_USERS_FILE": str(tmp_path / "u.json")}
    assert "very-secret" not in (home / ".intelligent-api/plugin-connection.json").read_text() + "\n".join(said)
    assert any("IAPI_ADMIN_TOKEN is set here, but it is not saved" in s for s in said)


@pytest.mark.parametrize("case", ["owner role", "remote url", "a file in the way"])
def test_connect_refuses_and_changes_nothing(home, said, case):
    env = {}
    if case == "owner role":
        add_user(users_file(home), PLUGIN_USER, Role.owner)
    elif case == "remote url":
        env = {"IAPI_URL": "http://10.0.0.5:8787"}
    else:
        link = home / ".intelligent-api/bin/iapi-agent"
        link.parent.mkdir(parents=True)
        link.write_text("mine")
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    assert connect(env, said.append) == 2 and "othing was changed" in said[-1]
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before


def test_disconnect_revokes_the_key_and_keeps_everything_else(home, said):
    connect({}, said.append)
    add_user(users_file(home), "me", Role.owner)
    key = saved(home)["key"]
    assert disconnect({}, said.append) == 0 and disconnect({}, said.append) == 0  # safe to run twice
    store = UserStore.load(users_file(home))
    assert store.authenticate(f"Bearer {key}") is None and store.named("me")
    assert sorted(p.name for p in (home / ".intelligent-api").rglob("*")) == ["agent-users.json", "bin"]


# --- what the tools answer when something is missing -------------------------

def test_every_setup_problem_has_a_next_step_and_clears_without_a_restart(home, said, fake_go, monkeypatch):
    monkeypatch.setattr(connection, "GoClient", lambda url, tok, *a: GoClient(url, tok, transport=fake_go.transport()))
    monkeypatch.setattr("iapi_agent.mcp_server.approval_server_answers", lambda url: False)
    m, audit = Metrics(), Audit(None)

    async def flow():
        async with Client(build(SavedBackend(), m, audit, program="/p/iapi-agent"), raise_exceptions=True) as c:
            async def call(name="list_contracts", args={}):
                r = await c.call_tool(name, args)
                return r.is_error, json.loads(r.content[0].text)

            async def problem(kind):
                bad, out = await call()
                assert bad and out["error"] == kind and out["next_step"].startswith(TELL_PERSON), out
                return out["next_step"]
            # The tools are offered from the start, so the chat need not be restarted after setup.
            assert len((await c.list_tools()).tools) == 4
            assert "connect-plugin" in await problem("not_connected")
            connect({}, said.append)
            assert "Go server" in await problem("server_never_started")
            token(home)
            assert (await call()) == (False, [])
            fake_go.fail.add("down")
            assert "PostgreSQL" in await problem("server_connection")
            fake_go.fail.clear()
            token(home, "another-token")
            assert "IAPI_ADMIN_TOKEN" in await problem("server_refused_token")
            token(home)
            _, p = await call("propose_change", NOTES)
            bad, a = await call("request_apply", {"proposal_id": p["id"], "summary": "notes"})
            assert not bad and a["approval_server_running"] is False
            assert "/p/iapi-agent serve" in a["how_the_person_approves"] and "/p/iapi-agent approve" in a["how_the_person_approves"]
            remove_user(users_file(home), PLUGIN_USER)
            assert "connect-plugin" in await problem("key_not_valid")
            assert (await call("propose_change", NOTES))[1]["error"] == "key_not_valid"
    anyio.run(flow)
    assert fake_go.contracts == {} and len(fake_go.proposals) == 1
    assert ADMIN_TOKEN not in json.dumps(audit.events)


def test_the_plugin_never_works_with_an_owner_key(home, said):
    connect({}, said.append)
    token(home)
    d = json.loads(users_file(home).read_text())
    d["users"][0]["role"] = "owner"
    users_file(home).write_text(json.dumps(d))
    got = SavedBackend()()
    assert isinstance(got, SetupProblem) and got.kind == "owner_key_refused"


def test_a_lowered_role_is_kept_when_connecting_again(home, said):
    connect({}, said.append)
    token(home)
    d = json.loads(users_file(home).read_text())
    d["users"][0]["role"] = "viewer"
    users_file(home).write_text(json.dumps(d))
    connect({}, said.append)
    got = SavedBackend()()
    assert isinstance(got, Backend) and got.user.role is Role.viewer


def test_a_stopped_database_is_named_as_such(go_client, monkeypatch):
    def stopped(*a, **kw):
        raise GoError(503, "the server cannot reach its PostgreSQL database", "database_unavailable")
    monkeypatch.setattr(go_client, "contracts", stopped)

    async def flow():
        from conftest import EDITOR
        async with Client(build_server(go_client, EDITOR, Ledger(), Metrics(), Audit(None))) as c:
            return json.loads((await c.call_tool("list_contracts", {})).content[0].text)
    out = anyio.run(flow)
    assert out["error"] == "database_unavailable" and "Start it in Terminal" in out["next_step"]


# --- iapi-agent approve ------------------------------------------------------

OWNER_KEY, EDITOR_KEY = "iak_owner-key", "iak_editor-key"


class Person:
    """Answers the prompts, and keeps what was printed."""

    def __init__(self, http, *answers, key=OWNER_KEY):
        self.lines, self.answers, self.http = [], list(answers), http
        self.keys = [key] if isinstance(key, str) else list(key)

    def run(self, wanted=None, owners=("me",)):
        return approve("http://127.0.0.1:8790", "http://127.0.0.1:8787", wanted, owners=list(owners), program="/p/iapi-agent",
                       say=self.lines.append, ask=lambda q: self.answers.pop(0), ask_key=lambda q: self.keys.pop(0),
                       http=self.http, interactive=True)

    @property
    def text(self):
        return "\n".join(self.lines)


@pytest.fixture
def desk(settings, go_client):
    """The approval server, and a way to put a change in its list."""
    from conftest import EDITOR
    from iapi_agent.tools import ToolExecutor
    ledger = Ledger()
    users = UserStore([{"name": "me", "role": "owner", "key_sha256": hash_key(OWNER_KEY)},
                       {"name": "editor", "role": "editor", "key_sha256": hash_key(EDITOR_KEY)}])
    ex = ToolExecutor(go_client, EDITOR, ledger, Metrics(), "t")

    def wait_for(args, summary="notes"):
        p = json.loads(ex.run("propose_change", args).content)
        return json.loads(ex.run("request_apply", {"proposal_id": p["id"], "summary": summary}).content)["approval_id"]
    return TestClient(create_app(settings, go=go_client, users=users, ledger=ledger)), wait_for


def test_approve_shows_the_change_first_and_applies_only_on_yes(desk, fake_go):
    http, wait_for = desk
    aid = wait_for(NOTES)
    for answer in ("", "y", "sure"):  # only the whole word applies
        p = Person(http, answer)
        assert p.run() == 0 and "still waiting" in p.text and fake_go.contracts == {}
    p = Person(http, "yes")
    assert p.run() == 0 and fake_go.contracts["notes"]["version"] == 1
    assert f"#{aid}  make a new API notes (v1)" in p.text and "+ title: string, required" in p.text
    assert "http://127.0.0.1:8787/api/notes" in p.text
    assert Person(http).run() == 0  # nothing left

    due = {"resource": "notes", "fields": [{"name": "due", "type": "timestamp", "required": False, "default": None}]}
    wait_for(due)
    p = Person(http, "no")
    assert p.run() == 0 and "extend the API notes (v1 to v2)" in p.text and "+ due: timestamp" in p.text
    assert "      title: string" in p.text and "rejected" in p.text and fake_go.contracts["notes"]["version"] == 1


def test_approve_with_several_waiting_asks_which(desk, fake_go):
    http, wait_for = desk
    wait_for(NOTES)
    tags = wait_for({**NOTES, "resource": "tags"})
    p = Person(http, "99")
    assert p.run() == 0 and "nothing was changed" in p.text and fake_go.contracts == {}
    assert Person(http, str(tags), "yes").run() == 0 and list(fake_go.contracts) == ["tags"]
    p = Person(http)
    assert p.run(wanted=tags) == 0 and f"with number {tags}" in p.text


def test_approve_needs_an_owner_key_and_a_terminal(desk, fake_go):
    http, wait_for = desk
    wait_for(NOTES)
    p = Person(http, "yes", key=EDITOR_KEY)  # sees its own request, cannot approve it
    assert p.run() == 1 and "may not approve" in p.text and fake_go.contracts == {}
    lines = []
    assert approve("http://127.0.0.1:8790", "", say=lines.append, http=http, interactive=False) == 2
    assert fake_go.contracts == {} and http.get("/agent/approvals", headers={"Authorization": f"Bearer {OWNER_KEY}"}).json()[0]["status"] == "pending"


def test_a_password_typed_as_the_owner_key_is_explained_and_never_sent(desk, fake_go):
    http, wait_for = desk
    wait_for(NOTES)
    sent = []
    http.event_hooks["request"].append(lambda r: sent.append(r.headers.get("authorization")))
    # Before anything is typed, the prompt says which key it means and which passwords it does not.
    p = Person(http, key=["my-mac-password", "iak_mistyped", ""])
    assert p.run() == 1 and fake_go.contracts == {}
    assert "iapi-agent add-user" in p.lines[0] and "iak_" in p.lines[0] and "not your computer's password" in p.lines[1]
    assert "was not sent" in p.text and "does not know that key" in p.text
    assert "/p/iapi-agent new-key me" in p.text and "still waiting" in p.lines[-1]
    assert sent == [None, "Bearer iak_mistyped"]  # the health check, then the one real try
    assert "my-mac-password" not in p.text
    # A second try with the right key goes on as usual.
    assert Person(http, "yes", key=["my-mac-password", OWNER_KEY]).run() == 0 and "notes" in fake_go.contracts
    p = Person(http, key="")
    assert p.run(owners=[]) == 1 and "add-user me owner" in p.text
    p = Person(http, key=["a", "b", "c", "d"])
    assert p.run() == 1 and p.keys == ["d"]  # three tries


def test_a_lost_owner_key_is_replaced_without_a_restart(home, monkeypatch, capsys, go_client):
    from iapi_agent.config import Settings
    lost = add_user(users_file(home), "me", Role.owner)
    connect({}, lambda s: None)
    token(home)
    plugin_key = saved(home)["key"]
    http = TestClient(create_app(Settings.from_env({}), go=go_client))  # already running

    def status(key):
        return http.get("/agent/approvals", headers={"Authorization": f"Bearer {key}"}).status_code
    assert status(lost) == 200
    typed = ["", "yes"]
    monkeypatch.setattr("builtins.input", lambda q: typed.pop(0))
    before = users_file(home).read_text()
    assert cli.main(["new-key", "me"]) == 2  # no terminal, as when an agent runs it
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    assert cli.main(["new-key", "me"]) == 0 and users_file(home).read_text() == before  # Enter leaves it
    capsys.readouterr()
    assert cli.main(["new-key", "me"]) == 0
    out = capsys.readouterr().out
    new = out.split("keep it private): ")[1].strip()
    assert "Save the key below now" in out and "~/.intelligent-api/bin/iapi-agent new-key me" in out
    assert (status(lost), status(new)) == (401, 200)
    assert UserStore.load(users_file(home)).named("me").role is Role.owner
    assert stat.S_IMODE(users_file(home).stat().st_mode) == 0o600
    # Not for the plugin's own key, and not for a name that does not exist.
    assert cli.main(["new-key", PLUGIN_USER]) == 2 and cli.main(["new-key", "nobody"]) == 2
    assert "connect-plugin" in capsys.readouterr().err
    assert UserStore.load(users_file(home)).authenticate(f"Bearer {plugin_key}")


def test_approve_says_when_the_approval_server_is_not_running(capsys):
    lines = []
    assert approve("http://127.0.0.1:1", "", say=lines.append, interactive=True) == 1
    assert "iapi-agent serve" in lines[0]


def test_text_from_an_agent_cannot_drive_the_terminal():
    a = {"id": 1, "resource": "notes", "requested_by": "codex", "summary": "ok\x1b[2J\r\nAPPLIED\u202e",
         "change": {"proposed": {"version": 1, "fields": [{"name": "t", "type": "string", "default": "\x1b]0;x\x07"}]}}}
    out = describe(a)
    assert len(out) == 3 and all(line.isprintable() for line in out)


def test_approve_uses_the_saved_addresses_in_a_plain_terminal(home, monkeypatch):
    seen = []
    monkeypatch.setattr("iapi_agent.approve_cli.approve", lambda *a, **kw: seen.append(a) or 0)
    assert cli.main(["approve"]) == 0
    connect({"IAPI_URL": "http://127.0.0.1:9001", "IAPI_AGENT_APPROVAL_URL": "http://127.0.0.1:9002"}, lambda s: None)
    assert cli.main(["approve", "3"]) == 0
    assert seen == [("http://127.0.0.1:8790", "http://127.0.0.1:8787", None),
                    ("http://127.0.0.1:9002", "http://127.0.0.1:9001", 3)]


# --- as an app starts it -------------------------------------------------------

def installed_copy(tmp_path) -> Path:
    """The app runs a copy of the plugin from its own cache folder."""
    return Path(shutil.copytree(PLUGIN, tmp_path / "cache" / "intelligent-api"))


DB = os.environ.get("IAPI_AGENT_IT_DATABASE_URL")


@pytest.mark.skipif(not DB and os.environ.get("IAPI_REQUIRE_DB") != "1", reason="IAPI_AGENT_IT_DATABASE_URL not set")
def test_installed_copy_proposes_and_the_person_approves_against_the_real_go_server(home, tmp_path):
    if not DB:
        raise RuntimeError("IAPI_AGENT_IT_DATABASE_URL is not set but IAPI_REQUIRE_DB=1")
    from goserver import GoServer
    srv = GoServer(DB).start()
    try:
        connect({"IAPI_URL": srv.url}, lambda s: None)
        token(home, srv.token)
        owner = add_user(users_file(home), "me", Role.owner)
        # No PATH to the program, no key and no settings: only a home folder.
        params = StdioServerParameters(command=str(installed_copy(tmp_path) / "bin/iapi-mcp"), args=[],
                                       env={"HOME": str(home), "PATH": "/usr/bin:/bin"})

        async def flow():
            async with Client(params) as c:
                p = json.loads((await c.call_tool("propose_change", NOTES)).content[0].text)
                return json.loads((await c.call_tool("request_apply", {"proposal_id": p["id"], "summary": "notes"})).content[0].text)
        a = anyio.run(flow)
        go = GoClient(srv.url, srv.token)
        assert a["status"] == "pending_owner_approval" and go.contracts() == []
        from iapi_agent.config import Settings
        http = TestClient(create_app(Settings.from_env({"IAPI_URL": srv.url})))
        assert Person(http, "yes", key=owner).run() == 0
        assert [c["resource"] for c in go.contracts()] == ["notes"]
        assert srv.data("POST", "/api/notes", {"title": "first"}).status_code == 201
    finally:
        srv.stop()


CODEX = os.environ.get("IAPI_CODEX_BIN")


@pytest.mark.skipif(not CODEX, reason="IAPI_CODEX_BIN not set")
def test_real_codex_installs_the_plugin_and_lists_its_tools(home, tmp_path):
    """The official Codex program, signed out: no account and no model call. It installs the plugin
    from this repo's marketplace file, starts it the way it starts any plugin, and reads its tools."""
    connect({}, lambda s: None)
    env = {"HOME": str(home), "CODEX_HOME": str(home / ".codex"), "PATH": os.environ["PATH"]}
    (home / ".codex").mkdir()
    for args in (["marketplace", "add", str(REPO)], ["add", "intelligent-api@intelligent-api"]):
        subprocess.run([CODEX, "plugin", *args], env=env, check=True, capture_output=True, cwd=tmp_path, timeout=60)
    p = subprocess.Popen([CODEX, "app-server"], env=env, cwd=tmp_path, text=True, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        def call(i, method, params):
            p.stdin.write(json.dumps({"id": i, "method": method, "params": params}) + "\n")
            p.stdin.flush()
            for line in p.stdout:
                m = json.loads(line)
                if m.get("id") == i and "method" not in m:
                    return m["result"]
        call(1, "initialize", {"clientInfo": {"name": "iapi-test", "version": "0"}})
        p.stdin.write('{"method":"initialized"}\n')
        servers = {s["name"]: s for s in call(2, "mcpServerStatus/list", {})["data"]}
    finally:
        p.kill()
        p.wait()
    assert sorted(servers["intelligent-api"]["tools"]) == ["get_contract", "link_computer", "list_contracts",
                                                             "propose_change", "request_apply"]
