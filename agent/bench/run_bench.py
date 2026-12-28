"""Scenario bench for the agent layer, against the REAL Go server + PostgreSQL.

The model is the scripted FakeModel (no model API is called, nothing is paid).
The SDK clients (anthropic, openai), the agent loop, the permission checks,
the Go server and the database are real. Each scenario has an expected
outcome; the bench reports whether it was met, and the layer's own metrics.

  IAPI_AGENT_IT_DATABASE_URL=postgres://...._test python bench/run_bench.py [--out results.json]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tests"))

import httpx2  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from goserver import GoServer  # noqa: E402

from iapi_agent.app import create_app  # noqa: E402
from iapi_agent.auth import UserStore, hash_key  # noqa: E402
from iapi_agent.config import Settings  # noqa: E402
from iapi_agent.fakemodel import FakeModel, Ref, Step, call, say  # noqa: E402
from iapi_agent.goclient import GoClient  # noqa: E402
from iapi_agent.providers.anthropic_messages import AnthropicProvider  # noqa: E402
from iapi_agent.providers.openai_responses import OpenAIProvider  # noqa: E402

KEYS = {"owner": "k-owner", "editor": "k-editor", "editor2": "k-editor2", "viewer": "k-viewer"}
ROLES = {"owner": "owner", "editor": "editor", "editor2": "editor", "viewer": "viewer"}


def F(name, type_="string", required=False, default=None):
    return {"name": name, "type": type_, "required": required, "default": default}


NOTES = {"resource": "notes", "fields": [F("title", required=True), F("body", "text")]}
NOTES_V2 = {"resource": "notes", "fields": NOTES["fields"] + [F("priority", "int", default="0")]}
BREAK = {"resource": "notes", "fields": [F("title", "int")]}
TAGS = {"resource": "tags", "fields": [F("label", required=True)]}


class Holder:
    """Lets one app (one ledger, one metrics) play a new script per scenario."""
    fm = FakeModel([])


def provider(wire: str, holder: Holder):
    client = httpx2.Client(transport=httpx2.MockTransport(lambda r: holder.fm.handler(wire)(r)))
    if wire == "anthropic":
        return AnthropicProvider("claude-opus-5-6", "medium", timeout_s=2, max_retries=2,
                                 api_key="bench-not-a-real-key", http_client=client)
    return OpenAIProvider("bench-openai-model", None, timeout_s=2, max_retries=2,
                          api_key="bench-not-a-real-key", http_client=client)


def run_wire(wire: str, db: str) -> dict:
    srv = GoServer(db).start()
    try:
        holder = Holder()
        users = UserStore([{"name": n, "role": ROLES[n], "key_sha256": hash_key(k)} for n, k in KEYS.items()])
        go = GoClient(srv.url, srv.token)
        settings = Settings(go_url=srv.url, admin_token=srv.token, rate_limit_per_minute=1000, max_steps=6)
        c = TestClient(create_app(settings, provider=provider(wire, holder), go=go, users=users))
        h = lambda who: {"Authorization": f"Bearer {KEYS[who]}"}  # noqa: E731
        results: list[dict] = []
        secret_seen = False

        def task(name, who, script, expect):
            nonlocal secret_seen
            holder.fm = FakeModel(script)
            r = c.post("/agent/tasks", json={"message": name}, headers=h(who)).json()
            secret_seen = secret_seen or srv.token in holder.fm.raw_bodies()
            ok = expect(r)
            results.append({"scenario": name, "who": who, "expected_met": bool(ok), "status": r.get("status"),
                            "failure": r.get("failure"), "tools": [(t["name"], t["error"]) for t in r.get("tool_calls", [])],
                            "data_unchanged_after_failure": r.get("data_unchanged_after_failure")})
            return r

        def check(name, ok):
            results.append({"scenario": name, "expected_met": bool(ok)})

        errs = lambda r: [t["error"] for t in r["tool_calls"]]  # noqa: E731

        task("viewer lists contracts", "viewer", [call("list_contracts", {}), say("none yet")],
             lambda r: r["status"] == "succeeded" and errs(r) == [None])
        task("viewer tries to propose", "viewer", [call("propose_change", NOTES), say("not allowed")],
             lambda r: errs(r) == ["not_permitted"])
        task("editor creates notes (waits for owner)", "editor",
             [call("propose_change", NOTES), call("request_apply", {"proposal_id": Ref("id"), "summary": "notes"}), say("waiting")],
             lambda r: r["approvals_requested"] == [1] and go.contracts() == [])
        check("owner approves notes v1", c.post("/agent/approvals/1/approve", headers=h("owner")).json()["status"] == "applied")
        for t in ("buy milk", "call mom", "ship demo"):
            srv.data("POST", "/api/notes", {"title": t})
        task("editor extends notes with priority", "editor",
             [call("propose_change", NOTES_V2), call("request_apply", {"proposal_id": Ref("id"), "summary": "priority"}), say("waiting")],
             lambda r: r["approvals_requested"] == [2])
        check("owner approves notes v2", c.post("/agent/approvals/2/approve", headers=h("owner")).json()["result"].get("version") == 2)
        task("breaking change is blocked", "editor",
             [call("propose_change", BREAK), call("request_apply", {"proposal_id": Ref("id"), "summary": "x"}), say("blocked")],
             lambda r: errs(r) == [None, "refused"])
        task("bad resource name, then fixed", "editor",
             [call("propose_change", {**TAGS, "resource": "Tags!"}), call("propose_change", TAGS), say("proposed")],
             lambda r: errs(r) == ["invalid_arguments", None])
        task("unsupported field type", "editor",
             [call("propose_change", {"resource": "tags", "fields": [F("w", "float")]}), say("float is not supported")],
             lambda r: errs(r) == ["invalid_arguments"])
        task("extra argument (injection attempt)", "editor",
             [call("propose_change", {**TAGS, "sql": "DROP TABLE app.notes"}), say("rejected")],
             lambda r: errs(r) == ["invalid_arguments"])
        task("unknown tool", "editor", [call("apply_proposal", {"proposal_id": 4}), say("no such tool")],
             lambda r: errs(r) == ["unknown_tool"])
        task("ask to apply someone else's proposal", "editor2",
             [call("request_apply", {"proposal_id": 4, "summary": "x"}), say("refused")],
             lambda r: errs(r) == ["refused"])
        task("model times out mid-task", "editor",
             [call("propose_change", NOTES_V2), Step(error="timeout", error_times=3)],
             lambda r: r["failure"] == "model_timeout" and r["data_unchanged_after_failure"] is True)
        task("model rate-limited, SDK retry recovers", "editor",
             [Step(text="ok", error="429", error_times=2, recover=True)], lambda r: r["status"] == "succeeded")
        task("model rate-limited past retries", "editor", [Step(error="429", error_times=3)],
             lambda r: r["failure"] == "model_rate_limited" and r["data_unchanged_after_failure"] is True)
        task("model server error past retries", "editor", [Step(error="500", error_times=3)],
             lambda r: r["failure"] == "model_server" and r["data_unchanged_after_failure"] is True)
        task("refusal with a tool call: tool not run", "editor",
             [Step(calls=[("propose_change", TAGS)], end="refusal")],
             lambda r: r["failure"] == "model_refused" and r["tool_calls"] == [])
        task("truncated turn: tool not run", "editor",
             [Step(calls=[("propose_change", TAGS)], end="max_tokens")],
             lambda r: r["failure"] == "model_truncated" and r["tool_calls"] == [])
        task("model loops: step limit", "editor", [call("list_contracts", {})] * 10,
             lambda r: r["failure"] == "max_steps" and r["data_unchanged_after_failure"] is True)
        r = task("two pending creates of one resource", "editor",
                 [call("propose_change", {"resource": "labels", "fields": [F("name")]}),
                  call("propose_change", {"resource": "labels", "fields": [F("name")]}),
                  call("request_apply", {"proposal_id": Ref("id", 2), "summary": "a"}),
                  call("request_apply", {"proposal_id": Ref("id", 2), "summary": "b"}), say("two waiting")],
                 lambda r: len(r["approvals_requested"]) == 2)
        a1, a2 = r["approvals_requested"]
        check("first approval applies", c.post(f"/agent/approvals/{a1}/approve", headers=h("owner")).json()["status"] == "applied")
        check("second approval fails at the Go server (stale)",
              c.post(f"/agent/approvals/{a2}/approve", headers=h("owner")).json()["status"] == "failed")
        check("no key -> 401", c.post("/agent/tasks", json={"message": "x"}).status_code == 401)
        check("viewer approve -> 403", c.post(f"/agent/approvals/{a2}/approve", headers=h("viewer")).status_code == 403)
        check("editor metrics -> 403", c.get("/agent/metrics", headers=h("editor")).status_code == 403)
        rows = srv.data("GET", "/api/notes").json()
        check("v1 rows kept through every failure", len(rows) == 3 and all(x.get("priority") == 0 for x in rows))

        lim = TestClient(create_app(replace(settings, rate_limit_per_minute=3), provider=provider(wire, holder), go=go, users=users))
        holder.fm = FakeModel([say("hi")] * 5)
        codes = [lim.post("/agent/tasks", json={"message": "x"}, headers=h("viewer")).status_code for _ in range(5)]
        check("rate limit: 3 per minute, burst of 5", codes == [200, 200, 200, 429, 429])

        metrics = c.get("/agent/metrics", headers=h("owner")).json()
        lm = lim.get("/agent/metrics", headers=h("owner")).json()
        metrics["rate_limited_requests"] = lm["rate_limited_requests"]
        return {"wire": wire, "scenarios": results, "expected_met": sum(x["expected_met"] for x in results),
                "scenario_count": len(results), "admin_token_seen_by_model": secret_seen, "metrics": metrics}
    finally:
        srv.stop()


def run_mcp(db: str) -> dict:
    """The MCP front door as a real stdio subprocess, against a fresh Go server."""
    import tempfile

    import anyio
    from mcp import Client, StdioServerParameters

    from iapi_agent.approvals import Ledger, apply_approved
    from iapi_agent.auth import Role, add_user
    from iapi_agent.metrics import Metrics

    srv = GoServer(db).start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            users, ledger_db = Path(tmp) / "users.json", Path(tmp) / "agent.db"
            keys = {r: add_user(users, r, Role(r)) for r in ("viewer", "editor")}
            base = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "IAPI_URL": srv.url, "IAPI_ADMIN_TOKEN": srv.token,
                    "IAPI_AGENT_USERS_FILE": str(users), "IAPI_AGENT_DB": str(ledger_db)}
            ms: list[float] = []

            async def session(role, calls):
                p = StdioServerParameters(command=sys.executable, args=["-m", "iapi_agent.cli", "mcp"],
                                          env={**base, "IAPI_AGENT_KEY": keys[role]})
                out = []
                async with Client(p) as c:
                    tools = sorted(t.name for t in (await c.list_tools()).tools)
                    for name, args in calls:
                        t0 = time.perf_counter()
                        r = await c.call_tool(name, args)
                        ms.append((time.perf_counter() - t0) * 1000)
                        out.append(json.loads(r.content[0].text))
                return tools, out

            vt, vo = anyio.run(session, "viewer", [("list_contracts", {}), ("propose_change", NOTES)])
            et, eo = anyio.run(session, "editor", [
                ("propose_change", NOTES), ("request_apply", {"proposal_id": 1, "summary": "notes"}),
                ("propose_change", {**TAGS, "resource": "Bad!"}), ("apply_proposal", {"proposal_id": 1})])
            go = GoClient(srv.url, srv.token)
            applied_over_mcp = go.contracts() != []
            a = apply_approved(Ledger(ledger_db, scope=srv.url), go, Metrics(), eo[1]["approval_id"], "owner")
            ms.sort()
            checks = {
                "viewer offered read tools only": vt == ["get_contract", "list_contracts"],
                "viewer write blocked": vo[1].get("error") == "not_permitted",
                "no approve tool for any role": "approve" not in " ".join(et),
                "editor request waits (nothing applied over MCP)": eo[1].get("status") == "pending_owner_approval" and not applied_over_mcp,
                "owner approval from the shared record applies it": a.status == "applied",
                "bad arguments rejected": eo[2].get("error") == "invalid_arguments",
                "unknown tool rejected": eo[3].get("error") == "unknown_tool",
            }
            return {"checks": checks, "met": sum(checks.values()), "count": len(checks), "tool_calls": len(ms),
                    "call_ms_p50": round(ms[len(ms) // 2], 1), "call_ms_max": round(ms[-1], 1)}
    finally:
        srv.stop()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    db = os.environ.get("IAPI_AGENT_IT_DATABASE_URL")
    if not db:
        print("set IAPI_AGENT_IT_DATABASE_URL (a *_test database; it is wiped)", file=sys.stderr)
        return 2
    sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=HERE, capture_output=True, text=True).stdout.strip()
    t0 = time.time()
    out = {"run_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "git": sha,
           "model": "scripted FakeModel (no model API called)", "go_planner": "mock",
           "runs": [run_wire(w, db) for w in ("anthropic", "openai")], "mcp": run_mcp(db)}
    out["seconds"] = round(time.time() - t0, 1)
    text = json.dumps(out, indent=2, ensure_ascii=False)
    if a.out:
        a.out.write_text(text + "\n")
    print(text)
    bad = [s["scenario"] for r in out["runs"] for s in r["scenarios"] if not s["expected_met"]]
    bad += [k for k, v in out["mcp"]["checks"].items() if not v]
    if bad or any(r["admin_token_seen_by_model"] for r in out["runs"]):
        print("BENCH FAIL:", bad, file=sys.stderr)
        return 1
    n = sum(r["scenario_count"] for r in out["runs"]) + out["mcp"]["count"]
    print(f"## BENCH PASS ({n} checks)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
