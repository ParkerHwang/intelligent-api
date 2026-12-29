"""Two computers, joined by real iroh connections on loopback: each side has its own key and
endpoint, in one process and one home (share.json and link.json are different files). No relay and
no internet here; scripts/link-trial.sh is the whole thing with a relay."""

import asyncio
import json
import stat
from types import SimpleNamespace

import pytest
from mcp import Client
from test_tools import NOTES

from iapi_agent import cli, connection, link
from iapi_agent.approvals import Ledger
from iapi_agent.audit import Audit
from iapi_agent.auth import Role
from iapi_agent.connection import Backend, SetupProblem
from iapi_agent.link import Address, LinkedServer, LinkError, Sharer
from iapi_agent.mcp_server import ToolCalls, build
from iapi_agent.metrics import Metrics

iroh = pytest.importorskip("iroh")
ID = "ab" * 32


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    for k in ("IAPI_LINK_RELAY", "IAPI_AGENT_AUDIT_LOG"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(link, "public_relays", lambda: [])
    monkeypatch.setattr(link, "RELAY_SECONDS", 0.05)
    monkeypatch.setattr(link, "CONNECT_SECONDS", 5)
    return h


class There:
    """The computer with the server: what `iapi-agent share` runs, on a stand-in Go server."""

    def __init__(self, go):
        self.said, self.ledger, self.go = [], Ledger(), go
        self.answer = lambda user: Backend(go, user, self.ledger)
        self.audit = Audit(None)
        self.calls = ToolCalls(Metrics(), self.audit, event="link_tool")

    async def __aenter__(self):
        link._save(link.share_file(), {"format": 1, "key": link._new_key(), "peers": [], "code": None})
        self.endpoint = await link._bind(json.loads(link.share_file().read_text())["key"], None)
        self.address = await link._where(self.endpoint, None)
        self.sharer = Sharer("linux-box", lambda u: self.answer(u), self.calls, self.said.append)
        self.task = asyncio.ensure_future(self.sharer.run(self.endpoint))
        return self

    async def __aexit__(self, *_):
        self.task.cancel()
        await self.endpoint.close()

    def code(self):
        return link.new_code(self.address)


@pytest.fixture
def there(go_client):
    return There(go_client)


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 40))


async def join(there, said=None):
    assert await link.link(there.code(), name="mac-mini", say=(said if said is not None else []).append) == 0


# --- the code ----------------------------------------------------------------

def test_a_code_carries_the_address_and_notices_a_typing_mistake():
    a = Address(ID, "https://relay.example./")
    code = link.make_code(a, b"s" * 16, "linux-box")
    assert link.read_code(f"  {code[:40]}\n{code[40:]} ") == link.Code(a, (b"s" * 16).hex(), "linux-box")
    wrong = code[:50] + ("a" if code[50] != "a" else "b") + code[51:]
    for bad in (wrong, code[:-9], "", "iapi1", "iapi1!!", "x" * 5000):
        with pytest.raises(LinkError, match="not a whole link code"):
            link.read_code(bad)


def test_a_code_works_once_for_ten_minutes_and_only_five_guesses():
    link._save(link.share_file(), {"format": 1, "key": link._new_key(), "peers": [], "code": None})
    a = Address(ID, "https://relay.example./")

    def secret(now=None):
        return link.read_code(link.new_code(a, now=now)).secret
    s = secret()
    assert s not in link.share_file().read_text()  # only its hash is kept
    assert stat.S_IMODE(link.share_file().stat().st_mode) == 0o600
    assert link.redeem(s, "p1", "My Mac.local").name == "My-Mac"
    assert link.redeem(s, "p2", "thief") is None
    assert link.redeem(s, "p1", "again").name == "My-Mac"  # its answer was lost; it is linked already
    old = secret(now=1000.0)
    assert link.redeem(old, "p2", "x", now=1000.0 + link.CODE_SECONDS) is None
    s = secret()
    first = secret()
    assert link.redeem(s, "p2", "x") is None  # replaced by a newer code
    for _ in range(4):
        link.redeem("0" * 32, "p2", "x")
    assert link.redeem(first, "p2", "x") is None
    assert link.redeem(secret(), "p2", "My Mac").name == "My-Mac-2"  # approvals belong to a name


def test_only_an_https_relay_is_accepted():
    assert link.own_relay({}) is None and link.own_relay({"IAPI_LINK_RELAY": "https://r.example"}) == "https://r.example"
    with pytest.raises(LinkError):
        link.own_relay({"IAPI_LINK_RELAY": "http://r.example"})


# --- linked ------------------------------------------------------------------

def test_the_plugins_tools_run_on_the_linked_computer_as_an_editor(there):
    async def flow():
        async with there:
            said = []
            await join(there, said)
            assert "linux-box" in said[0] and "it works" in said[1] and "directly" in said[1]
            far = LinkedServer()
            local = build(lambda: pytest.fail("this computer's own server was asked"), Metrics(), Audit(None), elsewhere=far)
            async with Client(local, raise_exceptions=True) as c:
                async def call(name, args={}):
                    r = await c.call_tool(name, args)
                    return r.is_error, json.loads(r.content[0].text)
                tools = {t.name: t for t in (await c.list_tools()).tools}
                assert len(tools) == 4 and "approval list on linux-box" in tools["request_apply"].description
                bad, p = await call("propose_change", NOTES)
                assert not bad and "approval list on linux-box" in p["next_step"] and "linux-box" in p["where"]
                bad, a = await call("request_apply", {"proposal_id": p["id"], "summary": "notes"})
                assert not bad and a["status"] == "pending_owner_approval"
                assert (await call("list_contracts")) == (False, [])  # nothing was applied
                for name in ("approve", "apply", "pair", "leave"):
                    assert (await call(name))[1]["error"] == "unknown_tool"
            await far.close()
            [waiting] = there.ledger.list()
            assert waiting["requested_by"] == "mac-mini (linked)" and waiting["status"] == "pending"
            assert {e["role"] for e in there.audit.events} == {"editor"}
    run(flow())


def test_the_file_cannot_make_a_linked_computer_an_owner():
    [p] = link.peers({"peers": [{"id": ID, "name": "x", "role": "owner"}]})
    assert p.user.role is Role.editor


def test_a_computer_that_is_not_linked_gets_nothing(there):
    async def flow():
        async with there:
            me = await link._bind(link._new_key(), None)
            conn = await me.connect(there.address.iroh(), link.ALPN)
            for r in ({"op": "ping"}, {"op": "call", "id": "12345678", "tool": "list_contracts", "args": {}}, {"op": "leave"}):
                assert await link._ask(conn, r, 5) == {"ok": False, "refused": "not_linked"}
            assert (await link._ask(conn, {"op": "pair", "secret": "0" * 32, "name": "x"}, 5))["refused"] == "code"
            assert there.audit.events == []
            # Another protocol name is refused in the handshake.
            with pytest.raises(iroh.IrohError):
                await me.connect(there.address.iroh(), b"other/1")
            await me.close()
    run(flow())


def test_a_stranger_may_not_stay(there, monkeypatch):
    monkeypatch.setattr(link, "STRANGER_SECONDS", 0.3)

    async def flow():
        async with there:
            me = await link._bind(link._new_key(), None)
            conn = await me.connect(there.address.iroh(), link.ALPN)
            await asyncio.wait_for(conn.closed(), 3)
            for _ in range(50):
                if there.sharer._open == 0:
                    break
                await asyncio.sleep(0.02)
            assert there.sharer._open == there.sharer._strangers == 0
            await me.close()
    run(flow())


def test_another_computer_at_the_same_address_is_not_believed(there):
    async def flow():
        async with there:
            await join(there)
            d = json.loads(link.link_file().read_text())
            d["server"]["id"] = str(iroh.SecretKey.generate().public())
            link._save(link.link_file(), d)
            far = LinkedServer()
            out = await far.call("propose_change", NOTES)
            assert out.error_kind == "other_computer_unreachable" and "nothing was done" in out.content
            await far.close()
    run(flow())


def test_removing_a_computer_counts_from_its_next_call(there):
    async def flow():
        async with there:
            await join(there)
            far = LinkedServer()
            assert (await far.call("list_contracts", {})).ok
            assert link.unshare("mac-mini", lambda s: None) == 0
            out = await far.call("list_contracts", {})
            assert out.error_kind == "not_linked" and "share --new-code" in out.content
            await far.close()
            assert link.unshare("mac-mini", lambda s: None) == 2
    run(flow())


def test_a_lost_answer_does_not_make_a_second_proposal(there, monkeypatch):
    real, lost = link._ask, []

    async def loses_one(conn, request, seconds):
        reply = await real(conn, request, seconds)
        if request.get("tool") == "propose_change" and not lost:
            lost.append(reply)
            raise link.Broken("cut")
        return reply

    async def flow():
        async with there:
            await join(there)
            monkeypatch.setattr(link, "_ask", loses_one)
            far = LinkedServer()
            out = await far.call("propose_change", NOTES)
            await far.close()
            assert out.ok and lost and json.loads(out.content)["id"] == json.loads(lost[0]["content"])["id"] == 1
            assert [e["tool"] for e in there.audit.events].count("propose_change") == 1
    run(flow())


def test_when_no_answer_ever_comes_it_does_not_claim_that_nothing_happened(there, monkeypatch):
    async def cut(conn, request, seconds):
        raise link.Broken("cut")

    async def flow():
        async with there:
            await join(there)
            monkeypatch.setattr(link, "_ask", cut)
            far = LinkedServer()
            out = await far.call("propose_change", NOTES)
            await far.close()
            assert out.error_kind == "answer_lost" and "may have run" in out.content and "Nothing was applied" in out.content
    run(flow())


def test_bad_requests_are_refused_and_the_link_goes_on(there):
    async def flow():
        async with there:
            await join(there)
            saved = link.saved_link()
            me = await link._bind(saved.key, None)
            conn = await me.connect(saved.server.iroh(), link.ALPN)
            for r in ([], {}, {"op": "apply"}, {"op": "call", "id": 1, "tool": "x", "args": {}},
                      {"op": "call", "id": "12345678", "tool": "list_contracts", "args": []}):
                assert (await link._ask(conn, r, 5))["refused"] == "bad_request"
            with pytest.raises(link.Broken):
                await link._ask(conn, {"op": "ping", "x": "x" * link.MAX_REQUEST}, 5)
            assert (await link._ask(conn, {"op": "ping"}, 5))["ok"]
            await me.close()
    run(flow())


def test_a_problem_on_the_server_reaches_the_person_with_where_to_fix_it(there):
    def crash(user):
        raise RuntimeError("secret detail")

    async def flow():
        async with there:
            await join(there)
            far = LinkedServer()
            there.answer = lambda u: SetupProblem("server_never_started", "not started on this computer yet", "Start it")
            d = json.loads((await far.call("list_contracts", {})).content)
            assert d["error"] == "server_never_started" and "on linux-box" in d["message"] and "linux-box" in d["where"]
            there.answer = crash
            out = await far.call("list_contracts", {})
            assert out.error_kind == "internal_error" and "secret detail" not in out.content
            await far.close()
    run(flow())


def test_unlink_tells_the_other_computer_and_the_plugin_goes_back(there):
    async def flow():
        async with there:
            await join(there)
            assert LinkedServer().name() == "linux-box"
            said = []
            assert await link.unlink(said.append) == 0
            assert len(said) == 1 and link.peers(link._load(link.share_file())) == []
            assert LinkedServer().name() is None and not link.link_file().exists()
    run(flow())


def test_a_refused_code_changes_nothing_here(there):
    async def flow():
        async with there:
            used = there.code()
            there.code()
            with pytest.raises(LinkError, match="did not accept this code"):
                await link.link(used)
            assert not link.link_file().exists()
            assert not connection.program_link().exists()
    run(flow())


def test_the_server_is_found_at_another_relay_after_it_moved(monkeypatch):
    """The saved relay does not know it (any more): the others are asked, and the one that worked is kept."""
    saved = Address(ID, "https://a.example/")
    monkeypatch.setattr(link, "public_relays", lambda: ["https://a.example/", "https://b.example/"])
    monkeypatch.setattr(link, "OTHER_RELAYS_AFTER", 0.05)
    monkeypatch.setattr(Address, "iroh", lambda self: self.relay)
    link._save(link.link_file(), {"format": 1, "key": "11" * 32, "server": saved.to_json(), "server_name": "x"})

    class Endpoint:
        async def connect(self, relay, alpn):
            if relay == "https://a.example/":
                await asyncio.sleep(30)
            return "connected"

    async def flow():
        far = LinkedServer()
        far._endpoint, far._link = Endpoint(), link.saved_link()
        assert await far._dial(far._link) == "connected"
        assert link.saved_link().server.relay == "https://b.example/" and far._link == link.saved_link()
    run(flow())


# --- the commands ------------------------------------------------------------

def test_share_prints_one_code_and_a_second_window_can_add_another():
    async def flow():
        said, more = [], []
        first = asyncio.ensure_future(link.share({}, name="linux-box", minutes=0.05, same_network=True, say=said.append))
        while not any("iapi1" in s for s in said):
            await asyncio.sleep(0.02)
        assert await link.share({}, want_code=True, say=more.append) == 0
        assert any("iapi1" in s for s in more)
        more.clear()
        assert await link.share({}, say=more.append) == 0 and "already sharing" in more[0]
        assert await first == 0
        assert "kept" in said[-1]
    run(flow())


def test_share_gives_no_code_when_no_relay_answers():
    """A code would look fine and then fail on the other computer."""
    said = []
    assert run(link.share({}, say=said.append)) == 1
    assert "no relay answered" in said[0] and "proxy" not in said[0] and not any("iapi1" in s for s in said)
    assert json.loads(link.share_file().read_text())["code"] is None
    said.clear()
    assert run(link.share({"HTTPS_PROXY": "http://user:secret@127.0.0.1:1"}, say=said.append)) == 1
    assert "HTTPS_PROXY" in said[0] and "secret" not in said[0]


def test_share_with_linked_computers_keeps_trying_when_no_relay_answers():
    link._save(link.share_file(), {"format": 1, "key": link._new_key(), "peers": [{"id": ID, "name": "mac-mini"}], "code": None})
    said = []
    assert run(link.share({}, minutes=0.01, say=said.append)) == 0
    assert "keeps trying" in said[1] and not any("iapi1" in s for s in said)


def test_the_link_commands_answer_plainly_when_there_is_nothing(capsys, monkeypatch):
    assert cli.main(["link"]) == 1 and "not linked" in capsys.readouterr().out
    assert cli.main(["unlink"]) == 0 and "was not linked" in capsys.readouterr().out
    assert cli.main(["unshare"]) == 0 and "none" in capsys.readouterr().out
    # A coding agent's shell is not a person at a terminal.
    assert cli.main(["link", "nonsense"]) == 2 and "for a person" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    assert cli.main(["link", "nonsense"]) == 2 and "not a whole link code" in capsys.readouterr().err
    link.link_file().parent.mkdir(exist_ok=True)
    link.link_file().write_text("broken")
    assert cli.main(["link"]) == 2 and "cannot be read" in capsys.readouterr().err
