"""iapi-agent serve | mcp | approve [ID] | add-user NAME ROLE | new-key NAME | connect-plugin | disconnect-plugin
share | unshare [NAME] (on the computer with the server) | link CODE | unlink (on the other one)"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .auth import Role, add_user
from .config import LOOPBACK_HOSTS, Settings, provider_setup_problem


def _show_key(name: str, role: Role, key: str) -> None:
    from .connection import command
    if role is Role.owner:
        print("Save the key below now, for example in your password manager: `iapi-agent approve` asks for it, "
              "and it is not shown again.")
    print(f"If you lose it: {command()} new-key {name}")
    print(f"key (shown once, keep it private): {key}")


def new_key_for(name: str) -> int:
    from .auth import UserStore, replace_key
    from .connection import PLUGIN_USER, saved_env, users_file
    path = users_file({**saved_env(), **os.environ})
    if name == PLUGIN_USER:
        print("the plugin's key is not shown to anyone; `iapi-agent connect-plugin` replaces it if it is lost",
              file=sys.stderr)
        return 2
    if UserStore.load(path).named(name) is None:
        print(f"there is no user {name!r} in {path}", file=sys.stderr)
        return 2
    if not sys.stdin.isatty():
        print("new-key is for a person at a terminal; nothing was changed", file=sys.stderr)
        return 2
    if input(f"Replace the key of {name}? The old key stops working at once. Type yes: ").strip().lower() != "yes":
        print("nothing was changed")
        return 0
    key, role = replace_key(path, name)
    _show_key(name, role, key)
    return 0


def _link_command(a: argparse.Namespace) -> int:
    import asyncio

    from . import link
    env = dict(os.environ)
    try:
        if a.cmd == "unshare":
            return link.unshare(a.name)
        if a.cmd == "share":
            return asyncio.run(link.share(env, name=a.name, want_code=a.new_code, minutes=a.minutes,
                                          same_network=a.same_network))
        if a.cmd == "unlink":
            return asyncio.run(link.unlink())
        if a.code and not sys.stdin.isatty():  # like new-key and approve; a chat has link_computer, which asks
            print("link CODE is for a person at a terminal; nothing was changed. In a chat, paste the code there.",
                  file=sys.stderr)
            return 2
        return asyncio.run(link.link(a.code, name=a.name) if a.code else link.check())
    except link.LinkError as e:
        print(e, file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="iapi-agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="run the agent HTTP server (loopback only)")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8790)
    mp = sub.add_parser("mcp", help="serve the tools over MCP on stdio (key from IAPI_AGENT_KEY)")
    mp.add_argument("--plugin", action="store_true", help="use the key and settings saved by connect-plugin")
    apr = sub.add_parser("approve", help="look at a waiting change and apply or reject it (asks for your owner key)")
    apr.add_argument("id", type=int, nargs="?")
    sub.add_parser("connect-plugin", help="let the ChatGPT or Codex plugin on this computer use this server "
                                          "(makes it a key that cannot approve); safe to run again")
    sub.add_parser("disconnect-plugin", help="revoke the plugin's key and remove its saved connection")
    au = sub.add_parser("add-user", help="add an agent user; prints its key once")
    au.add_argument("name")
    au.add_argument("role", choices=[r.value for r in Role])
    au.add_argument("--users-file", type=Path)
    nk = sub.add_parser("new-key", help="replace a lost key: same user and role, the old key stops working")
    nk.add_argument("name")
    sh = sub.add_parser("share", help="let another of your computers use this computer's server; leave it running")
    sh.add_argument("--new-code", action="store_true", help="also print a code for one more computer")
    sh.add_argument("--name", help="what the other computer calls this one (default: this computer's name)")
    sh.add_argument("--same-network", action="store_true", help="also make a code when no relay answers")
    sh.add_argument("--minutes", type=float, help="stop by itself after this long")
    us = sub.add_parser("unshare", help="list the linked computers, or remove one")
    us.add_argument("name", nargs="?")
    li = sub.add_parser("link", help="make the plugin here use the server of the computer that gave the code")
    li.add_argument("code", nargs="?", help="from `iapi-agent share`; without it, check the link there is")
    li.add_argument("--name", help="what the other computer calls this one (default: this computer's name)")
    sub.add_parser("unlink", help="make the plugin here use this computer's own server again")
    a = ap.parse_args(argv)

    if a.cmd == "add-user":
        # --users-file, else IAPI_AGENT_USERS_FILE, else the file connect-plugin saved, else the default.
        from .connection import saved_env, users_file
        path = a.users_file or users_file({**saved_env(), **os.environ})
        try:
            key = add_user(path, a.name, Role(a.role))
        except ValueError as e:
            print(f"{e} in {path}. If you lost its key, add a user with another name.", file=sys.stderr)
            return 2
        print(f"added {a.name} ({a.role}) to {path}")
        _show_key(a.name, Role(a.role), key)
        return 0

    if a.cmd in ("share", "unshare", "link", "unlink"):
        return _link_command(a)

    if a.cmd == "new-key":
        return new_key_for(a.name)

    if a.cmd == "mcp":
        from .mcp_server import main as mcp_main
        return mcp_main(plugin=a.plugin)

    if a.cmd == "connect-plugin":
        from .connection import connect
        return connect(dict(os.environ))
    if a.cmd == "disconnect-plugin":
        from .connection import disconnect
        return disconnect(dict(os.environ))
    if a.cmd == "approve":
        from .approve_cli import approve
        from .config import approval_url, require_loopback_url
        from .auth import UserStore
        from .connection import command, saved_env, users_file
        env = {**saved_env(), **os.environ}  # a plain terminal may not have the settings connect-plugin saved
        return approve(approval_url(env), require_loopback_url(env.get("IAPI_URL") or "http://127.0.0.1:8787"), a.id,
                       owners=UserStore.load(users_file(env)).names(Role.owner), program=command())

    if a.host not in LOOPBACK_HOSTS:
        print("refusing to listen on a non-loopback address", file=sys.stderr)
        return 2
    problem = provider_setup_problem(dict(os.environ))
    if problem:
        kind, msg = problem
        print(msg, file=sys.stderr)
        if kind == "refuse":
            return 2
    import uvicorn

    from .app import MissingExtra, create_app
    try:
        app = create_app(Settings.from_env())
    except MissingExtra as e:
        print(e, file=sys.stderr)
        return 2
    uvicorn.run(app, host=a.host, port=a.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
