"""Shared fixtures. FakeGo is a small stand-in for the Go server's control plane,
used by the unit tests; tests/test_integration_go.py runs against the real one."""

from __future__ import annotations

import hashlib
import json
import re

import httpx
import pytest

from iapi_agent.auth import Role, User, UserStore, hash_key
from iapi_agent.config import Settings
from iapi_agent.goclient import GoClient

ADMIN_TOKEN = "go-admin-token-SHOULD-NEVER-REACH-A-MODEL"
KEYS = {"owner": "key-owner", "editor": "key-editor", "viewer": "key-viewer", "editor2": "key-editor2"}


def content_hash(proposed: dict) -> str:
    return hashlib.sha256(json.dumps(proposed, sort_keys=True).encode()).hexdigest()


class FakeGo:
    def __init__(self):
        self.contracts: dict[str, dict] = {}
        self.proposals: dict[int, dict] = {}
        self.rows: dict[str, int] = {}
        # propose_503 | propose_timeout | apply_500 | apply_lost (applies, then no answer)
        # | apply_empty_200 (answers 200 {} and applies nothing) | read_down (GET proposal fails) | down
        self.fail: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        self.applies = 0
        # Like Go: one apply per proposal at a time (row lock), status changes at commit.
        import threading
        self._apply_lock = threading.Lock()
        self.slow_apply: threading.Event | None = None
        self.apply_started = threading.Event()

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append((req.method, req.url.path))
        if "down" in self.fail:
            raise httpx.ConnectError("down", request=req)
        if req.headers.get("authorization") != f"Bearer {ADMIN_TOKEN}":
            return httpx.Response(401, json={"error": "admin token required"})
        p = req.url.path
        if req.method == "GET" and p == "/v1/contracts":
            return httpx.Response(200, json=[self.contracts[k] for k in sorted(self.contracts)])
        m = re.fullmatch(r"/v1/resources/(\w+)/fingerprint", p)
        if m:
            n = self.rows.get(m.group(1), 0)
            return httpx.Response(200, json={"rows": n, "md5": hashlib.md5(str(n).encode()).hexdigest()})
        if req.method == "POST" and p == "/v1/proposals":
            if "propose_timeout" in self.fail:
                raise httpx.ReadTimeout("slow planner", request=req)
            if "propose_503" in self.fail:
                return httpx.Response(503, json={"error": "the planner gave no valid proposal; nothing was proposed or applied, so the same request can be sent again"})
            body = json.loads(req.content)
            return self._propose(body["resource"], body["fields"])
        m = re.fullmatch(r"/v1/proposals/(\d+)", p)
        if m and req.method == "GET":
            if "read_down" in self.fail or ("read_down_after_apply" in self.fail and self.applies):
                raise httpx.ConnectError("down", request=req)
            prop = self.proposals.get(int(m.group(1)))
            if prop is None:
                return httpx.Response(404, json={"error": "not found"})
            keep = ("id", "resource", "kind", "status", "from_version", "proposed", "reasons")
            out = {k: prop[k] for k in keep if k in prop}
            if "proposed" in prop:
                out["content_sha256"] = content_hash(prop["proposed"])
            return httpx.Response(200, json=out)
        m = re.fullmatch(r"/v1/proposals/(\d+)/apply", p)
        if m:
            if "apply_empty_200" in self.fail:
                return httpx.Response(200, json={})
            want = (json.loads(req.content) if req.content else {}).get("content_sha256")
            r = self._apply(int(m.group(1)), want)
            if "apply_lost" in self.fail:
                raise httpx.ReadTimeout("answer lost after the apply ran", request=req)
            return r
        return httpx.Response(404, json={"error": "not found"})

    def _propose(self, res: str, fields: list[dict]) -> httpx.Response:
        fields = [dict(f) for f in fields]
        pid = len(self.proposals) + 1
        cur = self.contracts.get(res)
        prop = {"id": pid, "resource": res, "reused_existing": cur is not None}
        if cur is None:
            prop.update(kind="create", status="needs_confirmation", proposed={"resource": res, "version": 1, "fields": fields},
                        message=f"New resource {res!r}.")
        else:
            have = {f["name"]: f for f in cur["fields"]}
            if any(f["name"] in have and have[f["name"]].get("type") != f["type"] for f in fields):
                prop.update(kind="breaking", status="blocked", message="This change would break existing clients or data.")
            else:
                added = [f for f in fields if f["name"] not in have]
                if not added:
                    prop.update(kind="noop", status="noop", message="nothing to do")
                else:
                    prop.update(kind="extend", status="needs_confirmation", from_version=cur["version"], added=added,
                                proposed={"resource": res, "version": cur["version"] + 1, "fields": cur["fields"] + added},
                                message=f"{res!r} already exists (v{cur['version']}). Extend it?")
        self.proposals[pid] = prop
        out = dict(prop)
        if "proposed" in prop:
            out["content_sha256"] = content_hash(prop["proposed"])
        return httpx.Response(201, json=out)

    def _apply(self, pid: int, want: str | None = None) -> httpx.Response:
        with self._apply_lock:
            self.apply_started.set()
            if self.slow_apply is not None:
                self.slow_apply.wait(5)
            return self._apply_locked(pid, want)

    def _apply_locked(self, pid: int, want: str | None = None) -> httpx.Response:
        prop = self.proposals.get(pid)
        if prop is None:
            return httpx.Response(404, json={"error": "not found"})
        if prop["status"] != "needs_confirmation":
            return httpx.Response(409, json={"error": "proposal is not pending"})
        if want and content_hash(prop["proposed"]) != want:  # like Go: compared under the row lock
            return httpx.Response(409, json={"error": "the proposal's content is not the one approved; nothing applied"})
        if "apply_500" in self.fail:
            return httpx.Response(500, json={"error": "internal"})
        cur = self.contracts.get(prop["resource"])
        if (cur["version"] if cur else None) != prop.get("from_version"):
            prop["status"] = "failed"  # like Go: a failed apply marks the proposal failed
            return httpx.Response(409, json={"error": "resource changed since this proposal was made; ask again"})
        self.contracts[prop["resource"]] = prop["proposed"]
        prop["status"] = "applied"
        self.applies += 1
        return httpx.Response(200, json={"applied": True, "contract": prop["proposed"], "path": "/api/" + prop["resource"]})


@pytest.fixture
def fake_go() -> FakeGo:
    return FakeGo()


@pytest.fixture
def go_client(fake_go: FakeGo) -> GoClient:
    return GoClient("http://127.0.0.1:8787", ADMIN_TOKEN, transport=fake_go.transport())


@pytest.fixture
def settings() -> Settings:
    return Settings(admin_token=ADMIN_TOKEN, max_steps=6, rate_limit_per_minute=100)


@pytest.fixture
def users() -> UserStore:
    roles = {"owner": "owner", "editor": "editor", "viewer": "viewer", "editor2": "editor"}
    return UserStore([{"name": n, "role": roles[n], "key_sha256": hash_key(k)} for n, k in KEYS.items()])


def auth(name: str) -> dict:
    return {"Authorization": f"Bearer {KEYS[name]}"}


OWNER, EDITOR, VIEWER = User("owner", Role.owner), User("editor", Role.editor), User("viewer", Role.viewer)


@pytest.fixture(params=["anthropic", "openai"])
def wire(request) -> str:
    return request.param
