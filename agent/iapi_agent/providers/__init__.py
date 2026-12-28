"""Model providers behind one small interface.

A provider holds one conversation. `step()` makes exactly one model call
and returns the tool calls it asked for (or the final text). The agent loop
never runs a tool unless the turn ended because the model asked for tools.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

# Turn endings the loop understands.
TOOL_CALLS = "tool_calls"
DONE = "done"
REFUSED = "refused"
TRUNCATED = "truncated"
SCHEMA_FAILED = "schema_failed"
UNEXPECTED = "unexpected_stop"


class ModelError(Exception):
    """A model call failed after the SDK's own retries. kind is a fixed code."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind  # timeout | rate_limited | connection | auth | bad_request | server


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Any  # dict (Anthropic) or JSON text (OpenAI); validated by the executor


@dataclass
class ToolResult:
    call_id: str
    content: str
    is_error: bool


@dataclass
class Turn:
    end: str
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0


class Conversation(Protocol):
    def step(self, timeout_s: float | None = None) -> Turn:
        """One model call. timeout_s bounds each HTTP attempt (the task's remaining time)."""
        ...
    def add_tool_results(self, results: list[ToolResult]) -> None: ...


class Provider(Protocol):
    name: str
    model: str

    def start(self, system: str, user_message: str, tools: list[dict]) -> Conversation: ...
