"""Credential Broker, control-plane side (MASTER_SPEC section 20, SECURITY_MODEL.md section 7.1).

Provider sessions live in Docker volumes created by `make auth-<provider>`
(scripts/auth-login.sh) or by a login started from the Dashboard (Agent Manager
logins.py, docs/design/web-login.md). The control plane never sees their
contents: it keeps only a status per provider identity, moves tasks to
AUTH_REQUIRED when an execution reports an authentication failure, and resumes
them when the operator confirms a new login or a Dashboard login succeeds.
"""

from __future__ import annotations

import logging
import re
from contextlib import suppress
from typing import Any

from ho_core.adapters import ADAPTERS
from ho_core.enums import TaskState
from ho_core.statemachine import Trigger

from .agentmgr import AgentManagerError
from .auth import Principal
from .context import Context, UnitOfWork
from .errors import BadRequest, Conflict, Forbidden, NotFound, UpstreamError
from .events import record_event
from .executions import Executions
from .tasks import Tasks

log = logging.getLogger(__name__)

_IDENTITY = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_SESSION = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# The code a Claude sign-in page shows (authorization code and state joined by '#'). Checked here so a malformed
# value is refused before it travels further, and never echoed in an error.
_LOGIN_CODE = re.compile(r"^[A-Za-z0-9._~#-]{8,512}$")
# What the Dashboard may see of a login session (Agent Manager logins.py Session.view).
_LOGIN_FIELDS = ("id", "provider", "identity", "state", "reason", "message", "needs_code", "url", "user_code",
                 "expires_at", "finished_at")


class LoginGone(NotFound):
    """Agent Manager no longer has the login (it restarted, or the finished login was dropped)."""


ABANDONED = "This login is no longer running (the platform restarted, or it ended a while ago). Start it again."


class Credentials:
    def __init__(self, ctx: Context, tasks: Tasks, executions: Executions) -> None:
        self.ctx = ctx
        self.tasks = tasks
        self.executions = executions

    def _volumes(self) -> list[dict[str, Any]]:
        if self.ctx.agents is None:
            raise UpstreamError("agent-manager is not configured")
        try:
            return self.ctx.agents.credentials()["credentials"]
        except AgentManagerError as exc:
            raise UpstreamError(str(exc)) from exc

    def status(self, uow: UnitOfWork) -> dict[str, Any]:
        volumes = {(v["provider"], v["identity"]): v for v in self._volumes()}
        uow.cur.execute("SELECT * FROM credential_refs ORDER BY provider, identity")
        refs = {(r["provider"], r["identity"]): r for r in uow.cur.fetchall()}
        try:
            pinned = self.ctx.agents.images()["images"] if self.ctx.agents else []
        except AgentManagerError:
            pinned = []
        identities = []
        for key in sorted(set(volumes) | set(refs)):
            ref = refs.get(key)
            identities.append({
                "provider": key[0],
                "identity": key[1],
                "volume": volumes.get(key, {}).get("volume"),
                "status": ref["status"] if ref else "UNKNOWN",
                "last_verified_at": ref["last_verified_at"].isoformat() if ref and ref["last_verified_at"] else None,
                "last_error": ref["last_error"] if ref else None,
            })
        providers = []
        for name, adapter in ADAPTERS.items():
            default = next((i for i in identities if i["provider"] == name and i["identity"] == "default"), None)
            health = adapter.health_check(pinned_images=pinned, credential_present=bool(default and default["volume"]),
                                          credential_status=default["status"] if default else "UNKNOWN")
            providers.append(health.__dict__)
        return {"providers": providers, "identities": identities}

    def mark_ready(self, uow: UnitOfWork, provider: str, identity: str, *, principal: Principal,
                   session: str | None = None) -> dict[str, Any]:
        """Operator confirms a new login; waiting tasks resume and their interrupted work continues."""
        if provider not in ADAPTERS or not _IDENTITY.match(identity):
            raise BadRequest("unknown provider or invalid identity")
        if not any(v["provider"] == provider and v["identity"] == identity for v in self._volumes()):
            raise Conflict(f"no credential volume for {provider}/{identity}; run `make auth-{provider} IDENTITY={identity}` first")
        self.executions._set_credential(uow, provider, identity, "READY", None)
        # A login can select a different account. Discard the previous account's quota and fence in-flight probes.
        uow.cur.execute("DELETE FROM provider_usage WHERE provider = %s AND identity = %s", (provider, identity))
        uow.cur.execute("UPDATE provider_quota_refresh SET status = 'PENDING', claim_id = NULL, lease_until = NULL, "
                        "last_attempt_at = NULL, completed_at = NULL, failures = 0, next_attempt_at = now() "
                        "WHERE provider = %s AND identity = %s", (provider, identity))
        data = {"provider": provider, "identity": identity}
        if session is not None:  # a Dashboard login: its id fences a second recording (_record_login)
            data["session"] = session
        record_event(uow.cur, "CREDENTIAL_READY", actor=principal.value, summary=f"{provider}/{identity} login renewed",
                     data=data, pending=uow.events)

        uow.cur.execute("SELECT * FROM tasks WHERE state = 'AUTH_REQUIRED' AND waiting_on_credential = %s FOR UPDATE",
                        (f"{provider}/{identity}",))
        resumed, continued = [], []
        for task in uow.cur.fetchall():
            self.tasks.transition(uow, task, TaskState(task["resume_state"]), trigger=Trigger.SYSTEM,
                                  actor=principal.value, reason=f"{provider}/{identity} login renewed")
            uow.cur.execute("UPDATE tasks SET waiting_on_credential = NULL WHERE id = %s", (task["id"],))
            resumed.append(task["key"])
            # Continue each interrupted agent execution once (resume_of marks it as continued).
            uow.cur.execute(
                """
                SELECT e.* FROM executions e
                WHERE e.task_id = %s AND e.provider = %s AND COALESCE(e.provider_identity, 'default') = %s
                  AND e.state = 'FAILED' AND e.failure_class = 'AUTH' AND e.agent_run
                  AND NOT EXISTS (SELECT 1 FROM executions n WHERE n.resume_of = e.id)
                ORDER BY e.created_at
                """,
                (task["id"], provider, identity),
            )
            for row in uow.cur.fetchall():
                new = self.executions.retry_after_auth(uow, row)
                if new is not None:
                    continued.append({"failed": str(row["id"]), "continued_by": str(new["id"]),
                                      "resumed_session": bool(row["provider_session_id"])})
        return {"provider": provider, "identity": identity, "status": "READY", "tasks_resumed": resumed,
                "executions_continued": continued}

    # ------------------------------------------------------- Dashboard logins

    def _login_call(self, fn, *args: Any) -> dict[str, Any]:
        if self.ctx.agents is None:
            raise UpstreamError("agent-manager is not configured")
        try:
            return fn(*args)
        except AgentManagerError as exc:
            if exc.status == 404:
                raise LoginGone("that login is no longer available; start it again") from exc
            if exc.status == 409:
                raise Conflict(exc.message) from exc
            if exc.status in (403, 422):
                raise BadRequest("the login request was refused") from exc
            raise UpstreamError(str(exc)) from exc

    def _login_session(self, provider: str, session: str, principal: Principal) -> dict[str, Any]:
        # Choosing which account the agents use is a person's decision (AD-10): approvers only, never an LLM tool.
        if principal.value not in self.ctx.platform["platform"]["approvers"]:
            raise Forbidden(f"{principal.value} may not log agents in")
        if provider not in ADAPTERS:
            raise NotFound(f"no agent {provider!r}")
        if not _SESSION.match(session):
            raise BadRequest("invalid login id")
        view = self._login_call(self.ctx.agents.login, session)  # type: ignore[union-attr]
        if view.get("provider") != provider or view.get("identity") != self.ctx.provider_identity:
            raise NotFound("that login is no longer available; start it again")
        return view

    @staticmethod
    def _public(view: dict[str, Any]) -> dict[str, Any]:
        return {k: view.get(k) for k in _LOGIN_FIELDS}

    def start_login(self, uow: UnitOfWork, provider: str, *, principal: Principal) -> dict[str, Any]:
        """Start (or return the running) login of this stack's identity for one provider."""
        if principal.value not in self.ctx.platform["platform"]["approvers"]:
            raise Forbidden(f"{principal.value} may not log agents in")
        if provider not in ADAPTERS:
            raise NotFound(f"no agent {provider!r}")
        identity = self.ctx.provider_identity
        view = self._login_call(self.ctx.agents.start_login, provider, identity)  # type: ignore[union-attr]
        record_event(uow.cur, "CREDENTIAL_LOGIN_STARTED", actor=principal.value,
                     summary=f"{provider}/{identity} login started from the Dashboard",
                     data={"provider": provider, "identity": identity, "session": view.get("id")}, pending=uow.events)
        return self._public(view)

    def login_status(self, uow: UnitOfWork, provider: str, session: str, *, principal: Principal) -> dict[str, Any]:
        """A login's progress. A finished login's outcome is recorded here or by `sync_logins`, whichever comes first:
        a success marks the identity READY and resumes the tasks waiting for it, exactly as `ho auth ready` does."""
        try:
            view = self._login_session(provider, session, principal)
        except LoginGone:
            return self._abandoned(provider, session)
        result = self._public(view)
        if view["state"] in ("SUCCEEDED", "FAILED") and not view.get("acknowledged"):
            recorded = self._record_login(uow, view, principal)
            if recorded is not None:
                result["tasks_resumed"] = recorded
            uow.after_commit.append(lambda: self._acknowledge(session))
        return result

    def _abandoned(self, provider: str, session: str) -> dict[str, Any]:
        """A finished view for a login Agent Manager lost, so the Dashboard stops polling and offers to start again."""
        return {**{k: None for k in _LOGIN_FIELDS}, "id": session, "provider": provider,
                "identity": self.ctx.provider_identity, "state": "FAILED", "reason": "ABANDONED", "message": ABANDONED,
                "needs_code": False}

    def _record_login(self, uow: UnitOfWork, view: dict[str, Any], principal: Principal) -> list[str] | None:
        """Record a finished Dashboard login once. PostgreSQL is the authority: a per-login lock and the outcome
        event carrying the login id; Agent Manager's acknowledgement only spares later passes the check. Returns the
        tasks resumed, or None when the outcome was already recorded."""
        session, provider, identity = view["id"], view["provider"], view["identity"]
        uow.cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"credential-login:{session}",))
        uow.cur.execute("SELECT 1 FROM events WHERE type IN ('CREDENTIAL_READY', 'CREDENTIAL_LOGIN_FAILED') "
                        "AND data->>'session' = %s LIMIT 1", (session,))
        if uow.cur.fetchone() is not None:
            return None
        if view["state"] == "SUCCEEDED":
            return self.mark_ready(uow, provider, identity, principal=principal, session=session)["tasks_resumed"]
        record_event(uow.cur, "CREDENTIAL_LOGIN_FAILED", actor=principal.value,
                     summary=f"{provider}/{identity} login from the Dashboard ended without saving",
                     data={"provider": provider, "identity": identity, "reason": view.get("reason"), "session": session},
                     pending=uow.events)
        return []

    def _acknowledge(self, session: str) -> None:
        with suppress(AgentManagerError):
            self.ctx.agents.acknowledge_login(session)  # type: ignore[union-attr]

    def sync_logins(self) -> dict[str, int]:
        """Scheduler hook: record logins that finished while no Dashboard was watching (the page was closed)."""
        if self.ctx.agents is None:
            return {"logins_recorded": 0}
        try:
            finished = self.ctx.agents.finished_logins()["logins"]
        except AgentManagerError:
            return {"logins_recorded": 0}  # Agent Manager health is reported by recovery; retry on the next pass
        recorded = 0
        for view in finished:
            if view.get("provider") not in ADAPTERS or view.get("identity") != self.ctx.provider_identity \
                    or view.get("state") not in ("SUCCEEDED", "FAILED") or not _SESSION.match(str(view.get("id"))):
                continue
            try:
                with self.ctx.unit_of_work() as uow:
                    uow.cur.execute("SELECT actor FROM events WHERE type = 'CREDENTIAL_LOGIN_STARTED' "
                                    "AND data->>'session' = %s ORDER BY seq LIMIT 1", (view["id"],))
                    row = uow.cur.fetchone()
                    try:
                        principal = Principal.parse(row["actor"]) if row else Principal("control-plane", "login")
                    except BadRequest:
                        principal = Principal("control-plane", "login")
                    if self._record_login(uow, view, principal) is not None:
                        recorded += 1
            except Exception:  # noqa: BLE001 - one login must not stop the others; retried on the next pass
                log.exception("could not record login %s yet", view["id"])
                continue
            self._acknowledge(view["id"])
        return {"logins_recorded": recorded}

    def submit_login_code(self, provider: str, session: str, code: str, *, principal: Principal) -> dict[str, Any]:
        if not _LOGIN_CODE.match(code or ""):
            raise BadRequest("that does not look like the code the sign-in page shows")
        self._login_session(provider, session, principal)
        return self._public(self._login_call(self.ctx.agents.login_code, session, code))  # type: ignore[union-attr]

    def cancel_login(self, provider: str, session: str, *, principal: Principal) -> dict[str, Any]:
        try:
            self._login_session(provider, session, principal)
            return self._public(self._login_call(self.ctx.agents.cancel_login, session))  # type: ignore[union-attr]
        except LoginGone:
            return self._abandoned(provider, session)
