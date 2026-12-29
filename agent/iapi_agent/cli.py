"""iapi-agent serve | mcp | approve [ID] | add-user NAME ROLE | connect-plugin | disconnect-plugin"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .auth import Role, add_user
from .config import LOOPBACK_HOSTS, Settings, provider_setup_problem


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
    a = ap.parse_args(argv)

    if a.cmd == "add-user":
        # The same file `serve` reads: --users-file, else IAPI_AGENT_USERS_FILE, else the default.
        env = os.environ.get("IAPI_AGENT_USERS_FILE")
        path = a.users_file or (Path(env) if env else
                                Settings.__dataclass_fields__["users_file"].default_factory())  # type: ignore[misc]
        try:
            key = add_user(path, a.name, Role(a.role))
        except ValueError as e:
            print(f"{e} in {path}. If you lost its key, add a user with another name.", file=sys.stderr)
            return 2
        print(f"added {a.name} ({a.role}) to {path}")
        print(f"key (shown once, keep it private): {key}")
        return 0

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
        from .connection import saved_env
        env = {**saved_env(), **os.environ}  # a plain terminal may not have the settings connect-plugin saved
        return approve(approval_url(env), require_loopback_url(env.get("IAPI_URL") or "http://127.0.0.1:8787"), a.id)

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
