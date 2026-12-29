"""Tools the model may call, with permission checks and strict argument validation.

Schemas sent to the model are kept simple (both providers' strict mode).
The real checks are the pydantic models below and, after them, the Go
server's own contract policy.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from .approvals import Ledger, Tracked
from .auth import Role, User
from .goclient import GoBadResponse, GoClient, GoError, GoUnavailable
from .metrics import Metrics

IDENT = r"^[a-z][a-z0-9_]{0,39}$"
Ident = Annotated[str, StringConstraints(pattern=IDENT)]
FIELD_TYPES = ("string", "text", "int", "bool", "timestamp")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NoArgs(_Strict):
    pass


class GetContractArgs(_Strict):
    resource: Ident


class FieldSpec(_Strict):
    name: Ident
    type: Literal["string", "text", "int", "bool", "timestamp"]
    required: bool
    # Sent to the Go server as JSON (not as text), so any characters are kept as given.
    default: Annotated[str, StringConstraints(max_length=200)] | None


class ProposeArgs(_Strict):
    resource: Ident
    fields: list[FieldSpec] = Field(min_length=1, max_length=40)


class RequestApplyArgs(_Strict):
    proposal_id: int = Field(ge=1)
    summary: Annotated[str, StringConstraints(min_length=1, max_length=300)]


_FIELD_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "lower_snake_case, starts with a letter, at most 40 chars"},
        "type": {"type": "string", "enum": list(FIELD_TYPES)},
        "required": {"type": "boolean"},
        "default": {"type": ["string", "null"], "description": "literal default as text, or null"},
    },
    "required": ["name", "type", "required", "default"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Hints:
    """What is true of a tool, for clients that decide by it (MCP tool annotations)."""
    title: str
    read_only: bool
    destructive: bool
    idempotent: bool
    open_world: bool = False  # every tool talks only to this computer's own server and record


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    schema: dict
    args: type[BaseModel]
    min_role: Role
    hints: Hints


TOOLS: dict[str, ToolSpec] = {t.name: t for t in [
    ToolSpec("list_contracts", "List every live API contract (resource, version, fields) on the server. Read only.",
             {"type": "object", "properties": {}, "required": [], "additionalProperties": False}, NoArgs, Role.viewer,
             Hints("List APIs", read_only=True, destructive=False, idempotent=True)),
    ToolSpec("get_contract", "Get the live contract of one resource. Read only.",
             {"type": "object", "properties": {"resource": {"type": "string"}}, "required": ["resource"],
              "additionalProperties": False}, GetContractArgs, Role.viewer,
             Hints("Read one API", read_only=True, destructive=False, idempotent=True)),
    ToolSpec("propose_change",
             "Step 1 of 2. Ask the server to propose a new API or an extension of an existing one. The server "
             "reuses an existing resource instead of making a second endpoint, and blocks breaking changes. This "
             "only PROPOSES: nothing in the database changes, and the proposal is NOT yet in the owner's approval "
             "list. When the result has status needs_confirmation and the person asked for this change, step 2 "
             "is request_apply with the returned id. The result's next_step says what to do.",
             {"type": "object", "properties": {"resource": {"type": "string"},
                                               "fields": {"type": "array", "items": _FIELD_SCHEMA}},
              "required": ["resource", "fields"], "additionalProperties": False}, ProposeArgs, Role.editor,
             Hints("Propose an API change", read_only=False, destructive=False, idempotent=False)),
    ToolSpec("request_apply",
             "Step 2 of 2, the normal next step after propose_change returned needs_confirmation. Adds that "
             "proposal to the approval list on this computer (one pending entry in the local record). It sends no "
             "message and contacts nobody, and it changes no API or data. The owner looks at the list and decides "
             "outside this tool; nothing is applied until they approve. Only for a proposal this user made. "
             "Calling it again for the same proposal returns the same approval.",
             {"type": "object", "properties": {"proposal_id": {"type": "integer"},
                                               "summary": {"type": "string",
                                                           "description": "one line the owner reads in the approval list"}},
              "required": ["proposal_id", "summary"], "additionalProperties": False}, RequestApplyArgs, Role.editor,
             Hints("Add to the approval list", read_only=False, destructive=False, idempotent=True)),
]}

# Setup problems are the person's to fix: an agent that tries to start a database itself, often
# inside a sandbox, only adds a second problem.
TELL_PERSON = "Do not start or repair anything yourself. Tell the person: "


def next_step_after_propose(p: dict) -> str:
    """Plain next step for the agent, so it neither stops early nor reports a wait that does not exist."""
    if p.get("status") == "needs_confirmation":
        return (f"Not in the approval list yet. If the person asked for this change, call request_apply with "
                f"proposal_id {p['id']}; that adds it to the owner's approval list on this computer and contacts "
                "nobody. Until then nothing is waiting for approval.")
    if p.get("status") == "noop":
        return "Nothing to apply: the API already has these fields. Do not call request_apply."
    return ("This proposal cannot be applied (status " + repr(p.get("status")) + "). Do not call request_apply; "
            "tell the person why, using the reasons above.")


_RANK = {Role.viewer: 0, Role.editor: 1, Role.owner: 2}


def allowed(role: Role, tool: str) -> bool:
    t = TOOLS.get(tool)
    return t is not None and _RANK[role] >= _RANK[t.min_role]


def tools_for(role: Role) -> list[ToolSpec]:
    return [t for t in TOOLS.values() if allowed(role, t.name)]


def go_fields(a: ProposeArgs) -> list[dict]:
    """The fields exactly as the Go contract format has them (omitted keys = Go's zero values)."""
    out = []
    for f in a.fields:
        d: dict = {"name": f.name, "type": f.type}
        if f.required:
            d["required"] = True
        if f.default is not None:
            d["default"] = f.default
        out.append(d)
    return out


@dataclass
class ToolOutcome:
    ok: bool
    content: str  # JSON text given back to the model
    error_kind: str | None = None


def _err(kind: str, message: str, **extra: Any) -> ToolOutcome:
    return ToolOutcome(False, json.dumps({"error": kind, "message": message, **extra}, ensure_ascii=False), kind)


class ToolExecutor:
    def __init__(self, go: GoClient, user: User, ledger: Ledger, metrics: Metrics, task_id: str,
                 time_left=None):
        self.go, self.user, self.ledger, self.metrics, self.task_id = go, user, ledger, metrics, task_id
        self.time_left = time_left or (lambda: None)  # seconds left in the task, or None for no limit
        self.approvals_requested: list[int] = []

    def run(self, name: str, raw: Any) -> ToolOutcome:
        out = self._run(name, raw)
        self.metrics.inc("tool_calls")
        if out.ok:
            self.metrics.inc("tool_calls_ok")
        else:
            self.metrics.inc(f"tool_error:{out.error_kind}")
            if out.error_kind == "not_permitted":
                self.metrics.inc("blocked_unauthorized")
                self.metrics.inc("blocked:tool_not_permitted_for_role")
        return out

    def _run(self, name: str, raw: Any) -> ToolOutcome:
        spec = TOOLS.get(name)
        if spec is None:
            return _err("unknown_tool", f"there is no tool named {name[:60]!r}")
        if not allowed(self.user.role, name):
            return _err("not_permitted", f"role {self.user.role.value!r} may not call {name}; nothing was done")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw) if raw.strip() else {}
            except ValueError:
                return _err("invalid_arguments", "arguments are not valid JSON; nothing was done")
        if not isinstance(raw, dict):
            return _err("invalid_arguments", "arguments must be a JSON object; nothing was done")
        try:
            args = spec.args.model_validate(raw)
        except ValidationError as e:
            problems = [f"{'.'.join(str(p) for p in err['loc']) or '(root)'}: {err['msg']}" for err in e.errors()[:8]]
            return _err("invalid_arguments", "arguments did not pass validation; nothing was done", problems=problems)
        try:
            return getattr(self, "_" + name)(args)
        except GoUnavailable as e:
            return _err(f"server_{e.kind}", "the intelligent-api server did not answer; nothing was applied",
                        next_step=TELL_PERSON + ("The server is not running. In Terminal, start PostgreSQL if it is "
                                                 "stopped, then the Go server; then ask again."
                                                 if e.kind == "connection" else
                                                 "The server is slow or stuck. Look at the terminal it runs in, then ask again."))
        except GoBadResponse:
            return _err("server_bad_response", "the intelligent-api server gave an unexpected answer; nothing was applied")
        except GoError as e:
            if e.code == "database_unavailable":
                return _err(e.code, "the server runs, but its PostgreSQL database does not answer; nothing was applied",
                            next_step=TELL_PERSON + "PostgreSQL is stopped. Start it in Terminal, then ask again; the "
                                                    "Go server reconnects by itself.")
            if e.status == 401:
                return _err("server_refused_token", "the server refused this agent layer's admin token; nothing was done",
                            next_step=TELL_PERSON + "The running server uses another admin token than the token file. "
                                                    "Restart it without IAPI_ADMIN_TOKEN, then ask again.")
            return _err("server_rejected", e.message, http_status=e.status)

    def _list_contracts(self, _: NoArgs) -> ToolOutcome:
        return ToolOutcome(True, json.dumps(self.go.contracts(timeout=self.time_left()), ensure_ascii=False))

    def _get_contract(self, a: GetContractArgs) -> ToolOutcome:
        c = next((c for c in self.go.contracts(timeout=self.time_left()) if c["resource"] == a.resource), None)
        if c is None:
            return _err("not_found", f"no live contract named {a.resource!r}")
        return ToolOutcome(True, json.dumps(c, ensure_ascii=False))

    def _propose_change(self, a: ProposeArgs) -> ToolOutcome:
        p = self.go.propose_fields(a.resource, go_fields(a), timeout=self.time_left())
        # What the owner will see and approve: the change as the Go server validated it.
        change = {k: p[k] for k in ("kind", "from_version", "added", "proposed", "reasons", "message", "content_sha256")
                  if k in p}
        self.ledger.track(Tracked(proposal_id=int(p["id"]), resource=p["resource"], status=p["status"],
                                  created_by=self.user.name, change=change))
        keep = ("id", "resource", "kind", "status", "reused_existing", "from_version", "added", "reasons", "message")
        out = {k: p[k] for k in keep if k in p}
        out["in_approval_list"] = False
        out["next_step"] = next_step_after_propose(p)
        return ToolOutcome(True, json.dumps(out, ensure_ascii=False))

    def _request_apply(self, a: RequestApplyArgs) -> ToolOutcome:
        appr, created, refusal = self.ledger.request(a.proposal_id, self.user.name, a.summary, self.task_id)
        if refusal:
            self.metrics.inc("apply_request_refused")
            return _err("refused", refusal + "; nothing was done")
        if created:
            self.metrics.inc("approvals_requested")
            self.approvals_requested.append(appr.id)
        return ToolOutcome(True, json.dumps({
            "approval_id": appr.id, "status": "pending_owner_approval", "in_approval_list": True,
            "message": "No change has been made. An owner must approve this before the server applies it.",
            "next_step": (f"Tell the person that approval {appr.id} is in the owner's approval list and that "
                          "nothing is applied until the owner approves it. Do not say it is applied or live."),
        }))
