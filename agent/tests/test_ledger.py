"""The approval record: shared between processes, survives restarts, one apply per approval."""

import os
import stat
import threading

from conftest import EDITOR
from test_tools import NOTES

from iapi_agent.approvals import Ledger, Tracked, apply_approved, reject
from iapi_agent.metrics import Metrics
from iapi_agent.tools import ToolExecutor


def test_survives_restart_and_is_shared(tmp_path, go_client):
    path = tmp_path / "agent.db"
    first = Ledger(path)
    ToolExecutor(go_client, EDITOR, first, Metrics(), "t").run("propose_change", NOTES)
    first.request(first.proposal(1), "editor", "notes")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    again = Ledger(path)  # a restart, or the MCP server process
    assert again.proposal(1).created_by == "editor"
    assert [a["status"] for a in again.list()] == ["pending"]


def test_one_open_approval_per_proposal(tmp_path):
    led = Ledger(tmp_path / "a.db")
    t = Tracked(7, "notes", "needs_confirmation", "editor")
    a1, c1 = led.request(t, "editor", "x")
    a2, c2 = led.request(t, "editor", "y")
    assert c1 and not c2 and a1.id == a2.id


def test_two_owners_approving_at_once_apply_once(tmp_path, go_client, fake_go):
    led, m = Ledger(tmp_path / "a.db"), Metrics()
    ToolExecutor(go_client, EDITOR, led, m, "t").run("propose_change", NOTES)
    a, _ = led.request(led.proposal(1), "editor", "notes")
    results, start = [], threading.Barrier(8)

    def press():
        start.wait()
        try:
            results.append(apply_approved(led, go_client, m, a.id, "owner").status)
        except Exception as e:  # the losers get a 409 ApprovalError
            results.append(type(e).__name__)

    threads = [threading.Thread(target=press) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("applied") == 1 and results.count("ApprovalError") == 7
    assert fake_go.applies == 1 and fake_go.calls.count(("POST", "/v1/proposals/1/apply")) == 1


def test_reject_only_while_pending(tmp_path):
    led, m = Ledger(tmp_path / "a.db"), Metrics()
    a, _ = led.request(Tracked(1, "notes", "needs_confirmation", "editor"), "editor", "x")
    assert reject(led, m, a.id, "editor") and not reject(led, m, a.id, "owner")
    assert led.get(a.id).status == "rejected" and m.snapshot()["approvals_rejected"] == 1
