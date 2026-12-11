"""Agent Manager private API (ARCHITECTURE.md section 7.3).

Only the control plane holds the token. Every create request carries the full
capability grant; the plan is rebuilt and every hard invariant re-checked here,
independently of the Policy Engine.
"""

from __future__ import annotations

import hmac
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from typing import Literal

from docker.errors import APIError, NotFound
from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from ho_core import attachments
from ho_core.bodylimit import BodyLimit
from pydantic import BaseModel, Field

from .docker_ops import CapacityExceeded, CredentialMissing, DockerOps, EnvironmentFailed
from .images import ImageNotAllowed, ImageUnavailable
from .logins import LoginConflict, LoginNotFound, Logins
from .plan import Rejected, build_plan

log = logging.getLogger(__name__)


class StopRequest(BaseModel):
    grace_seconds: int = Field(default=10, ge=0, le=300)


class QuotaRequest(BaseModel):
    identity: str = Field(default="default", pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")


class LoginRequest(BaseModel):
    provider: Literal["claude", "codex"]
    identity: str = Field(default="default", pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")


class LoginCode(BaseModel):
    code: str = Field(min_length=8, max_length=512, pattern=r"^[A-Za-z0-9._~#-]+$")


class EnvironmentRequest(BaseModel):
    project: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    project_path: str = Field(min_length=1, max_length=300)
    workspace: str = Field(min_length=1, max_length=400)
    compose_files: list[str] = Field(default_factory=list, max_length=10)
    services: list[str] = Field(default_factory=list, max_length=50)
    startup_timeout: int = Field(default=180, ge=10, le=1800)
    # Developers and reviewers reuse running services instead of reconfiguring them under another agent's tests.
    reuse: bool = False


def create_app(ops: DockerOps, *, token: str, projects_root: Path, projects_root_host: str, reap_seconds: float = 15) -> FastAPI:
    stop_reaper = threading.Event()
    logins = Logins(ops)

    def reaper() -> None:
        while not stop_reaper.wait(reap_seconds):
            try:
                expired = ops.reap_expired()
                if expired:
                    log.warning("stopped executions with expired grants: %s", expired)
            except Exception:  # noqa: BLE001 - keep reaping
                log.exception("reaper pass failed")
            try:
                logins.reap()
            except Exception:  # noqa: BLE001 - keep reaping
                log.exception("login reaper pass failed")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        thread = threading.Thread(target=reaper, name="reaper", daemon=True)
        if reap_seconds > 0:
            thread.start()
        yield
        stop_reaper.set()

    app = FastAPI(title="Hermes Orchestrator Agent Manager", version="0.1.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    # An execution request carries its attachments (base64): bounded while it arrives, a few at a time.
    app.add_middleware(BodyLimit, default=4 * 1024 * 1024, large={("POST", "/v1/executions"): 2 * attachments.MAX_REQUEST_BYTES})

    def error(status: int, code: str, message: str) -> JSONResponse:
        return JSONResponse({"error": code, "message": message}, status_code=status)

    @app.exception_handler(Rejected)
    async def rejected(_: Request, exc: Rejected) -> JSONResponse:
        log.warning("request rejected: %s", exc, extra={"event": "INVARIANT_REJECTED"})
        return error(403, "rejected", str(exc))

    @app.exception_handler(ImageNotAllowed)
    async def image_not_allowed(_: Request, exc: ImageNotAllowed) -> JSONResponse:
        return error(403, "image_not_allowed", str(exc))

    @app.exception_handler(ImageUnavailable)
    async def image_unavailable(_: Request, exc: ImageUnavailable) -> JSONResponse:
        return error(409, "image_unavailable", str(exc))

    @app.exception_handler(CapacityExceeded)
    async def capacity(_: Request, exc: CapacityExceeded) -> JSONResponse:
        return error(409, "capacity_exceeded", str(exc))

    @app.exception_handler(CredentialMissing)
    async def credential(_: Request, exc: CredentialMissing) -> JSONResponse:
        return error(424, "auth_required", str(exc))

    @app.exception_handler(LoginNotFound)
    async def login_not_found(_: Request, exc: LoginNotFound) -> JSONResponse:
        return error(404, "not_found", str(exc))

    @app.exception_handler(LoginConflict)
    async def login_conflict(_: Request, exc: LoginConflict) -> JSONResponse:
        return error(409, "conflict", str(exc))

    @app.exception_handler(NotFound)
    async def not_found(_: Request, exc: NotFound) -> JSONResponse:
        return error(404, "not_found", str(exc))

    @app.exception_handler(APIError)
    async def docker_error(_: Request, exc: APIError) -> JSONResponse:
        log.error("docker error: %s", exc)
        return error(502, "docker_error", "Docker rejected the operation; see agent-manager logs")

    def authorized(authorization: str | None = Header(default=None)) -> None:
        presented = (authorization or "").removeprefix("Bearer ").strip()
        if not token or not hmac.compare_digest(presented.encode(), token.encode()):
            raise Rejected("unauthorized") from None

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready() -> JSONResponse:
        try:
            ops.client.ping()
            return JSONResponse({"status": "ok"})
        except Exception:  # noqa: BLE001 - readiness reports failure only
            return JSONResponse({"status": "unavailable"}, status_code=503)

    @app.post("/v1/executions", dependencies=[Depends(authorized)])
    def create_execution(body: dict[str, Any]) -> JSONResponse:
        plan = build_plan(body, platform=ops.platform, projects_root=projects_root, projects_root_host=projects_root_host)
        status = ops.create(plan)
        return JSONResponse(status.as_json(), status_code=201)

    @app.get("/v1/executions/{execution}", dependencies=[Depends(authorized)])
    def get_execution(execution: str) -> dict[str, Any]:
        return ops.status(execution).as_json()

    @app.post("/v1/executions/{execution}/stop", dependencies=[Depends(authorized)])
    def stop_execution(execution: str, body: StopRequest) -> dict[str, Any]:
        return ops.stop(execution, grace_seconds=body.grace_seconds).as_json()

    @app.post("/v1/executions/{execution}/collect", dependencies=[Depends(authorized)])
    def collect(execution: str) -> dict[str, Any]:
        return ops.collect(execution)

    @app.delete("/v1/executions/{execution}", dependencies=[Depends(authorized)])
    def remove(execution: str) -> dict[str, Any]:
        return ops.remove(execution)

    @app.post("/v1/tasks/{task}/environment", dependencies=[Depends(authorized)])
    def start_environment(task: str, body: EnvironmentRequest) -> JSONResponse:
        try:
            result = ops.start_environment(task=task, project=body.project, project_path=body.project_path,
                                           workspace=body.workspace, compose_files=body.compose_files, services=body.services,
                                           startup_timeout=body.startup_timeout, projects_root=projects_root,
                                           projects_root_host=projects_root_host, reuse=body.reuse)
        except EnvironmentFailed as exc:
            return error(502, "environment_failed", str(exc))
        return JSONResponse(result, status_code=201)

    @app.get("/v1/tasks/{task}/environment", dependencies=[Depends(authorized)])
    def environment_status(task: str) -> dict[str, Any]:
        return {"services": ops.environment_status(task)}

    @app.delete("/v1/tasks/{task}/environment", dependencies=[Depends(authorized)])
    def remove_environment(task: str, services_only: bool = False) -> dict[str, Any]:
        return {"removed": ops.remove_task_environment(task, services_only=services_only)}

    @app.get("/v1/credentials", dependencies=[Depends(authorized)])
    def credentials() -> dict[str, Any]:
        return {"credentials": ops.credentials()}

    # Provider logins from the Dashboard (logins.py). Responses carry the login URL and device code only while
    # the operator can use them; the code pasted into a Claude login is never returned or logged.
    @app.post("/v1/logins", dependencies=[Depends(authorized)])
    def start_login(body: LoginRequest) -> JSONResponse:
        return JSONResponse(logins.start(body.provider, body.identity), status_code=201)

    @app.get("/v1/logins", dependencies=[Depends(authorized)])
    def finished_logins() -> dict[str, Any]:
        return {"logins": logins.finished()}

    @app.get("/v1/logins/{session}", dependencies=[Depends(authorized)])
    def login_status(session: str) -> dict[str, Any]:
        return logins.get(session)

    @app.post("/v1/logins/{session}/code", dependencies=[Depends(authorized)])
    def login_code(session: str, body: LoginCode) -> dict[str, Any]:
        return logins.submit_code(session, body.code)

    @app.post("/v1/logins/{session}/acknowledge", dependencies=[Depends(authorized)])
    def login_acknowledge(session: str) -> dict[str, Any]:
        return logins.acknowledge(session)

    @app.delete("/v1/logins/{session}", dependencies=[Depends(authorized)])
    def login_cancel(session: str) -> dict[str, Any]:
        return logins.cancel(session)

    @app.get("/v1/images", dependencies=[Depends(authorized)])
    def images_view() -> dict[str, Any]:
        return ops.images()

    @app.post("/v1/providers/{provider}/quota", dependencies=[Depends(authorized)])
    def quota_read(provider: Literal["claude", "codex"], body: QuotaRequest) -> dict[str, Any]:
        from .quota import refresh
        return refresh(ops, provider, body.identity)

    @app.post("/v1/images/{name}/ensure", dependencies=[Depends(authorized)])
    def ensure_image(name: str) -> dict[str, Any]:
        image = ops.ensure_image(name)
        return {"image": name, "id": image.id, "present": True}

    @app.get("/v1/managed", dependencies=[Depends(authorized)])
    def managed() -> dict[str, Any]:
        return ops.list_managed()

    @app.get("/v1/caches", dependencies=[Depends(authorized)])
    def caches_view() -> dict[str, Any]:
        return ops.caches()

    @app.post("/v1/caches/maintain", dependencies=[Depends(authorized)])
    def maintain_caches() -> dict[str, Any]:
        return ops.maintain_caches()

    @app.delete("/v1/caches/{project}", dependencies=[Depends(authorized)])
    def clear_caches(project: str, ecosystem: str | None = None) -> dict[str, Any]:
        return ops.clear_cache(project, ecosystem)

    @app.get("/v1/stats", dependencies=[Depends(authorized)])
    def stats_view() -> dict[str, Any]:
        return ops.stats()

    @app.get("/v1/capacity", dependencies=[Depends(authorized)])
    def capacity_view() -> dict[str, Any]:
        return ops.capacity()

    return app
