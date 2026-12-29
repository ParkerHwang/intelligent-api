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
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .approvals import Ledger
from .auth import Role, User, UserStore, add_user, remove_user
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


def saved_env() -> dict[str, str]:
    saved = _read(connection_file())
    return saved["env"] if saved else {}


def _write_private(path: Path, text: str) -> None:
    """Replaces the file in one step, never readable by others, also if it was before."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")  # mkstemp makes it 0600
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _users_file(env: dict[str, str]) -> Path:
    return Path(env.get("IAPI_AGENT_USERS_FILE") or Path.home() / ".intelligent-api" / "agent-users.json")


def _program() -> Path | None:
    """The iapi-agent of the Python environment that is running now."""
    p = Path(sys.executable).parent / "iapi-agent"
    return p if p.is_file() and os.access(p, os.X_OK) else None


def connect(env: dict[str, str], say: Callable[[str], None] = print) -> int:
    program, link, file = _program(), program_link(), connection_file()
    if program is None:
        say(f"no iapi-agent program next to {sys.executable}: install it first (pip install -e . in agent/)")
        return 2
    if link.exists() and not link.is_symlink():
        say(f"{link} exists and is not a link made by this command; move it away first. Nothing was changed.")
        return 2
    try:
        saved = {k: require_loopback_url(env[k]) for k in SAVED_URLS if env.get(k)}
    except ValueError as e:
        say(f"{e}. Nothing was changed.")
        return 2
    saved |= {k: str(Path(env[k]).expanduser().absolute()) for k in SAVED_PATHS if env.get(k)}

    users = _users_file(saved)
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

    link.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = link.with_name(link.name + ".new")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(program)
    os.replace(tmp, link)
    _write_private(file, json.dumps({"format": FORMAT, "key": key, "env": saved}, indent=2) + "\n")
    say(f"connected: {link} -> {program}")
    say(f"the plugin's key and settings are in {file} (only you can read it)")

    token_file = Path(saved.get("IAPI_TOKEN_FILE") or default_token_file())
    if env.get("IAPI_ADMIN_TOKEN"):
        say(f"note: IAPI_ADMIN_TOKEN is set here, but it is not saved. The plugin reads {token_file}, so start the "
            "Go server without IAPI_ADMIN_TOKEN.")
    if not token_file.exists():
        say(f"next: start the Go server once; it writes {token_file}, which the plugin needs")
    if not UserStore.load(users).has_role(Role.owner):
        say("next: make your own key, to approve changes with: iapi-agent add-user me owner")
    return 0


def disconnect(env: dict[str, str], say: Callable[[str], None] = print) -> int:
    link, file = program_link(), connection_file()
    old = _read(file)
    users = _users_file(old["env"] if old else env)
    gone = remove_user(users, PLUGIN_USER)
    file.unlink(missing_ok=True)
    if link.is_symlink():
        link.unlink()
    say(f"disconnected: the plugin's key {'no longer works' if gone else 'was already gone'}. "
        "Your APIs, data and approval records were not touched.")
    return 0


class SavedBackend:
    """Reads the saved connection on every call, so what a person fixes (connects, starts the
    server, removes the key) counts from the next call, without restarting the app."""

    def __init__(self, path: Path | None = None):
        self._path = path or connection_file()
        self._made: tuple[tuple, GoClient, Ledger] | None = None

    def __call__(self) -> Backend | SetupProblem:
        saved = _read(self._path)
        again = f"Run this once in Terminal, in the agent folder with its Python environment on: {CONNECT}"
        if saved is None:
            return SetupProblem("not_connected", "this computer's intelligent-api is not connected to the plugin yet", again)
        env = saved["env"]
        user = UserStore.load(_users_file(env)).authenticate(f"Bearer {saved['key']}")
        if user is None:
            return SetupProblem("key_not_valid", "the plugin's saved key is no longer valid", again)
        if user.role is Role.owner:
            return SetupProblem("owner_key_refused", "the plugin's saved key is an owner's key, which it must not hold",
                                f"Give the user {user.name!r} the editor role in the agent users file.")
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

    def audit_log(self) -> Path | None:
        saved = _read(self._path)
        path = saved["env"].get("IAPI_AGENT_AUDIT_LOG") if saved else None
        return Path(path) if path else None
