"""In-process counters for the numbers the agent layer reports."""

from __future__ import annotations

import threading
from collections import Counter


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    k = min(len(s) - 1, max(0, round(p / 100 * (len(s) - 1))))
    return round(s[k], 1)


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.c: Counter[str] = Counter()
        self.task_ms: list[float] = []

    def inc(self, key: str, n: int = 1) -> None:
        with self._lock:
            self.c[key] += n

    def task_done(self, ms: float) -> None:
        with self._lock:
            self.task_ms.append(ms)

    def snapshot(self) -> dict:
        with self._lock:
            c = dict(self.c)
            ms = list(self.task_ms)
        tool_total = c.get("tool_calls", 0)
        tool_ok = c.get("tool_calls_ok", 0)
        tasks = c.get("tasks", 0)
        return {
            "tasks": tasks,
            "tasks_succeeded": c.get("tasks_succeeded", 0),
            "tasks_failed": c.get("tasks_failed", 0),
            "task_failures_by_reason": {k[len("task_failed:"):]: v for k, v in sorted(c.items()) if k.startswith("task_failed:")},
            "model_calls": c.get("model_calls", 0),
            "model_input_tokens": c.get("model_input_tokens", 0),
            "model_output_tokens": c.get("model_output_tokens", 0),
            "model_errors_by_kind": {k[len("model_error:"):]: v for k, v in sorted(c.items()) if k.startswith("model_error:")},
            "tool_calls": tool_total,
            "tool_calls_ok": tool_ok,
            "tool_success_rate": round(tool_ok / tool_total, 3) if tool_total else None,
            "tool_errors_by_kind": {k[len("tool_error:"):]: v for k, v in sorted(c.items()) if k.startswith("tool_error:")},
            "blocked_unauthorized": c.get("blocked_unauthorized", 0),
            "blocked_unauthorized_by_kind": {k[len("blocked:"):]: v for k, v in sorted(c.items()) if k.startswith("blocked:")},
            "rate_limited_requests": c.get("rate_limited_requests", 0),
            "approvals_requested": c.get("approvals_requested", 0),
            "approvals_applied": c.get("approvals_applied", 0),
            "approvals_rejected": c.get("approvals_rejected", 0),
            "approvals_apply_failed": c.get("approvals_apply_failed", 0),
            "approvals_cancelled": c.get("approvals_cancelled", 0),
            "approvals_unknown": c.get("approvals_unknown", 0),
            "approvals_reconciled": c.get("approvals_reconciled", 0),
            "approvals_reapplied": c.get("approvals_reapplied", 0),
            "repeated_failing_calls": c.get("repeated_failing_calls", 0),
            "failures_checked_for_data_change": c.get("failures_checked", 0),
            "failures_that_changed_data": c.get("data_changed_on_failure", 0),
            "failures_not_checked": c.get("failure_state_unchecked", 0),
            "task_ms_p50": _pct(ms, 50),
            "task_ms_p95": _pct(ms, 95),
        }
