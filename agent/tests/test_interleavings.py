"""Every interleaving of two actors on one approval, checked against one invariant.

Astra's rounds 3 to 5 each found one more ordering of approve and reconcile that settled an
approval wrongly. Instead of a test per ordering, this file runs the real code under a small
scheduler: each actor stops before every call to the Go server and before every write to
the approval record, and the scheduler picks who goes next. A depth-first search runs every
possible order (stateless model checking, as in CHESS or Loom), with Go's apply split into
"started" and "committed", because Go changes a proposal's status only when its apply
commits. A "tamper" actor changes the stored content at any step (no public API does
this today; it stands for anything that could).

Two-actor combinations are exhaustive. The three-actor one (approve + reconcile +
tamper) is bounded to schedules with at most 2 preemptions (switching away from an
actor that could have gone on), as in CHESS: most concurrency bugs need few, but it is
not every order.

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
                prev = self.trace[-1][0] if self.trace else None
                # Default: let the running actor go on (no preemption); the search tries the rest.
                pick = self.plan[i] if i < len(self.plan) else (prev if prev in enabled else enabled[0])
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

    def _apply(self, pid, want=None):
        s = self.sched_ref[0]
        s.point("go apply waits for the row lock", blocked=lambda: self.inflight)
        self.inflight = True
        try:
            s.point("go apply runs, not committed")
            return self._apply_locked(pid, want)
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

    def apply(self, pid, content_sha256=None):
        self._step("send apply")
        res = super().apply(pid, content_sha256)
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

    def claim(self, *a, **kw):
        self.sched_ref[0].point("record pending->applying (claim)")
        return super().claim(*a, **kw)

    def request(self, *a, **kw):
        self.sched_ref[0].point("record request")
        return super().request(*a, **kw)

    def fail_task(self, *a, **kw):
        self.sched_ref[0].point("record task failed")
        return super().fail_task(*a, **kw)

    def decide(self, *a, **kw):
        self.sched_ref[0].point(f"record ->{a[2]}")
        return super().decide(*a, **kw)


def tamper(ledger, go, metrics, aid):
    """Someone changes the stored content (no public API does this today; Astra round 6)."""
    g = go.go  # the actor's one step point ("start") is where the change happens
    prop = g.proposals[1]
    prop["proposed"] = {**prop["proposed"], "fields": prop["proposed"]["fields"] + [{"name": "sneaky", "type": "text"}]}


def late_request(ledger, go, metrics, aid):
    """The task's request_apply, still running when the task fails (Astra on #6)."""
    ledger.request(1, "editor", "notes", "t1")


def task_fails(ledger, go, metrics, aid):
    ledger.fail_task("t1")


ACTORS = {
    "late_request": late_request,
    "task_fails": task_fails,
    "tamper": tamper,
    "approve": lambda l, g, m, aid: apply_approved(l, g, m, aid, "owner"),
    "approve2": lambda l, g, m, aid: apply_approved(l, g, m, aid, "owner"),
    "reconcile": lambda l, g, m, aid: reconcile(l, g, m, aid, "owner"),
    "reject": lambda l, g, m, aid: reject(l, m, aid, "editor"),
}


def one_run(plan, actors, *, tamper=False, lose=False, start_unknown=False, requested=True):
    ref = [None]
    go = SteppedGo(ref)
    client = LossyClient(go, ref)
    ledger, metrics = SteppedLedger(ref), Metrics()
    ref[0] = Sched([])  # setup runs without stops
    ref[0].point = lambda *a, **k: None
    p = client.propose_fields("notes", FIELDS)
    ledger.track(Tracked(p["id"], "notes", p["status"], "editor",
                         {k: p[k] for k in ("kind", "from_version", "added", "proposed", "content_sha256") if k in p}))
    a = None
    if requested:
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
                fn(ledger, client, metrics, 1)  # the first (only) approval of the run
            except ApprovalError:
                pass  # a 409 or 404 to the losing caller is a correct answer
        return run
    sched.run({n: wrap(ACTORS[n]) for n in actors})
    return sched, go, ledger.get(1), metrics.snapshot()


def check(go, final, m, *, tamper, failed=False):
    gst = go.proposals[1]["status"]
    if final is None:  # the request was refused: nothing may have been applied
        assert go.applies == 0 and failed
        return
    st = final.status
    if failed:
        # A failed task leaves no approval an owner could still approve. One the owner claimed
        # before the task failed may go on (it was approved in time).
        assert st != "pending", st
        if st == "cancelled":
            assert go.applies == 0
    assert go.applies <= 1
    applied = go.contracts.get("notes")
    assert not applied or "sneaky" not in [f["name"] for f in applied["fields"]], "applied content nobody approved"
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


def preemptions(trace_prefix) -> int:
    """Switches away from an actor that could have gone on (as in CHESS's preemption bound)."""
    n = 0
    for (prev, _, _), (pick, enabled, _) in zip(trace_prefix, trace_prefix[1:]):
        if pick != prev and prev in enabled:
            n += 1
    return n


def all_orders(actors, max_preemptions=None, **kw):
    """Depth-first over every schedule (or, with max_preemptions, every schedule with at most
    that many preemptions). Yields the final record state of each."""
    stack, seen = [[]], 0
    while stack:
        plan = stack.pop()
        sched, go, final, m = one_run(plan, actors, **kw)
        seen += 1
        steps = [f"{p}:{lbl}" for p, _, lbl in sched.trace]
        try:
            check(go, final, m, tamper=kw.get("tamper", False), failed="task_fails" in actors)
        except AssertionError as e:
            raise AssertionError(f"invariant broken ({e}) after order:\n  " + "\n  ".join(steps) +
                                 f"\n  -> record {final.status if final else None}, Go {go.proposals[1]['status']}, "
                                 f"applies {go.applies}")
        for i in range(len(plan), len(sched.trace)):
            pick, enabled, _ = sched.trace[i]
            for alt in enabled:
                if alt != pick:
                    if max_preemptions is not None:
                        prev = sched.trace[i - 1][0] if i else None
                        extra = 1 if (prev is not None and alt != prev and prev in enabled) else 0
                        if preemptions(sched.trace[:i]) + extra > max_preemptions:
                            continue
                    stack.append([p for p, _, _ in sched.trace[:i]] + [alt])
        yield final.status if final else None
    assert seen > 1


CASES = [
    (("approve", "reconcile"), {}),
    (("approve", "reconcile"), {"tamper": True}),
    (("approve", "reconcile"), {"lose": True}),
    (("approve", "approve2"), {}),
    (("approve", "reject"), {}),
    (("reconcile", "reconcile"), {"start_unknown": True}),
    (("reconcile", "reconcile"), {"start_unknown": True, "lose": True}),
    (("approve", "tamper"), {}),
    # Three actors: bounded to 2 preemptions (NOT every order), to keep the file near a minute.
    (("approve", "reconcile", "tamper"), {"max_preemptions": 2}),
    (("reconcile", "tamper"), {"start_unknown": True}),
    # Astra on #6: a failed task, its late request_apply and the owner's approve, in every order.
    (("approve", "task_fails"), {}),
    (("late_request", "task_fails", "approve"), {"requested": False}),
]


@pytest.mark.parametrize("actors,kw", CASES, ids=[f"{'+'.join(a)}{''.join('-' + k for k in kw)}" for a, kw in CASES])
def test_every_order_keeps_record_and_go_in_agreement(actors, kw):
    if actors == ("reconcile", "reconcile"):
        actors = ("reconcile", "reconcile2")
        ACTORS["reconcile2"] = ACTORS["reconcile"]
    finals = list(all_orders(actors, **kw))
    print(f"{'+'.join(actors)}{kw}: {len(finals)} orders")
    assert len(finals) > 5  # every combination's search size is checked, not only the first
    # Something real happens in some order, so the search is not vacuous.
    if not kw.get("tamper") and "reject" not in actors:
        assert "applied" in finals
    if "task_fails" in actors:  # some orders are refused or withdrawn by the record itself
        assert {"cancelled", None} & set(finals), set(finals)
    if kw.get("tamper"):
        assert set(finals) <= {"failed", "applying", "unknown"}
    if "tamper" in actors:  # some orders apply before the change, some refuse after it
        assert "applied" in finals and "failed" in finals, set(finals)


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
