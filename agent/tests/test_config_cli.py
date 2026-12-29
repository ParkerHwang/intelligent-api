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
    assert (s.provider, s.model, s.effort) == ("none", "", None)  # no model loop unless asked for
    a = Settings.from_env({"IAPI_ADMIN_TOKEN": "t", "IAPI_AGENT_PROVIDER": "anthropic"})
    assert (a.provider, a.model, a.effort) == ("anthropic", "claude-opus-5-6", "medium")
    with pytest.raises(ValueError):
        Settings.from_env({"IAPI_ADMIN_TOKEN": "t", "IAPI_AGENT_PROVIDER": "gemini"})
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


def test_add_user_writes_the_file_serve_reads(tmp_path, monkeypatch, capsys):
    """IAPI_AGENT_USERS_FILE is honoured by add-user too (it used to write the default file)."""
    from iapi_agent import cli
    p = tmp_path / "users.json"
    monkeypatch.setenv("IAPI_AGENT_USERS_FILE", str(p))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert cli.main(["add-user", "parker", "owner"]) == 0
    assert p.exists() and not (tmp_path / "home" / ".intelligent-api").exists()
    key = capsys.readouterr().out.split("keep it private): ")[1].strip()
    assert UserStore.load(p).authenticate(f"Bearer {key}").name == "parker"
    assert cli.main(["add-user", "parker", "owner"]) == 2  # said in words, not a traceback
    assert "already exists" in capsys.readouterr().err
