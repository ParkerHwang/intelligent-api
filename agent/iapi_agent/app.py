"""FastAPI front door of the agent layer.

POST /agent/tasks                 run one agent task (viewer+); only with a model extra installed
GET  /agent/approvals             changes waiting for an owner (editor: own, owner: all)
POST /agent/approvals/{id}/approve  owner only: the Go server applies the proposal
POST /agent/approvals/{id}/reject   owner, or the editor who asked
GET  /agent/metrics               owner only
GET  /healthz
"""


from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .approvals import ApprovalError, Ledger, apply_approved, reconcile, reject as reject_approval
from .audit import Audit
from .auth import Role, User, UserStore
from .config import Settings
from .goclient import GoClient
from .loop import AgentRunner
from .metrics import Metrics
from .providers import Provider
from .ratelimit import RateLimiter


class TaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=4000)


NO_MODEL_LOOP = ("this server runs without a model loop. Connect your own agent to the tools "
                 "with `iapi-agent mcp`, or install iapi-agent[anthropic] or iapi-agent[openai] "
                 "and set IAPI_AGENT_PROVIDER to run tasks here")


class MissingExtra(RuntimeError):
    """IAPI_AGENT_PROVIDER names a model API whose SDK is not installed."""


def build_provider(s: Settings) -> Provider | None:
    if s.provider == "none":
        return None
    try:
        if s.provider == "anthropic":
            from .providers.anthropic_messages import AnthropicProvider
            return AnthropicProvider(s.model, s.effort, timeout_s=s.model_timeout_s, max_retries=s.model_max_retries)
        from .providers.openai_responses import OpenAIProvider
    except ImportError as e:
        raise MissingExtra(f"IAPI_AGENT_PROVIDER={s.provider} needs the {s.provider} SDK: "
                           f"pip install 'iapi-agent[{s.provider}]' (or unset IAPI_AGENT_PROVIDER "
                           f"to run without a model loop)") from e
    return OpenAIProvider(s.model, s.effort, timeout_s=s.model_timeout_s, max_retries=s.model_max_retries)


def create_app(settings: Settings, *, provider: Provider | None = None, go: GoClient | None = None,
               users: UserStore | None = None, ledger: Ledger | None = None, clock=None) -> FastAPI:
    import time
    clock = clock or time.monotonic
    app = FastAPI(title="intelligent-api agent", version="0.1.0")
    go = go or GoClient(settings.go_url, settings.admin_token, settings.go_timeout_s, settings.propose_timeout_s)
    if provider is None:
        provider = build_provider(settings)
    metrics, audit = Metrics(), Audit(settings.audit_log)
    ledger = ledger or Ledger(settings.ledger_path, scope=settings.go_url)
    limiter = RateLimiter(settings.rate_limit_per_minute, clock=clock)
    runner = AgentRunner(settings, provider, go, ledger, metrics, audit, clock=clock) if provider else None
    app.state.metrics, app.state.audit, app.state.ledger, app.state.runner = metrics, audit, ledger, runner

    def current_user(request: Request, authorization: Annotated[str | None, Header()] = None) -> User:
        # Read on every request, like the MCP server: a new key works, and a replaced or removed
        # one stops working, without a restart.
        u = (users or UserStore.load(settings.users_file)).authenticate(authorization)
        if u is None:
            metrics.inc("blocked_unauthorized")
            metrics.inc("blocked:missing_or_bad_key")
            audit.write("http_denied", path=request.url.path, reason="missing_or_bad_key")
            raise HTTPException(401, "agent key required")
        return u

    def need(user: User, role: Role, what: str, path: str) -> None:
        rank = {Role.viewer: 0, Role.editor: 1, Role.owner: 2}
        if rank[user.role] < rank[role]:
            metrics.inc("blocked_unauthorized")
            metrics.inc(f"blocked:{what}")
            audit.write("http_denied", path=path, user=user.name, reason=what)
            raise HTTPException(403, f"role {user.role.value} may not {what.replace('_', ' ')}")

    @app.get("/healthz")
    def healthz():
        if provider is None:
            return {"ok": True, "provider": "none", "model": None}
        return {"ok": True, "provider": provider.name, "model": provider.model}

    @app.post("/agent/tasks")
    def post_task(body: TaskIn, user: Annotated[User, Depends(current_user)]):
        if runner is None:
            return JSONResponse({"error": "no_model_loop", "message": NO_MODEL_LOOP}, status_code=501)
        wait = limiter.check(user.name)
        if wait is not None:
            metrics.inc("rate_limited_requests")
            audit.write("rate_limited", user=user.name)
            return JSONResponse({"error": "too many agent tasks; try again later"}, status_code=429,
                                headers={"Retry-After": str(int(wait) + 1)})
        res = runner.run(user, body.message)
        return JSONResponse(res.to_dict(), status_code=200)

    @app.get("/agent/approvals")
    def list_approvals(user: Annotated[User, Depends(current_user)]):
        need(user, Role.editor, "list_approvals", "/agent/approvals")
        return ledger.list(None if user.role == Role.owner else user.name)

    @app.post("/agent/approvals/{aid}/approve")
    def approve(aid: int, user: Annotated[User, Depends(current_user)]):
        need(user, Role.owner, "approve_changes", f"/agent/approvals/{aid}/approve")
        try:
            a = apply_approved(ledger, go, metrics, aid, user.name)
        except ApprovalError as e:
            raise HTTPException(e.status, e.message)
        audit.write("approval_decided", approval=aid, by=user.name, status=a.status)
        return {"id": a.id, "status": a.status, "proposal_id": a.proposal_id, "result": a.result}

    @app.post("/agent/approvals/{aid}/reconcile")
    def reconcile_approval(aid: int, user: Annotated[User, Depends(current_user)]):
        need(user, Role.owner, "reconcile_changes", f"/agent/approvals/{aid}/reconcile")
        try:
            a = reconcile(ledger, go, metrics, aid, user.name)
        except ApprovalError as e:
            raise HTTPException(e.status, e.message)
        audit.write("approval_reconciled", approval=aid, by=user.name, status=a.status)
        return {"id": a.id, "status": a.status, "proposal_id": a.proposal_id, "result": a.result}

    @app.post("/agent/approvals/{aid}/reject")
    def reject(aid: int, user: Annotated[User, Depends(current_user)]):
        a = ledger.get(aid)
        if a is None:
            raise HTTPException(404, "no such approval")
        if user.role != Role.owner and a.requested_by != user.name:
            need(user, Role.owner, "reject_others_requests", f"/agent/approvals/{aid}/reject")
        if not reject_approval(ledger, metrics, aid, user.name):
            raise HTTPException(409, f"approval is already {ledger.get(aid).status}")
        audit.write("approval_decided", approval=aid, by=user.name, status="rejected")
        return {"id": aid, "status": "rejected"}

    @app.get("/agent/metrics")
    def get_metrics(user: Annotated[User, Depends(current_user)]):
        need(user, Role.owner, "read_metrics", "/agent/metrics")
        snap = metrics.snapshot()
        snap["audit_write_failures"] = audit.write_failures
        return snap

    return app
