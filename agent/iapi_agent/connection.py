"""The saved connection a bundled plugin uses (`iapi-agent connect-plugin`).

A desktop app starts the plugin's tools itself: without your shell's PATH,
without your exported variables, and from a copy of the plugin, so neither
"iapi-agent" nor a path into the repo can be found from there. This module
puts the two things the plugin needs at one fixed place under your home:

  ~/.intelligent-api/bin/iapi-agent           a link to the installed program
  ~/.intelligent-api/plugin-connection.json   an agent key and the settings in use (0600)

The key is made here, on this computer, and never goes into the plugin or the
repo. It is never an owner's key: a plugin can propose and ask, not approve.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .approvals import Ledger
from .auth import Role, User, UserStore, add_user, remove_user, write_private
from .config import Settings, approval_url, default_token_file, require_loopback_url
from .goclient import GoClient

PLUGIN_USER = "chatgpt-plugin"
FORMAT = 1
# Settings copied from the shell that runs connect-plugin, if set there. Not a secret among them:
# IAPI_ADMIN_TOKEN is left out on purpose.
SAVED_URLS = ("IAPI_URL", "IAPI_AGENT_APPROVAL_URL")
SAVED_PATHS = ("IAPI_TOKEN_FILE", "IAPI_AGENT_USERS_FILE", "IAPI_AGENT_DB", "IAPI_AGENT_AUDIT_LOG")
CONNECT = "iapi-agent connect-plugin"
START = "the README's 'Start it again after a restart' has the commands"


def program_link() -> Path:
    return Path.home() / ".intelligent-api" / "bin" / "iapi-agent"


def connection_file() -> Path:
    return Path.home() / ".intelligent-api" / "plugin-connection.json"


@dataclass(frozen=True)
class SetupProblem:
    """Why the tools cannot work now, and the one thing the person can do about it."""
    kind: str
    message: str
    next_step: str


@dataclass(frozen=True)
class Backend:
    go: GoClient
    user: User
    ledger: Ledger
    approval_url: str | None = None


def _read(path: Path) -> dict | None:
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    ok = (isinstance(d, dict) and d.get("format") == FORMAT and isinstance(d.get("key"), str)
          and isinstance(d.get("env"), dict) and all(isinstance(v, str) for v in d["env"].values()))
    return d if ok else None


def command() -> str:
    """How to start this program from any terminal: the link if connect-plugin made it."""
    return "~/.intelligent-api/bin/iapi-agent" if program_link().is_symlink() else "iapi-agent"


def saved_env() -> dict[str, str]:
    saved = _read(connection_file())
    return saved["env"] if saved else {}


def users_file(env: dict[str, str]) -> Path:
    return Path(env.get("IAPI_AGENT_USERS_FILE") or Path.home() / ".intelligent-api" / "agent-users.json")


def _program() -> Path | None:
    """The iapi-agent of the Python environment that is running now."""
    p = Path(sys.executable).parent / "iapi-agent"
    return p if p.is_file() and os.access(p, os.X_OK) else None


def program_problem() -> str | None:
    """Why the fixed link to this program cannot be made, or None."""
    if _program() is None:
        return f"no iapi-agent program next to {sys.executable}: install it first (pip install -e . in agent/)"
    link = program_link()
    if link.exists() and not link.is_symlink():
        return f"{link} exists and is not a link made by this command; move it away first"
    return None


def make_program_link() -> tuple[Path, Path]:
    """Call program_problem() first."""
    link, program = program_link(), _program()
    assert program is not None
    link.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = link.with_name(link.name + ".new")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(program)
    os.replace(tmp, link)
    return link, program


def link_file() -> Path:
    """Exists when the plugin here uses the intelligent-api on another computer (link.py)."""
    return Path.home() / ".intelligent-api" / "link.json"


def connect(env: dict[str, str], say: Callable[[str], None] = print) -> int:
    file = connection_file()
    problem = program_problem()
    if problem:
        say(f"{problem}. Nothing was changed.")
        return 2
    try:
        saved = {k: require_loopback_url(env[k]) for k in SAVED_URLS if env.get(k)}
    except ValueError as e:
        say(f"{e}. Nothing was changed.")
        return 2
    saved |= {k: str(Path(env[k]).expanduser().absolute()) for k in SAVED_PATHS if env.get(k)}

    users = users_file(saved)
    store, old = UserStore.load(users), _read(file)
    mine = store.named(PLUGIN_USER)
    if mine is not None and mine.role is Role.owner:
        say(f"the agent user {PLUGIN_USER!r} has the owner role in {users}. A plugin must not hold an owner's key; "
            "give that user another name first. Nothing was changed.")
        return 2
    key = old["key"] if old and mine is not None and store.authenticate(f"Bearer {old['key']}") == mine else None
    if key is None:
        # First time, or the saved key is lost or was revoked: a new key replaces this user's old one.
        role = mine.role if mine else Role.editor
        if mine:
            remove_user(users, PLUGIN_USER)
        key = add_user(users, PLUGIN_USER, role)
        say(f"added the agent user {PLUGIN_USER!r} ({role.value}): it can {'propose changes, not approve them' if role is Role.editor else 'only read'}")
    else:
        say(f"kept the key of the agent user {PLUGIN_USER!r} ({mine.role.value})")  # type: ignore[union-attr]

    link, program = make_program_link()
    write_private(file, json.dumps({"format": FORMAT, "key": key, "env": saved}, indent=2) + "\n")
    say(f"connected: {link} -> {program}")
    say(f"the plugin's key and settings are in {file} (only you can read it)")

    token_file = Path(saved.get("IAPI_TOKEN_FILE") or default_token_file())
    if env.get("IAPI_ADMIN_TOKEN"):
        say(f"note: IAPI_ADMIN_TOKEN is set here, but it is not saved. The plugin reads {token_file}, so start the "
            "Go server without IAPI_ADMIN_TOKEN.")
    if not token_file.exists():
        say(f"next: start the Go server once; it writes {token_file}, which the plugin needs")
    if not UserStore.load(users).names(Role.owner):
        say("next: make your own key, to approve changes with, and save it: iapi-agent add-user me owner")
    if link_file().exists():
        say("note: the plugin still uses the other computer you linked; `iapi-agent unlink` makes it use this one")
    return 0


def disconnect(env: dict[str, str], say: Callable[[str], None] = print) -> int:
    link, file = program_link(), connection_file()
    old = _read(file)
    users = users_file(old["env"] if old else env)
    gone = remove_user(users, PLUGIN_USER)
    file.unlink(missing_ok=True)
    if link.is_symlink() and not link_file().exists():  # a linked plugin still starts through it
        link.unlink()
    say(f"disconnected: the plugin's key {'no longer works' if gone else 'was already gone'}. "
        "Your APIs, data and approval records were not touched.")
    return 0


class LocalServer:
    """The Go server and the approval record on this computer, opened from settings that may change
    between calls. Makes new clients only when the settings did change."""

    def __init__(self) -> None:
        self._made: tuple[tuple, GoClient, Ledger] | None = None

    def backend(self, env: dict[str, str], user: User, again: str) -> Backend | SetupProblem:
        """`again`: what the person does about a setting that is not usable."""
        try:
            s = Settings.from_env(env)
        except (SystemExit, PermissionError):  # no admin token file that this user can read
            return SetupProblem("server_never_started", "the intelligent-api server has not been started on this computer yet",
                                f"Start PostgreSQL and the Go server in Terminal; {START}.")
        except ValueError as e:
            return SetupProblem("bad_settings", f"a saved setting is not usable: {e}", again)
        want = (s.go_url, s.admin_token, s.ledger_path)
        if self._made is None or self._made[0] != want:
            try:
                ledger = Ledger(s.ledger_path, scope=s.go_url)
            except RuntimeError as e:  # a record file in an older format; the text says what to do
                return SetupProblem("old_record_file", "the approval record file cannot be used", str(e))
            self._made = (want, GoClient(s.go_url, s.admin_token, s.go_timeout_s, s.propose_timeout_s), ledger)
        return Backend(self._made[1], user, self._made[2], approval_url(env))


class SavedBackend:
    """Reads the saved connection on every call, so what a person fixes (connects, starts the
    server, removes the key) counts from the next call, without restarting the app."""

    def __init__(self, path: Path | None = None):
        self._path = path or connection_file()
        self._server = LocalServer()

    def __call__(self) -> Backend | SetupProblem:
        saved = _read(self._path)
        again = f"Run this once in Terminal, in the agent folder with its Python environment on: {CONNECT}"
        if saved is None:
            return SetupProblem("not_connected", "this computer's intelligent-api is not connected to the plugin yet", again)
        env = saved["env"]
        user = UserStore.load(users_file(env)).authenticate(f"Bearer {saved['key']}")
        if user is None:
            return SetupProblem("key_not_valid", "the plugin's saved key is no longer valid", again)
        if user.role is Role.owner:
            return SetupProblem("owner_key_refused", "the plugin's saved key is an owner's key, which it must not hold",
                                f"Give the user {user.name!r} the editor role in the agent users file.")
        return self._server.backend(env, user, again)

    def audit_log(self) -> Path | None:
        saved = _read(self._path)
        path = saved["env"].get("IAPI_AGENT_AUDIT_LOG") if saved else None
        return Path(path) if path else None
