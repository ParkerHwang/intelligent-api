"""`iapi-agent approve`: look at a waiting change and decide on it, in a terminal.

The same two HTTP calls as the curl steps (list, then approve or reject one
id), so the approval server keeps every check. The owner's key is asked for
each time and never stored: an agent on this computer can start this command
but has no key to give it.
"""

from __future__ import annotations

import sys
from getpass import getpass
from typing import Callable

import httpx

from .auth import KEY_PREFIX


def plain(text: object) -> str:
    """An agent wrote some of this text; keep control characters out of the terminal."""
    return "".join(c if c.isprintable() else "\N{REPLACEMENT CHARACTER}" for c in str(text))


def _field(f: dict, sign: str) -> str:
    out = f"    {sign} {plain(f.get('name'))}: {plain(f.get('type'))}"
    if f.get("required"):
        out += ", required"
    if f.get("default") is not None:
        out += f", default {plain(repr(f['default']))}"
    return out


def describe(a: dict) -> list[str]:
    c = a.get("change") or {}
    new = c.get("proposed") or {}
    name = plain(a.get("resource"))
    if c.get("from_version"):
        head = f"extend the API {name} (v{c['from_version']} to v{new.get('version')})"
    else:
        head = f"make a new API {name} (v{new.get('version')})"
    added = {f.get("name") for f in c.get("added") or []}
    return [f"#{a.get('id')}  {head}",
            *(_field(f, "+" if not c.get("from_version") or f.get("name") in added else " ")
              for f in new.get("fields") or []),
            f"    asked by {plain(a.get('requested_by'))}, who wrote: {plain(a.get('summary'))}"]


def lost_key(owners: list[str], program: str) -> list[str]:
    """What to do without the key. A new key replaces the lost one, which then stops working."""
    if not owners:
        return ["There is no owner yet. Make one and save the key it prints:", f"  {program} add-user me owner"]
    which = f" (your owner name: {', '.join(plain(o) for o in owners)})" if len(owners) > 1 else ""
    return [f"Lost it? Make a new one, save it, then run approve again{which}:", f"  {program} new-key {plain(owners[0])}"]


def _ask_owner_key(http: httpx.Client, say, ask_key, owners: list[str], program: str) -> tuple[dict, httpx.Response] | None:
    say(f"Approving needs your owner key. It starts with {KEY_PREFIX} and was shown once, when you ran "
        "`iapi-agent add-user ... owner`.")
    say("It is not your computer's password or your ChatGPT password. Press Enter if you do not have it.")
    for left in (2, 1, 0):
        key = ask_key("Owner key (stays hidden while you paste): ").strip()
        if not key:
            break
        if not key.startswith(KEY_PREFIX):  # perhaps a password: do not send it anywhere
            say(f"That is not an owner key: it does not start with {KEY_PREFIX}. It was not sent or saved.")
        else:
            head = {"Authorization": "Bearer " + key}
            r = http.get("/agent/approvals", headers=head)
            if r.status_code != 401:
                return head, r
            say("The approval server does not know that key.")
        if left:
            say("Try again, or press Enter if you do not have it.")
    for line in lost_key(owners, program):
        say(line)
    say("Nothing was changed; the request is still waiting.")
    return None


def approve(url: str, go_url: str, wanted: int | None = None, *, owners: list[str] | None = None,
            program: str = "iapi-agent", say: Callable[[str], None] = print, ask: Callable[[str], str] = input, ask_key: Callable[[str], str] = getpass,
            http: httpx.Client | None = None, interactive: bool | None = None) -> int:
    if not (sys.stdin.isatty() if interactive is None else interactive):
        say("approve is for a person at a terminal; nothing was done")
        return 2
    http = http or httpx.Client(base_url=url, timeout=60)
    try:
        if "provider" not in http.get("/healthz").json():
            raise ValueError
    except (httpx.HTTPError, ValueError, TypeError):
        say(f"the approval server does not answer on {url}. Start it in another terminal: {program} serve")
        return 1
    try:
        got = _ask_owner_key(http, say, ask_key, owners or [], program)
        if got is None:
            return 1
        head, r = got
        if r.status_code != 200:
            say(f"the approval server answered {r.status_code}; nothing was done")
            return 1
        waiting = [a for a in r.json() if a.get("status") == "pending"]
        if wanted is not None:
            waiting = [a for a in waiting if a.get("id") == wanted]
        if not waiting:
            say("nothing is waiting for approval" + (f" with number {wanted}" if wanted is not None else ""))
            return 0
        for a in waiting:
            for line in describe(a):
                say(line)
        if len(waiting) > 1:
            pick = ask("Which number? (Enter to leave) ").strip().lstrip("#")
            chosen = next((a for a in waiting if str(a["id"]) == pick), None)
            if chosen is None:
                say("nothing was changed")
                return 0
        else:
            chosen = waiting[0]
        aid = chosen["id"]
        answer = ask(f"Apply #{aid}? Type yes to apply it, no to reject it, Enter to decide later: ").strip().lower()
        if answer not in ("yes", "no"):
            say("nothing was changed; it is still waiting")
            return 0
        r = http.post(f"/agent/approvals/{aid}/{'approve' if answer == 'yes' else 'reject'}", headers=head)
        out = r.json()
    except (EOFError, KeyboardInterrupt):
        say("\nnothing was changed")
        return 1
    except (httpx.HTTPError, ValueError):
        say("no clear answer from the approval server. Look at the list again before you decide again.")
        return 1
    if r.status_code != 200:
        say(f"not done: {plain(out.get('detail', r.status_code) if isinstance(out, dict) else r.status_code)}")
        return 1
    status, result = out.get("status"), out.get("result") or {}
    if status == "applied":
        say(f"applied. The API is at {go_url}/api/{plain(chosen['resource'])}")
        return 0
    if status == "rejected":
        say("rejected; nothing was applied")
        return 0
    say(f"{plain(status)}: {plain(result.get('error') or result.get('note') or '')}")
    if status == "unknown":
        say(f"It may or may not have been applied. When the server answers again, settle it with "
            f"POST /agent/approvals/{aid}/reconcile (agent/README.md).")
    return 1
