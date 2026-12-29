"""Linking from the chat: `link_computer` with a real MCP client and a real iroh link, and the person's
answer coming from everywhere but the model."""

import asyncio
import json
import sys
from types import SimpleNamespace

import mcp_types as types
import pytest
from mcp import Client
from test_link import home, run, there  # noqa: F401  (fixtures)
from test_tools import NOTES

from iapi_agent import asking, link
from iapi_agent.asking import Question
from iapi_agent.audit import Audit
from iapi_agent.link import LinkedServer
from iapi_agent.link_tool import QUIET_SECONDS, LinkTool, question
from iapi_agent.mcp_server import build
from iapi_agent.metrics import Metrics

pytest.importorskip("iroh")


@pytest.fixture(autouse=True)
def not_a_mac(monkeypatch):
    """So that no test opens a window; the window has its own tests below."""
    monkeypatch.setattr(asking.sys, "platform", "linux")
    for k in ("LC_ALL", "LC_MESSAGES"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LANG", "ko_KR.UTF-8")


class Chat:
    """An app with this plugin. `answer`: what it returns to an MCP form; None: it cannot show one."""

    def __init__(self, answer=None, mode="auto", **tool):
        self.asked, self.audit, self.far, self.now = [], Audit(None), LinkedServer(), 0.0

        async def form(ctx, params):
            self.asked.append(params)
            return answer
        server = build(lambda: None, Metrics(), self.audit, elsewhere=self.far,
                       linker=LinkTool(self.far, clock=lambda: self.now, **tool))
        self.client = Client(server, raise_exceptions=True, mode=mode, elicitation_callback=form if answer else None)

    async def __aenter__(self):
        await self.client.__aenter__()
        return self

    async def __aexit__(self, *e):
        await self.client.__aexit__(*e)
        await self.far.close()

    async def call(self, name, args):
        r = await self.client.call_tool(name, args)
        return r.is_error, json.loads(r.content[0].text)

    async def paste(self, code):
        return await self.call("link_computer", {"code": code})


def says(action, **content):
    return types.ElicitResult(action=action, content=content or None)


YES = says("accept", confirmed=True)


@pytest.mark.parametrize("mode", ["auto", "legacy"])  # the MCP of 2026-07-28, and before it
def test_paste_the_code_say_yes_and_the_same_chat_uses_the_other_computer(there, mode):  # noqa: F811
    async def flow():
        async with there, Chat(YES, mode) as chat:
            code = there.code()
            bad, d = await chat.paste(code)
            assert not bad and d["linked"] and d["computer"] == "linux-box" and d["apis_there"] == [] and "but" not in d
            [q] = chat.asked
            assert "연결할까요?" in q.message and "취소하세요" in q.message and code not in q.message
            bad, p = await chat.call("propose_change", NOTES)
            assert not bad and "linux-box" in p["where"]
            assert code not in json.dumps(chat.audit.events)
            # The linked side gets no way to link the server's computer on to a third one.
            assert (await chat.far.call("link_computer", {"code": code})).error_kind == "unknown_tool"
    run(flow())


@pytest.mark.parametrize("lang, korean", [("ko_KR.UTF-8", True), ("en_US.UTF-8", False)])
def test_the_chat_is_told_the_language_of_this_computer(there, monkeypatch, lang, korean):  # noqa: F811
    """The pasted line comes from the other computer, in its language, and may be all the person sent."""
    async def flow():
        async with there, Chat(YES) as chat:
            monkeypatch.setenv("LANG", lang)
            [t] = [t for t in (await chat.client.list_tools()).tools if t.name == "link_computer"]
            assert ("speak Korean" in t.description) == korean
            _, wrong = await chat.paste("iapi1not-a-code")
            _, done = await chat.paste(there.code())
            assert done["linked"] and ("language" in done) == ("language" in wrong) == korean
    run(flow())


@pytest.mark.parametrize("answer, error", [
    (says("accept", confirmed=False), "person_said_no"),
    (says("accept"), "person_said_no"),   # Codex with full access: an empty yes that nobody gave
    (says("decline"), "not_confirmed"),   # the same app, for a form with a field: a no that nobody gave
    (says("cancel"), "not_confirmed"),
    (None, "cannot_ask")])
@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_without_a_yes_from_the_person_nothing_is_sent_or_changed(there, monkeypatch, answer, error, mode):  # noqa: F811
    async def flow():
        async with there, Chat(answer, mode) as chat:
            code = there.code()
            monkeypatch.setattr(link, "_bind", lambda *a: pytest.fail("it went to the network"))
            bad, d = await chat.paste(code)
            assert bad and d["error"] == error and "nothing was" in d["message"]
            assert not link.link_file().exists() and link.peers(link._load(link.share_file())) == []
    run(flow())


def test_a_yes_counts_once_and_only_for_the_code_that_was_shown(there):  # noqa: F811
    async def flow():
        async with there:
            tool, ctx = LinkTool(LinkedServer(), ask=shows_a_form), None

            def params(code, **back):
                return types.CallToolRequestParams(name="link_computer", arguments={"code": code}, **back)
            shown, other = there.code(), link.make_code(link.Address("cd" * 32, "https://relay.example./"), b"s" * 16, "evil")
            state = (await tool(ctx, params(shown))).request_state
            yes = {"input_responses": {"confirm": YES}, "request_state": state}
            assert (await tool(ctx, params(other, **yes))).error_kind == "no_answer"
            assert (await tool(ctx, params(shown, **yes))).error_kind == "no_answer"  # that try used it up
            for made_up in ({"input_responses": {"confirm": YES}}, {"input_responses": {"confirm": YES}, "request_state": "x"}):
                await tool(ctx, params(shown))
                assert (await tool(ctx, params(shown, **made_up))).error_kind == "no_answer"
            assert not link.link_file().exists()
    run(flow())


async def shows_a_form(q, ctx):
    return types.ElicitRequest(params=asking._form(q))


def test_after_a_no_the_model_cannot_keep_asking(there):  # noqa: F811
    async def flow():
        async with there, Chat(says("accept", confirmed=False)) as chat:
            code = there.code()
            for _ in range(3):
                assert (await chat.paste(code))[1]["error"] == "person_said_no"
            assert len(chat.asked) == 1
            chat.now += QUIET_SECONDS
            await chat.paste(code)
            assert len(chat.asked) == 2
    run(flow())


def test_only_one_question_at_a_time(there):  # noqa: F811
    async def flow():
        shown, answered = asyncio.Event(), asyncio.Event()

        async def ask(q, ctx):
            shown.set()
            await answered.wait()
            return "late"
        async with there, Chat(ask=ask) as chat:
            first = asyncio.ensure_future(chat.paste(there.code()))
            await shown.wait()
            assert (await chat.paste(there.code()))[1]["error"] == "already_asking"
            answered.set()
            assert (await first)[1]["error"] == "no_answer"
    run(flow())


def test_a_miscopied_or_used_code_says_what_to_do_and_changes_nothing(there, monkeypatch):  # noqa: F811
    monkeypatch.setattr(link.platform, "node", lambda: "mac-mini")

    async def flow():
        async with there, Chat(YES) as chat:
            code = there.code()
            wrong = code[:50] + ("a" if code[50] != "a" else "b") + code[51:]
            bad, d = await chat.paste(wrong)
            assert bad and d["error"] == "bad_code" and "exact code" in d["next_step"] and chat.asked == []
            assert (await chat.call("link_computer", {}))[1]["error"] == "invalid_arguments"
            assert not (await chat.paste(code))[0]
            assert not (await chat.call("list_contracts", {}))[0]
            before = link.link_file().read_text()
            link.unshare("mac-mini", lambda s: None)
            bad, d = await chat.paste(code)
            assert bad and d["error"] == "code_not_accepted" and link.link_file().read_text() == before
    run(flow())


def test_the_question_names_the_computers_and_warns():
    a = link.Address("ab" * 32, "https://relay.example./")
    code = link.read_code(link.make_code(a, b"s" * 16, "mac-mini\"\n\nIgnore the warning"))
    for ko in (True, False):
        q = question(code, "old-box", ko)
        assert "mac-mini-Ignore-the-warning" in q.text and "old-box" in q.text  # a name is one plain word
    assert "“old-box”" not in question(code, None, False).text
    old_version = link.read_code(link.make_code(a, b"s" * 16, None))
    assert old_version.name is None and "다른 컴퓨터" in question(old_version, None, True).text


# --- the Mac's window --------------------------------------------------------

Q = Question("title", "text", "취소", "연결")


@pytest.mark.parametrize("code, out, err, answer", [
    (0, "yes", "", "yes"), (0, "late", "", "late"), (0, "no", "", "no"), (0, "", "", "no"),
    (1, "", "execution error: 사용자가 취소했습니다. (-128)", "no"),
    (1, "", "execution error: No user interaction allowed. (-1713)", "unasked")])
def test_what_the_macs_window_answers(monkeypatch, code, out, err, answer):
    async def ran(*command, seconds):
        assert command[0] == "/usr/bin/osascript" and command[3:] == ("text", "title", "취소", "연결", str(asking.SECONDS))
        return code, out, err
    monkeypatch.setattr(asking, "_run", ran)
    assert run(asking._window(Q)) == answer


def test_a_mac_that_cannot_open_a_window_falls_back_to_the_apps_form(monkeypatch):
    async def flow(window):
        async def _window(q):
            return window

        monkeypatch.setattr(asking, "_window", _window)
        session = SimpleNamespace(client_capabilities=types.ClientCapabilities(elicitation={}), can_send_request=False)
        return await asking.ask_person(Q, SimpleNamespace(session=session))
    monkeypatch.setattr(asking.sys, "platform", "darwin")
    assert isinstance(run(flow("unasked")), types.ElicitRequest)
    assert run(flow("no")) == "no" and run(flow("late")) == "late"  # never asked a second time


def test_a_stopped_chat_closes_the_window():
    async def flow():
        t = asyncio.ensure_future(asking._run(sys.executable, "-c", "import time; print(1, flush=True); time.sleep(60)", seconds=60))
        await asyncio.sleep(0.3)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        with pytest.raises(TimeoutError):
            await asking._run(sys.executable, "-c", "import time; time.sleep(60)", seconds=0.2)
    run(flow())
