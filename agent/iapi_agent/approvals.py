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

    def request(self, t: Tracked, user: str, summary: str, task_id: str | None = None) -> tuple[Approval, bool]:
        """Returns (approval, created). An open approval for the same proposal is reused.

        Insert and read back run in one IMMEDIATE transaction, so another process cannot
        decide the approval in between."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                created = self._db.execute(
                    "INSERT OR IGNORE INTO approvals (scope, proposal_id, resource, requested_by, summary, change, "
                    "task_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (self.scope, t.proposal_id, t.resource, user, summary, json.dumps(t.change), task_id,
                     time.time())).rowcount == 1
                r = self._db.execute("SELECT * FROM approvals WHERE scope=? AND proposal_id=? "
                                     "AND status IN ('pending','applying','unknown')", (self.scope, t.proposal_id)).fetchone()
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return _approval(r), created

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


def _approval(r: sqlite3.Row) -> Approval:
    return Approval(id=r["id"], proposal_id=r["proposal_id"], resource=r["resource"], requested_by=r["requested_by"],
                    summary=r["summary"], change=json.loads(r["change"]), status=r["status"],
                    decided_by=r["decided_by"], result=json.loads(r["result"]), task_id=r["task_id"])


class ApprovalError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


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
    if now.get("status") != "needs_confirmation" or now.get("proposed") != a.change.get("proposed"):
        ledger.transition(aid, "applying", "failed", owner,
                          {"error": "the proposal on the server is not the one shown for approval; nothing applied",
                           "server_status": now.get("status")})
        ledger.set_proposal_status(a.proposal_id, now.get("status", "unknown"))
        metrics.inc("approvals_apply_failed")
        return ledger.get(aid)  # type: ignore[return-value]
    try:
        before = go.state()
    except (GoError, GoUnavailable, GoBadResponse):
        before = None
    try:
        res = go.apply(a.proposal_id)
    except GoError as e:
        # Go answered with an error: it did not apply (its apply is one transaction).
        ledger.transition(aid, "applying", "failed", owner, {"error": e.message, "http_status": e.status})
        ledger.set_proposal_status(a.proposal_id, "failed")
        metrics.inc("approvals_apply_failed")
        _check_unchanged(go, metrics, before)
        return ledger.get(aid)  # type: ignore[return-value]
    except (GoUnavailable, GoBadResponse) as e:
        # No usable answer: the apply may or may not have run. Ask Go what happened.
        return _reconcile(ledger, go, metrics, aid, owner, why=_why(e), before=before)
    ledger.transition(aid, "applying", "applied", owner,
                      {"version": res["contract"]["version"], "path": res.get("path")})
    ledger.set_proposal_status(a.proposal_id, "applied")
    metrics.inc("approvals_applied")
    return ledger.get(aid)  # type: ignore[return-value]


def reconcile(ledger: Ledger, go: GoClient, metrics: Metrics, aid: int, owner: str) -> Approval:
    """Settles an approval left `unknown` (or `applying` after a crash) from the Go server's record."""
    a = ledger.get(aid)
    if a is None:
        raise ApprovalError(404, "no such approval")
    if a.status not in ("unknown", "applying"):
        raise ApprovalError(409, f"approval is {a.status}; nothing to reconcile")
    return _reconcile(ledger, go, metrics, aid, owner, why="asked to reconcile", before=None, frm=a.status)


def _reconcile(ledger, go, metrics, aid, owner, *, why: str, before, frm: str = "applying") -> Approval:
    a = ledger.get(aid)
    try:
        now = go.proposal(a.proposal_id)
    except (GoError, GoUnavailable, GoBadResponse) as e:
        ledger.transition(aid, frm, "unknown", owner,
                          {"error": f"no answer from the apply ({why}) and the proposal could not be read ({_why(e)})"})
        metrics.inc("approvals_unknown")
        return ledger.get(aid)
    st = now.get("status")
    if st == "applied":
        ledger.transition(aid, frm, "applied", owner, {"reconciled": True, "note": why,
                                                       "version": (now.get("proposed") or {}).get("version")})
        ledger.set_proposal_status(a.proposal_id, "applied")
        metrics.inc("approvals_applied")
        metrics.inc("approvals_reconciled")
    else:
        ledger.transition(aid, frm, "failed", owner, {"reconciled": True, "note": why, "server_status": st})
        metrics.inc("approvals_apply_failed")
        metrics.inc("approvals_reconciled")
        _check_unchanged(go, metrics, before)
    return ledger.get(aid)


def reject(ledger: Ledger, metrics: Metrics, aid: int, by: str) -> bool:
    ok = ledger.transition(aid, "pending", "rejected", by)
    if ok:
        metrics.inc("approvals_rejected")
        a = ledger.get(aid)
        ledger.set_proposal_status(a.proposal_id, "rejected")  # type: ignore[union-attr]
    return ok


def cancel_for_task(ledger: Ledger, metrics: Metrics, approval_ids: list[int]) -> list[int]:
    """A failed task withdraws the approvals it asked for, so half-done work is never applied later."""
    done = []
    for aid in approval_ids:
        if ledger.transition(aid, "pending", "cancelled", "agent", {"note": "the task that asked for it failed"}):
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
