"""Settings, read from the environment. Secrets are never logged or repr'd."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def default_token_file() -> Path:
    return Path.home() / ".intelligent-api" / "admin-token"


def read_admin_token(env: dict[str, str] | None = None) -> str:
    """Same lookup as the Go server: IAPI_ADMIN_TOKEN, else the token file."""
    env = os.environ if env is None else env
    if env.get("IAPI_ADMIN_TOKEN"):
        return env["IAPI_ADMIN_TOKEN"]
    path = Path(env.get("IAPI_TOKEN_FILE") or default_token_file())
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        raise SystemExit(f"admin token not found: set IAPI_ADMIN_TOKEN or start the Go server once so it writes {path}")


def require_loopback_url(url: str) -> str:
    host = urlsplit(url).hostname or ""
    if host not in LOOPBACK_HOSTS:
        raise ValueError(f"the server URL must be loopback (127.0.0.1, ::1, localhost), got host {host!r}")
    return url.rstrip("/")


def approval_url(env: dict[str, str] | None = None) -> str:
    """Where `iapi-agent serve` listens; set IAPI_AGENT_APPROVAL_URL if you serve on another port."""
    env = os.environ if env is None else env
    return require_loopback_url(env.get("IAPI_AGENT_APPROVAL_URL") or "http://127.0.0.1:8790")


def provider_setup_problem(env: dict[str, str]) -> tuple[str, str] | None:
    """Old setups ran Anthropic when IAPI_AGENT_PROVIDER was unset. Now unset means no model loop.

    Returns ("refuse" | "warn", message), or None. A model setting with no provider is
    ambiguous, so serve refuses until IAPI_AGENT_PROVIDER says which. A model API key alone
    may belong to other tools, so it only gets a warning.
    """
    if env.get("IAPI_AGENT_PROVIDER"):
        return None
    how = ("set IAPI_AGENT_PROVIDER=anthropic or openai (and install iapi-agent[anthropic] or "
           "iapi-agent[openai]) to run the model loop here, or IAPI_AGENT_PROVIDER=none to run without it")
    old = [k for k in ("IAPI_AGENT_MODEL", "IAPI_AGENT_EFFORT") if env.get(k)]
    if old:
        return "refuse", (f"{' and '.join(old)} {'is' if len(old) == 1 else 'are'} set but IAPI_AGENT_PROVIDER "
                          f"is not; it no longer defaults to anthropic. {how[0].upper() + how[1:]}")
    keys = [k for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY") if env.get(k)]
    if keys:
        return "warn", (f"note: {' and '.join(keys)} {'is' if len(keys) == 1 else 'are'} set but no model "
                        f"loop runs here, because IAPI_AGENT_PROVIDER is not set. To use one, {how}")
    return None


@dataclass(frozen=True)
class Settings:
    go_url: str = "http://127.0.0.1:8787"
    admin_token: str = field(default="", repr=False)
    # none: no model loop here; your own agent calls the tools over MCP.
    # anthropic | openai: POST /agent/tasks runs a loop (needs that extra installed).
    provider: str = "none"
    model: str = ""
    effort: str | None = None
    model_timeout_s: float = 60.0
    model_max_retries: int = 2
    go_timeout_s: float = 10.0
    # A propose call runs the Go planner, which may be a real model turn
    # (default limit 2m in the Go server), so it gets a longer budget.
    propose_timeout_s: float = 150.0
    task_deadline_s: float = 300.0
    max_steps: int = 8
    max_tool_calls_per_turn: int = 8
    rate_limit_per_minute: int = 10
    users_file: Path = field(default_factory=lambda: Path.home() / ".intelligent-api" / "agent-users.json")
    audit_log: Path | None = None
    # Approvals and the agent's proposal record. ":memory:" for library use and tests;
    # from_env uses a file so the HTTP server and the MCP server share it.
    ledger_path: str = ":memory:"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        provider = env.get("IAPI_AGENT_PROVIDER") or "none"
        if provider not in ("none", "anthropic", "openai"):
            raise ValueError("IAPI_AGENT_PROVIDER must be none, anthropic or openai")
        model = env.get("IAPI_AGENT_MODEL", "")
        if provider == "none":
            model = ""
        elif not model:
            if provider == "openai":
                raise ValueError("set IAPI_AGENT_MODEL to the OpenAI model you use (no default is assumed)")
            model = "claude-opus-5-6"
        effort = None if provider == "none" else env.get("IAPI_AGENT_EFFORT") or ("medium" if provider == "anthropic" else None)

        def num(name: str, default: float) -> float:
            return float(env.get(name, default))

        audit = env.get("IAPI_AGENT_AUDIT_LOG")
        return cls(
            go_url=require_loopback_url(env.get("IAPI_URL", "http://127.0.0.1:8787")),
            admin_token=read_admin_token(env),
            provider=provider,
            model=model,
            effort=effort,
            model_timeout_s=num("IAPI_AGENT_MODEL_TIMEOUT", 60),
            model_max_retries=int(num("IAPI_AGENT_MODEL_RETRIES", 2)),
            go_timeout_s=num("IAPI_AGENT_GO_TIMEOUT", 10),
            propose_timeout_s=num("IAPI_AGENT_PROPOSE_TIMEOUT", 150),
            task_deadline_s=num("IAPI_AGENT_TASK_DEADLINE", 300),
            max_steps=int(num("IAPI_AGENT_MAX_STEPS", 8)),
            rate_limit_per_minute=int(num("IAPI_AGENT_RATE_LIMIT", 10)),
            users_file=Path(env.get("IAPI_AGENT_USERS_FILE") or Path.home() / ".intelligent-api" / "agent-users.json"),
            audit_log=Path(audit) if audit else None,
            ledger_path=env.get("IAPI_AGENT_DB") or str(Path.home() / ".intelligent-api" / "agent.db"),
        )
