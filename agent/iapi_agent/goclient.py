"""Client for the Go server's control plane. Holds the admin token; the model never sees it."""

from __future__ import annotations

from typing import Any

import httpx


class GoError(Exception):
    """The Go server answered with an error status. Its messages are fixed texts."""

    def __init__(self, status: int, message: str, code: str | None = None):
        super().__init__(f"{status}: {message}")
        self.code = code  # a fixed word for errors a caller may act on, e.g. database_unavailable
        self.status = status
        self.message = message


class GoBadResponse(Exception):
    """The Go server answered 2xx with a body that is not what the call promises."""


class GoUnavailable(Exception):
    """The Go server could not be reached or did not answer in time."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind  # timeout | connection


class GoClient:
    def __init__(self, base_url: str, admin_token: str, timeout_s: float = 10.0,
                 propose_timeout_s: float = 150.0, transport: httpx.BaseTransport | None = None):
        self._propose_timeout = propose_timeout_s
        self._http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=timeout_s,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def _call(self, method: str, path: str, *, json_body: Any = None, timeout: float | None = None) -> Any:
        if timeout is not None and timeout <= 0:
            raise GoUnavailable("timeout")
        try:
            kw: dict[str, Any] = {}
            if json_body is not None:
                kw["json"] = json_body
            if timeout is not None:
                kw["timeout"] = timeout
            r = self._http.request(method, path, **kw)
        except httpx.TimeoutException:
            raise GoUnavailable("timeout") from None
        except httpx.TransportError:
            raise GoUnavailable("connection") from None
        try:
            body = r.json()
        except ValueError:
            body = None
        if r.status_code >= 400:
            msg = body.get("error", "") if isinstance(body, dict) else ""
            code = body.get("code") if isinstance(body, dict) else None
            raise GoError(r.status_code, str(msg)[:300] or f"HTTP {r.status_code}",
                          code if isinstance(code, str) else None)
        return body

    def contracts(self, timeout: float | None = None) -> list[dict]:
        body = self._call("GET", "/v1/contracts", timeout=timeout)
        if body is None:  # the Go server sends null for none
            return []
        if not isinstance(body, list):
            raise GoBadResponse("contracts: not a list")
        return body

    def fingerprint(self, resource: str, version: int) -> dict:
        return self._call("GET", f"/v1/resources/{resource}/fingerprint?version={version}")

    def propose(self, request: str) -> dict:
        """Text request through the Go server's planner."""
        return self._call("POST", "/v1/requests", json_body={"request": request}, timeout=self._propose_timeout)

    def propose_fields(self, resource: str, fields: list[dict], timeout: float | None = None) -> dict:
        """Structured request: the fields go to Go as JSON, never through text parsing."""
        t = self._propose_timeout if timeout is None else min(timeout, self._propose_timeout)
        body = self._call("POST", "/v1/proposals", json_body={"resource": resource, "fields": fields}, timeout=t)
        if not isinstance(body, dict) or not isinstance(body.get("id"), int) or "status" not in body:
            raise GoBadResponse("propose: no proposal id or status")
        return body

    def proposal(self, proposal_id: int) -> dict:
        """The proposal as the Go server stored it now (status, proposed contract)."""
        body = self._call("GET", f"/v1/proposals/{proposal_id}")
        if not isinstance(body, dict) or body.get("id") != proposal_id or "status" not in body:
            raise GoBadResponse("proposal: unexpected body")
        return body

    def apply(self, proposal_id: int, content_sha256: str | None = None) -> dict:
        """With content_sha256, Go applies only if the proposal still has exactly that content,
        compared inside its row lock (HTTP 409 otherwise)."""
        body = self._call("POST", f"/v1/proposals/{proposal_id}/apply",
                          json_body={"content_sha256": content_sha256} if content_sha256 else {})
        # An empty or odd 200 is not proof of an apply.
        if not (isinstance(body, dict) and body.get("applied") is True
                and isinstance(body.get("contract"), dict) and isinstance(body["contract"].get("version"), int)):
            raise GoBadResponse("apply: the answer does not confirm an apply")
        return body

    def state(self) -> dict[str, tuple[int, str, int]]:
        """Contract version plus row fingerprint for every live resource.

        Used before and after a task: if a failed task leaves this different,
        a failure changed data.
        """
        out: dict[str, tuple[int, str, int]] = {}
        for c in self.contracts():
            fp = self.fingerprint(c["resource"], c["version"])
            out[c["resource"]] = (c["version"], fp["md5"], fp["rows"])
        return out
