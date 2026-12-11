"""In-memory stand-in for the Agent Manager API, for control-plane tests.

The real Agent Manager is tested against Docker in tests/docker.
"""

from __future__ import annotations

from datetime import datetime, timezone

import base64
import uuid
from typing import Any

from control_plane.agentmgr import AgentManagerError


class FakeAgentManager:
    def __init__(self) -> None:
        self.containers: dict[str, dict[str, Any]] = {}
        self.specs: dict[str, dict[str, Any]] = {}
        self.fail_with: AgentManagerError | None = None
        self.stopped: list[str] = []
        self.removed: list[str] = []
        self.released: list[str] = []
        self.environments: dict[str, dict[str, Any]] = {}  # task -> start request
        self.services_stopped: list[str] = []
        self.environment_error: AgentManagerError | None = None
        self.volumes: set[tuple[str, str]] = {("claude", "default"), ("codex", "default")}
        self.networks: list[dict[str, Any]] = []  # managed networks left behind (orphan tests)
        self.preflight_passes = True  # developer runs report a passing preflight (ho-verify) unless a test sets False
        self.quota_calls: list[tuple[str, str]] = []
        self.quota_results: dict[str, Any] = {}
        self.logins: dict[str, dict[str, Any]] = {}
        self.login_codes: list[str] = []

    def quota(self, provider: str, identity: str) -> dict[str, Any]:
        self.quota_calls.append((provider, identity))
        result = self.quota_results.get(provider, {"status": "UNAVAILABLE", "windows": []})
        if isinstance(result, Exception):
            raise result
        return result() if callable(result) else result

    def ensure_image(self, name: str) -> dict[str, Any]:
        if getattr(self, "image_error", None):
            raise self.image_error
        return {"image": name, "present": True}

    def create(self, spec: dict[str, Any]) -> dict[str, Any]:
        if self.fail_with:
            raise self.fail_with
        assert spec["grant"]["capabilities"]["docker"] == "NONE"
        execution = spec["execution_id"]
        self.specs[execution] = spec
        self.containers.setdefault(execution, {"state": "running", "exit_code": None, "files": {}, "logs": ""})
        return {"execution": execution, "state": "running"}

    def finish(self, execution: str, exit_code: int = 0, files: dict[str, bytes] | None = None, logs: str = "") -> None:
        self.containers[execution].update(state="exited", exit_code=exit_code, files=files or {}, logs=logs,
                                          finished_at=datetime.now(timezone.utc).isoformat())

    def finish_agent(self, execution: str, events: bytes, *, exit_code: int = 0, reason: str = "cli_exited",
                     extra: dict[str, bytes] | None = None) -> None:
        """Simulate the in-container runner's output files (see workers/providers/*/ho-agent-run)."""
        files = {"ho/events.jsonl": events,
                 "ho/runner.json": f'{{"exit_code": {exit_code}, "reason": "{reason}"}}'.encode(), **(extra or {})}
        steps = sorted(n for n in (self.specs.get(execution) or {}).get("inputs", {}) if n.startswith("step-"))
        if steps and self.specs[execution].get("role") == "DEVELOPER" and "test_results.json" not in files \
                and self.preflight_passes:
            # The developer's preflight (`ho-verify` with the gate's steps) passed, unless a test says otherwise.
            import json
            files["test_results.json"] = json.dumps({"steps": [
                {"name": n.removesuffix(".sh").split("-", 2)[-1], "status": "PASSED", "exit_code": 0} for n in steps]}).encode()
        lines = [line for line in events.splitlines() if line.strip()]
        if lines:
            files["ho/final.json"] = lines[-1]
        self.finish(execution, exit_code, files=files)

    def vanish(self, execution: str) -> None:
        self.containers.pop(execution)

    def status(self, execution: str) -> dict[str, Any]:
        if self.fail_with and self.fail_with.status == 0:
            raise self.fail_with
        container = self.containers.get(execution)
        if container is None:
            return {"execution": execution, "state": "absent"}
        return {"execution": execution, "state": container["state"], "exit_code": container["exit_code"], "oom_killed": False,
                "finished_at": container.get("finished_at")}

    def stop(self, execution: str, grace_seconds: int = 10) -> dict[str, Any]:
        self.stopped.append(execution)
        if execution in self.containers:
            self.containers[execution].update(state="exited", exit_code=143)
        return self.status(execution)

    def collect(self, execution: str) -> dict[str, Any]:
        container = self.containers[execution]
        return {
            "files": {k: base64.b64encode(v).decode() for k, v in container["files"].items()},
            "truncated": False,
            "logs": container["logs"],
            "egress": [{"event": "EGRESS_DENIED", "host": "evil.example", "reason": "not in ALLOWLIST allowlist"}],
        }

    def remove(self, execution: str) -> dict[str, int]:
        self.removed.append(execution)
        self.containers.pop(execution, None)
        self.networks = [n for n in self.networks if n["labels"].get("ho.execution") != execution]
        return {"containers": 1, "networks": 0, "volumes": 1}

    def caches(self) -> dict[str, Any]:
        return {"caches": [], "max_bytes_per_cache": 2 * 1024**3}

    def maintain_caches(self) -> dict[str, Any]:
        self.cache_maintenance = getattr(self, "cache_maintenance", 0) + 1
        return {"trimmed": []}

    def clear_cache(self, project: str, ecosystem: str | None = None) -> dict[str, Any]:
        return {"removed": [f"ho-cache-{project}-{ecosystem or 'pip'}"]}

    def stats(self) -> dict[str, Any]:
        return {"workers": [{"execution": e, "task": self.specs.get(e, {}).get("task"), "role": None, "provider": None,
                             "cpu_percent": 12.5, "memory_bytes": 100 * 1024**2, "memory_limit_bytes": 2 * 1024**3}
                            for e, c in self.containers.items() if c["state"] == "running"]}

    def capacity(self) -> dict[str, Any]:
        return {"agent_workers": sum(1 for c in self.containers.values() if c["state"] == "running")}

    def managed(self) -> dict[str, Any]:
        if self.fail_with:
            raise self.fail_with
        containers = [{"name": f"worker-{e}", "status": c["state"], "labels": {"ho.execution": e, "ho.kind": "worker"}}
                      for e, c in self.containers.items()]
        return {"containers": containers, "networks": list(self.networks), "volumes": []}

    def start_environment(self, task: str, body: dict[str, Any]) -> dict[str, Any]:
        if self.environment_error:
            raise self.environment_error
        self.environments[task] = body
        return {"project": f"ho-{task.lower()}-{body['project']}", "network": f"ho-t-{task.lower()}-svc",
                "services": [{"service": s, "state": "running", "health": "healthy"} for s in body["services"]]}

    def stop_test_services(self, task: str) -> dict[str, int]:
        self.services_stopped.append(task)
        return {"removed": 1}

    def remove_task_environment(self, task: str) -> dict[str, int]:
        self.released.append(task)
        return {"removed": 1}

    def credentials(self) -> dict[str, Any]:
        return {"credentials": [{"provider": p, "identity": i, "volume": f"cred-{p}-{i}", "created_at": ""}
                                for p, i in sorted(self.volumes)]}

    def images(self) -> dict[str, Any]:
        return {"images": ["agent-base", "claude-generic", "codex-generic", "runner-generic"], "versions": {}}

    # Dashboard logins: tests move a session with finish_login(); the real flow is tested in tests/docker.
    def start_login(self, provider: str, identity: str) -> dict[str, Any]:
        if self.fail_with:
            raise self.fail_with
        for session in self.logins.values():
            if (session["provider"], session["identity"]) == (provider, identity) and session["state"] in ("STARTING", "WAITING", "VERIFYING"):
                return dict(session)
        session_id = str(uuid.uuid4())
        self.logins[session_id] = {
            "id": session_id, "provider": provider, "identity": identity, "state": "WAITING", "reason": None,
            "message": None, "needs_code": provider == "claude", "acknowledged": False, "finished_at": None,
            "url": "https://claude.com/cai/oauth/authorize?code=true" if provider == "claude" else "https://auth.openai.com/codex/device",
            "user_code": None if provider == "claude" else "ABCD-12345", "expires_at": datetime.now(timezone.utc).isoformat()}
        return dict(self.logins[session_id])

    def _login(self, session: str) -> dict[str, Any]:
        if session not in self.logins:
            raise AgentManagerError(404, "not_found", f"no login {session}")
        return self.logins[session]

    def login(self, session: str) -> dict[str, Any]:
        return dict(self._login(session))

    def login_code(self, session: str, code: str) -> dict[str, Any]:
        login = self._login(session)
        if not login["needs_code"] or login["state"] != "WAITING":
            raise AgentManagerError(409, "conflict", "the login is not waiting for a code")
        self.login_codes.append(code)
        login.update(state="VERIFYING", needs_code=False)
        return dict(login)

    def finish_login(self, session: str, *, ok: bool = True, reason: str | None = None) -> None:
        login = self._login(session)
        login.update(state="SUCCEEDED" if ok else "FAILED", reason=None if ok else (reason or "LOGIN_FAILED"),
                     url=None, user_code=None, needs_code=False, finished_at=datetime.now(timezone.utc).isoformat())
        if ok:
            self.volumes.add((login["provider"], login["identity"]))

    def finished_logins(self) -> dict[str, Any]:
        if self.fail_with:
            raise self.fail_with
        return {"logins": [dict(s) for s in self.logins.values()
                           if s["state"] in ("SUCCEEDED", "FAILED") and not s["acknowledged"]]}

    def acknowledge_login(self, session: str) -> dict[str, Any]:
        login = self._login(session)
        first = login["state"] in ("SUCCEEDED", "FAILED") and not login["acknowledged"]
        if first:
            login["acknowledged"] = True
        return {**login, "first": first}

    def cancel_login(self, session: str) -> dict[str, Any]:
        login = self._login(session)
        if login["state"] in ("STARTING", "WAITING", "VERIFYING"):
            login.update(state="FAILED", reason="CANCELLED", url=None, user_code=None, needs_code=False)
        return dict(login)

    def ping(self) -> bool:
        return self.fail_with is None or self.fail_with.status != 0
