"""Task API (ARCHITECTURE.md section 7.2). Internal network only; every call is authenticated."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, Response
from ho_core import attachments
from ho_core.bodylimit import BodyLimit
from ho_core.enums import Autonomy
from ho_core.policy.engine import decide_command
from pydantic import BaseModel, Field

from .agents import Agents
from .approvals import Approvals
from .auth import PRINCIPAL_HEADER, Authenticator, Identity, Principal
from .context import Context, UnitOfWork
from .db import Row, jsonb
from .credentials import Credentials
from .gitops import GitChanges
from .verification import QualityGate, Reviews, Verifications
from .agentmgr import AgentManagerError
from .errors import ApiError, Conflict, Forbidden, NotFound, UpstreamError
from .idempotency import run_idempotent
from .projects import Projects
from .maintenance import Maintenance
from .notifications import Outbox
from .recovery import Health, Recovery
from . import budgets, dashboard, manifests, notifications
from .budgets import BudgetExhausted
from .executions import ExecutionRequest, Executions
from .scheduler import Scheduler
from .orchestration import Orchestration
from .children import Children
from .new_projects import NewProjects
from .tasks import Tasks
from .updates import Updates
from .views import approval_view, config_view, execution_view, project_view

log = logging.getLogger(__name__)


@dataclass
class Services:
    ctx: Context
    auth: Authenticator
    approvals: Approvals
    projects: Projects
    tasks: Tasks
    scheduler: Scheduler
    executions: Executions
    run_scheduler: bool = True
    credentials: Credentials | None = None
    git: GitChanges | None = None
    verifications: Verifications | None = None
    reviews: Reviews | None = None
    gate: QualityGate | None = None
    orchestration: Orchestration | None = None
    recovery: Recovery | None = None
    outbox: Outbox | None = None
    maintenance: Maintenance | None = None
    updates: Updates | None = None
    children: Children | None = None
    agents: Agents | None = None
    new_projects: NewProjects | None = None


def build_services(ctx: Context, auth: Authenticator, *, run_scheduler: bool = True, dispatcher: Any = None,
                   orchestration: bool = False, hermes_webhook_url: str | None = None,
                   hermes_webhook_secret: str | None = None, outbox_client: Any = None) -> Services:
    approvals = Approvals(ctx)
    projects = Projects(ctx, approvals)
    tasks = Tasks(ctx, projects, approvals)
    executions = Executions(ctx, tasks)
    scheduler = Scheduler(ctx, tasks, approvals, dispatcher, executions)
    from .quota_refresh import QuotaRefresh
    scheduler.hooks.append(QuotaRefresh(ctx).background_tick)
    credentials = Credentials(ctx, tasks, executions)
    scheduler.hooks.append(credentials.sync_logins)  # Dashboard logins finished while no page watched
    git = GitChanges(ctx, tasks, approvals, executions)
    verifications = Verifications(ctx, tasks, executions, git)
    reviews = Reviews(ctx, tasks, executions, git)
    gate = QualityGate(ctx, tasks, approvals, git, reviews)
    from .ui_designs import UIDesigns
    UIDesigns(ctx, tasks, approvals, executions)
    scheduler.hooks += [git.sync, verifications.sync, gate.sync]
    tasks.on_budget_resume.append(verifications.relaunch_waiting)  # as after a budget raise
    orchestrator = None
    if orchestration:
        orchestrator = Orchestration(ctx, tasks, approvals, executions, git, verifications, reviews, gate)
        if dispatcher is None:
            scheduler.dispatcher = orchestrator
        scheduler.hooks.append(orchestrator.sync)
    health = Health(ctx)
    recovery = Recovery(ctx, tasks, executions, git, verifications, health, orchestrator)
    outbox = Outbox(ctx, health, hermes_webhook_url, hermes_webhook_secret, client=outbox_client)
    scheduler.startup_hooks.append(recovery.startup)
    maintenance = Maintenance(ctx)
    scheduler.hooks += [recovery.periodic, outbox.deliver, maintenance.tick]
    gate.on_evaluated.append(_request_merge_when_ready(git, orchestrator))
    children = Children(ctx, projects, approvals)
    scheduler.hooks.append(children.sync)
    new_projects = NewProjects(ctx, projects, approvals)
    scheduler.hooks.append(new_projects.sync)
    return Services(ctx, auth, approvals, projects, tasks, scheduler, executions, run_scheduler, credentials, git,
                    verifications, reviews, gate, orchestrator, recovery, outbox, maintenance, Updates(ctx, approvals), children,
                    Agents(ctx), new_projects)


def _request_merge_when_ready(git: GitChanges, orchestrator: Any = None) -> Any:
    """A passing gate leaves the merge one decision away (MASTER_SPEC section 90): the control plane requests the
    action-bound MERGE approval itself, so the person approves it from Hermes (/orch approve) or the Dashboard."""
    def hook(uow: UnitOfWork, task: Row, evaluation: Row) -> None:
        if evaluation["outcome"] != "PASS":
            return
        try:
            with uow.cur.connection.transaction():
                approval = git.request_merge(uow, task["key"], principal=Principal("control-plane", "quality-gate"),
                                             reintegrate_if_moved=True)
                if approval is None and orchestrator is not None:
                    orchestrator.integrate_again(uow, task["key"])  # onto the target as it is now
        except ApiError as exc:
            log.info("merge approval for %s not requested automatically: %s", task["key"], exc)
    return hook


# ------------------------------------------------------------------ request models


class RegisterProject(BaseModel):
    path: str = Field(min_length=1, max_length=1000, description="Host path inside the projects root, or a path relative to it")
    name: str | None = Field(default=None, max_length=100)
    slug: str | None = None


class AnswerQuestions(BaseModel):
    answers: dict[str, dict[str, str]] | None = Field(default=None, description="{q1: {option: 'b'} | {text: '...'}}")
    use_recommended: bool = False


class NewChild(BaseModel):
    name: str = Field(min_length=2, max_length=41, pattern=r"^[a-z][a-z0-9_]{1,40}$")
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)


class NewProject(BaseModel):
    name: str = Field(min_length=2, max_length=41, pattern=r"^[a-z][a-z0-9-]{1,40}$")
    description: str = Field(min_length=1, max_length=500)
    github: bool = True


class Decision(BaseModel):
    decision: Literal["APPROVE", "REJECT"]
    note: str | None = Field(default=None, max_length=1000)


class PreviewDeployment(BaseModel):
    image_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    base_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    module_heads: dict[str, str]
    snapshot_id: str | None = Field(default=None, max_length=100)


class PreviewPrepare(BaseModel):
    deployment: PreviewDeployment | None = None
    environment: str = Field(min_length=1, max_length=63)
    url: str = Field(max_length=500)
    tasks: list[str] = Field(min_length=1, max_length=50)


class PreviewFeedback(BaseModel):
    candidate_id: UUID
    text: str = Field(min_length=1, max_length=4000)


class PreviewReady(BaseModel):
    manifest_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class LoginCodeBody(BaseModel):
    # Unconstrained here on purpose: a validation error would echo the value; Credentials checks it without echoing.
    code: str


class AgentModelUpdate(BaseModel):
    model: str | None = Field(default=None, max_length=100)


class CreateExecution(BaseModel):
    role: Literal["ORCHESTRATOR", "DEVELOPER", "REVIEWER", "TESTER", "BROWSER"]
    prompt: str | None = Field(default=None, min_length=1, max_length=100_000,
                               description="Agent assignment, run through the provider's adapter (agent roles)")
    command: list[str] = Field(default_factory=list, max_length=64, description="Raw command instead of a prompt")
    provider: Literal["claude", "codex"] | None = None
    image: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    workspace: str | None = Field(default=None, description=".hermes/worktrees/<name> inside the project")
    capabilities: dict[str, Any] = Field(default_factory=dict)
    resource_profile: Literal["LIGHT", "NORMAL", "HEAVY"] | None = None
    timeout_minutes: int = Field(default=60, ge=1, le=1440)
    env: dict[str, str] = Field(default_factory=dict)
    secrets: list[str] = Field(default_factory=list, max_length=32, description="Secret NAMEs from the project configuration")
    max_turns: int = Field(default=60, ge=1, le=500)
    model: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]{1,64}$")


class GitWorkspace(BaseModel):
    suffix: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,30}$")


class GitResolve(BaseModel):
    provider: Literal["claude", "codex"]


class ReviewRequest(BaseModel):
    provider: Literal["claude", "codex"]


class SuppressNotifications(BaseModel):
    before: datetime | None = None  # default: now (the whole pending backlog)


class UpdateRequest(BaseModel):
    to_version: str


class UpdateStart(BaseModel):
    backup: str | None = None


class UpdateFinish(BaseModel):
    state: str
    report: dict[str, Any] = Field(default_factory=dict)


class ReviseRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


class BudgetIncreaseRequest(BaseModel):
    add: dict[str, int]


class KnowledgeDecision(BaseModel):
    decision: Literal["CONFIRM", "REJECT"]


class ResumeExecution(BaseModel):
    prompt: str = Field(min_length=1, max_length=100_000)


class StopExecution(BaseModel):
    reason: str = Field(default="stopped by operator", max_length=300)


class CommandCheck(BaseModel):
    command: str = Field(min_length=1, max_length=4000)
    autonomy: Autonomy = Autonomy.BALANCED


# ---------------------------------------------------------------------- the app


def create_app(services: Services) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if services.run_scheduler:
            services.scheduler.start()
        yield
        services.scheduler.stop()

    app = FastAPI(title="Hermes Orchestrator Task API", version="0.1.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url="/v1/openapi.json")
    ctx = services.ctx
    # Bodies are bounded while they arrive; only task creation (attachments) may be large, a few at a time.
    app.add_middleware(BodyLimit, default=4 * 1024 * 1024, large={("POST", "/v1/tasks"): attachments.MAX_REQUEST_BYTES})

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(exc.to_dict(), status_code=exc.status)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
        return JSONResponse({"error": "internal", "message": "internal error; see control-plane logs"}, status_code=500)

    def identity(authorization: str | None = Header(default=None)) -> Identity:
        return services.auth.identify(authorization)

    def principal(
        who: Identity = Depends(identity), x_ho_principal: str | None = Header(default=None, alias=PRINCIPAL_HEADER)
    ) -> Principal:
        return services.auth.principal(who, x_ho_principal)

    def idempotent(key: str | None, who: Principal, request: Any, command) -> JSONResponse:
        with ctx.unit_of_work() as uow:
            status, body = run_idempotent(uow.cur, principal=who.value, key=key, request=request,
                                          command=lambda: command(uow))
        return JSONResponse(body, status_code=status)

    # ---------------------------------------------------------------- health

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready() -> JSONResponse:
        checks = {"postgres": ctx.db.ping(), "redis": ctx.coordinator.ping(), "git_service": ctx.git.ping()}
        if ctx.agents is not None:
            checks["agent_manager"] = ctx.agents.ping()
        # Redis is not authoritative: its loss degrades, it does not fail readiness.
        healthy = checks["postgres"] and checks["git_service"]
        body = {"status": "ok" if healthy and checks["redis"] else "degraded" if healthy else "unavailable", "checks": checks}
        return JSONResponse(body, status_code=200 if healthy else 503)

    # -------------------------------------------------------------- projects

    @app.post("/v1/projects", status_code=201)
    def register_project(body: RegisterProject, who: Principal = Depends(principal),
                         idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            row = services.projects.register(uow, principal=who, path=body.path, name=body.name, slug=body.slug)
            return 201, project_view(row)
        return idempotent(idempotency_key, who, {"op": "register", **body.model_dump()}, command)

    @app.get("/v1/projects")
    def list_projects(_: Identity = Depends(identity), include_unregistered: bool = False) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            rows = services.projects.list(uow, include_unregistered=include_unregistered)
            slugs = {r["id"]: r["slug"] for r in rows}
            out = []
            for row in rows:
                config = services.projects.active_config(uow, row["id"])
                effective = (config or {}).get("effective_config") or {}
                settings = effective.get("children")
                out.append({**project_view(row), "parent": slugs.get(row.get("parent_project_id")),
                            "children": {"label": settings.get("label") or "child project"} if settings else None,
                            "toolchain": list((effective.get("toolchain") or {}).get("profiles") or [])})
            return {"projects": out}

    # New projects from a platform template (docs/design/new-projects.md); approvers only.
    @app.get("/v1/project-creations")
    def list_project_creations(_: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            settings = ctx.platform["platform"].get("new_projects") or {}
            return jsonable({"creations": services.new_projects.list(uow), "github_owner": settings.get("github_owner"),
                             "private": settings.get("private", True)})

    @app.post("/v1/project-creations")
    def create_project(body: NewProject, who: Principal = Depends(principal),
                       idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            return 201, jsonable(services.new_projects.request(uow, principal=who, name=body.name, description=body.description,
                                                               github=body.github))
        return idempotent(idempotency_key, who, {"op": "create-project", **body.model_dump()}, command)

    @app.post("/v1/project-creations/{operation_id}/{verb}")
    def project_creation_action(operation_id: UUID, verb: Literal["retry", "abandon"], who: Principal = Depends(principal)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            action = services.new_projects.retry if verb == "retry" else services.new_projects.abandon
            return jsonable(action(uow, principal=who, operation_id=operation_id))

    @app.get("/v1/projects/{slug}/children")
    def list_children(slug: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return jsonable({"creations": services.children.list(uow, slug)})

    @app.post("/v1/projects/{slug}/children")
    def create_child(slug: str, body: NewChild, who: Principal = Depends(principal),
                     idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            return 201, jsonable(services.children.request(uow, principal=who, slug=slug, name=body.name, title=body.title,
                                                           description=body.description))
        return idempotent(idempotency_key, who, {"op": "create-child", "slug": slug, **body.model_dump()}, command)

    @app.post("/v1/projects/{slug}/children/{operation_id}/{verb}")
    def child_action(slug: str, operation_id: UUID, verb: Literal["retry", "abandon"], who: Principal = Depends(principal)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            action = services.children.retry if verb == "retry" else services.children.abandon
            return jsonable(action(uow, principal=who, slug=slug, operation_id=operation_id))

    @app.get("/v1/projects/{slug}")
    def get_project(slug: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            project = services.projects.get(uow, slug)
            return {**project_view(project),
                    "active_config": config_view(services.projects.active_config(uow, project["id"])),
                    "latest_config": config_view(services.projects.latest_config(uow, project["id"]))}

    @app.post("/v1/projects/{slug}/scan")
    def scan_project(slug: str, who: Principal = Depends(principal), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            result = services.projects.scan(uow, slug=slug, principal=who)
            return 200, {"project": project_view(result["project"]), "config": config_view(result["config"]),
                         "approval": approval_view(result["approval"]) if result["approval"] else None,
                         "changed": result["changed"], "notes": result["notes"],
                         "missing_commands": result.get("missing_commands", [])}
        return idempotent(idempotency_key, who, {"op": "scan", "slug": slug}, command)

    @app.delete("/v1/projects/{slug}")
    def unregister_project(slug: str, who: Principal = Depends(principal), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            return 200, project_view(services.projects.unregister(uow, slug=slug, principal=who))
        return idempotent(idempotency_key, who, {"op": "unregister", "slug": slug}, command)

    # ----------------------------------------------------------------- tasks

    @app.post("/v1/tasks", status_code=201)
    def create_task(body: dict[str, Any], who: Principal = Depends(principal),
                    idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        key = idempotency_key or body.get("idempotency_key")
        if key and body.get("idempotency_key") not in (None, key):
            raise Conflict("Idempotency-Key header and body idempotency_key differ")
        payload = {**body, "idempotency_key": key}

        def command(uow: UnitOfWork):
            task = services.tasks.create(uow, principal=who, body=payload)
            return 201, services.tasks.summary(uow, task)
        return idempotent(key, who, {"op": "create_task", **payload}, command)

    @app.get("/v1/tasks")
    def list_tasks(_: Identity = Depends(identity), project: str | None = None, state: str | None = None,
                   limit: int = Query(default=100, ge=1, le=500), active: bool = False) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            rows = services.tasks.list(uow, project=project, state=state, limit=limit, active=active)
            return {"tasks": [services.tasks.summary(uow, t) for t in rows]}

    @app.get("/v1/tasks/{key}")
    def get_task(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return services.tasks.summary(uow, services.tasks.get(uow, key))

    def task_command(action: str):
        def endpoint(key: str, who: Principal = Depends(principal), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
            def command(uow: UnitOfWork):
                if action == "repair":
                    if services.orchestration is None:
                        raise Conflict("orchestration is disabled")
                    task = services.orchestration.repair(uow, key, principal=who)
                elif action == "retry":
                    task = services.tasks.retry(uow, key, principal=who, idempotency_key=f"retry:{idempotency_key}")
                else:
                    task = getattr(services.tasks, action)(uow, key, principal=who)
                return 200, services.tasks.summary(uow, task)
            return idempotent(idempotency_key, who, {"op": action, "task": key}, command)
        return endpoint

    for action in ("pause", "resume", "cancel", "retry", "repair"):
        app.post(f"/v1/tasks/{{key}}/{action}", name=f"{action}_task")(task_command(action))

    # ------------------------------------------------------------ executions

    @app.post("/v1/tasks/{key}/executions", status_code=201)
    def create_execution(key: str, body: CreateExecution, who_identity: Identity = Depends(identity),
                         who: Principal = Depends(principal), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        # Phase 3: operators start executions by hand to exercise Agent Manager. From Phase 4/7
        # the orchestrator requests them through accepted action proposals instead.
        if who_identity.name != "operator":
            raise Forbidden("only the operator can start executions directly")
        request = ExecutionRequest(**body.model_dump())

        def command(uow: UnitOfWork):
            row = services.executions.request(uow, principal=who, task_key=key, req=request)
            return 201, execution_view(row)
        try:
            return idempotent(idempotency_key, who, {"op": "execution", "task": key, **body.model_dump()}, command)
        except BudgetExhausted as exc:
            services.executions.pause_for_budget(key, str(exc))
            raise

    @app.get("/v1/executions")
    def list_executions(_: Identity = Depends(identity), task: str | None = None, state: str | None = None) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return {"executions": [execution_view(r) for r in services.executions.list(uow, task=task, state=state)]}

    @app.get("/v1/executions/{execution_id}")
    def get_execution(execution_id: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            row = services.executions.get(uow, execution_id)
            return execution_view(row, grant=services.executions.grant(uow, row["id"]))

    @app.post("/v1/executions/{execution_id}/stop")
    def stop_execution(execution_id: str, body: StopExecution, who: Principal = Depends(principal),
                       idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            return 200, execution_view(services.executions.stop(uow, execution_id, actor=who.value, reason=body.reason))
        return idempotent(idempotency_key, who, {"op": "stop", "id": execution_id, **body.model_dump()}, command)

    @app.post("/v1/executions/{execution_id}/replace", status_code=201)
    def replace_execution(execution_id: str, body: StopExecution, who_identity: Identity = Depends(identity),
                          who: Principal = Depends(principal), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        if who_identity.name != "operator":
            raise Forbidden("only the operator can replace executions directly")

        def command(uow: UnitOfWork):
            return 201, execution_view(services.executions.replace(uow, execution_id, principal=who, reason=body.reason))
        return idempotent(idempotency_key, who, {"op": "replace", "id": execution_id, **body.model_dump()}, command)

    @app.post("/v1/executions/{execution_id}/resume", status_code=201)
    def resume_execution(execution_id: str, body: ResumeExecution, who_identity: Identity = Depends(identity),
                         who: Principal = Depends(principal), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        """Continue a finished agent execution's provider session with a new prompt (resume_task)."""
        if who_identity.name != "operator":
            raise Forbidden("only the operator can start executions directly")

        def command(uow: UnitOfWork):
            old = services.executions.get(uow, execution_id)
            uow.cur.execute("SELECT key FROM tasks WHERE id = %s", (old["task_id"],))
            task_key = uow.cur.fetchone()["key"]  # type: ignore[index]
            uow.cur.execute("SELECT requested FROM capability_grants WHERE execution_id = %s", (old["id"],))
            requested = uow.cur.fetchone()["requested"]  # type: ignore[index]
            assignment = (old["spec"] or {}).get("assignment") or {}
            request = ExecutionRequest(role=old["role"], prompt=body.prompt, provider=old["provider"], resume=str(old["id"]),
                                       capabilities=requested, resource_profile=old["resource_profile"],
                                       secrets=list(assignment.get("secrets") or []),
                                       max_turns=int(assignment.get("max_turns") or 60), model=assignment.get("model"))
            return 201, execution_view(services.executions.request(uow, principal=who, task_key=task_key, req=request))
        return idempotent(idempotency_key, who, {"op": "resume", "id": execution_id, **body.model_dump()}, command)

    # ------------------------------------------------------------------ git

    def git_view(uow: UnitOfWork, key: str) -> dict[str, Any]:
        task = services.tasks.get(uow, key)
        uow.cur.execute("SELECT * FROM git_changes WHERE task_id = %s", (task["id"],))
        changes = uow.cur.fetchone()
        uow.cur.execute("SELECT name, kind, path, branch, base_sha, head_sha, status, collected_at FROM workspaces "
                        "WHERE task_id = %s ORDER BY created_at", (task["id"],))
        workspaces = uow.cur.fetchall()
        clean = {k: (str(v) if isinstance(v, UUID) else v.isoformat() if hasattr(v, "isoformat") else v)
                 for k, v in (changes or {}).items()}
        return {"task": key, "state": task["state"], "base_commit": task["base_commit"], "target_branch": task["target_branch"],
                "changes": clean or None,
                "workspaces": [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in w.items()} for w in workspaces]}

    @app.get("/v1/tasks/{key}/git")
    def git_status(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return git_view(uow, key)

    def git_command(name: str, action):
        def endpoint(key: str, request: Request, who_identity: Identity = Depends(identity), who: Principal = Depends(principal),
                     idempotency_key: str | None = Header(default=None)) -> JSONResponse:
            # Operators drive Git operations by hand until the orchestrator does (Phase 7).
            if who_identity.name != "operator":
                raise Forbidden("only the operator can run Git operations directly")
            body = getattr(request.state, "git_body", {})

            def command(uow: UnitOfWork):
                result = action(uow, key, who, body)
                return 200, jsonable(result)
            return idempotent(idempotency_key, who, {"op": f"git-{name}", "task": key, **body}, command)
        return endpoint

    def jsonable(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: jsonable(v) for k, v in value.items()}
        if isinstance(value, list):
            return [jsonable(v) for v in value]
        if isinstance(value, UUID):
            return str(value)
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return value

    assert services.git is not None
    git = services.git

    @app.post("/v1/tasks/{key}/git/workspaces")
    def git_workspace(key: str, body: GitWorkspace, who_identity: Identity = Depends(identity), who: Principal = Depends(principal),
                      idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        if who_identity.name != "operator":
            raise Forbidden("only the operator can run Git operations directly")

        def command(uow: UnitOfWork):
            return 201, jsonable(dict(git.workspace(uow, key, principal=who, suffix=body.suffix)))
        return idempotent(idempotency_key, who, {"op": "git-workspace", "task": key, **body.model_dump()}, command)

    @app.post("/v1/tasks/{key}/git/resolve")
    def git_resolve(key: str, body: GitResolve, who_identity: Identity = Depends(identity), who: Principal = Depends(principal),
                    idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        if who_identity.name != "operator":
            raise Forbidden("only the operator can run Git operations directly")

        def command(uow: UnitOfWork):
            return 201, git.resolve_conflicts(uow, key, provider=body.provider, principal=who)
        return idempotent(idempotency_key, who, {"op": "git-resolve", "task": key, **body.model_dump()}, command)

    for name, action in (
        ("collect", lambda uow, key, who, body: {"workspaces": git.collect(uow, key)}),
        ("divergence", lambda uow, key, who, body: (git.collect(uow, key), git.check_divergence(uow, key))[1]),
        ("integrate", lambda uow, key, who, body: git.integrate(uow, key)),
        ("push", lambda uow, key, who, body: git.push(uow, key)),
        ("pr", lambda uow, key, who, body: git.pull_request(uow, key)),
        ("checks", lambda uow, key, who, body: git.checks(uow, key)),
        ("merge-request", lambda uow, key, who, body: approval_view(git.request_merge(uow, key, principal=who))),
    ):
        app.post(f"/v1/tasks/{{key}}/git/{name}", name=f"git_{name.replace('-', '_')}")(git_command(name, action))

    # ------------------------------------------------ verification and Quality Gate

    assert services.verifications is not None and services.reviews is not None and services.gate is not None
    verifications, reviews, gate = services.verifications, services.reviews, services.gate

    def operator_only(who_identity: Identity) -> None:
        if who_identity.name != "operator":
            raise Forbidden("only the operator can run this directly")

    @app.post("/v1/tasks/{key}/verify", status_code=201)
    def verify(key: str, who_identity: Identity = Depends(identity), who: Principal = Depends(principal),
               idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        operator_only(who_identity)

        def command(uow: UnitOfWork):
            task = services.tasks.get(uow, key)
            uow.cur.execute("SELECT integration_ref FROM git_changes WHERE task_id = %s", (task["id"],))
            row = uow.cur.fetchone()
            if not row or not row["integration_ref"]:
                raise Conflict(f"integrate {key} first")
            return 201, jsonable(dict(verifications.start(uow, key, ref=row["integration_ref"], purpose="INTEGRATION")))
        return idempotent(idempotency_key, who, {"op": "verify", "task": key}, command)

    @app.get("/v1/tasks/{key}/tests")
    def test_results(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return {"task": key, "verifications": jsonable(verifications.results(uow, key))}

    @app.post("/v1/tasks/{key}/reviews", status_code=201)
    def request_review(key: str, body: ReviewRequest, who_identity: Identity = Depends(identity),
                       who: Principal = Depends(principal), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        operator_only(who_identity)

        def command(uow: UnitOfWork):
            return 201, execution_view(reviews.request(uow, key, provider=body.provider, principal=who))
        return idempotent(idempotency_key, who, {"op": "review", "task": key, **body.model_dump()}, command)

    @app.get("/v1/tasks/{key}/reviews")
    def list_reviews(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key)
            uow.cur.execute("SELECT * FROM reviews WHERE task_id = %s ORDER BY created_at DESC", (task["id"],))
            result = []
            for review in uow.cur.fetchall():
                uow.cur.execute("SELECT severity, category, path, line, description, status FROM review_findings "
                                "WHERE review_id = %s ORDER BY severity", (review["id"],))
                result.append({**jsonable(dict(review)), "findings": uow.cur.fetchall()})
            return {"task": key, "reviews": result}

    @app.post("/v1/tasks/{key}/quality-gate")
    def evaluate_gate(key: str, who_identity: Identity = Depends(identity), who: Principal = Depends(principal),
                      idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        operator_only(who_identity)

        def command(uow: UnitOfWork):
            return 200, jsonable(dict(gate.evaluate(uow, key, actor=who.value)))
        return idempotent(idempotency_key, who, {"op": "quality-gate", "task": key}, command)

    # ------------------------------------------------------------ orchestration (Phase 7)

    def orchestrator() -> Orchestration:
        if services.orchestration is None:
            raise Conflict("orchestration is disabled (HO_ORCHESTRATION=false)")
        return services.orchestration

    @app.post("/v1/tasks/{key}/revise")
    def revise_task(key: str, body: ReviseRequest, who: Principal = Depends(principal),
                    idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            return 200, orchestrator().revise(uow, key, body.text, principal=who)
        return idempotent(idempotency_key, who, {"op": "revise", "task": key, **body.model_dump()}, command)

    @app.post("/v1/tasks/{key}/clarifications/{reference}/answer")
    def answer_questions(key: str, reference: str, body: AnswerQuestions, who: Principal = Depends(principal),
                         idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            return 200, jsonable(orchestrator().answer_questions(uow, key, reference, principal=who, answers=body.answers,
                                                                 use_recommended=body.use_recommended))
        return idempotent(idempotency_key, who, {"op": "answer", "task": key, "ref": reference, **body.model_dump()}, command)

    @app.post("/v1/clarifications/{number}/answer")
    def answer_by_number(number: int, body: AnswerQuestions, who: Principal = Depends(principal),
                         idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        """Chat answers name the round by its number only (`r 21 1a 2b`)."""
        def command(uow: UnitOfWork):
            uow.cur.execute("SELECT t.key FROM clarifications c JOIN tasks t ON t.id = c.task_id WHERE c.number = %s", (number,))
            row = uow.cur.fetchone()
            if row is None:
                raise NotFound(f"no questions #{number}")
            return 200, jsonable(orchestrator().answer_questions(uow, row["key"], str(number), principal=who, answers=body.answers,
                                                                 use_recommended=body.use_recommended))
        return idempotent(idempotency_key, who, {"op": "answer-number", "number": number, **body.model_dump()}, command)

    @app.get("/v1/tasks/{key}/budget")
    def task_budget(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return {"task": key, **jsonable(budgets.state(uow, services.tasks.get(uow, key)))}

    @app.post("/v1/tasks/{key}/budget", status_code=201)
    def raise_budget(key: str, body: BudgetIncreaseRequest, who: Principal = Depends(principal),
                     idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            return 201, approval_view(orchestrator().request_budget_increase(uow, key, body.add, principal=who))
        return idempotent(idempotency_key, who, {"op": "budget", "task": key, **body.model_dump()}, command)

    @app.get("/v1/tasks/{key}/orchestration")
    def inspect_orchestration(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return jsonable(orchestrator().inspect(uow, key))

    @app.get("/v1/tasks/{key}/health")
    def task_health(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        from .task_health import task_health as health
        with ctx.unit_of_work() as uow:
            return jsonable(health(uow, services.tasks.get(uow, key)))

    @app.post("/v1/tasks/{key}/manifest", status_code=201)
    def task_manifest(key: str, who: Principal = Depends(principal),
                      idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            row = manifests.store(uow, ctx, services.tasks.get(uow, key, lock=True), "ON_DEMAND")
            uow.cur.execute("SELECT path FROM artifacts WHERE id = %s", (row["artifact_id"],))
            return 201, json.loads(ctx.artifacts.read(uow.cur.fetchone()["path"]))
        return idempotent(idempotency_key, who, {"op": "manifest", "task": key}, command)

    @app.get("/v1/recovery")
    def recovery_status(_: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return jsonable(services.recovery.status(uow))  # type: ignore[union-attr]

    @app.post("/v1/recovery/run")
    def recovery_run(who_identity: Identity = Depends(identity)) -> dict[str, Any]:
        operator_only(who_identity)
        return jsonable(services.recovery.run("OPERATOR"))  # type: ignore[union-attr]

    # ------------------------------------------------------------ platform updates (Phase 11)

    @app.get("/v1/platform/updates")
    def list_updates(_: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return {"version": services.updates.current, "updates": jsonable(services.updates.list(uow))}  # type: ignore[union-attr]

    @app.post("/v1/platform/updates", status_code=201)
    def request_update(body: UpdateRequest, who_identity: Identity = Depends(identity), who: Principal = Depends(principal),
                       idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        operator_only(who_identity)

        def command(uow: UnitOfWork):
            return 201, approval_view(services.updates.request(uow, body.to_version, principal=who))  # type: ignore[union-attr]
        return idempotent(idempotency_key, who, {"op": "update", **body.model_dump()}, command)

    @app.post("/v1/platform/updates/{approval_id}/start", status_code=201)
    def start_update(approval_id: UUID, body: UpdateStart, who_identity: Identity = Depends(identity)) -> dict[str, Any]:
        operator_only(who_identity)
        with ctx.unit_of_work() as uow:
            return jsonable(services.updates.start(uow, approval_id, backup=body.backup))  # type: ignore[union-attr]

    @app.post("/v1/platform/updates/runs/{update_id}/finish")
    def finish_update(update_id: UUID, body: UpdateFinish, who_identity: Identity = Depends(identity)) -> dict[str, Any]:
        operator_only(who_identity)
        with ctx.unit_of_work() as uow:
            return jsonable(services.updates.finish(uow, update_id, state=body.state, report=body.report))  # type: ignore[union-attr]

    @app.post("/v1/notifications/suppress")
    def suppress_notifications(body: SuppressNotifications, who_identity: Identity = Depends(identity),
                               who: Principal = Depends(principal)) -> dict[str, Any]:
        operator_only(who_identity)
        before = body.before or datetime.now(timezone.utc)
        with ctx.unit_of_work() as uow:
            return {"suppressed": notifications.suppress(uow, before=before, actor=who.value), "before": before.isoformat()}

    @app.post("/v1/notifications/test")
    def test_notification(who_identity: Identity = Depends(identity), who: Principal = Depends(principal)) -> dict[str, Any]:
        operator_only(who_identity)
        with ctx.unit_of_work() as uow:
            return {"event_seq": notifications.send_test(uow, actor=who.value)}

    @app.post("/v1/maintenance/run")
    def maintenance_run(who_identity: Identity = Depends(identity)) -> dict[str, Any]:
        operator_only(who_identity)
        return jsonable(services.maintenance.run())  # type: ignore[union-attr]

    @app.get("/v1/caches")
    def list_caches(who_identity: Identity = Depends(identity)) -> dict[str, Any]:
        operator_only(who_identity)
        try:
            return ctx.agents.caches()  # type: ignore[union-attr]
        except AgentManagerError as exc:
            raise UpstreamError(str(exc)) from exc

    @app.delete("/v1/caches/{project}")
    def clear_caches(project: str, who_identity: Identity = Depends(identity), ecosystem: str | None = None) -> dict[str, Any]:
        operator_only(who_identity)
        try:
            return ctx.agents.clear_cache(project, ecosystem)  # type: ignore[union-attr]
        except AgentManagerError as exc:
            raise (Conflict(exc.message) if exc.status == 409 or exc.status == 400 else UpstreamError(str(exc))) from exc

    @app.get("/v1/tasks/{key}/checkpoints")
    def task_checkpoints(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key)
            uow.cur.execute("SELECT seq, reason, state, epoch, snapshot, created_at FROM task_checkpoints WHERE task_id = %s "
                            "ORDER BY seq DESC LIMIT 50", (task["id"],))
            return {"task": key, "checkpoints": jsonable(uow.cur.fetchall())}

    @app.get("/v1/projects/{slug}/knowledge")
    def list_knowledge(slug: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            project = services.projects.get(uow, slug)
            uow.cur.execute("SELECT * FROM knowledge_items WHERE project_id = %s ORDER BY updated_at DESC LIMIT 200",
                            (project["id"],))
            return {"project": slug, "items": jsonable(uow.cur.fetchall())}

    @app.post("/v1/knowledge/{item_id}/decision")
    def decide_knowledge(item_id: UUID, body: KnowledgeDecision, who_identity: Identity = Depends(identity),
                         who: Principal = Depends(principal), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        operator_only(who_identity)

        def command(uow: UnitOfWork):
            return 200, jsonable(orchestrator().decide_knowledge(uow, item_id, confirm=body.decision == "CONFIRM",
                                                                 principal=who))
        return idempotent(idempotency_key, who, {"op": "knowledge", "item": str(item_id), **body.model_dump()}, command)

    @app.get("/v1/tasks/{key}/quality-gate")
    def show_gate(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key)
            uow.cur.execute("SELECT * FROM quality_gate_evaluations WHERE task_id = %s ORDER BY evaluated_at DESC LIMIT 1",
                            (task["id"],))
            row = uow.cur.fetchone()
            return {"task": key, "evaluation": jsonable(dict(row)) if row else None}

    # ---------------------------------------------------------- credentials

    @app.get("/v1/credentials")
    def credentials(_: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return services.credentials.status(uow)

    @app.post("/v1/credentials/{provider}/{credential_identity}/ready")
    def credential_ready(provider: str, credential_identity: str, who_identity: Identity = Depends(identity),
                         who: Principal = Depends(principal), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        # A human operator attests that they completed the provider login on the host.
        if who_identity.name != "operator":
            raise Forbidden("only the operator can confirm a provider login")

        def command(uow: UnitOfWork):
            return 200, services.credentials.mark_ready(uow, provider, credential_identity, principal=who)
        return idempotent(idempotency_key, who, {"op": "credential-ready", "provider": provider, "identity": credential_identity},
                          command)

    # Logins started from the Dashboard (docs/design/web-login.md); human principals in platform.approvers only.
    @app.post("/v1/credentials/{provider}/login")
    def credential_login(provider: str, who: Principal = Depends(principal)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return services.credentials.start_login(uow, provider, principal=who)

    @app.get("/v1/credentials/{provider}/login/{session}")
    def credential_login_status(provider: str, session: str, who: Principal = Depends(principal)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return jsonable(services.credentials.login_status(uow, provider, session, principal=who))

    @app.post("/v1/credentials/{provider}/login/{session}/code")
    def credential_login_code(provider: str, session: str, body: LoginCodeBody,
                              who: Principal = Depends(principal)) -> dict[str, Any]:
        return services.credentials.submit_login_code(provider, session, body.code, principal=who)

    @app.delete("/v1/credentials/{provider}/login/{session}")
    def credential_login_cancel(provider: str, session: str, who: Principal = Depends(principal)) -> dict[str, Any]:
        return services.credentials.cancel_login(provider, session, principal=who)

    @app.get("/v1/workers")
    def workers(_: Identity = Depends(identity)) -> dict[str, Any]:
        if ctx.agents is None:
            raise UpstreamError("agent-manager is not configured")
        try:
            capacity, managed = ctx.agents.capacity(), ctx.agents.managed()
        except AgentManagerError as exc:
            raise UpstreamError(str(exc)) from exc
        try:
            stats = {w["execution"]: w for w in ctx.agents.stats().get("workers", [])}
        except AgentManagerError:
            stats = {}  # CPU and memory are best effort
        with ctx.unit_of_work() as uow:
            uow.cur.execute("SELECT e.id::text AS id, e.role, e.provider, e.state, e.started_at, t.key AS task FROM executions e "
                            "JOIN tasks t ON t.id = e.task_id WHERE e.state IN ('STARTING', 'RUNNING', 'STOPPING') "
                            "ORDER BY e.started_at")
            running = [{**jsonable(r), **{k: v for k, v in stats.get(r["id"], {}).items()
                                          if k in ("cpu_percent", "memory_bytes", "memory_limit_bytes")}}
                       for r in uow.cur.fetchall()]
        return {"capacity": capacity, "managed": managed, "running": running}

    # ---------------------------------------------------------------- dashboard (Phase 10)

    @app.get("/v1/dashboard/summary")
    def dashboard_summary(_: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            queue = [e.as_json() for e in services.scheduler.queue(uow)]
            health = services.recovery.health.summary(uow) if services.recovery else {}
            return jsonable(dashboard.summary(uow, queue, health, ctx.platform.get("project_defaults") or {}))

    @app.get("/v1/previews")
    def previews_list(_: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            uow.cur.execute("SELECT * FROM preview_candidates ORDER BY created_at DESC LIMIT 50")
            return jsonable({"candidates": uow.cur.fetchall()})

    @app.post("/v1/previews", status_code=201)
    def preview_prepare(body: PreviewPrepare, who_identity: Identity = Depends(identity),
                        who: Principal = Depends(principal)) -> dict[str, Any]:
        operator_only(who_identity)
        from .previews import Previews
        with ctx.unit_of_work() as uow:
            return jsonable(Previews(ctx).prepare(uow, environment=body.environment, url=body.url,
                                                 tasks=body.tasks, principal=who,
                                                 deployment=body.deployment.model_dump() if body.deployment else None))

    @app.post("/v1/previews/{candidate_id}/ready")
    def preview_ready(candidate_id: UUID, body: PreviewReady, who_identity: Identity = Depends(identity),
                      who: Principal = Depends(principal)) -> dict[str, Any]:
        operator_only(who_identity)
        from .previews import Previews
        with ctx.unit_of_work() as uow:
            row = Previews(ctx).activate(uow, candidate_id, manifest_hash=body.manifest_hash, principal=who)
            for entry in row["manifest"]["tasks"]:
                uow.after_commit.append(lambda key=entry["task"]: request_preview_merge(key))
            return jsonable(row)

    def request_preview_merge(key: str) -> None:
        try:
            with ctx.unit_of_work() as uow:
                services.git.request_merge(uow, key, principal=Principal("control-plane", "preview"), reintegrate_if_moved=True)
        except ApiError as exc:
            log.info("candidate for %s needs revalidation: %s", key, exc)

    @app.post("/v1/previews/{candidate_id}/{verb}")
    def preview_action(candidate_id: UUID, verb: str, who: Principal = Depends(principal)) -> dict[str, Any]:
        from .previews import Previews
        with ctx.unit_of_work() as uow:
            previews = Previews(ctx)
            if verb == "begin":
                return jsonable(previews.begin(uow, candidate_id, who))
            if verb == "retire":
                return jsonable(previews.retire(uow, candidate_id, who))
            raise NotFound("unknown preview action")

    @app.get("/v1/agents")
    def agents_view(_: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return jsonable({"agents": services.agents.view(uow)})

    @app.post("/v1/agents/quota-refresh")
    def refresh_agent_quotas(who: Identity = Depends(identity)) -> dict[str, Any]:
        if who.name != "operator":
            raise Forbidden("only the operator can request quota refresh")
        from .quota_refresh import QuotaRefresh
        result = QuotaRefresh(ctx).tick(requested=True)
        with ctx.unit_of_work() as uow:
            return jsonable({**result, "agents": services.agents.view(uow)})

    @app.post("/v1/agents/{provider}/model")
    def agent_model(provider: str, body: AgentModelUpdate, who: Principal = Depends(principal)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return jsonable(services.agents.set_model(uow, provider, body.model, principal=who))

    @app.post("/v1/agents/{provider}/models/{role}")
    def role_model(provider: str, role: str, body: AgentModelUpdate,
                   who: Principal = Depends(principal)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return jsonable(services.agents.set_role_model(uow, provider, role, body.model, principal=who))

    @app.post("/v1/agents/{provider}/{verb}")
    def agents_action(provider: str, verb: str, who: Principal = Depends(principal)) -> dict[str, Any]:
        if verb not in ("pause", "resume"):
            raise NotFound(f"unknown action {verb!r}")
        with ctx.unit_of_work() as uow:
            return jsonable(services.agents.set_enabled(uow, provider, verb == "resume", principal=who))

    @app.get("/v1/dashboard/board")
    def dashboard_board(_: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return jsonable({"tasks": dashboard.board(uow)})

    @app.get("/v1/dashboard/tasks/{key}")
    def dashboard_task(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key)
            body = {"task": services.tasks.summary(uow, task), **dashboard.task_detail(uow, task)}
            uow.cur.execute("SELECT * FROM preview_candidates WHERE manifest->'tasks' @> %s "
                            "ORDER BY created_at DESC LIMIT 1", (jsonb([{'task': key}]),))
            body['preview'] = uow.cur.fetchone()
            uow.cur.execute("SELECT a.path FROM feature_plans p JOIN artifacts a ON a.id = p.document_artifact_id "
                            "WHERE p.task_id = %s ORDER BY p.version DESC LIMIT 1", (task['id'],))
            plan = uow.cur.fetchone()
            body['feature_plan'] = ctx.artifacts.read(plan['path']).decode('utf-8', 'replace') if plan else None
            if services.orchestration is not None:
                body["orchestration"] = services.orchestration.inspect(uow, key)
            return jsonable(body)

    @app.get("/v1/dashboard/tasks/{key}/request")
    def dashboard_task_request(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return jsonable(dashboard.task_request(uow, ctx.artifacts, services.tasks.get(uow, key)))

    @app.post("/v1/tasks/{key}/preview-feedback")
    def preview_feedback(key: str, body: PreviewFeedback, who: Principal = Depends(principal)) -> dict[str, Any]:
        from .previews import Previews
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key, lock=True)
            previews = Previews(ctx)
            previews._human(who)
            candidate = previews.get(uow, body.candidate_id)
            if not any(entry['task'] == key for entry in candidate['manifest']['tasks']):
                raise Conflict("the candidate does not contain this task")
            if services.orchestration is None:
                raise Conflict("orchestration is not enabled")
            current = services.orchestration._requirements_text(uow, task) or services.reviews._request_text(uow, task)
            text = current + f"\n\n## Human feedback on test version {candidate['version']}\n" + body.text.strip()
            result = services.orchestration.revise(uow, key, text, principal=who)
            previews.retire(uow, body.candidate_id, who)
            return jsonable(result)

    @app.get("/v1/ui-designs/deliveries")
    def ui_deliveries(caller: Identity = Depends(identity)) -> dict[str, Any]:
        if caller.name != 'hermes-plugin':
            raise Forbidden('UI delivery is reserved for the Hermes plugin')
        with ctx.unit_of_work() as uow:
            uow.cur.execute("SELECT d.*, t.key, a.number FROM ui_designs d JOIN tasks t ON t.id = d.task_id "
                            "JOIN approvals a ON a.id = d.approval_id WHERE d.state = 'PENDING' AND a.state = 'PENDING' "
                            "AND t.state = 'APPROVAL_REQUIRED' ORDER BY d.created_at LIMIT 10")
            designs = uow.cur.fetchall()
            for design in designs:
                design['summary'] = services.executions.ui_designs.summary(uow, design)
            return {'designs': jsonable(designs)}

    @app.get("/v1/tasks/{key}/ui-design")
    def ui_design_status(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key)
            designs = services.executions.ui_designs
            design = designs.current(uow, task)
            if design:
                design['summary'] = designs.summary(uow, design)
                design['current'] = bool(designs.matches(design, task))
                uow.cur.execute('SELECT number FROM approvals WHERE id = %s', (design['approval_id'],))
                approval = uow.cur.fetchone()
                design['number'] = approval['number'] if approval else None
                # The model the provider reported for the designer execution (none before usage was recorded).
                uow.cur.execute("SELECT units->>'model' AS model FROM usage_records WHERE execution_id = %s "
                                "AND units ? 'model' LIMIT 1", (design['execution_id'],))
                usage = uow.cur.fetchone()
                design['designer_model'] = usage['model'] if usage else None
            return {'required': task['ui_design_required'], 'design': jsonable(design)}

    @app.get("/v1/tasks/{key}/ui-design/{design_id}/{name}")
    def ui_design_file(key: str, design_id: UUID, name: str, _: Identity = Depends(identity)) -> Response:
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key)
            content, media = services.executions.ui_designs.file(uow, task, design_id, name)
        return Response(content, media_type=media, headers={'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-store',
                        'Content-Disposition': f'attachment; filename="{name}"'})

    @app.post("/v1/tasks/{key}/ui-design/{design_id}/delivered/{name}")
    def ui_design_delivered(key: str, design_id: UUID, name: str, caller: Identity = Depends(identity)) -> dict[str, Any]:
        if caller.name != 'hermes-plugin':
            raise Forbidden('only Hermes records image delivery')
        from .ui_designs import shown
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key, lock=True)
            design = services.executions.ui_designs.current(uow, task)
            if not design or design['id'] != design_id or design['state'] != 'PENDING':
                raise Conflict('this UI design is no longer pending')
            if name not in shown(design):
                raise NotFound('unknown design image')
            uow.cur.execute("UPDATE ui_designs SET delivered_images = array_append(delivered_images, %s) "
                            "WHERE id = %s AND NOT (%s = ANY(delivered_images))", (name, design_id, name))
            return {'delivered': name}

    @app.post("/v1/tasks/{key}/ui-design/{design_id}/reviewed")
    def ui_design_reviewed(key: str, design_id: UUID, who: Principal = Depends(principal)) -> dict[str, Any]:
        # Operator fallback after opening the authenticated image downloads (for hosts without a chat channel).
        if who.value not in ctx.platform['platform']['approvers']:
            raise Forbidden('only an approver can attest that the design images were reviewed')
        from .ui_designs import shown
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key, lock=True)
            design = services.executions.ui_designs.current(uow, task)
            if not services.executions.ui_designs.matches(design, task) or design['id'] != design_id or design['state'] != 'PENDING':
                raise Conflict('this UI design is no longer pending')
            services.executions.ui_designs.package(uow, design)
            uow.cur.execute('UPDATE ui_designs SET delivered_images = %s WHERE id = %s', (list(shown(design)), design_id))
            from .events import record_event
            record_event(uow.cur, 'UI_DESIGN_REVIEWED', actor=who.value, project_id=task['project_id'], task_id=task['id'],
                         summary='Human attested review of the UI design images',
                         data={'design_id': str(design_id)}, pending=uow.events)
            return {'reviewed': str(design_id)}

    @app.get("/v1/tasks/{key}/attachments")
    def list_attachments(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key)
            rows = [{k: v for k, v in a.items() if k not in ("path", "task_id", "artifact_id")}
                    for a in services.tasks.attachments(uow, task["id"])]
            return {"task": key, "attachments": jsonable(rows)}

    @app.get("/v1/tasks/{key}/attachments/{attachment_id}")
    def download_attachment(key: str, attachment_id: UUID, _: Identity = Depends(identity)) -> Response:
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key)
            found = next((a for a in services.tasks.attachments(uow, task["id"]) if a["id"] == attachment_id), None)
            if found is None:
                raise NotFound(f"{key} has no attachment {attachment_id}")
        content = ctx.artifacts.read(found["path"])
        # Always a download, never rendered in a browser origin (an HTML or SVG file must not run there).
        return Response(content, media_type="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="{found["name"]}"', "X-Content-Type-Options": "nosniff",
            "X-Attachment-SHA256": found["sha256"], "Cache-Control": "no-store"})

    @app.get("/v1/tasks/{key}/manifests")
    def list_manifests(key: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key)
            uow.cur.execute("SELECT id, kind, sha256, generated_at FROM manifests WHERE task_id = %s ORDER BY generated_at DESC",
                            (task["id"],))
            return {"task": key, "manifests": jsonable(uow.cur.fetchall())}

    @app.get("/v1/tasks/{key}/manifests/{manifest_id}")
    def get_manifest(key: str, manifest_id: UUID, _: Identity = Depends(identity)) -> Any:
        with ctx.unit_of_work() as uow:
            task = services.tasks.get(uow, key)
            uow.cur.execute("SELECT a.path FROM manifests m JOIN artifacts a ON a.id = m.artifact_id WHERE m.id = %s "
                            "AND m.task_id = %s", (manifest_id, task["id"]))
            row = uow.cur.fetchone()
            if row is None:
                raise NotFound("manifest not found")
            return json.loads(ctx.artifacts.read(row["path"]))

    @app.get("/metrics")
    def metrics(who_identity: Identity = Depends(identity)) -> Response:
        operator_only(who_identity)
        with ctx.unit_of_work() as uow:
            text = dashboard.metrics_text(uow, len(services.scheduler.queue(uow)))
        return Response(content=text, media_type="text/plain; version=0.0.4")

    @app.get("/v1/queue")
    def queue(_: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return {"dispatcher": type(services.scheduler.dispatcher).__name__,
                    "queue": [e.as_json() for e in services.scheduler.queue(uow)]}

    # ------------------------------------------------------------- approvals

    @app.get("/v1/approvals")
    def list_approvals(_: Identity = Depends(identity), state: str | None = "PENDING") -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return {"approvals": [approval_view(r) for r in services.approvals.list(uow, state=state or None)]}

    @app.get("/v1/approvals/{approval_id}")
    def get_approval(approval_id: str, _: Identity = Depends(identity)) -> dict[str, Any]:
        with ctx.unit_of_work() as uow:
            return approval_view(services.approvals.get(uow, approval_id))

    @app.post("/v1/approvals/{approval_id}/decision")
    def decide(approval_id: str, body: Decision, who: Principal = Depends(principal),
               idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            row = services.approvals.decide(uow, approval_id, principal=who, approve=body.decision == "APPROVE", note=body.note)
            return (409 if row["state"] == "EXPIRED" else 200), approval_view(row)
        return idempotent(idempotency_key, who, {"op": "decide", "id": approval_id, **body.model_dump()}, command)

    @app.post("/v1/approvals/{approval_id}/renew", status_code=201)
    def renew(approval_id: str, who: Principal = Depends(principal), idempotency_key: str | None = Header(default=None)) -> JSONResponse:
        def command(uow: UnitOfWork):
            return 201, approval_view(services.approvals.renew(uow, approval_id, principal=who))
        return idempotent(idempotency_key, who, {"op": "renew", "id": approval_id}, command)

    # ---------------------------------------------------------------- events

    @app.get("/v1/events")
    def events(_: Identity = Depends(identity), task: str | None = None, project: str | None = None,
               after: int = 0, limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
        query = ("SELECT e.seq, e.occurred_at, e.type, e.actor, e.summary, e.data, e.audit, t.key AS task, p.slug AS project "
                 "FROM events e LEFT JOIN tasks t ON t.id = e.task_id LEFT JOIN projects p ON p.id = e.project_id WHERE e.seq > %s")
        params: list[Any] = [after]
        if task:
            query += " AND t.key = %s"
            params.append(task)
        if project:
            query += " AND p.slug = %s"
            params.append(project)
        query += " ORDER BY e.seq LIMIT %s"
        params.append(limit)
        with ctx.unit_of_work() as uow:
            uow.cur.execute(query, params)
            rows = uow.cur.fetchall()
        return {"events": [{**r, "occurred_at": r["occurred_at"].isoformat()} for r in rows]}

    # ---------------------------------------------------------------- policy

    @app.post("/v1/policy/commands/evaluate")
    def evaluate_command(body: CommandCheck, _: Identity = Depends(identity)) -> dict[str, Any]:
        """Dry-run classification; executions record their decisions from Phase 3 onward."""
        decision = decide_command(body.command, autonomy=body.autonomy)
        return {"class": decision.command_class, "decision": decision.decision, "rule_ids": list(decision.rule_ids),
                "summary": decision.summary}

    return app
