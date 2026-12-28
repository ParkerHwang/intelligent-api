"""TEST DOUBLE for the model APIs. Used only by tests and the bench.

A FakeModel plays a fixed script of turns. It sits behind the real
`anthropic` / `openai` SDK clients as an HTTP transport, so the SDKs' own
request building, response parsing, retries and timeouts run for real; only
the model's answers are scripted. It records every request body, so tests
can check what was sent (which tools were offered, that no secret leaked).
"""

from __future__ import annotations

import itertools
import json
import threading
from dataclasses import dataclass, field
from typing import Any

import httpx2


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
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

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
            return httpx2.Response(200, json=self._anthropic(step) if wire == "anthropic" else self._openai(step))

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
        for name, args in s.calls:
            if not isinstance(args, dict):  # the Messages API always gives an object
                args = {"_raw": args}
            content.append({"type": "tool_use", "id": f"toolu_{next(self._ids):04d}", "name": name, "input": args})
        return {"id": f"msg_{next(self._ids):04d}", "type": "message", "role": "assistant", "model": "fake",
                "content": content, "stop_reason": s.resolved_end(), "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1}}

    def _openai(self, s: Step) -> dict:
        out: list[dict] = []
        for name, args in s.calls:
            n = next(self._ids)
            out.append({"type": "function_call", "id": f"fc_{n:04d}", "call_id": f"call_{n:04d}", "name": name,
                        "arguments": args if isinstance(args, str) else json.dumps(args), "status": "completed"})
        end = s.resolved_end()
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
