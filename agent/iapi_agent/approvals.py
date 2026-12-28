"""Proposals the agent made, and changes waiting for an owner.

The model can only *ask* for a change. Applying it happens here, on an
owner's HTTP call, through the Go server's own apply.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .goclient import GoClient, GoError, GoUnavailable
from .metrics import Metrics


@dataclass
class Tracked:
    proposal_id: int
    resource: str
    status: str  # as the Go server reported it at propose time
    created_by: str


@dataclass
class Approval:
    id: int
    proposal_id: int
    resource: str
    requested_by: str
    summary: str
    status: str = "pending"  # pending | applying | applied | rejected | failed
    decided_by: str | None = None
    result: dict = field(default_factory=dict)


class Ledger:
    """SQLite-backed, so the HTTP server and the MCP server share one record and a
    restart forgets nothing. Every state change is one conditional UPDATE, so two
    owners pressing approve at once cannot both run the Go apply."""

    def __init__(self, path: str | Path = ":memory:") -> None:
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
  proposal_id INTEGER PRIMARY KEY, resource TEXT NOT NULL, status TEXT NOT NULL, created_by TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, proposal_id INTEGER NOT NULL, resource TEXT NOT NULL,
  requested_by TEXT NOT NULL, summary TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  decided_by TEXT, result TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_approval ON approvals(proposal_id)
  WHERE status IN ('pending', 'applying');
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
        self._exec("INSERT OR REPLACE INTO proposals VALUES (?,?,?,?)", (t.proposal_id, t.resource, t.status, t.created_by))

    def proposal(self, pid: int) -> Tracked | None:
        r = self._one("SELECT * FROM proposals WHERE proposal_id=?", (pid,))
        return Tracked(r["proposal_id"], r["resource"], r["status"], r["created_by"]) if r else None

    def open_approval_for(self, pid: int) -> Approval | None:
        r = self._one("SELECT * FROM approvals WHERE proposal_id=? AND status IN ('pending','applying')", (pid,))
        return _approval(r) if r else None

    def request(self, t: Tracked, user: str, summary: str) -> tuple[Approval, bool]:
        """Returns (approval, created). An open approval for the same proposal is reused."""
        created = self._exec("INSERT OR IGNORE INTO approvals (proposal_id, resource, requested_by, summary, created_at) "
                             "VALUES (?,?,?,?,?)", (t.proposal_id, t.resource, user, summary, time.time())) == 1
        return self.open_approval_for(t.proposal_id), created  # type: ignore[return-value]

    def get(self, aid: int) -> Approval | None:
        r = self._one("SELECT * FROM approvals WHERE id=?", (aid,))
        return _approval(r) if r else None

    def list(self, user: str | None = None) -> list[dict]:
        if user is None:
            rows = self._all("SELECT * FROM approvals ORDER BY id")
        else:
            rows = self._all("SELECT * FROM approvals WHERE requested_by=? ORDER BY id", (user,))
        return [asdict(_approval(r)) for r in rows]

    def transition(self, aid: int, frm: str, to: str, by: str | None = None, result: dict | None = None) -> bool:
        """Moves an approval from one status to another only if it is still in `frm`."""
        return self._exec("UPDATE approvals SET status=?, decided_by=COALESCE(?, decided_by), result=? WHERE id=? AND status=?",
                          (to, by, json.dumps(result or {}), aid, frm)) == 1


def _approval(r: sqlite3.Row) -> Approval:
    return Approval(id=r["id"], proposal_id=r["proposal_id"], resource=r["resource"], requested_by=r["requested_by"],
                    summary=r["summary"], status=r["status"], decided_by=r["decided_by"], result=json.loads(r["result"]))


class ApprovalError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def apply_approved(ledger: Ledger, go: GoClient, metrics: Metrics, aid: int, owner: str) -> Approval:
    a = ledger.get(aid)
    if a is None:
        raise ApprovalError(404, "no such approval")
    # Claim it first: only one caller can move pending -> applying.
    if not ledger.transition(aid, "pending", "applying", owner):
        raise ApprovalError(409, f"approval is already {ledger.get(aid).status}")  # type: ignore[union-attr]
    try:
        before = go.state()
    except (GoError, GoUnavailable):
        before = None
    try:
        res = go.apply(a.proposal_id)
    except (GoError, GoUnavailable) as e:
        msg = e.message if isinstance(e, GoError) else f"go server {e.kind}"
        ledger.transition(aid, "applying", "failed", owner, {"error": msg})
        metrics.inc("approvals_apply_failed")
        _check_unchanged(go, metrics, before)
        return ledger.get(aid)  # type: ignore[return-value]
    ledger.transition(aid, "applying", "applied", owner,
                      {"version": res.get("contract", {}).get("version"), "path": res.get("path")})
    metrics.inc("approvals_applied")
    return ledger.get(aid)  # type: ignore[return-value]


def reject(ledger: Ledger, metrics: Metrics, aid: int, by: str) -> bool:
    ok = ledger.transition(aid, "pending", "rejected", by)
    if ok:
        metrics.inc("approvals_rejected")
    return ok


def _check_unchanged(go: GoClient, metrics: Metrics, before: dict | None) -> None:
    if before is None:
        metrics.inc("failure_state_unchecked")
        return
    try:
        after = go.state()
    except (GoError, GoUnavailable):
        metrics.inc("failure_state_unchecked")
        return
    metrics.inc("failures_checked")
    if after != before:
        metrics.inc("data_changed_on_failure")
