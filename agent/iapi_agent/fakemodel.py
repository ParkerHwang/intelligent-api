"""TEST DOUBLE for the model APIs. Used only by tests and the bench.

A FakeModel plays a fixed script of turns. It sits behind the real
`anthropic` / `openai` SDK clients as an HTTP transport, so the SDKs' own
request building, response parsing, retries and timeouts run for real; only
the model's answers are scripted. It records every request body, so tests
can check what was sent (which tools were offered, that no secret leaked).

It is strict about the tool loop, like a real API: after a turn with tool
calls, the next request must carry one result for each call id, or it
answers 400. Scripted arguments can use `Ref("id")` to take a value from a
tool result the agent actually sent back, so a script never hard-codes ids.
"""

from __future__ import annotations

import itertools
import json
import threading
from dataclasses import dataclass, field
from typing import Any

import httpx2


@dataclass(frozen=True)
class Ref:
    """A value from a tool result the agent sent back: `back`=1 is the newest result."""
    path: str
    back: int = 1


@dataclass
class Step:
    """One scripted model answer.

    calls: [(tool_name, arguments_dict_or_raw_json_text)]
    end:   "tool_use" | "end_turn" | "refusal" | "max_tokens"
    error: None | "timeout" | "429" | "500" | "401". The error repeats for error_times HTTP
           attempts. Then, with recover=True, the step's normal answer is sent (an SDK retry that
           works); with recover=False the step is used up and the next attempt gets the next step.
    """
    text: str = ""
    calls: list[tuple[str, Any]] = field(default_factory=list)
    end: str | None = None
    error: str | None = None
    error_times: int = 10**6  # default: fail every attempt
    recover: bool = False

    def resolved_end(self) -> str:
        return self.end or ("tool_use" if self.calls else "end_turn")


def _result_ids(body: dict, wire: str) -> list[str]:
    if wire == "anthropic":
        msgs = body.get("messages") or []
        last = msgs[-1] if msgs else {}
        if last.get("role") != "user" or not isinstance(last.get("content"), list):
            return []
        return [b.get("tool_use_id") for b in last["content"] if isinstance(b, dict) and b.get("type") == "tool_result"]
    return [i.get("call_id") for i in body.get("input") or [] if isinstance(i, dict) and i.get("type") == "function_call_output"]


def _fresh(body: dict, wire: str) -> bool:
    if wire == "anthropic":
        return len(body.get("messages") or []) == 1
    return not any(isinstance(i, dict) and i.get("type") in ("function_call", "message") for i in body.get("input") or [])


def _results(body: dict, wire: str) -> list[str]:
    """Every tool result's content the agent has sent back so far, oldest first."""
    if wire == "anthropic":
        out = []
        for m in body.get("messages") or []:
            if isinstance(m.get("content"), list):
                out += [b.get("content", "") for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_result"]
        return out
    return [i.get("output", "") for i in body.get("input") or [] if isinstance(i, dict) and i.get("type") == "function_call_output"]


def say(text: str) -> Step:
    return Step(text=text)


def call(name: str, args: Any, text: str = "") -> Step:
    return Step(text=text, calls=[(name, args)])


class FakeModel:
    def __init__(self, script: list[Step]):
        self.script = list(script)
        self.requests: list[dict] = []
        self.http_attempts = 0
        self._i = 0
        self._err_left: int | None = None
        self._results: list[str] = []
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._expect: list[str] = []  # call ids whose results the next request must carry
        self.violations: list[str] = []

    # -- transports -----------------------------------------------------
    def handler(self, wire: str):
        return lambda r: self._handle(r, wire)

    def anthropic_client(self) -> httpx2.Client:
        return httpx2.Client(transport=httpx2.MockTransport(lambda r: self._handle(r, "anthropic")))

    def openai_client(self) -> httpx2.Client:
        return httpx2.Client(transport=httpx2.MockTransport(lambda r: self._handle(r, "openai")))

    def raw_bodies(self) -> str:
        return "\n".join(json.dumps(r) for r in self.requests)

    # -- internals ------------------------------------------------------
    def _handle(self, req: httpx2.Request, wire: str) -> httpx2.Response:
        with self._lock:
            self.http_attempts += 1
            body = json.loads(req.content or b"{}")
            self.requests.append(body)
            got = _result_ids(body, wire)
            if _fresh(body, wire):  # a new conversation (a new task) owes no results
                self._expect = []
            if self._expect and not set(self._expect) <= set(got):
                self.violations.append(f"missing tool results for {sorted(set(self._expect) - set(got))}")
                return httpx2.Response(400, json=self._bad(wire, "tool results missing or call ids wrong"))
            self._results = _results(body, wire)
            if self._i >= len(self.script):
                return httpx2.Response(500, json={"error": {"type": "api_error", "message": "script exhausted"}})
            step = self.script[self._i]
            if step.error:
                if self._err_left is None:
                    self._err_left = step.error_times
                if self._err_left > 0:
                    self._err_left -= 1
                    if self._err_left == 0 and not step.recover:
                        self._i += 1
                        self._err_left = None
                    return self._error(step.error, wire, req)
            self._i += 1
            self._err_left = None
            try:
                answer = self._anthropic(step) if wire == "anthropic" else self._openai(step)
            except LookupError as e:  # a Ref pointed at a result the agent never sent
                self.violations.append(str(e))
                return httpx2.Response(400, json=self._bad(wire, str(e)))
            return httpx2.Response(200, json=answer)

    def _bad(self, wire: str, msg: str) -> dict:
        if wire == "anthropic":
            return {"type": "error", "error": {"type": "invalid_request_error", "message": msg}}
        return {"error": {"type": "invalid_request_error", "message": msg, "code": None}}

    def _resolve(self, v: Any) -> Any:
        if isinstance(v, Ref):
            if len(self._results) < v.back:
                raise LookupError(f"Ref({v.path!r}, back={v.back}): only {len(self._results)} tool results sent")
            cur: Any = json.loads(self._results[-v.back])
            for part in v.path.split("."):
                if not isinstance(cur, dict) or part not in cur:
                    raise LookupError(f"Ref({v.path!r}): not in the tool result")
                cur = cur[part]
            return cur
        if isinstance(v, dict):
            return {k: self._resolve(x) for k, x in v.items()}
        if isinstance(v, list):
            return [self._resolve(x) for x in v]
        return v

    def _error(self, kind: str, wire: str, req: httpx2.Request) -> httpx2.Response:
        if kind == "timeout":
            raise httpx2.ReadTimeout("scripted timeout", request=req)
        status = int(kind)
        etype = {429: "rate_limit_error", 401: "authentication_error"}.get(status, "api_error")
        headers = {"retry-after-ms": "1"} if status == 429 else {}
        if wire == "anthropic":
            return httpx2.Response(status, headers=headers, json={"type": "error", "error": {"type": etype, "message": "scripted"}})
        return httpx2.Response(status, headers=headers, json={"error": {"type": etype, "message": "scripted", "code": None}})

    def _anthropic(self, s: Step) -> dict:
        content: list[dict] = []
        if s.text:
            content.append({"type": "text", "text": s.text})
        ids = []
        for name, args in s.calls:
            args = self._resolve(args)
            if not isinstance(args, dict):  # the Messages API always gives an object
                args = {"_raw": args}
            cid = f"toolu_{next(self._ids):04d}"
            ids.append(cid)
            content.append({"type": "tool_use", "id": cid, "name": name, "input": args})
        self._expect = ids if s.resolved_end() == "tool_use" else []
        return {"id": f"msg_{next(self._ids):04d}", "type": "message", "role": "assistant", "model": "fake",
                "content": content, "stop_reason": s.resolved_end(), "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1}}

    def _openai(self, s: Step) -> dict:
        out: list[dict] = []
        ids = []
        for name, args in s.calls:
            args = self._resolve(args)
            n = next(self._ids)
            ids.append(f"call_{n:04d}")
            out.append({"type": "function_call", "id": f"fc_{n:04d}", "call_id": f"call_{n:04d}", "name": name,
                        "arguments": args if isinstance(args, str) else json.dumps(args), "status": "completed"})
        end = s.resolved_end()
        self._expect = ids if end == "tool_use" else []
        if end == "refusal":
            out.append({"type": "message", "id": f"m_{next(self._ids):04d}", "role": "assistant", "status": "completed",
                        "content": [{"type": "refusal", "refusal": s.text or "declined"}]})
        elif s.text:
            out.append({"type": "message", "id": f"m_{next(self._ids):04d}", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": s.text, "annotations": []}]})
        status, incomplete = "completed", None
        if end == "max_tokens":
            status, incomplete = "incomplete", {"reason": "max_output_tokens"}
        return {"id": f"resp_{next(self._ids):04d}", "object": "response", "created_at": 0, "model": "fake",
                "status": status, "incomplete_details": incomplete, "output": out, "parallel_tool_calls": True,
                "tool_choice": "auto", "tools": [], "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}


def make_provider(wire: str, model: FakeModel, *, timeout_s: float = 5.0, max_retries: int = 2):
    """A real provider class whose HTTP goes to the fake."""
    if wire == "anthropic":
        from .providers.anthropic_messages import AnthropicProvider
        return AnthropicProvider("claude-opus-5-6", "medium", timeout_s=timeout_s, max_retries=max_retries,
                                 api_key="test-not-a-real-key", http_client=model.anthropic_client())
    from .providers.openai_responses import OpenAIProvider
    return OpenAIProvider("test-openai-model", None, timeout_s=timeout_s, max_retries=max_retries,
                          api_key="test-not-a-real-key", http_client=model.openai_client())
