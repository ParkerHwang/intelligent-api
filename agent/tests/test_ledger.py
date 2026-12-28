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
    first.request(1, "editor", "notes")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    again = Ledger(path)  # a restart, or the MCP server process
    assert again.proposal(1).created_by == "editor"
    assert [a["status"] for a in again.list()] == ["pending"]


def test_one_open_approval_per_proposal(tmp_path):
    led = Ledger(tmp_path / "a.db")
    led.track(Tracked(7, "notes", "needs_confirmation", "editor"))
    a1, c1, _ = led.request(7, "editor", "x")
    a2, c2, _ = led.request(7, "editor", "y")
    assert c1 and not c2 and a1.id == a2.id


def test_two_owners_approving_at_once_apply_once(tmp_path, go_client, fake_go):
    led, m = Ledger(tmp_path / "a.db"), Metrics()
    ToolExecutor(go_client, EDITOR, led, m, "t").run("propose_change", NOTES)
    a, _, _ = led.request(1, "editor", "notes")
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
    led.track(Tracked(1, "notes", "needs_confirmation", "editor"))
    a, _, _ = led.request(1, "editor", "x")
    assert reject(led, m, a.id, "editor") and not reject(led, m, a.id, "owner")
    assert led.get(a.id).status == "rejected" and m.snapshot()["approvals_rejected"] == 1


def test_an_old_record_file_is_refused_with_a_clear_message(tmp_path):
    import sqlite3

    import pytest
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)  # the f2950ad format: no scope, change or task_id, no user_version
    db.executescript("""CREATE TABLE proposals (proposal_id INTEGER PRIMARY KEY, resource TEXT, status TEXT, created_by TEXT);
CREATE TABLE approvals (id INTEGER PRIMARY KEY AUTOINCREMENT, proposal_id INTEGER, resource TEXT, requested_by TEXT,
  summary TEXT, status TEXT, decided_by TEXT, result TEXT, created_at REAL);""")
    db.close()
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="older iapi-agent"):
        Ledger(path)
    assert path.read_bytes() == before  # nothing changed
    assert Ledger(tmp_path / "new.db") and Ledger(tmp_path / "new.db")  # a current file opens again


def test_decision_and_proposal_state_change_together(tmp_path):
    led, m = Ledger(tmp_path / "a.db"), Metrics()
    led.track(Tracked(1, "notes", "needs_confirmation", "editor"))
    a, _, _ = led.request(1, "editor", "x")
    assert reject(led, m, a.id, "editor")
    assert led.proposal(1).status == "rejected"
    again, created, refusal = led.request(1, "editor", "x")
    assert again is None and not created and "rejected" in refusal


def test_rejected_between_requests_from_two_processes(tmp_path):
    """The re-request check runs in the same transaction as the insert, so a reject that
    lands in another process (another Ledger on the same file) is always seen."""
    p1, p2, m = Ledger(tmp_path / "a.db"), Ledger(tmp_path / "a.db"), Metrics()
    p1.track(Tracked(1, "notes", "needs_confirmation", "editor"))
    a, _, _ = p1.request(1, "editor", "x")
    assert reject(p2, m, a.id, "owner")
    assert p1.request(1, "editor", "again")[2] is not None
