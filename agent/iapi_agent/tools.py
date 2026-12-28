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
class ToolSpec:
    name: str
    description: str
    schema: dict
    args: type[BaseModel]
    min_role: Role


TOOLS: dict[str, ToolSpec] = {t.name: t for t in [
    ToolSpec("list_contracts", "List every live API contract (resource, version, fields) on the server.",
             {"type": "object", "properties": {}, "required": [], "additionalProperties": False}, NoArgs, Role.viewer),
    ToolSpec("get_contract", "Get the live contract of one resource.",
             {"type": "object", "properties": {"resource": {"type": "string"}}, "required": ["resource"],
              "additionalProperties": False}, GetContractArgs, Role.viewer),
    ToolSpec("propose_change",
             "Ask the server to propose a new API or an extension of an existing one. The server reuses an "
             "existing resource instead of making a second endpoint, and blocks breaking changes. This only "
             "PROPOSES: nothing in the database changes.",
             {"type": "object", "properties": {"resource": {"type": "string"},
                                               "fields": {"type": "array", "items": _FIELD_SCHEMA}},
              "required": ["resource", "fields"], "additionalProperties": False}, ProposeArgs, Role.editor),
    ToolSpec("request_apply",
             "Ask an owner to approve applying a proposal you (this user) made through the agent, with "
             "status needs_confirmation. This does NOT apply it; an owner decides.",
             {"type": "object", "properties": {"proposal_id": {"type": "integer"},
                                               "summary": {"type": "string", "description": "one line for the owner"}},
              "required": ["proposal_id", "summary"], "additionalProperties": False}, RequestApplyArgs, Role.editor),
]}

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
            return _err(f"server_{e.kind}", "the intelligent-api server did not answer; nothing was applied")
        except GoBadResponse:
            return _err("server_bad_response", "the intelligent-api server gave an unexpected answer; nothing was applied")
        except GoError as e:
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
        change = {k: p[k] for k in ("kind", "from_version", "added", "proposed", "reasons", "message") if k in p}
        self.ledger.track(Tracked(proposal_id=int(p["id"]), resource=p["resource"], status=p["status"],
                                  created_by=self.user.name, change=change))
        keep = ("id", "resource", "kind", "status", "reused_existing", "from_version", "added", "reasons", "message")
        return ToolOutcome(True, json.dumps({k: p[k] for k in keep if k in p}, ensure_ascii=False))

    def _request_apply(self, a: RequestApplyArgs) -> ToolOutcome:
        t = self.ledger.proposal(a.proposal_id)
        if t is None or t.created_by != self.user.name:
            self.metrics.inc("apply_request_refused")
            return _err("refused", "you can only ask to apply a proposal you made through this agent; nothing was done")
        if t.status != "needs_confirmation":
            self.metrics.inc("apply_request_refused")
            return _err("refused", f"proposal {t.proposal_id} has status {t.status!r} and cannot be applied; nothing was done")
        appr, created = self.ledger.request(t, self.user.name, a.summary, self.task_id)
        if created:
            self.metrics.inc("approvals_requested")
            self.approvals_requested.append(appr.id)
        return ToolOutcome(True, json.dumps({
            "approval_id": appr.id, "status": "pending_owner_approval",
            "message": "No change has been made. An owner must approve this before the server applies it.",
        }))
