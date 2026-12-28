"""Proposals the agent made, and changes waiting for an owner.

The model can only *ask* for a change. Applying it happens here, on an
owner's HTTP call, through the Go server's own apply.

States of an approval:
  pending -> applying -> applied | failed | unknown
  pending -> rejected | cancelled
  unknown -> applied | failed      (reconcile: read the proposal back from Go)
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .goclient import GoBadResponse, GoClient, GoError, GoUnavailable
from .metrics import Metrics

OPEN = ("pending", "applying", "unknown")
SCHEMA_VERSION = 2  # 1 (f2950ad, no user_version set) had no scope, change or task_id


@dataclass
class Tracked:
    proposal_id: int
    resource: str
    status: str  # Go status at propose time, then updated by decisions here
    created_by: str
    change: dict = field(default_factory=dict)  # the Go-validated change, shown to the owner


@dataclass
class Approval:
    id: int
    proposal_id: int
    resource: str
    requested_by: str
    summary: str
    change: dict
    status: str = "pending"
    decided_by: str | None = None
    result: dict = field(default_factory=dict)
    task_id: str | None = None


class Ledger:
    """SQLite-backed, so the HTTP server and the MCP server share one record and a
    restart forgets nothing (ids are never reused). Every state change is one
    conditional UPDATE, so two owners pressing approve at once cannot both run
    the Go apply, and a reject cannot slip in after an approve started."""

    def __init__(self, path: str | Path = ":memory:", scope: str = "") -> None:
        # scope: which Go server (and so which proposal id space) these records belong to.
        # A record made against another server is never looked up by id here.
        self.scope = scope
        self._lock = threading.Lock()
        if str(path) != ":memory:":
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            if not p.exists():
                os.close(os.open(p, os.O_WRONLY | os.O_CREAT, 0o600))
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        has_tables = self._db.execute("SELECT count(*) FROM sqlite_master WHERE name='approvals'").fetchone()[0]
        if has_tables and version != SCHEMA_VERSION:
            self._db.close()
            raise RuntimeError(
                f"{path} was written by an older iapi-agent (approval record format {version}, this version needs "
                f"{SCHEMA_VERSION}). Nothing was changed. Settle or note its pending approvals, then move the file "
                f"aside (or set IAPI_AGENT_DB to a new path) and start again.")
        self._db.executescript("""
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS proposals (
  scope TEXT NOT NULL, proposal_id INTEGER NOT NULL, resource TEXT NOT NULL, status TEXT NOT NULL,
  created_by TEXT NOT NULL, change TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (scope, proposal_id));
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, proposal_id INTEGER NOT NULL, resource TEXT NOT NULL,
  requested_by TEXT NOT NULL, summary TEXT NOT NULL, change TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'pending', decided_by TEXT, result TEXT NOT NULL DEFAULT '{}',
  task_id TEXT, created_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_approval ON approvals(scope, proposal_id)
  WHERE status IN ('pending', 'applying', 'unknown');
CREATE TABLE IF NOT EXISTS failed_tasks (
  scope TEXT NOT NULL, task_id TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (scope, task_id));
""")
        self._db.execute(f"PRAGMA user_version={int(SCHEMA_VERSION)}")

    # One connection shared by threads: run and read each statement under the lock.
    def _exec(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def track(self, t: Tracked) -> None:
        self._exec("INSERT OR REPLACE INTO proposals VALUES (?,?,?,?,?,?)",
                   (self.scope, t.proposal_id, t.resource, t.status, t.created_by, json.dumps(t.change)))

    def proposal(self, pid: int) -> Tracked | None:
        r = self._one("SELECT * FROM proposals WHERE scope=? AND proposal_id=?", (self.scope, pid))
        return Tracked(r["proposal_id"], r["resource"], r["status"], r["created_by"], json.loads(r["change"])) if r else None

    def set_proposal_status(self, pid: int, status: str) -> None:
        self._exec("UPDATE proposals SET status=? WHERE scope=? AND proposal_id=?", (status, self.scope, pid))

    def open_approval_for(self, pid: int) -> Approval | None:
        r = self._one("SELECT * FROM approvals WHERE scope=? AND proposal_id=? AND status IN ('pending','applying','unknown')",
                      (self.scope, pid))
        return _approval(r) if r else None

    def request(self, pid: int, user: str, summary: str, task_id: str | None = None
                ) -> tuple[Approval | None, bool, str | None]:
        """Returns (approval, created, refusal). The check that the proposal is this user's and
        still applicable, the insert and the read back run in one IMMEDIATE transaction, so no
        decision (in this or another process) can land in between. An open approval for the
        same proposal is reused."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                p = self._db.execute("SELECT * FROM proposals WHERE scope=? AND proposal_id=?", (self.scope, pid)).fetchone()
                if p is None or p["created_by"] != user:
                    self._db.execute("COMMIT")
                    return None, False, "you can only ask to apply a proposal you made through this agent"
                if p["status"] != "needs_confirmation":
                    self._db.execute("COMMIT")
                    return None, False, f"proposal {pid} has status {p['status']!r} and cannot be applied"
                if task_id and self._db.execute("SELECT 1 FROM failed_tasks WHERE scope=? AND task_id=?",
                                                (self.scope, task_id)).fetchone():
                    self._db.execute("COMMIT")
                    return None, False, "the task that asked for this has failed"
                created = self._db.execute(
                    "INSERT OR IGNORE INTO approvals (scope, proposal_id, resource, requested_by, summary, change, "
                    "task_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (self.scope, pid, p["resource"], user, summary, p["change"], task_id, time.time())).rowcount == 1
                r = self._db.execute("SELECT * FROM approvals WHERE scope=? AND proposal_id=? "
                                     "AND status IN ('pending','applying','unknown')", (self.scope, pid)).fetchone()
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return _approval(r), created, None

    def fail_task(self, task_id: str) -> list[int]:
        """Records a task as failed and withdraws its pending approvals, in one transaction.
        From then on the record itself refuses a new request from that task (request) and an
        owner's claim of its approvals (claim), so no order of a late request, the task's end
        and an owner's approve can apply half-done work. Returns the ids withdrawn."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("INSERT OR IGNORE INTO failed_tasks VALUES (?,?,?)", (self.scope, task_id, time.time()))
                ids = [r["id"] for r in self._db.execute(
                    "SELECT id FROM approvals WHERE scope=? AND task_id=? AND status='pending'", (self.scope, task_id))]
                for aid in ids:
                    self._db.execute("UPDATE approvals SET status='cancelled', decided_by='agent', result=? "
                                     "WHERE id=? AND status='pending'",
                                     (json.dumps({"note": "the task that asked for it failed"}), aid))
                    self._db.execute("UPDATE proposals SET status='cancelled' WHERE scope=? AND proposal_id="
                                     "(SELECT proposal_id FROM approvals WHERE id=?)", (self.scope, aid))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return ids

    def claim(self, aid: int, by: str) -> bool:
        """pending -> applying for an owner's approve, only if the task that asked for it has
        not failed (checked in the same statement)."""
        return self._exec("UPDATE approvals SET status='applying', decided_by=?, result='{}' "
                          "WHERE id=? AND scope=? AND status='pending' AND NOT EXISTS "
                          "(SELECT 1 FROM failed_tasks f WHERE f.scope=approvals.scope AND f.task_id=approvals.task_id)",
                          (by, aid, self.scope)) == 1

    def task_failed(self, task_id: str | None) -> bool:
        return bool(task_id) and self._one("SELECT 1 FROM failed_tasks WHERE scope=? AND task_id=?",
                                           (self.scope, task_id)) is not None

    def get(self, aid: int) -> Approval | None:
        r = self._one("SELECT * FROM approvals WHERE id=? AND scope=?", (aid, self.scope))
        return _approval(r) if r else None

    def list(self, user: str | None = None) -> list[dict]:
        if user is None:
            rows = self._all("SELECT * FROM approvals WHERE scope=? ORDER BY id", (self.scope,))
        else:
            rows = self._all("SELECT * FROM approvals WHERE scope=? AND requested_by=? ORDER BY id", (self.scope, user))
        return [asdict(_approval(r)) for r in rows]

    def transition(self, aid: int, frm: str | tuple[str, ...], to: str, by: str | None = None,
                   result: dict | None = None) -> bool:
        """Moves an approval to `to` only if it is still in `frm`."""
        frm = (frm,) if isinstance(frm, str) else frm
        marks = ",".join("?" * len(frm))
        return self._exec(f"UPDATE approvals SET status=?, decided_by=COALESCE(?, decided_by), result=? "
                          f"WHERE id=? AND scope=? AND status IN ({marks})",
                          (to, by, json.dumps(result or {}), aid, self.scope, *frm)) == 1


    def decide(self, aid: int, frm: str | tuple[str, ...], to: str, by: str | None, result: dict | None = None,
               proposal_status: str | None = None) -> bool:
        """Moves an approval and, in the same transaction, its proposal's recorded status."""
        frm = (frm,) if isinstance(frm, str) else frm
        marks = ",".join("?" * len(frm))
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                ok = self._db.execute(f"UPDATE approvals SET status=?, decided_by=COALESCE(?, decided_by), result=? "
                                      f"WHERE id=? AND scope=? AND status IN ({marks})",
                                      (to, by, json.dumps(result or {}), aid, self.scope, *frm)).rowcount == 1
                if ok and proposal_status:
                    self._db.execute("UPDATE proposals SET status=? WHERE scope=? AND proposal_id="
                                     "(SELECT proposal_id FROM approvals WHERE id=?)", (proposal_status, self.scope, aid))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return ok


def _approval(r: sqlite3.Row) -> Approval:
    return Approval(id=r["id"], proposal_id=r["proposal_id"], resource=r["resource"], requested_by=r["requested_by"],
                    summary=r["summary"], change=json.loads(r["change"]), status=r["status"],
                    decided_by=r["decided_by"], result=json.loads(r["result"]), task_id=r["task_id"])


class ApprovalError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


FINAL_FAILED = ("failed", "blocked", "noop")  # Go states in which the proposal will never be applied


def apply_approved(ledger: Ledger, go: GoClient, metrics: Metrics, aid: int, owner: str) -> Approval:
    """The owner's approve. Once claimed, an approval never goes back to pending, so a reject
    can never win after an apply may have been sent. From there every caller (this one, a
    reconcile, a retry) settles it the same way, from Go's own record: see _settle."""
    a = ledger.get(aid)
    if a is None:
        raise ApprovalError(404, "no such approval")
    # Claim it first: only one caller can move pending -> applying, and a reject can no longer win.
    if not ledger.claim(aid, owner):
        now = ledger.get(aid)
        if now.status == "pending" and ledger.task_failed(now.task_id):  # type: ignore[union-attr]
            ledger.fail_task(now.task_id)  # type: ignore[union-attr]
            raise ApprovalError(409, "the task that asked for this approval failed; it was withdrawn, nothing applied")
        raise ApprovalError(409, f"approval is already {now.status}")  # type: ignore[union-attr]
    try:
        before = go.state()
    except (GoError, GoUnavailable, GoBadResponse):
        before = None
    return _settle(ledger, go, metrics, aid, owner, "approved", before, may_apply=True)


def reconcile(ledger: Ledger, go: GoClient, metrics: Metrics, aid: int, owner: str) -> Approval:
    """Settles an approval left `unknown` (or `applying` after a crash or a lost answer) from the
    Go server's record, with the same rules as the first approve. If Go still holds exactly the
    shown change as needs_confirmation, the apply is sent again: Go locks the proposal row, so a
    second apply can never apply twice; it gets 409 and the status is read again."""
    a = ledger.get(aid)
    if a is None:
        raise ApprovalError(404, "no such approval")
    if a.status not in UNDECIDED:
        raise ApprovalError(409, f"approval is {a.status}; nothing to reconcile")
    return _settle(ledger, go, metrics, aid, owner, "asked to reconcile", None, may_apply=True)


UNDECIDED = ("applying", "unknown")  # claimed by an owner, outcome not settled yet


def _shown(a: Approval, now: dict) -> bool:
    """Go holds exactly the change the owner was shown when they approved. Go's own content
    hash must match too; Go checks it again under its row lock at apply."""
    return (now.get("proposed") == a.change.get("proposed")
            and bool(a.change.get("content_sha256")) and now.get("content_sha256") == a.change["content_sha256"])


def _count(metrics, changed: bool, *names: str) -> None:
    """Only the caller whose decision changed the state counts it, so one apply is counted once."""
    if changed:
        for n in names:
            metrics.inc(n)


def _settle(ledger, go, metrics, aid, owner, why, before, *, may_apply: bool) -> Approval:
    """The one place an undecided approval is settled. It follows Go's record of the proposal:

    - applied              -> applied (whoever's apply it was; the data did change)
    - failed/blocked/noop  -> failed
    - needs_confirmation   -> not final (Go's status changes only when an apply commits):
        content differs from what the owner saw -> failed, and nothing is sent
        may_apply          -> send the apply, then settle again from its answer
        otherwise          -> unknown
    - unreadable or other  -> unknown

    Every write is conditional on the approval still being undecided, so whichever caller
    settles first wins and the others change nothing (and count nothing)."""
    a = ledger.get(aid)
    try:
        now = go.proposal(a.proposal_id)
    except (GoError, GoUnavailable, GoBadResponse) as e:
        return _unknown(ledger, metrics, aid, owner, f"{why}; the proposal could not be read ({_why(e)})")
    st = now.get("status")
    if st == "applied":
        result = {"reconciled": True, "note": why, "version": (now.get("proposed") or {}).get("version")}
        if not _shown(a, now):
            result["warning"] = "the applied change is not the one shown for approval"
        _count(metrics, ledger.decide(aid, UNDECIDED, "applied", owner, result, proposal_status="applied"),
               "approvals_applied", "approvals_reconciled")
        return ledger.get(aid)
    if st in FINAL_FAILED:
        if ledger.decide(aid, UNDECIDED, "failed", owner, {"error": why, "reconciled": True, "server_status": st},
                         proposal_status=st):
            _count(metrics, True, "approvals_apply_failed", "approvals_reconciled")
            _check_unchanged(go, metrics, before)
        return ledger.get(aid)
    if st == "needs_confirmation":
        if not _shown(a, now):
            _count(metrics, ledger.decide(
                aid, UNDECIDED, "failed", owner,
                {"error": "the proposal on the server is not the one shown for approval; nothing applied",
                 "server_status": st}, proposal_status=st), "approvals_apply_failed")
            return ledger.get(aid)
        if may_apply:
            if why != "approved":
                metrics.inc("approvals_reapplied")
            return _apply(ledger, go, metrics, aid, owner, before)
    return _unknown(ledger, metrics, aid, owner, f"{why}; the server shows status {st!r}")


def _apply(ledger, go, metrics, aid, owner, before) -> Approval:
    a = ledger.get(aid)
    try:
        # Go compares the approved content's hash inside its row lock, so content that changes
        # after _settle's check (between check and apply) is never applied.
        res = go.apply(a.proposal_id, a.change["content_sha256"])
    except GoError as e:
        if e.status == 409 or e.status >= 500:
            # 409: another apply of the same proposal may have won, or it went stale; 5xx: unclear. Ask Go.
            return _settle(ledger, go, metrics, aid, owner, f"apply answered {e.status}: {e.message}", before,
                           may_apply=False)
        if ledger.decide(aid, UNDECIDED, "failed", owner, {"error": e.message, "http_status": e.status},
                         proposal_status="failed"):
            metrics.inc("approvals_apply_failed")
            _check_unchanged(go, metrics, before)
        return ledger.get(aid)
    except (GoUnavailable, GoBadResponse) as e:
        # No usable answer: the apply may or may not have run. Ask Go what happened.
        return _settle(ledger, go, metrics, aid, owner, _why(e), before, may_apply=False)
    _count(metrics, ledger.decide(aid, UNDECIDED, "applied", owner,
                                  {"version": res["contract"]["version"], "path": res.get("path")},
                                  proposal_status="applied"), "approvals_applied")
    return ledger.get(aid)


def _unknown(ledger, metrics, aid, owner, note) -> Approval:
    if ledger.transition(aid, "applying", "unknown", owner, {"note": note}):
        metrics.inc("approvals_unknown")
    else:
        ledger.transition(aid, "unknown", "unknown", owner, {"note": note})
    return ledger.get(aid)


def reject(ledger: Ledger, metrics: Metrics, aid: int, by: str) -> bool:
    ok = ledger.decide(aid, "pending", "rejected", by, proposal_status="rejected")
    if ok:
        metrics.inc("approvals_rejected")
    return ok


def cancel_for_task(ledger: Ledger, metrics: Metrics, approval_ids: list[int]) -> list[int]:
    """A failed task withdraws the approvals it asked for, so half-done work is never applied later."""
    done = []
    for aid in approval_ids:
        if ledger.decide(aid, "pending", "cancelled", "agent", {"note": "the task that asked for it failed"}):
            metrics.inc("approvals_cancelled")
            done.append(aid)
    return done


def _why(e: Exception) -> str:
    if isinstance(e, GoError):
        return f"{e.status}: {e.message}"
    if isinstance(e, GoUnavailable):
        return f"go server {e.kind}"
    return str(e)


def _check_unchanged(go: GoClient, metrics: Metrics, before: dict | None) -> None:
    if before is None:
        metrics.inc("failure_state_unchecked")
        return
    try:
        after = go.state()
    except (GoError, GoUnavailable, GoBadResponse):
        metrics.inc("failure_state_unchecked")
        return
    metrics.inc("failures_checked")
    if after != before:
        metrics.inc("data_changed_on_failure")
