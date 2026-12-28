"""OpenAI Responses API with function tools."""

from __future__ import annotations

from typing import Any

import openai

from . import DONE, REFUSED, TOOL_CALLS, TRUNCATED, UNEXPECTED, ModelError, ToolCall, ToolResult, Turn


def map_error(e: Exception) -> ModelError:
    if isinstance(e, openai.APITimeoutError):
        return ModelError("timeout")
    if isinstance(e, openai.RateLimitError):
        return ModelError("rate_limited")
    if isinstance(e, openai.APIConnectionError):
        return ModelError("connection")
    if isinstance(e, (openai.AuthenticationError, openai.PermissionDeniedError)):
        return ModelError("auth")
    if isinstance(e, openai.BadRequestError):
        return ModelError("bad_request")
    return ModelError("server")


class OpenAIProvider:
    name = "openai"

    def __init__(self, model: str, effort: str | None = None, *, timeout_s: float = 60.0, max_retries: int = 2,
                 api_key: str | None = None, http_client: Any = None):
        if not model:
            raise ValueError("OpenAIProvider needs a model name")
        # api_key=None: the SDK reads OPENAI_API_KEY itself.
        self.client = openai.OpenAI(api_key=api_key, timeout=timeout_s, max_retries=max_retries,
                                    http_client=http_client)
        self.model, self.effort = model, effort

    def start(self, system: str, user_message: str, tools: list[dict]) -> "OpenAIConversation":
        return OpenAIConversation(self, system, user_message, tools)


class OpenAIConversation:
    def __init__(self, p: OpenAIProvider, system: str, user_message: str, tools: list[dict]):
        self.p, self.system = p, system
        self.tools = [{"type": "function", "name": t["name"], "description": t["description"],
                       "parameters": t["schema"], "strict": True} for t in tools]
        self.items: list[Any] = [{"role": "user", "content": user_message}]

    def step(self, timeout_s: float | None = None) -> Turn:
        kw: dict[str, Any] = {"model": self.p.model, "instructions": self.system, "input": self.items}
        if self.tools:
            kw["tools"] = self.tools
        if self.p.effort:
            kw["reasoning"] = {"effort": self.p.effort}
        if timeout_s is not None:
            kw["timeout"] = timeout_s
        try:
            r = self.p.client.responses.create(**kw)
        except openai.APIError as e:
            raise map_error(e) from None
        # Output items (reasoning and function calls included) go back as input on the next call.
        self.items += [item.model_dump(mode="json", exclude_none=True) for item in r.output]
        calls = [ToolCall(i.call_id, i.name, i.arguments) for i in r.output if i.type == "function_call"]
        refused = any(getattr(c, "type", "") == "refusal"
                      for i in r.output if i.type == "message" for c in (i.content or []))
        text = r.output_text or ""
        u = {"input_tokens": getattr(r.usage, "input_tokens", 0) or 0,
             "output_tokens": getattr(r.usage, "output_tokens", 0) or 0} if r.usage else {}
        if r.status == "incomplete":
            reason = getattr(r.incomplete_details, "reason", None)
            return Turn(REFUSED if reason == "content_filter" else TRUNCATED, text, **u)
        if refused:
            return Turn(REFUSED, text, **u)
        if calls:
            return Turn(TOOL_CALLS, text, calls, **u)
        if r.status == "completed":
            return Turn(DONE, text, **u)
        return Turn(UNEXPECTED, text, **u)

    def add_tool_results(self, results: list[ToolResult]) -> None:
        for res in results:
            self.items.append({"type": "function_call_output", "call_id": res.call_id, "output": res.content})
