"""Every interleaving of two actors on one approval, checked against one invariant.

Astra's rounds 3 to 5 each found one more ordering of approve and reconcile that settled an
approval wrongly. Instead of a test per ordering, this file runs the real code under a small
scheduler: each actor stops before every call to the Go server and before every write to
the approval record, and the scheduler picks who goes next. A depth-first search runs every
possible order (stateless model checking, as in CHESS or Loom), with Go's apply split into
"started" and "committed", because Go changes a proposal's status only when its apply
commits.

The invariant, checked after every order:
  1. Go applied the proposal at most once.
  2. If the content was changed after the owner saw it, Go never applied it.
  3. The record agrees with Go, or is still undecided:
       Go applied              -> applied, or unknown/applying
       Go needs_confirmation   -> anything but applied (pending, failed, rejected, undecided)
       Go failed               -> failed, or undecided
  4. A rejected or cancelled approval was never applied.
  5. Metrics count each decision once: approvals_applied is 1 exactly when the record says applied.
"""

from __future__ import annotations

import threading

import pytest
from conftest import ADMIN_TOKEN, FakeGo

from iapi_agent.approvals import ApprovalError, Ledger, Tracked, apply_approved, reconcile, reject
from iapi_agent.goclient import GoClient
from iapi_agent.metrics import Metrics

FIELDS = [{"name": "title", "type": "string", "required": True}]


class Sched:
    """Runs actors one step at a time, in the order given by `plan` (then the first enabled)."""

    def __init__(self, plan: list[str]):
        self.plan = list(plan)
        self.cv = threading.Condition()
        self.turn: str | None = None
        self.waiting: dict[str, tuple[str, object]] = {}
        self.done: set[str] = set()
        self.trace: list[tuple[str, list[str], str]] = []  # (picked, enabled, label)
        self.errors: list[BaseException] = []

    def point(self, label: str, blocked=None) -> None:
        me = threading.current_thread().name
        with self.cv:
            self.waiting[me] = (label, blocked)
            self.cv.notify_all()
            self.cv.wait_for(lambda: self.turn == me)
            del self.waiting[me]
            self.turn = None
            self.cv.notify_all()

    def run(self, actors: dict[str, callable]) -> None:
        def body(name, fn):
            try:
                self.point("start")
                fn()
            except BaseException as e:  # noqa: BLE001
                self.errors.append(e)
            finally:
                with self.cv:
                    self.done.add(name)
                    self.cv.notify_all()

        ts = [threading.Thread(target=body, args=(n, f), name=n, daemon=True) for n, f in actors.items()]
        for t in ts:
            t.start()
        with self.cv:
            while True:
                ok = self.cv.wait_for(lambda: self.turn is None and
                                      all(n in self.done or n in self.waiting for n in actors), timeout=10)
                assert ok, "an actor got stuck outside a step point"
                if len(self.done) == len(actors):
                    break
                enabled = sorted(n for n, (_, blocked) in self.waiting.items() if not (blocked and blocked()))
                assert enabled, f"deadlock: {self.waiting}"
                i = len(self.trace)
                pick = self.plan[i] if i < len(self.plan) else enabled[0]
                assert pick in enabled, (pick, enabled)
                self.trace.append((pick, enabled, self.waiting[pick][0]))
                self.turn = pick
                self.cv.notify_all()
        for t in ts:
            t.join(5)
        if self.errors:
            raise self.errors[0]


class SteppedGo(FakeGo):
    """FakeGo whose apply takes two steps, start and commit, like Go's transaction: the
    proposal row stays needs_confirmation (and locked) until commit."""

    def __init__(self, sched_ref):
        super().__init__()
        self.sched_ref = sched_ref
        self.inflight = False
        self.lose_first_answer = False
        self._answers = 0

    def _apply(self, pid):
        s = self.sched_ref[0]
        s.point("go apply waits for the row lock", blocked=lambda: self.inflight)
        self.inflight = True
        try:
            s.point("go apply runs, not committed")
            return self._apply_locked(pid)
        finally:
            self.inflight = False


class LossyClient(GoClient):
    def __init__(self, go: SteppedGo, sched_ref):
        super().__init__("http://127.0.0.1:8787", ADMIN_TOKEN, transport=go.transport())
        self.go, self.sched_ref = go, sched_ref

    def _step(self, label):
        self.sched_ref[0].point(label)

    def proposal(self, pid):
        self._step("read proposal")
        return super().proposal(pid)

    def state(self):
        self._step("read state")
        return super().state()

    def apply(self, pid):
        self._step("send apply")
        res = super().apply(pid)
        if self.go.lose_first_answer and self.go._answers == 0:
            self.go._answers += 1
            from iapi_agent.goclient import GoUnavailable
            raise GoUnavailable("connection")  # Go applied, the answer was lost
        return res


class SteppedLedger(Ledger):
    def __init__(self, sched_ref):
        super().__init__()
        self.sched_ref = sched_ref

    def transition(self, *a, **kw):
        self.sched_ref[0].point(f"record {a[1]}->{a[2]}")
        return super().transition(*a, **kw)

    def decide(self, *a, **kw):
        self.sched_ref[0].point(f"record ->{a[2]}")
        return super().decide(*a, **kw)


ACTORS = {
    "approve": lambda l, g, m, aid: apply_approved(l, g, m, aid, "owner"),
    "approve2": lambda l, g, m, aid: apply_approved(l, g, m, aid, "owner"),
    "reconcile": lambda l, g, m, aid: reconcile(l, g, m, aid, "owner"),
    "reject": lambda l, g, m, aid: reject(l, m, aid, "editor"),
}


def one_run(plan, actors, *, tamper=False, lose=False, start_unknown=False):
    ref = [None]
    go = SteppedGo(ref)
    client = LossyClient(go, ref)
    ledger, metrics = SteppedLedger(ref), Metrics()
    ref[0] = Sched([])  # setup runs without stops
    ref[0].point = lambda *a, **k: None
    p = client.propose_fields("notes", FIELDS)
    ledger.track(Tracked(p["id"], "notes", p["status"], "editor",
                         {k: p[k] for k in ("kind", "from_version", "added", "proposed") if k in p}))
    a, _, refusal = ledger.request(p["id"], "editor", "notes", "t1")
    assert refusal is None
    if start_unknown:
        ledger.transition(a.id, "pending", "unknown", "owner")
    if tamper:
        go.proposals[p["id"]]["proposed"]["fields"].append({"name": "sneaky", "type": "text"})
    go.lose_first_answer = lose
    sched = Sched(plan)
    ref[0] = sched

    def wrap(fn):
        def run():
            try:
                fn(ledger, client, metrics, a.id)
            except ApprovalError:
                pass  # a 409 or 404 to the losing caller is a correct answer
        return run
    sched.run({n: wrap(ACTORS[n]) for n in actors})
    return sched, go, ledger.get(a.id), metrics.snapshot()


def check(go, final, m, *, tamper):
    gst = go.proposals[1]["status"]
    st = final.status
    assert go.applies <= 1
    if tamper:
        assert go.applies == 0 and gst != "applied"
    if gst == "applied":
        assert st in ("applied", "applying", "unknown"), st
    elif gst == "needs_confirmation":
        assert st != "applied", st
    elif gst == "failed":
        assert st in ("failed", "applying", "unknown"), st
    if st in ("rejected", "cancelled"):
        assert go.applies == 0
    assert m["approvals_applied"] == (1 if st == "applied" else 0), (st, m)


def all_orders(actors, **kw):
    """Depth-first over every schedule. Yields (picked steps, final state)."""
    stack, seen = [[]], 0
    while stack:
        plan = stack.pop()
        sched, go, final, m = one_run(plan, actors, **kw)
        seen += 1
        steps = [f"{p}:{lbl}" for p, _, lbl in sched.trace]
        try:
            check(go, final, m, tamper=kw.get("tamper", False))
        except AssertionError as e:
            raise AssertionError(f"invariant broken ({e}) after order:\n  " + "\n  ".join(steps) +
                                 f"\n  -> record {final.status}, Go {go.proposals[1]['status']}, applies {go.applies}")
        for i in range(len(plan), len(sched.trace)):
            pick, enabled, _ = sched.trace[i]
            for alt in enabled:
                if alt > pick:
                    stack.append([p for p, _, _ in sched.trace[:i]] + [alt])
        yield final.status
    assert seen > 1


CASES = [
    (("approve", "reconcile"), {}),
    (("approve", "reconcile"), {"tamper": True}),
    (("approve", "reconcile"), {"lose": True}),
    (("approve", "approve2"), {}),
    (("approve", "reject"), {}),
    (("reconcile", "reconcile"), {"start_unknown": True}),
    (("reconcile", "reconcile"), {"start_unknown": True, "lose": True}),
]


@pytest.mark.parametrize("actors,kw", CASES, ids=[f"{'+'.join(a)}{''.join('-' + k for k in kw)}" for a, kw in CASES])
def test_every_order_keeps_record_and_go_in_agreement(actors, kw):
    if actors == ("reconcile", "reconcile"):
        actors = ("reconcile", "reconcile2")
        ACTORS["reconcile2"] = ACTORS["reconcile"]
    finals = list(all_orders(actors, **kw))
    # Something real happens in some order, so the search is not vacuous.
    if not kw.get("tamper") and "reject" not in actors:
        assert "applied" in finals
    if kw.get("tamper"):
        assert set(finals) <= {"failed", "applying", "unknown"}


def test_the_searcher_finds_a_planted_bug(monkeypatch):
    """The search must be able to fail: plant round 5's bug (settle 'applied' on Go as failed)
    and expect it to be found."""
    import iapi_agent.approvals as ap
    real = ap._settle

    def buggy(ledger, go, metrics, aid, owner, why, before, *, may_apply):
        a = ledger.get(aid)
        now = go.proposal(a.proposal_id)
        if now.get("status") == "applied" and why == "approved":
            ledger.decide(aid, ap.UNDECIDED, "failed", owner, {"error": "planted"})
            return ledger.get(aid)
        return real(ledger, go, metrics, aid, owner, why, before, may_apply=may_apply)
    monkeypatch.setattr(ap, "_settle", buggy)
    with pytest.raises(AssertionError, match="invariant broken"):
        list(all_orders(("approve", "reconcile")))


def test_order_count_is_reported():
    """Keeps the size of the search visible in the test log."""
    n = {f"{'+'.join(a)}": sum(1 for _ in all_orders(a if a != ("reconcile", "reconcile") else ("reconcile", "reconcile2"),
                                                       **kw))
         for a, kw in CASES[:1]}
    assert all(v > 10 for v in n.values()), n
