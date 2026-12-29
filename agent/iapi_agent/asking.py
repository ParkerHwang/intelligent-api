"""Asks the person at this computer a yes-or-no question that the model cannot answer for them.

On a Mac: a window of the system's own, because the apps do not always pass a question on. Codex
0.177.4 shows an MCP form (elicitation) when it runs with its default permissions. With full access
it declines the form unseen unless the app asked for forms, and it even *accepts* a form that has no
fields. So the form here has a field that must come back true, and an empty yes counts as no.

Elsewhere, or when the Mac cannot open a window (no one is logged in): that form.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from dataclasses import dataclass
from typing import Literal

import mcp_types as types
from mcp.shared.exceptions import MCPError

SECONDS = 120  # Codex gives a tool call 60 to 300 seconds, depending on its version

# "yes" and "no" are the person's. "late": the window closed by itself. "unasked": nobody can be
# asked. "not_shown_or_no": the app returned a no, which may be its own.
Answer = Literal["yes", "no", "late", "unasked", "not_shown_or_no"]

# The texts are arguments, never part of the script. Cancel is the button that Return presses.
_WINDOW = """on run argv
  try
    tell current application to activate
  end try
  set r to display dialog (item 1 of argv) with title (item 2 of argv) buttons {item 3 of argv, item 4 of argv} default button 1 cancel button 1 with icon caution giving up after (item 5 of argv as integer)
  if gave up of r then return "late"
  if button returned of r is (item 4 of argv) then return "yes"
  return "no"
end run"""


@dataclass(frozen=True)
class Question:
    title: str
    text: str
    no: str
    yes: str


async def _run(*command: str, seconds: float) -> tuple[int, str, str]:
    # stdin is closed: this process's own carries the MCP messages.
    p = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL,
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        async with asyncio.timeout(seconds):
            out, err = await p.communicate()
        return p.returncode or 0, out.decode(errors="replace").strip(), err.decode(errors="replace").strip()
    finally:  # also when the chat was stopped while the window was open
        if p.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                p.kill()


async def korean() -> bool:
    if sys.platform == "darwin":  # an app does not get the terminal's LANG
        with contextlib.suppress(OSError, TimeoutError):
            code, out, _ = await _run("/usr/bin/defaults", "read", "-g", "AppleLanguages", seconds=5)
            if code == 0:
                return out.lstrip("( \n\t\"").startswith("ko")
    said = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG") or ""
    return said.startswith("ko")


async def _window(q: Question) -> Answer:
    try:
        code, out, err = await _run("/usr/bin/osascript", "-e", _WINDOW, q.text, q.title, q.no, q.yes, str(SECONDS),
                                    seconds=SECONDS + 10)
    except TimeoutError:
        return "late"
    except OSError:
        return "unasked"
    if code == 0:
        return "yes" if out == "yes" else "late" if out == "late" else "no"
    return "no" if "-128" in err else "unasked"  # -128: the person cancelled


def _form(q: Question) -> types.ElicitRequestFormParams:
    # No title on the form itself: the ChatGPT app for Windows refused forms with one (openai/codex#46003).
    return types.ElicitRequestFormParams(message=q.text, requested_schema={
        "type": "object", "required": ["confirmed"],
        "properties": {"confirmed": {"type": "boolean", "title": q.yes, "default": False}}})


def read_form(r: object) -> Answer:
    if not isinstance(r, types.ElicitResult):
        return "no"
    if r.action == "accept":
        return "yes" if (r.content or {}).get("confirmed") is True else "no"
    return "not_shown_or_no"


async def ask_person(q: Question, ctx) -> Answer | types.ElicitRequest:
    """An ElicitRequest: the app must be asked in the tool's own answer (MCP from 2026-07-28 on, which
    Codex speaks). It then makes the same call again, with the person's answer beside the arguments."""
    if sys.platform == "darwin" and (answer := await _window(q)) != "unasked":
        return answer
    can = ctx.session.client_capabilities
    if can is None or can.elicitation is None:
        return "unasked"
    form = _form(q)
    if not ctx.session.can_send_request:
        return types.ElicitRequest(params=form)
    try:
        async with asyncio.timeout(SECONDS):
            return read_form(await ctx.session.elicit_form(form.message, form.requested_schema, ctx.request_id))
    except TimeoutError:
        return "late"
    except MCPError:
        return "unasked"
