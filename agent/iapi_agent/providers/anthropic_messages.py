"""Anthropic Messages API with client tools (manual loop, so approval gates stay outside the model)."""

from __future__ import annotations

from typing import Any

import anthropic

from . import DONE, REFUSED, SCHEMA_FAILED, TOOL_CALLS, TRUNCATED, UNEXPECTED, ModelError, ToolCall, ToolResult, Turn

DEFAULT_MODEL = "claude-opus-5-6"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


def map_error(e: Exception) -> ModelError:
    # APITimeoutError is a subclass of APIConnectionError: check it first.
    if isinstance(e, anthropic.APITimeoutError):
        return ModelError("timeout")
    if isinstance(e, anthropic.RateLimitError):
        return ModelError("rate_limited")
    if isinstance(e, anthropic.APIConnectionError):
        return ModelError("connection")
    if isinstance(e, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return ModelError("auth")
    if isinstance(e, anthropic.BadRequestError):
        return ModelError("bad_request")
    return ModelError("server")


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, model: str = DEFAULT_MODEL, effort: str | None = "medium", *, timeout_s: float = 60.0,
                 max_retries: int = 2, max_tokens: int = 16000, fallbacks: bool = True,
                 api_key: str | None = None, http_client: Any = None):
        # api_key=None: the SDK finds credentials itself (ANTHROPIC_API_KEY or an `ant auth login` profile).
        self.client = anthropic.Anthropic(api_key=api_key, timeout=timeout_s, max_retries=max_retries,
                                          http_client=http_client)
        self.model, self.effort, self.max_tokens, self.fallbacks = model, effort, max_tokens, fallbacks

    def start(self, system: str, user_message: str, tools: list[dict]) -> "AnthropicConversation":
        return AnthropicConversation(self, system, user_message, tools)


class AnthropicConversation:
    def __init__(self, p: AnthropicProvider, system: str, user_message: str, tools: list[dict]):
        self.p, self.system = p, system
        self.tools = [{"name": t["name"], "description": t["description"], "input_schema": t["schema"],
                       "strict": True} for t in tools]
        self.messages: list[dict] = [{"role": "user", "content": user_message}]

    def step(self, timeout_s: float | None = None) -> Turn:
        kw: dict[str, Any] = {"model": self.p.model, "max_tokens": self.p.max_tokens, "system": self.system,
                              "messages": self.messages}
        if self.tools:
            kw["tools"] = self.tools
        if self.p.effort:
            kw["output_config"] = {"effort": self.p.effort}
        if timeout_s is not None:
            kw["timeout"] = timeout_s
        try:
            if self.p.fallbacks:
                # On a policy decline the API re-runs the request on a fallback model in the same call.
                r = self.p.client.beta.messages.create(**kw, betas=[FALLBACK_BETA], fallbacks="default")
            else:
                r = self.p.client.messages.create(**kw)
        except anthropic.APIError as e:
            raise map_error(e) from None
        # Send the content back unchanged (thinking and fallback blocks included).
        self.messages.append({"role": "assistant", "content": r.content})
        text = "".join(getattr(b, "text", "") for b in r.content if b.type == "text")
        usage = {"input_tokens": getattr(r.usage, "input_tokens", 0) or 0,
                 "output_tokens": getattr(r.usage, "output_tokens", 0) or 0}
        if r.stop_reason == "tool_use":
            calls = [ToolCall(b.id, b.name, b.input) for b in r.content if b.type == "tool_use"]
            return Turn(TOOL_CALLS, text, calls, **usage)
        end = {"end_turn": DONE, "stop_sequence": DONE, "refusal": REFUSED, "max_tokens": TRUNCATED,
               "schema_enforcement_failed": SCHEMA_FAILED}.get(r.stop_reason or "", UNEXPECTED)
        return Turn(end, text, **usage)

    def add_tool_results(self, results: list[ToolResult]) -> None:
        # All results of one turn go back in one user message.
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": r.call_id, "content": r.content, "is_error": r.is_error}
            for r in results]})
