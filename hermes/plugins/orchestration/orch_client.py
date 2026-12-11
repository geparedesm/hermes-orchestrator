"""Task API client shared by the plugin's tools, slash command, CLI, and Dashboard routes.

Standard library only (it runs inside the official Hermes image). Every call carries the plugin's
service token and the human principal it acts for; mutating calls carry an Idempotency-Key. The
control plane decides what each principal may do; this client holds no task state.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

DEFAULT_URL = "http://control-plane:8080"
TIMEOUT_SECONDS = 15


UNKNOWN = -1  # the request may have been applied: it was sent and no answer arrived


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _token() -> str:
    path = os.environ.get("HO_PLUGIN_TOKEN_FILE", "/run/secrets/ho_plugin_token")
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError as exc:
        raise ApiError(0, f"the orchestrator token is not available ({path})") from exc


class TaskApi:
    def __init__(self, principal: str, base_url: str | None = None) -> None:
        self.principal = principal
        self.base_url = (base_url or os.environ.get("HO_API_URL") or DEFAULT_URL).rstrip("/")

    def call(self, method: str, path: str, body: dict[str, Any] | None = None,
             params: dict[str, str] | None = None, idempotency_key: str | None = None, *,
             raw: bool = False, timeout: float = TIMEOUT_SECONDS) -> Any:
        url = self.base_url + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        headers = {"Authorization": f"Bearer {_token()}", "X-HO-Principal": self.principal,
                   "Accept": "application/json"}
        data = None
        if method != "GET":
            headers["Idempotency-Key"] = idempotency_key or f"hermes-{uuid.uuid4()}"
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed internal URL
                content = response.read()
                headers = dict(response.headers.items())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(detail)
                message = parsed.get("message") or parsed.get("detail") or detail
            except ValueError:
                message = detail
            raise ApiError(exc.code, str(message)[:500]) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (ConnectionRefusedError, ConnectionResetError)) or "Name or service" in str(exc.reason):
                raise ApiError(0, f"the orchestrator is unreachable: {exc.reason}") from exc
            raise ApiError(UNKNOWN if method != "GET" else 0, f"no answer from the orchestrator: {exc.reason}") from exc
        except (TimeoutError, OSError) as exc:
            # Sent, but no answer: a mutation may have been applied.
            raise ApiError(UNKNOWN if method != "GET" else 0, f"no answer from the orchestrator: {exc}") from exc
        if raw:
            return content, headers
        return json.loads(content) if content else {}

    # ------------------------------------------------------------ operations

    def projects(self) -> Any:
        return self.call("GET", "/v1/projects")

    def tasks(self, project: str | None = None, state: str | None = None, active: bool = False) -> Any:
        params = {k: v for k, v in (("project", project), ("state", state)) if v}
        if active:
            params["active"] = "true"
        return self.call("GET", "/v1/tasks", params=params or None)

    def task(self, key: str) -> Any:
        return self.call("GET", f"/v1/tasks/{_key(key)}")

    def inspect(self, key: str) -> Any:
        return self.call("GET", f"/v1/tasks/{_key(key)}/orchestration")

    def create(self, project: str, request: str, title: str | None = None, priority: str | None = None, *,
               budget: str | None = None, depends_on: list[str] | None = None, idempotency_key: str | None = None,
               attachments: list[dict[str, str]] | None = None, approve_plan: bool = False,
               delivery_mode: str | None = None, human_test_required: bool | None = None,
               model_overrides: dict[str, dict[str, str]] | None = None) -> Any:
        body: dict[str, Any] = {"project": project, "request": request}
        if delivery_mode is not None:
            body["delivery_mode"] = delivery_mode
        if human_test_required is not None:
            body["human_test_required"] = human_test_required
        if model_overrides:
            body["model_overrides"] = model_overrides
        if approve_plan:
            body["approve_plan"] = True
        if title:
            body["title"] = title
        if priority:
            body["priority"] = priority.upper()
        if budget:
            body["budget_profile"] = budget.upper()
        if depends_on:
            body["related_tasks"] = [{"task": key, "kind": "DEPENDENCY"} for key in depends_on]
        if attachments:
            body["attachments"] = attachments  # [{name, content_base64}]
        return self.call("POST", "/v1/tasks", body, idempotency_key=idempotency_key, timeout=120 if attachments else TIMEOUT_SECONDS)

    def attachment(self, key: str, attachment_id: str) -> tuple[bytes, dict[str, str]]:
        return self.call("GET", f"/v1/tasks/{key}/attachments/{attachment_id}", raw=True, timeout=60)

    def ui_design(self, key: str) -> Any:
        return self.call("GET", f"/v1/tasks/{_key(key)}/ui-design")

    def ui_design_file(self, key: str, design_id: str, name: str) -> tuple[bytes, dict[str, str]]:
        return self.call("GET", f"/v1/tasks/{_key(key)}/ui-design/{urllib.parse.quote(design_id, safe='')}/"
                         f"{urllib.parse.quote(name, safe='')}", raw=True, timeout=60)

    def action(self, key: str, verb: str) -> Any:
        if verb not in ("pause", "resume", "cancel", "retry", "repair"):
            raise ApiError(400, f"unknown task action {verb}")
        return self.call("POST", f"/v1/tasks/{_key(key)}/{verb}")

    def revise(self, key: str, text: str) -> Any:
        return self.call("POST", f"/v1/tasks/{_key(key)}/revise", {"text": text})

    def budget(self, key: str, add: dict[str, int] | None = None) -> Any:
        if add:
            return self.call("POST", f"/v1/tasks/{_key(key)}/budget", {"add": add})
        return self.call("GET", f"/v1/tasks/{_key(key)}/budget")

    def summary(self) -> Any:
        return self.call("GET", "/v1/dashboard/summary")

    def children(self, slug: str) -> Any:
        return self.call("GET", f"/v1/projects/{_slug(slug)}/children")

    def create_child(self, slug: str, name: str, title: str, description: str, *, idempotency_key: str | None = None) -> Any:
        return self.call("POST", f"/v1/projects/{_slug(slug)}/children", {"name": name, "title": title, "description": description},
                         idempotency_key=idempotency_key)

    def child_action(self, slug: str, operation_id: str, verb: str) -> Any:
        if verb not in ("retry", "abandon"):
            raise ApiError(400, f"unknown creation action {verb}")
        return self.call("POST", f"/v1/projects/{_slug(slug)}/children/{urllib.parse.quote(operation_id, safe='')}/{verb}")

    def project_creations(self) -> Any:
        return self.call("GET", "/v1/project-creations")

    def create_project(self, name: str, description: str, github: bool, *, idempotency_key: str | None = None) -> Any:
        return self.call("POST", "/v1/project-creations", {"name": name, "description": description, "github": bool(github)},
                         idempotency_key=idempotency_key)

    def project_creation_action(self, operation_id: str, verb: str) -> Any:
        if verb not in ("retry", "abandon"):
            raise ApiError(400, f"unknown creation action {verb}")
        return self.call("POST", f"/v1/project-creations/{urllib.parse.quote(operation_id, safe='')}/{verb}")

    def board(self) -> Any:
        return self.call("GET", "/v1/dashboard/board")

    def task_view(self, key: str) -> Any:
        return self.call("GET", f"/v1/dashboard/tasks/{_key(key)}")

    def task_request(self, key: str) -> Any:
        return self.call("GET", f"/v1/dashboard/tasks/{_key(key)}/request")

    def workers(self) -> Any:
        return self.call("GET", "/v1/workers")

    def manifest(self, key: str, manifest_id: str) -> Any:
        return self.call("GET", f"/v1/tasks/{_key(key)}/manifests/{urllib.parse.quote(manifest_id, safe='')}")

    def generate_manifest(self, key: str) -> Any:
        return self.call("POST", f"/v1/tasks/{_key(key)}/manifest")

    def approvals(self, include_decided: bool = False) -> Any:
        return self.call("GET", "/v1/approvals", params={"state": "" if include_decided else "PENDING"})

    def answer(self, number: str, *, answers: dict[str, dict[str, str]] | None = None, use_recommended: bool = False) -> Any:
        """Answers to a round of planning questions, named by its number (as notifications show it)."""
        ref = str(number).lstrip("#")
        if not ref.isdigit():
            raise ApiError(400, f"question rounds are numbers, not {number!r}")
        return self.call("POST", f"/v1/clarifications/{ref}/answer", {"answers": answers, "use_recommended": use_recommended})

    def answer_task(self, key: str, reference: str, body: dict[str, Any]) -> Any:
        return self.call("POST", f"/v1/tasks/{_key(key)}/clarifications/{urllib.parse.quote(reference, safe='')}/answer", body)

    def renew(self, approval_id: str) -> Any:
        # The shown reference may be "#12": strip the mark and encode, so it stays a path segment.
        return self.call("POST", f"/v1/approvals/{urllib.parse.quote(str(approval_id).lstrip('#'), safe='')}/renew")

    def expired_approvals(self) -> Any:
        return self.call("GET", "/v1/approvals", params={"state": "EXPIRED"})

    def agents(self) -> Any:
        return self.call("GET", "/v1/agents")

    def agent_action(self, provider: str, verb: str) -> Any:
        if not re.match(r"^[a-z][a-z0-9-]{0,30}$", provider or "") or verb not in ("pause", "resume"):
            raise ApiError(400, "invalid agent action")
        return self.call("POST", f"/v1/agents/{provider}/{verb}", {})

    def set_agent_model(self, provider: str, model: str | None) -> Any:
        if not re.match(r"^[a-z][a-z0-9-]{0,30}$", provider or ""):
            raise ApiError(400, "invalid agent")
        return self.call("POST", f"/v1/agents/{provider}/model", {"model": model})

    def set_role_model(self, provider: str, role: str, model: str | None) -> Any:
        if provider not in ("claude", "codex") or role not in ("ORCHESTRATOR", "DEVELOPER", "REVIEWER"):
            raise ApiError(400, "invalid agent role")
        return self.call("POST", f"/v1/agents/{provider}/models/{role}", {"model": model})

    # Provider logins from the Dashboard (docs/design/web-login.md). Human-only: never offered as LLM tools.
    def start_login(self, provider: str) -> Any:
        if provider not in ("claude", "codex"):
            raise ApiError(400, "invalid agent")
        return self.call("POST", f"/v1/credentials/{provider}/login", {})

    def login(self, provider: str, session: str) -> Any:
        return self.call("GET", _login_path(provider, session))

    def login_code(self, provider: str, session: str, code: str) -> Any:
        return self.call("POST", _login_path(provider, session) + "/code", {"code": code})

    def cancel_login(self, provider: str, session: str) -> Any:
        return self.call("DELETE", _login_path(provider, session))

    def preview_feedback(self, key: str, candidate_id: str, text: str) -> Any:
        return self.call("POST", f"/v1/tasks/{_key(key)}/preview-feedback", {"candidate_id": candidate_id, "text": text})

    def previews(self) -> Any:
        return self.call("GET", "/v1/previews")

    def preview_action(self, candidate_id: str, verb: str) -> Any:
        try:
            candidate_id = str(uuid.UUID(candidate_id))
        except (ValueError, AttributeError):
            raise ApiError(400, "invalid candidate") from None
        if verb not in ("begin", "retire"):
            raise ApiError(400, "invalid preview action")
        return self.call("POST", f"/v1/previews/{candidate_id}/{verb}", {})

    def decide(self, approval_id: str, approve: bool, note: str | None = None) -> Any:
        body: dict[str, Any] = {"decision": "APPROVE" if approve else "REJECT"}
        if note:
            body["note"] = note
        return self.call("POST", f"/v1/approvals/{urllib.parse.quote(approval_id, safe='')}/decision", body)


def _login_path(provider: str, session: str) -> str:
    if provider not in ("claude", "codex") or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", session or ""):
        raise ApiError(400, "invalid login")
    return f"/v1/credentials/{provider}/login/{session}"


def _key(key: str) -> str:
    key = key.strip().upper()
    if not key.startswith("T-") or not key[2:].isdigit():
        raise ApiError(400, f"task keys look like T-12, not {key!r}")
    return key


# ---------------------------------------------------------------- rendering


def _slug(slug: str) -> str:
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,62}$", slug or ""):
        raise ApiError(400, "invalid project")
    return slug


def task_line(task: dict[str, Any]) -> str:
    return f"{task['key']} [{task['state']}] {task.get('title') or ''}".strip()


def task_summary(task: dict[str, Any]) -> str:
    lines = [task_line(task)]
    for field in ("project", "priority", "state_reason"):
        if task.get(field):
            lines.append(f"  {field.replace('_', ' ')}: {task[field]}")
    return "\n".join(lines)


def approval_line(approval: dict[str, Any]) -> str:
    ref = f"#{approval['number']}" if approval.get("number") is not None else approval["id"]
    return f"{ref} {approval['action']} — {approval.get('summary') or ''}".strip()
