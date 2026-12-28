import json
import os
import stat

import pytest

from iapi_agent.auth import Role, UserStore, add_user
from iapi_agent.cli import main
from iapi_agent.config import Settings, require_loopback_url


def test_loopback_only():
    assert require_loopback_url("http://127.0.0.1:8787/") == "http://127.0.0.1:8787"
    with pytest.raises(ValueError):
        require_loopback_url("http://10.0.0.5:8787")
    assert main(["serve", "--host", "0.0.0.0"]) == 2


def test_settings_defaults_and_openai_needs_a_model():
    s = Settings.from_env({"IAPI_ADMIN_TOKEN": "secret-admin-token-xyz"})
    assert (s.provider, s.model, s.effort) == ("anthropic", "claude-opus-5-6", "medium")
    assert s.admin_token == "secret-admin-token-xyz" and "secret-admin-token-xyz" not in repr(s)
    with pytest.raises(ValueError):
        Settings.from_env({"IAPI_ADMIN_TOKEN": "t", "IAPI_AGENT_PROVIDER": "openai"})
    with pytest.raises(ValueError):
        Settings.from_env({"IAPI_ADMIN_TOKEN": "t", "IAPI_URL": "http://example.com"})


def test_add_user_stores_only_a_hash(tmp_path):
    p = tmp_path / "users.json"
    key = add_user(p, "parker", Role.owner)
    raw = p.read_text()
    assert key not in raw and json.loads(raw)["users"][0]["role"] == "owner"
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    u = UserStore.load(p).authenticate(f"Bearer {key}")
    assert u and u.name == "parker" and u.role == Role.owner
    assert UserStore.load(p).authenticate("Bearer wrong") is None
    with pytest.raises(ValueError):
        add_user(p, "parker", Role.viewer)
