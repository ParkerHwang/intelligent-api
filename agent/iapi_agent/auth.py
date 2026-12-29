"""Agent users and roles. Only SHA-256 hashes of keys are stored."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class Role(str, Enum):
    viewer = "viewer"  # read contracts
    editor = "editor"  # + propose changes and ask for them to be applied
    owner = "owner"  # + approve or reject; read metrics


@dataclass(frozen=True)
class User:
    name: str
    role: Role


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


KEY_PREFIX = "iak_"


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


class UserStore:
    def __init__(self, entries: list[dict]):
        self._by_hash: dict[str, User] = {}
        for e in entries:
            self._by_hash[e["key_sha256"]] = User(name=e["name"], role=Role(e["role"]))

    def named(self, name: str) -> User | None:
        return next((u for u in self._by_hash.values() if u.name == name), None)

    def names(self, role: Role) -> list[str]:
        return [u.name for u in self._by_hash.values() if u.role is role]

    @classmethod
    def load(cls, path: Path) -> "UserStore":
        if not path.exists():
            return cls([])
        return cls(json.loads(path.read_text()).get("users", []))

    def authenticate(self, authorization: str | None) -> User | None:
        if not authorization or not authorization.startswith("Bearer "):
            return None
        got = hash_key(authorization[len("Bearer "):].strip())
        found = None
        for h, user in self._by_hash.items():  # constant-time compare, no early exit
            if hmac.compare_digest(h, got):
                found = user
        return found


def add_user(path: Path, name: str, role: Role) -> str:
    """Adds a user and returns the key. The key is shown once and not stored."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(path.read_text()) if path.exists() else {"users": []}
    if any(u["name"] == name for u in data["users"]):
        raise ValueError(f"user {name!r} already exists")
    key = new_key()
    data["users"].append({"name": name, "role": role.value, "key_sha256": hash_key(key)})
    _save(path, data)
    return key


def replace_key(path: Path, name: str) -> tuple[str, Role]:
    """Gives an existing user a new key, same role; the old key stops working. Returns the new key."""
    data = json.loads(path.read_text()) if path.exists() else {"users": []}
    user = next((u for u in data["users"] if u["name"] == name), None)
    if user is None:
        raise ValueError(f"there is no user {name!r}")
    key = new_key()
    user["key_sha256"] = hash_key(key)
    _save(path, data)
    return key, Role(user["role"])


def remove_user(path: Path, name: str) -> bool:
    """Removes a user, so its key stops working. False if there was none."""
    data = json.loads(path.read_text()) if path.exists() else {"users": []}
    keep = [u for u in data["users"] if u["name"] != name]
    if len(keep) == len(data["users"]):
        return False
    _save(path, {**data, "users": keep})
    return True


def _save(path: Path, data: dict) -> None:
    write_private(path, json.dumps(data, indent=2))


def write_private(path: Path, text: str) -> None:
    """Replaces the file in one step (a running server may be reading it), readable only by this user."""
    path = path.resolve()  # keep a link a link
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")  # mkstemp makes it 0600
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
