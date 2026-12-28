"""Proposals the agent made, and changes waiting for an owner.

The model can only *ask* for a change. Applying it happens here, on an
owner's HTTP call, through the Go server's own apply.
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import asdict, dataclass, field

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
    status: str = "pending"  # pending | applied | rejected | failed
    decided_by: str | None = None
    result: dict = field(default_factory=dict)


class Ledger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proposals: dict[int, Tracked] = {}
        self._approvals: dict[int, Approval] = {}
        self._ids = itertools.count(1)

    def track(self, t: Tracked) -> None:
        with self._lock:
            self._proposals[t.proposal_id] = t

    def proposal(self, pid: int) -> Tracked | None:
        with self._lock:
            return self._proposals.get(pid)

    def open_approval_for(self, pid: int) -> Approval | None:
        with self._lock:
            return next((a for a in self._approvals.values() if a.proposal_id == pid and a.status == "pending"), None)

    def request(self, t: Tracked, user: str, summary: str) -> Approval:
        with self._lock:
            a = Approval(id=next(self._ids), proposal_id=t.proposal_id, resource=t.resource,
                         requested_by=user, summary=summary)
            self._approvals[a.id] = a
            return a

    def get(self, aid: int) -> Approval | None:
        with self._lock:
            return self._approvals.get(aid)

    def list(self, user: str | None = None) -> list[dict]:
        with self._lock:
            return [asdict(a) for a in self._approvals.values() if user is None or a.requested_by == user]

    def decide(self, aid: int, status: str, by: str, result: dict) -> None:
        with self._lock:
            a = self._approvals[aid]
            a.status, a.decided_by, a.result = status, by, result


class ApprovalError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def apply_approved(ledger: Ledger, go: GoClient, metrics: Metrics, aid: int, owner: str) -> Approval:
    a = ledger.get(aid)
    if a is None:
        raise ApprovalError(404, "no such approval")
    if a.status != "pending":
        raise ApprovalError(409, f"approval is already {a.status}")
    try:
        before = go.state()
    except (GoError, GoUnavailable):
        before = None
    try:
        res = go.apply(a.proposal_id)
    except (GoError, GoUnavailable) as e:
        msg = e.message if isinstance(e, GoError) else f"go server {e.kind}"
        ledger.decide(aid, "failed", owner, {"error": msg})
        metrics.inc("approvals_apply_failed")
        _check_unchanged(go, metrics, before)
        return ledger.get(aid)  # type: ignore[return-value]
    ledger.decide(aid, "applied", owner, {"version": res.get("contract", {}).get("version"), "path": res.get("path")})
    metrics.inc("approvals_applied")
    return ledger.get(aid)  # type: ignore[return-value]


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
