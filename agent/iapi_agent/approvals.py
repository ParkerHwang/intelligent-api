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
    a = ledger.get(aid)
    if a is None:
        raise ApprovalError(404, "no such approval")
    # Claim it first: only one caller can move pending -> applying, and a reject can no longer win.
    if not ledger.transition(aid, "pending", "applying", owner):
        raise ApprovalError(409, f"approval is already {ledger.get(aid).status}")  # type: ignore[union-attr]
    # The owner approved what they were shown: check Go still holds exactly that, still pending.
    try:
        now = go.proposal(a.proposal_id)
    except (GoError, GoUnavailable, GoBadResponse) as e:
        ledger.transition(aid, "applying", "pending", None, {"note": f"could not read the proposal back: {_why(e)}"})
        raise ApprovalError(503, "could not check the proposal on the Go server; nothing applied, try again")
    if now.get("status") != "needs_confirmation" or not _shown(a, now):
        _mismatch(ledger, metrics, aid, owner, "applying", now)
        return ledger.get(aid)  # type: ignore[return-value]
    try:
        before = go.state()
    except (GoError, GoUnavailable, GoBadResponse):
        before = None
    return _apply_and_settle(ledger, go, metrics, aid, owner, before, frm="applying")


def _shown(a: Approval, now: dict) -> bool:
    """Go still holds exactly the change the owner was shown when they approved."""
    return now.get("proposed") == a.change.get("proposed")


def _mismatch(ledger, metrics, aid, owner, frm, now) -> None:
    if ledger.decide(aid, frm, "failed", owner,
                     {"error": "the proposal on the server is not the one shown for approval; nothing applied",
                      "server_status": now.get("status")}, proposal_status=now.get("status", "unknown")):
        metrics.inc("approvals_apply_failed")


def _count(metrics, changed: bool, *names: str) -> None:
    """Only the caller whose decision changed the state counts it, so one apply is counted once."""
    if changed:
        for n in names:
            metrics.inc(n)


def _apply_and_settle(ledger, go, metrics, aid, owner, before, *, frm: str) -> Approval:
    a = ledger.get(aid)
    try:
        res = go.apply(a.proposal_id)
    except GoError as e:
        if e.status == 409 or e.status >= 500:
            # 409: someone else's apply of the same proposal may have won; 5xx: unclear. Ask Go.
            return _settle_from_server(ledger, go, metrics, aid, owner, f"apply answered {e.status}: {e.message}", before, frm,
                                       may_reapply=False)
        if ledger.decide(aid, frm, "failed", owner, {"error": e.message, "http_status": e.status},
                         proposal_status="failed"):
            metrics.inc("approvals_apply_failed")
            _check_unchanged(go, metrics, before)
        return ledger.get(aid)
    except (GoUnavailable, GoBadResponse) as e:
        # No usable answer: the apply may or may not have run. Ask Go what happened.
        return _settle_from_server(ledger, go, metrics, aid, owner, _why(e), before, frm, may_reapply=False)
    _count(metrics, ledger.decide(aid, frm, "applied", owner, {"version": res["contract"]["version"],
                                                               "path": res.get("path")}, proposal_status="applied"),
           "approvals_applied")
    return ledger.get(aid)


def reconcile(ledger: Ledger, go: GoClient, metrics: Metrics, aid: int, owner: str) -> Approval:
    """Settles an approval left `unknown` (or `applying` after a crash) from the Go server's record.

    The owner already approved this proposal. If Go still has it as needs_confirmation (the
    first apply never ran, or is still running), the apply is sent again: Go locks the proposal
    row, so a second apply can never apply twice; it gets 409 and the status is read again."""
    a = ledger.get(aid)
    if a is None:
        raise ApprovalError(404, "no such approval")
    if a.status not in ("unknown", "applying"):
        raise ApprovalError(409, f"approval is {a.status}; nothing to reconcile")
    return _settle_from_server(ledger, go, metrics, aid, owner, "asked to reconcile", None, a.status, may_reapply=True)


def _settle_from_server(ledger, go, metrics, aid, owner, why, before, frm, *, may_reapply: bool) -> Approval:
    """Only final Go states settle an approval. needs_confirmation is NOT final: Go's apply may
    still be running (its status changes only when its transaction commits)."""
    a = ledger.get(aid)
    try:
        now = go.proposal(a.proposal_id)
    except (GoError, GoUnavailable, GoBadResponse) as e:
        return _unknown(ledger, metrics, aid, owner, frm, f"{why}; the proposal could not be read ({_why(e)})")
    st = now.get("status")
    if st == "applied":
        _count(metrics, ledger.decide(aid, frm, "applied", owner,
                                      {"reconciled": True, "note": why,
                                       "version": (now.get("proposed") or {}).get("version")},
                                      proposal_status="applied"),
               "approvals_applied", "approvals_reconciled")
        return ledger.get(aid)
    if st in FINAL_FAILED:
        if ledger.decide(aid, frm, "failed", owner, {"error": why, "reconciled": True, "server_status": st},
                         proposal_status=st):
            _count(metrics, True, "approvals_apply_failed", "approvals_reconciled")
            _check_unchanged(go, metrics, before)
        return ledger.get(aid)
    if st == "needs_confirmation" and may_reapply:
        # A re-apply is held to the same check as the first apply: only what the owner saw.
        if not _shown(a, now):
            _mismatch(ledger, metrics, aid, owner, frm, now)
            return ledger.get(aid)
        metrics.inc("approvals_reapplied")
        return _apply_and_settle(ledger, go, metrics, aid, owner, before, frm=frm)
    return _unknown(ledger, metrics, aid, owner, frm, f"{why}; the server still shows status {st!r}")


def _unknown(ledger, metrics, aid, owner, frm, note) -> Approval:
    if frm != "unknown":
        _count(metrics, ledger.transition(aid, frm, "unknown", owner, {"note": note}), "approvals_unknown")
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
