"""LangChain adapter: the same four tools as LangChain StructuredTools.

For people who already run a LangChain agent. LangChain runs the loop, so this
adapter carries the rules the HTTP loop (loop.py) would otherwise enforce:

- each task gets its own id; the user is looked up again on every call (a removed
  key or changed role takes effect at once);
- a call limit, a deadline, and a stop after the same failing call is repeated;
- one propose at a time per process (each takes a Go advisory lock);
- every call is written to the audit log;
- when the task ends badly (an exception, or `finish(ok=False)`), the approvals it
  asked for are withdrawn, so half-done work is never applied later.

Calling a tool goes through the same ToolExecutor (role check, strict validation,
then the Go server), so LangChain adds no way around the rules. The JSON schema is
passed as-is, so LangChain does not coerce arguments before the executor sees them.
Approvals are written to the same SQLite record (and scope) as the HTTP server, so an
owner approves them there. Optional: `pip install 'iapi-agent[langchain]'`.

    with langchain_task(go, lambda: users.get_by_key(key), ledger, audit=audit) as task:
        agent = create_agent(model, task.tools)   # any LangChain agent
        agent.invoke(...)
    # leaving the block normally keeps the approvals; an exception withdraws them
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Callable

from .approvals import Ledger, cancel_for_task
from .audit import Audit
from .auth import User
from .goclient import GoClient
from .metrics import Metrics
from .tools import ToolExecutor, ToolOutcome, _err, tools_for

_one_propose = threading.Semaphore(1)


class LangChainTask:
    def __init__(self, go: GoClient, user: User | Callable[[], User | None], ledger: Ledger,
                 metrics: Metrics | None = None, audit: Audit | None = None, *, max_calls: int = 30,
                 deadline_s: float = 300.0, task_id: str | None = None, clock=time.monotonic):
        self.go, self.ledger = go, ledger
        self.who = user if callable(user) else (lambda: user)
        self.metrics, self.audit = metrics or Metrics(), audit or Audit(None)
        self.max_calls, self.clock = max_calls, clock
        self.deadline = clock() + deadline_s
        self.task_id = task_id or "langchain-" + uuid.uuid4().hex[:8]
        self.calls = 0
        self.stopped: str | None = None  # why later calls are refused
        self.approvals_requested: list[int] = []
        self._failed_calls: set[str] = set()
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._inflight = 0  # calls running now; finish() waits for them
        u = self.who()
        self.tools = self._tools(u) if u else []

    def run(self, name: str, args: dict) -> ToolOutcome:
        u = self.who()
        with self._lock:
            out = self._guard(u)
            if out is None:
                self.calls += 1
                self._inflight += 1
        new: list[int] = []
        if out is None:
            ex = ToolExecutor(self.go, u, self.ledger, self.metrics, self.task_id,
                              time_left=lambda: max(0.0, self.deadline - self.clock()))
            try:
                if name == "propose_change":
                    with _one_propose:
                        out = ex.run(name, args)
                else:
                    out = ex.run(name, args)
            finally:
                # Record what this call asked for before finish() may run: it waits for us.
                with self._lock:
                    try:
                        new = list(ex.approvals_requested)
                        self.approvals_requested += new
                        if out is not None and not out.ok:
                            self._note_failure(name, args)
                    finally:  # whatever happens above, finish() must not wait forever
                        self._inflight -= 1
                        self._idle.notify_all()
        self.audit.write("langchain_tool", task=self.task_id, user=u.name if u else None,
                         role=u.role.value if u else None, tool=name[:60], ok=out.ok, error=out.error_kind,
                         approvals=new)
        return out

    def _note_failure(self, name: str, args) -> None:
        try:
            key = name + json.dumps(args, sort_keys=True, default=str)
        except (TypeError, ValueError):  # keys that cannot be sorted, from a direct Python call
            key = name + repr(args)
        if key in self._failed_calls:
            self.stopped = "repeated_failing_call"
            self.metrics.inc("repeated_failing_calls")
        self._failed_calls.add(key)

    def _guard(self, u: User | None) -> ToolOutcome | None:
        if u is None:
            self.metrics.inc("blocked_unauthorized")
            return _err("not_permitted", "this agent key is no longer valid; nothing was done")
        if self.stopped:
            return _err("refused", f"this task was stopped ({self.stopped}); nothing was done")
        if self.clock() >= self.deadline:
            self.stopped = "deadline"
            return _err("refused", "this task ran past its deadline; nothing was done")
        if self.calls >= self.max_calls:
            self.stopped = "max_calls"
            return _err("refused", f"this task used its {self.max_calls} tool calls; nothing was done")
        return None

    def finish(self, ok: bool) -> list[int]:
        """Ends the task. No new call starts after this. ok=False withdraws the approvals it asked
        for: the ones already known at once (so an owner cannot approve them while we wait), then,
        after calls already running have ended, any a running request_apply recorded meanwhile.
        Returns the ids withdrawn."""
        with self._lock:
            self.stopped = self.stopped or "finished"
            known = list(self.approvals_requested)
        cancelled = [] if ok else cancel_for_task(self.ledger, self.metrics, known)
        with self._lock:
            self._idle.wait_for(lambda: self._inflight == 0)
            late = [a for a in self.approvals_requested if a not in known]
        if not ok and late:
            cancelled += cancel_for_task(self.ledger, self.metrics, late)
        self.audit.write("langchain_task", task=self.task_id, ok=ok, calls=self.calls,
                         approvals=self.approvals_requested, approvals_cancelled=cancelled)
        return cancelled

    def _tools(self, u: User) -> list:
        from langchain_core.tools import StructuredTool, ToolException

        def make(name: str):
            def run(**kwargs) -> str:
                out = self.run(name, kwargs)
                if not out.ok:
                    raise ToolException(out.content)  # with handle_tool_error=True, LangChain returns it to the model
                return out.content
            return run

        # The tools offered follow the role at the start; every call checks the role again.
        return [StructuredTool.from_function(func=make(t.name), name=t.name, description=t.description,
                                             args_schema=t.schema, handle_tool_error=True)
                for t in tools_for(u.role)]


@contextmanager
def langchain_task(go: GoClient, user, ledger: Ledger, metrics: Metrics | None = None, audit: Audit | None = None,
                   **kw):
    """A LangChainTask that withdraws its approvals if the block raises."""
    task = LangChainTask(go, user, ledger, metrics, audit, **kw)
    try:
        yield task
    except BaseException:
        task.finish(ok=False)
        raise
    task.finish(ok=True)


def langchain_tools(go: GoClient, user: User, ledger: Ledger, metrics: Metrics | None = None, **kw) -> list:
    """The tools of one LangChainTask. The caller then owns the task's end: prefer
    langchain_task(), which withdraws approvals when the agent fails."""
    return LangChainTask(go, user, ledger, metrics, **kw).tools
