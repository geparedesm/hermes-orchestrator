"""Multi-agent orchestration (MASTER_SPEC sections 5-9, 29-33, 43-49; docs/design/phase-7.md).

The model plans, the control plane drives:

Leases        one leader per task; acquiring bumps the epoch, renewing does not.
Launches      every automatic execution goes through `launch`: capacity, budget, scope conflicts,
              and higher-priority work make it wait in `pending_launches`, retried with aging.
Orchestrator  bounded steps (ORCHESTRATOR executions) triggered only by new external events;
              each returns actions from a closed vocabulary that are validated, applied, and audited.
Pipeline      deterministic cycle the model cannot skip: developer -> cross-review by the other
              provider -> fixes up to the review-cycle limit -> alternate developer or BLOCKED;
              all subtasks accepted -> integration -> verification -> integration review(s) ->
              Quality Gate -> READY_FOR_MERGE or FIX_REQUIRED.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from ho_core.adapters.base import FailureClass
from ho_core.enums import ApprovalAction, Priority, Risk, TaskState
from ho_core.ids import uuid7
from ho_core.routing import ProviderStats, route
from ho_core.statemachine import ACTIVE_STATES, TERMINAL_STATES, WAITING_STATES, Trigger

from . import budgets, manifests, recovery, testenv
from .agents import at_capacity, out_of_credit, paused, routing_quota
from .approvals import Approvals
from .auth import Principal
from .budgets import BudgetExhausted
from .context import Context, UnitOfWork
from .db import Row, jsonb
from .errors import ApiError, BadRequest, CapacityFull, Conflict, Forbidden, NotFound, UpstreamError, WorkerImageRejected
from .events import record_event
from .executions import ACTIVE, ExecutionRequest, Executions
from .gitops import CONTROL_PLANE, GitChanges
from .tasks import Tasks
from .verification import BLOCKING_ALWAYS, QualityGate, Reviews, Verifications, required_reviewer_set

log = logging.getLogger(__name__)
S = TaskState
ORCHESTRATOR = Principal("control-plane", "orchestrator")
LEASE_MINUTES = 30
STEP_TIMEOUT_MINUTES = 45  # default for scheduler.orchestrator_step_minutes
STALL_MINUTES = 30  # a working task with nothing running and no event this long is reported once
WORKING_STATES = ('PLANNING', 'QUEUED', 'RUNNING', 'FIX_REQUIRED', 'TESTING', 'REVIEW', 'QUALITY_GATE', 'MERGING', 'VERIFYING')
GATE_FAILURES_NOTICE = 3  # tell the person every third failed Quality Gate of a task
MAX_SESSION_ROUNDS = 4  # a FEATURE developer session is resumed at most 3 times, then starts fresh
MAX_STEP_FAILURES = 3
MAX_ACTIONS = 30
FAILBACK_HOLD = timedelta(minutes=10)
MAX_REVIEW_RETRIES = 2
MAX_PREFLIGHT_FIXES = 2  # preflight fixes in a row before a review sees the change anyway
# Only these events make the orchestrator think again (design change 2).
RESOLVE_ATTEMPTS = 5  # agent-assisted conflict resolutions per task
UI_DESIGN_MAX_TURNS = 120  # desktop and mobile frames built, checked and exported: T-12's design ran out at the default 60
REQUIREMENTS_LIMIT = 50_000  # characters of one requirements version
PLAN_CHURN_LIMIT = 4  # plan versions within PLAN_CHURN_WINDOW without a developer start stop the task
PLAN_CHURN_WINDOW = timedelta(minutes=60)
TRIGGERS = ("ORCHESTRATOR_INPUT", "REQUIREMENTS_REVISED", "APPROVAL_DECIDED", "BUDGET_RAISED")
STEP_STATES = (S.PLANNING, S.QUEUED, S.RUNNING, S.FIX_REQUIRED)
OTHER = {"claude": "codex", "codex": "claude"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------------ leases



def _deferred(action: Row) -> str:
    """What a rejected action proposed, when it was refused only because the task was waiting for the person: the next
    step sees it and can propose it again, instead of starting over without it (T-6 lost its fix plan this way)."""
    if not str(action["reason"] or "").startswith("task is "):
        return ""
    payload = action["payload"] or {}
    parts = [str(payload.get("text") or "")[:400]]
    parts += [f"{x.get('key')}: {x.get('title')}" for x in (payload.get("subtasks") or [])[:10] if isinstance(x, dict)]
    if payload.get("subtask"):
        parts.append(f"subtask {payload['subtask']}")
    shown = "; ".join(p for p in parts if p)
    return f" (not applied; it proposed: {shown})" if shown else ""

class Leases:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx

    def get(self, uow: UnitOfWork, task_id: UUID, *, lock: bool = False) -> Row | None:
        uow.cur.execute(f"SELECT * FROM task_leases WHERE task_id = %s{' FOR UPDATE' if lock else ''}", (task_id,))
        return uow.cur.fetchone()

    def acquire(self, uow: UnitOfWork, task_id: UUID, provider: str) -> int:
        """Take the lead (new epoch). Fails if another holder's lease has not expired."""
        uow.cur.execute(
            """
            INSERT INTO task_leases (task_id, holder, provider, epoch, expires_at)
            VALUES (%s, %s, %s, (SELECT COALESCE(max(lease_epoch), 0) + 1 FROM executions WHERE task_id = %s), now() + %s)
            ON CONFLICT (task_id) DO UPDATE SET epoch = task_leases.epoch + 1, holder = EXCLUDED.holder,
                provider = EXCLUDED.provider, acquired_at = now(), renewed_at = now(), expires_at = EXCLUDED.expires_at
            WHERE task_leases.expires_at < now() OR task_leases.holder = EXCLUDED.holder
            RETURNING epoch
            """,
            (task_id, self.ctx.instance_id, provider, task_id, timedelta(minutes=LEASE_MINUTES)),
        )
        row = uow.cur.fetchone()
        if row is None:
            raise Conflict("another control plane holds this task's lease")
        return int(row["epoch"])

    def renew(self, uow: UnitOfWork, task_id: UUID) -> bool:
        """Extend our lease without changing its epoch."""
        uow.cur.execute("UPDATE task_leases SET renewed_at = now(), expires_at = now() + %s WHERE task_id = %s AND holder = %s",
                        (timedelta(minutes=LEASE_MINUTES), task_id, self.ctx.instance_id))
        return uow.cur.rowcount == 1

    def release(self, uow: UnitOfWork, task_id: UUID) -> None:
        uow.cur.execute("DELETE FROM task_leases WHERE task_id = %s", (task_id,))


# ---------------------------------------------------------------------- the module


class Orchestration:
    def __init__(self, ctx: Context, tasks: Tasks, approvals: Approvals, executions: Executions, git: GitChanges,
                 verifications: Verifications, reviews: Reviews, gate: QualityGate) -> None:
        self.ctx = ctx
        self.tasks = tasks
        self.approvals = approvals
        self.executions = executions
        self.git = git
        self.verifications = verifications
        self.reviews = reviews
        self.gate = gate
        self.leases = Leases(ctx)
        self.ui_designs = executions.ui_designs
        self.ui_designs.recover_failure = self._recover_design_assignment
        executions.on_agent_result.append(self._on_agent_result)
        executions.on_finished.append(self._on_execution_finished)
        reviews.on_recorded.append(self._on_review)
        verifications.on_finished.append(self._on_verification)
        tasks.on_transition.append(self._on_resumed)
        tasks.on_transition.append(self._on_paused)
        gate.on_evaluated.append(self._on_gate)
        approvals.register_handler(ApprovalAction.ASSUMPTION, self._on_waiting_approval)
        approvals.register_renewer(ApprovalAction.ASSUMPTION, self._renew_assumption)
        approvals.register_handler(ApprovalAction.SCOPE_EXPANSION, self._on_waiting_approval)
        approvals.register_handler(ApprovalAction.BUDGET_INCREASE, self._on_budget_increase)
        approvals.register_handler(ApprovalAction.PLAN, self._on_plan_decision)

    def repair(self, uow: UnitOfWork, key: str, *, principal: Principal) -> Row:
        """Ask Hermes to recover a blocked task with its recorded evidence and normal limits."""
        task = self.tasks.get(uow, key, lock=True)
        if task["state"] != S.BLOCKED:
            raise Conflict(f"{key} is {task['state']}; repair requires BLOCKED")
        uow.cur.execute("SELECT 1 FROM executions WHERE task_id = %s AND state = ANY(%s) LIMIT 1",
                        (task["id"], list(ACTIVE)))
        if uow.cur.fetchone():
            raise Conflict("work is still active; wait for it to finish before requesting repair")
        budgets.require_available(uow, task)
        self._event(uow, task, "TASK_REPAIR_REQUESTED", "Hermes will diagnose the recorded blockage and attempt recovery",
                    {"reason": task.get("state_reason"), "resume_state": task.get("resume_state")}, actor=principal.value)
        # The existing retry path preserves post-merge recovery, accepted work and all approval boundaries.
        return self.tasks.retry(uow, key, principal=principal, idempotency_key=f"repair:{task['id']}")

    # ------------------------------------------------------------- helpers

    def _task(self, uow: UnitOfWork, task_id: UUID, *, lock: bool = True) -> Row:
        uow.cur.execute(f"SELECT * FROM tasks WHERE id = %s{' FOR UPDATE' if lock else ''}", (task_id,))
        task = uow.cur.fetchone()
        assert task is not None
        return task

    def _event(self, uow: UnitOfWork, task: Row, event: str, summary: str, data: dict[str, Any] | None = None,
               actor: str = "orchestration") -> None:
        record_event(uow.cur, event, actor=actor, project_id=task["project_id"], task_id=task["id"], summary=summary[:300],
                     data=data or {}, pending=uow.events)

    def _input(self, uow: UnitOfWork, task: Row, summary: str, data: dict[str, Any] | None = None) -> None:
        """Something only the orchestrator can decide happened: it triggers the next step."""
        self._event(uow, task, "ORCHESTRATOR_INPUT", summary, data)

    def _move(self, uow: UnitOfWork, task: Row, *targets: S, reason: str) -> Row:
        """Walk the task through `targets` in order (skipping the ones it is already past)."""
        for target in targets:
            if task["state"] == target:
                continue
            task = self.tasks.transition(uow, task, target, trigger=Trigger.SYSTEM, actor="orchestration", reason=reason)
        return task

    def _slug(self, uow: UnitOfWork, task: Row) -> str:
        uow.cur.execute("SELECT slug FROM projects WHERE id = %s", (task["project_id"],))
        return uow.cur.fetchone()["slug"]  # type: ignore[index]

    def _subtasks(self, uow: UnitOfWork, task: Row) -> list[Row]:
        uow.cur.execute("SELECT * FROM subtasks WHERE task_id = %s AND plan_version = %s ORDER BY key",
                        (task["id"], task["current_plan_version"] or 0))
        return uow.cur.fetchall()

    def _subtask(self, uow: UnitOfWork, task: Row, key: str | None, *, lock: bool = True) -> Row | None:
        if not key:
            return None
        uow.cur.execute(f"SELECT * FROM subtasks WHERE task_id = %s AND (key = %s OR (local_key = %s AND plan_version = %s))"
                        f"{' FOR UPDATE' if lock else ''}",
                        (task["id"], key, key, task["current_plan_version"] or 0))
        return uow.cur.fetchone()

    def _set_subtask(self, uow: UnitOfWork, subtask: Row, state: str, reason: str | None = None, **fields: Any) -> None:
        sets = ", ".join(f"{k} = %s" for k in fields)
        uow.cur.execute(f"UPDATE subtasks SET state = %s, state_reason = %s, updated_at = now(){', ' + sets if sets else ''} "
                        f"WHERE id = %s", (state, reason, *fields.values(), subtask["id"]))

    def _last_subtask_review(self, uow: UnitOfWork, subtask: Row) -> Row | None:
        uow.cur.execute("SELECT * FROM reviews WHERE subtask_id = %s ORDER BY created_at DESC LIMIT 1", (subtask["id"],))
        return uow.cur.fetchone()

    @staticmethod
    def _approving(review: Row) -> bool:
        return review["outcome"] == "APPROVED" and bool(review["requirements_met"])

    def _review_feedback(self, uow: UnitOfWork, review: Row, *, limit: int = 40) -> str:
        """A subtask review's verdict and findings, as given to the developer that fixes them."""
        uow.cur.execute("SELECT severity, path, line, description FROM review_findings WHERE review_id = %s ORDER BY severity",
                        (review["id"],))
        findings = uow.cur.fetchall()
        return "\n".join([
            "## Review feedback (fix these)",
            f"Verdict: {review['outcome'].lower()} by {review['reviewer_provider']} on commit {review['commit_sha'][:12]}",
            *[f"- [{f['severity']}] {f['path'] or ''}{':' + str(f['line']) if f['line'] else ''} {f['description'][:1500]}"
              for f in findings[:limit]],
            *[f"- unmet requirement: {u}" for u in (review["unmet_requirements"] or [])[:10]]])

    def _config(self, uow: UnitOfWork, task: Row) -> dict[str, Any]:
        return self.git._context(uow, task["key"])[2]

    def _available(self, uow: UnitOfWork) -> list[str]:
        uow.cur.execute("SELECT provider, status FROM credential_refs WHERE identity = %s", (self.ctx.provider_identity,))
        blocked = {r["provider"] for r in uow.cur.fetchall()
                   if r["status"] not in ("READY", "UNKNOWN")}
        blocked |= set(out_of_credit(uow, self.ctx.provider_identity))  # until its plan resets
        blocked |= paused(uow, self.ctx.provider_identity)  # a person paused it in the Dashboard
        return [p for p in ("claude", "codex") if p not in blocked]

    def _held(self, uow: UnitOfWork, agent: str | None) -> str | None:
        """Why work for this agent waits for the agent itself (paused, or out of credit until its plan resets), or None.
        Such work is queued, never failed: it starts by itself when the agent is back, and never counts as a retry."""
        if not agent:
            return None
        if agent in paused(uow, self.ctx.provider_identity):
            return f"{agent} is paused; the work waits until it is resumed"
        until = out_of_credit(uow, self.ctx.provider_identity).get(agent)
        if until is not None:
            return f"{agent} is out of credit until {until:%Y-%m-%d %H:%M} UTC; the work waits and starts by itself then"
        until = at_capacity(uow, self.ctx.provider_identity).get(agent)
        if until is not None:
            return f"{agent}'s model is at capacity; the work is tried again at {until:%H:%M} UTC"
        return None

    def _held_agents(self, uow: UnitOfWork) -> set[str]:
        return (paused(uow, self.ctx.provider_identity) | set(out_of_credit(uow, self.ctx.provider_identity))
                | set(at_capacity(uow, self.ctx.provider_identity)))

    def _route(self, uow: UnitOfWork, task: Row, kind: str, *, suggested: str | None = None,
               exclude: tuple[str, ...] = (), quota_aware: bool = False) -> str | None:
        decision = self._routing_decision(uow, task, kind, suggested=suggested, exclude=exclude, quota_aware=quota_aware)
        self._record_routing(uow, task, kind, decision)
        return decision["provider"]

    def _record_routing(self, uow: UnitOfWork, task: Row, kind: str, decision: dict[str, Any]) -> None:
        self._event(uow, task, "AGENT_ROUTED", f"{kind.lower()} -> {decision['provider'] or 'no provider available'} "
                    f"[{decision['policy']}/{decision['mode']}] {decision['scores']}: {decision['reason']}", decision)

    def _routing_decision(self, uow: UnitOfWork, task: Row, kind: str, *, suggested: str | None = None,
                          exclude: tuple[str, ...] = (), quota_aware: bool = False) -> dict[str, Any]:
        config = self._config(uow, task)
        agents = config.get("agents") or {}
        settings = (agents.get("routing") or {}) if quota_aware else {}
        policy = settings.get("policy", "SCORED")
        uow.cur.execute("SELECT provider, count(*) AS n FROM executions WHERE state = ANY(%s) AND role IN ('DEVELOPER', 'REVIEWER') "
                        "GROUP BY provider",
                        (list(ACTIVE),))
        running = {r["provider"]: int(r["n"]) for r in uow.cur.fetchall()}
        uow.cur.execute(
            "SELECT e.provider, count(*) AS runs, count(*) FILTER (WHERE e.state = 'SUCCEEDED') AS ok, "
            "avg(extract(epoch FROM e.ended_at - e.started_at) / 60) AS minutes "
            "FROM executions e WHERE e.role = 'DEVELOPER' AND e.agent_run AND e.ended_at > now() - interval '30 days' "
            "GROUP BY e.provider")
        stats = {r["provider"]: ProviderStats(int(r["runs"]), int(r["ok"]), float(r["minutes"] or 0)) for r in uow.cur.fetchall()}
        allowed = agents.get("allowed_providers", ("claude", "codex"))
        available = [p for p in self._available(uow) if p in allowed]
        quota = routing_quota(uow, self.ctx.provider_identity, now=_now(),
                              max_age_seconds=settings.get("max_age_seconds", 900)) if policy != "SCORED" else {}
        decision = route(kind, available=available, project_preferred=agents.get("preferred"),
                         suggested=suggested, running=running, mix=self.ctx.platform["machine"].get("starting_mix"),
                         stats=stats, exclude=exclude, policy=policy, mode=settings.get("mode", "ENFORCE"), quota=quota)
        return {**decision.as_json(), "identity": self.ctx.provider_identity,
                "excluded_providers": {p: ("excluded for this assignment" if p in exclude
                                            else "not allowed by project" if p not in allowed
                                            else self._held(uow, p) or "authentication unavailable")
                                       for p in ("claude", "codex") if p not in available or p in exclude}}

    # ------------------------------------------------------------ launches

    def launch(self, uow: UnitOfWork, task: Row, kind: str, request: dict[str, Any], *, subtask: Row | None = None,
               queue: bool = True) -> Row | None:
        """Start an execution now, or queue it when capacity, budget, a scope conflict, or a
        higher-priority task stands in the way (design changes 3 and 6)."""
        blocker = self._blocker(uow, task, kind, subtask)
        if blocker is None and kind == "DEVELOP" and (request.get("purpose") or {}).get("new_assignment_routing"):
            from .quota_refresh import before_assignment
            config = self._config(uow, task).get("agents") or {}
            routing = config.get("routing") or {}
            if routing.get("policy") == "MOST_REMAINING_QUOTA" and routing.get("mode", "ENFORCE") == "ENFORCE":
                providers = [p for p in self._available(uow) if p in config.get("allowed_providers", ("claude", "codex"))]
                blocker = before_assignment(self.ctx, uow, providers=providers, max_age_seconds=routing.get("max_age_seconds", 900))
        agent = request.get("provider") or request.get("reviewer")
        if blocker is None:
            # Held before any Git work (a review would otherwise prepare a workspace on every retry).
            blocker = self._held(uow, agent)
        if blocker is None:
            try:
                with uow.cur.connection.transaction():
                    if kind == "SUBTASK_REVIEW" and subtask is not None:  # a queued cross-review
                        return self._launch_review(uow, task, subtask, request)
                    return self._start(uow, task, request)
            except WorkerImageRejected as exc:
                self._move(uow, task, S.BLOCKED, reason=str(exc)[:300])
                return None
            except BudgetExhausted as exc:
                blocker = f"budget: {exc}"
                uow.after_commit.append(lambda key=task["key"], reason=str(exc): self.executions.pause_for_budget(key, reason))
            except Conflict as exc:
                if "stale orchestration decision" in str(exc):
                    raise
                blocker = str(exc)
            except UpstreamError as exc:  # a platform service is down: wait, never fail the caller's transaction
                blocker = f"service unavailable: {exc}"
        if queue:
            uow.cur.execute("INSERT INTO pending_launches (id, task_id, subtask_id, kind, request, reason) VALUES (%s, %s, %s, %s, %s, %s)",
                            (uuid7(), task["id"], subtask["id"] if subtask else None, kind, jsonb(request), blocker[:300]))
            self._note_waiting(uow, task, kind, blocker)
        return None

    def _note_waiting(self, uow: UnitOfWork, task: Row, kind: str, reason: str) -> None:
        summary = f"{kind.lower()} waits: {reason}"
        # Retried every scheduler pass: record the wait once per reason, not every few seconds (T-1, T-56).
        uow.cur.execute("SELECT 1 FROM events WHERE task_id = %s AND type = 'LAUNCH_WAITING' AND summary = %s "
                        "AND occurred_at > now() - interval '30 minutes' LIMIT 1", (task["id"], summary[:300]))  # as stored
        if uow.cur.fetchone() is None:
            self._event(uow, task, "LAUNCH_WAITING", summary, {"kind": kind})
        if " is out of credit until " in reason:
            # The person hears once per agent and reset time, not on every queued launch.
            notice = reason.split(";")[0]
            uow.cur.execute("SELECT 1 FROM events WHERE task_id = %s AND type = 'WAITING_FOR_CREDIT' AND summary = %s LIMIT 1",
                            (task["id"], notice[:300]))
            if uow.cur.fetchone() is None:
                self._event(uow, task, "WAITING_FOR_CREDIT", notice, {"kind": kind})

    def _start(self, uow: UnitOfWork, task: Row, request: dict[str, Any]) -> Row:
        fields = dict(request)
        if fields.get("subtask_id"):
            fields["subtask_id"] = UUID(str(fields["subtask_id"]))
        principal = Principal.parse(fields.pop("principal", ORCHESTRATOR.value))
        return self.executions.request(uow, principal=principal, task_key=task["key"], req=ExecutionRequest(**fields))

    def _rank(self, task: Row, since: datetime | None) -> int:
        aging = int(self.ctx.platform["scheduler"]["aging_minutes"])
        waited = 0.0 if since is None else (_now() - since).total_seconds() / 60
        return max(0, Priority(task["priority"]).rank - int(waited // aging))

    def _blocker(self, uow: UnitOfWork, task: Row, kind: str, subtask: Row | None) -> str | None:
        """Why a launch must wait, or None."""
        mine = self._rank(task, task["launch_suspended_at"])
        # Launches held for a paused or out-of-credit agent wait for that agent, not for capacity: they never hold back
        # other work.
        uow.cur.execute(
            "SELECT t.*, min(p.requested_at) AS since FROM pending_launches p JOIN tasks t ON t.id = p.task_id "
            "WHERE t.id <> %s AND coalesce(p.request->>'provider', p.request->>'reviewer', '') <> ALL(%s) GROUP BY t.id",
            (task["id"], sorted(self._held_agents(uow))))
        for other in uow.cur.fetchall():
            if self._rank(other, other["launch_suspended_at"] or other["since"]) < mine:
                if task["launch_suspended_at"] is None:
                    uow.cur.execute("UPDATE tasks SET launch_suspended_at = now() WHERE id = %s", (task["id"],))
                return f"{other['key']} has higher priority and is waiting for capacity"
        if subtask and kind in ("DEVELOP", "FIX"):
            files = set((subtask["estimated_scope"] or {}).get("files") or [])
            if files:
                uow.cur.execute(
                    "SELECT s.key, s.estimated_scope, t.priority, t.key AS task_key FROM subtasks s JOIN tasks t ON t.id = s.task_id "
                    "WHERE t.project_id = %s AND s.id <> %s AND s.state IN ('IN_PROGRESS', 'IN_REVIEW') "
                    # A cancelled or finished task leaves its subtasks as they were; they hold no scope (T-15 held T-18).
                    "AND t.state <> ALL(%s)",
                    (task["project_id"], subtask["id"], [s.value for s in TERMINAL_STATES]))
                for other in uow.cur.fetchall():
                    overlap = files & set((other["estimated_scope"] or {}).get("files") or [])
                    if overlap and (other["task_key"] == task["key"] or Priority(other["priority"]).rank <= Priority(task["priority"]).rank):
                        return f"scope overlaps {other['key']} ({', '.join(sorted(overlap)[:3])})"
        return None

    def process_pending(self) -> int:
        """Retry waiting launches, best effective priority first (aging prevents starvation)."""
        started = 0
        with self.ctx.unit_of_work() as uow:
            # Launches of waiting tasks (paused, budget, approval, login) stay queued until the task resumes.
            uow.cur.execute("SELECT p.*, t.priority, t.launch_suspended_at FROM pending_launches p JOIN tasks t ON t.id = p.task_id "
                            "WHERE t.state <> ALL(%s) ORDER BY p.requested_at", ([w.value for w in WAITING_STATES],))
            rows = uow.cur.fetchall()
        rows.sort(key=lambda r: (self._rank(r, r["launch_suspended_at"] or r["requested_at"]), r["requested_at"]))
        for row in rows:
            with self.ctx.unit_of_work() as uow:
                uow.cur.execute("DELETE FROM pending_launches WHERE id = %s RETURNING id", (row["id"],))
                if uow.cur.fetchone() is None:
                    continue
                task = self._task(uow, row["task_id"])
                if S(task["state"]) not in (*STEP_STATES, S.TESTING, S.REVIEW, S.QUALITY_GATE):
                    self._release(uow, row)
                    continue  # the task left active work; its pending launches are dropped
                epoch = row["request"].get("lease_epoch")
                lease = self.leases.get(uow, task["id"])
                if epoch is not None and (lease is None or int(lease["epoch"]) != int(epoch)):
                    self._event(uow, task, "LAUNCH_DROPPED", f"{row['kind'].lower()} decided under an older lease epoch")
                    self._release(uow, row)
                    continue
                if row["kind"] in ("DEVELOP", "FIX"):
                    try:
                        self._check_plan_approved(uow, task)
                    except Conflict as exc:
                        self._event(uow, task, "LAUNCH_DROPPED", f"{row['kind'].lower()} dropped: {exc}")
                        self._release(uow, row)
                        continue
                subtask = None
                if row["subtask_id"]:
                    uow.cur.execute("SELECT * FROM subtasks WHERE id = %s", (row["subtask_id"],))
                    subtask = uow.cur.fetchone()
                request = row["request"]
                routing = (request.get("purpose") or {}).get("new_assignment_routing")
                decision = None
                # Only a never-started new assignment can change developer. No provider session or
                # model selected for the old provider may leak into the replacement request.
                if (row["kind"] == "DEVELOP" and routing and subtask is not None
                        and self._blocker(uow, task, row["kind"], subtask) is None and self._available(uow)):
                    decision = self._routing_decision(uow, task, routing["kind"], suggested=routing.get("suggested"), quota_aware=True)
                    if decision["mode"] == "OBSERVE":
                        # Legacy routing pins the queued provider. Shadow evaluation must not change
                        # that assignment even if the scores/load changed while it waited.
                        decision["provider"] = request.get("provider")
                    provider = decision["provider"]
                    if provider and provider != request.get("provider"):
                        request = {**request, "provider": provider}
                        for field in ("resume", "model", "image"):
                            request.pop(field, None)
                execution = self.launch(uow, task, row["kind"], request, subtask=subtask)
                if decision and (execution is not None or request.get("provider") != row["request"].get("provider")):
                    self._record_routing(uow, task, routing["kind"], decision)
                if execution is not None:
                    started += 1
                    uow.cur.execute("UPDATE tasks SET launch_suspended_at = NULL WHERE id = %s AND NOT EXISTS "
                                    "(SELECT 1 FROM pending_launches WHERE task_id = %s)", (task["id"], task["id"]))
                    self._after_launch(uow, task, row["kind"], subtask, execution)
        return started

    def _idle(self, uow: UnitOfWork, subtask: Row) -> bool:
        """No execution runs for the subtask and no launch waits for it."""
        uow.cur.execute("SELECT 1 FROM executions WHERE subtask_id = %s AND state = ANY(%s) "
                        "UNION ALL SELECT 1 FROM pending_launches WHERE subtask_id = %s LIMIT 1",
                        (subtask["id"], list(ACTIVE), subtask["id"]))
        return uow.cur.fetchone() is None

    def _release(self, uow: UnitOfWork, row: Row) -> None:
        """A dropped development launch gives its subtask back. _develop marks it IN_PROGRESS when the launch is
        queued; left that way, every later REQUEST_EXECUTION was refused and T-10 blocked with nothing running."""
        if row["kind"] not in ("DEVELOP", "FIX") or not row["subtask_id"]:
            return
        uow.cur.execute("SELECT * FROM subtasks WHERE id = %s FOR UPDATE", (row["subtask_id"],))
        subtask = uow.cur.fetchone()
        if subtask and subtask["state"] == "IN_PROGRESS" and self._idle(uow, subtask):
            self._set_subtask(uow, subtask, "FIX_REQUIRED" if row["kind"] == "FIX" else "READY", "its launch was dropped")

    def _after_launch(self, uow: UnitOfWork, task: Row, kind: str, subtask: Row | None, execution: Row) -> None:
        if subtask is not None and kind in ("DEVELOP", "FIX"):
            self._set_subtask(uow, subtask, "IN_PROGRESS", None, developer_provider=execution["provider"])
        elif subtask is not None and kind == "SUBTASK_REVIEW":
            self._set_subtask(uow, subtask, "IN_REVIEW", None)

    # --------------------------------------------------------- dispatching

    def dispatch(self, uow: UnitOfWork, task: Row) -> bool:
        """Scheduler dispatcher: take a READY task, lead it, and plan it."""
        cap = int(self.ctx.platform["machine"]["max_agent_workers"])
        uow.cur.execute("SELECT count(*) AS n FROM executions WHERE state = ANY(%s) AND role IN ('ORCHESTRATOR', 'DEVELOPER', 'REVIEWER')",
                        (list(ACTIVE),))
        if int(uow.cur.fetchone()["n"]) >= cap:  # type: ignore[index]
            return False
        if self._classify(uow, task):
            return True  # a duplicate waits for the user instead of being planned
        provider = self._route(uow, task, "PLANNING")
        if provider is None:
            return False
        try:
            with uow.cur.connection.transaction():
                self.leases.acquire(uow, task["id"], provider)
        except Conflict:
            log.warning("%s is led by another control plane instance; not dispatched", task["key"])
            return True  # keep dispatching the rest of the queue
        uow.cur.execute("UPDATE tasks SET started_at = COALESCE(started_at, now()), step_requested = true WHERE id = %s", (task["id"],))
        task = self._move(uow, self._task(uow, task["id"]), S.PLANNING, reason=f"orchestrated by {provider}")
        self.request_step(uow, task)
        return True

    def _classify(self, uow: UnitOfWork, task: Row) -> bool:
        """Relate a new task to the project's active tasks (section 7); True when it is a duplicate."""
        uow.cur.execute("SELECT 1 FROM events WHERE task_id = %s AND type = 'TASK_CLASSIFIED'", (task["id"],))
        if uow.cur.fetchone() is not None:
            return False  # already classified (a released duplicate goes ahead)
        mine = _words(self.reviews._request_text(uow, task))
        uow.cur.execute("SELECT * FROM tasks WHERE project_id = %s AND id <> %s AND state NOT IN ('DONE', 'CANCELLED', 'FAILED', 'BACKLOG')",
                        (task["project_id"], task["id"]))
        duplicate = None
        for other in uow.cur.fetchall():
            similarity = _similarity(mine, _words(self.reviews._request_text(uow, other)))
            kind = "DUPLICATE" if similarity >= DUPLICATE_SIMILARITY else "RELATED" if similarity >= RELATED_SIMILARITY else None
            if kind is None:
                continue
            uow.cur.execute("INSERT INTO task_relationships (id, from_task_id, to_task_id, kind, classified_by, evidence) "
                            "VALUES (%s, %s, %s, %s, 'control-plane', %s) ON CONFLICT DO NOTHING",
                            (uuid7(), task["id"], other["id"], kind, f"request similarity {similarity:.2f}"))
            self._event(uow, task, "TASK_RELATED", f"{task['key']} is {kind.lower()} to {other['key']} ({similarity:.0%} similar)",
                        {"task": other["key"], "kind": kind})
            if kind == "DUPLICATE" and duplicate is None:
                duplicate = other
        self._event(uow, task, "TASK_CLASSIFIED", f"{task['key']} is " + (f"a duplicate of {duplicate['key']}" if duplicate
                    else "independent of the active tasks or related to them"))
        if duplicate is not None:
            self.tasks.transition(uow, task, S.BLOCKED, trigger=Trigger.SCHEDULER, actor="orchestration",
                                  reason=f"duplicate of {duplicate['key']}: release it (ho task retry) or cancel it")
            return True
        return False

    def _knowledge_for(self, uow: UnitOfWork, task: Row, files: list[str]) -> list[Row]:
        """Trusted project knowledge whose anchors overlap the given paths."""
        if not files:
            return []
        uow.cur.execute("SELECT category, trust, title, body FROM knowledge_items WHERE project_id = %s AND trust IN "
                        "('CONFIRMED', 'OBSERVED') AND anchors && %s ORDER BY updated_at DESC LIMIT 8", (task["project_id"], files))
        return uow.cur.fetchall()

    # ------------------------------------------------------------- steps

    def request_step(self, uow: UnitOfWork, task: Row) -> Row | None:
        # Conflict resolution owns progress until it finishes. Another orchestrator step can only resubmit the
        # same integration, and its worker may exhaust the memory needed by the resolver and test services.
        uow.cur.execute("SELECT 1 FROM executions WHERE task_id = %s AND spec->'purpose'->>'kind' = 'RESOLVE' "
                        "AND state = ANY(%s) LIMIT 1", (task["id"], list(ACTIVE)))
        if uow.cur.fetchone() is not None:
            return None
        lease = self.leases.get(uow, task["id"], lock=True)
        if lease is None:
            return None
        uow.cur.execute("SELECT 1 FROM executions WHERE task_id = %s AND role = 'ORCHESTRATOR' AND state = ANY(%s)",
                        (task["id"], list(ACTIVE)))
        if uow.cur.fetchone() is not None:
            return None
        uow.cur.execute("SELECT 1 FROM pending_launches WHERE task_id = %s AND kind = 'STEP'", (task["id"],))
        if uow.cur.fetchone() is not None:
            return None
        if self._held(uow, lease["provider"]) and OTHER[lease["provider"]] in self._available(uow):
            # Its orchestrator is out of credit or paused and the other agent is not: lead with the other one now
            # instead of waiting (or failing first).
            recovery.checkpoint(uow, task, f"failover from {lease['provider']}")
            epoch = self.leases.acquire(uow, task["id"], OTHER[lease["provider"]])
            self._event(uow, task, "FAILOVER_COMPLETED", f"orchestration moved to {OTHER[lease['provider']]} (epoch {epoch}): "
                        f"{lease['provider']} is unavailable", {"from": lease["provider"], "to": OTHER[lease["provider"]], "epoch": epoch})
            lease = self.leases.get(uow, task["id"], lock=True)
            assert lease is not None
        uow.cur.execute("SELECT coalesce(max(seq) FILTER (WHERE type = 'PLAN_VERSIONED'), 0) > "
                        "coalesce(max(seq) FILTER (WHERE type = 'REQUIREMENTS_REVISED'), 0) AS current "
                        "FROM events WHERE task_id = %s", (task["id"],))
        plan_current = bool(uow.cur.fetchone()["current"])  # type: ignore[index]  # no revision waits to be planned
        if task["state"] == S.PLANNING and task["current_plan_version"] and plan_current:
            subtasks = self._subtasks(uow, task)
            if (subtasks and all(x["state"] in ("ACCEPTED", "INTEGRATED", "CANCELLED") for x in subtasks)
                    and not self._gate_failed_since_acceptance(uow, task)):
                # Back from a retry or resume with the whole plan accepted: nothing to decide, integrate it. The step
                # request is consumed here; a failed integration asks for a step itself (_input).
                self._event(uow, task, "INTEGRATION_REQUESTED", "every subtask of the plan is accepted; integrating without a step")
                uow.cur.execute("UPDATE tasks SET step_requested = false, orchestrator_cursor_seq = "
                                "(SELECT coalesce(max(seq), 0) FROM events WHERE task_id = %s) WHERE id = %s", (task["id"], task["id"]))
                self._integrate_if_ready(uow, self._task(uow, task["id"]))
                return None
        uow.cur.execute("SELECT coalesce(max(seq), 0) AS seq FROM events WHERE task_id = %s", (task["id"],))
        cursor = int(uow.cur.fetchone()["seq"])  # type: ignore[index]
        uow.cur.execute("UPDATE tasks SET step_requested = false WHERE id = %s", (task["id"],))
        request = {"role": "ORCHESTRATOR", "provider": lease["provider"], "prompt": self.context_bundle(uow, task),
                   "result_schema": "orchestrator-step", "capabilities": {"project_read": True, "egress": "ALLOWLIST"},
                   "max_turns": 40, "resource_profile": "LIGHT",  # reads and plans only: 2 GB, not a developer's 4
                   "timeout_minutes": int(self.ctx.platform["scheduler"].get("orchestrator_step_minutes", STEP_TIMEOUT_MINUTES)), "lease_epoch": int(lease["epoch"]),
                   "purpose": {"orchestrator_step": True, "fenced": True, "epoch": int(lease["epoch"]), "cursor": cursor,
                               "retry": int(task["orchestrator_failures"]) > 0}}
        return self.launch(uow, task, "STEP", request)

    def context_bundle(self, uow: UnitOfWork, task: Row) -> str:
        """Everything the orchestrator needs for one step, from durable state (section 47); bounded size."""
        lines = ["UI rule: any frontend or UI task requires REQUEST_UI_DESIGN after SET_REQUIREMENTS and SET_PLAN. "
                 "The platform creates the design in headless pen.dev, delivers desktop/mobile images and waits for human approval. "
                 "Never implement UI in research or bypass visual approval. Missing pen.dev authentication is BLOCKED. "
                 "After rejection, request a revised UI design using the person's feedback. After approval, REQUEST_EXECUTION. "
                 "Explicitly use REQUEST_UI_DESIGN for UI work even when filenames or request wording are ambiguous.",
                 f"# Orchestrator step: task {task['key']}", "", f"Current task state: {task['state']} (events below are history; "
                 "this state is authoritative).", "",
                 "You lead this task. Return actions; the platform validates and executes them and enforces policy, budgets,",
                 "and approvals. The platform automatically runs cross-review by the other provider after each developer",
                 "execution, fix cycles, integration, verification, integration reviews, and the Quality Gate: do not ask for",
                 "those. Never plan subtasks to rebase, merge, or resolve conflicts with the target branch: integrating onto the",
                 "current target (GitHub's, for GitHub projects) and conflict resolution in a prepared clone are the platform's",
                 "job — when every subtask is accepted, use SUBMIT_FOR_QUALITY_GATE, also after a merge was refused for a moved",
                 "target. Plan small, independent subtasks with accurate `files`; request DEVELOPER executions only for READY",
                 "subtasks; use WAIT when nothing needs deciding. Every subtask kind, TEST_AUTHORING included, runs with role DEVELOPER. Record assumptions instead of guessing silently; HIGH or",
                 "irreversible ambiguity needs RECORD_ASSUMPTION with level HIGH (a human decides).",
                 "Follow the project's own rules (AGENTS.md, CLAUDE.md in the project files). When they require tests with every",
                 "feature, each IMPLEMENT subtask writes and runs its own tests: never tell a developer not to write or touch tests,",
                 "and use TEST_AUTHORING subtasks only for extra coverage. An assignment that contradicts the project's rules makes",
                 "the developer stop (BLOCKED).",
                 "Subtasks that edit the same shared files (an Odoo module's __manifest__.py, models/__init__.py, security CSV,",
                 "menus, README) must not run in parallel: chain them with depends_on, or group them into one subtask.",
                 "Accepted subtask work lives in its workspace until integration, so the mounted main branch does not show it:",
                 "that is normal. Start READY subtasks with REQUEST_EXECUTION; the platform prepares each one's base from the",
                 "accepted work it depends on, and when those dependencies conflict its developer reconciles them first.", "",
                 "## Request", "", self.reviews._request_text(uow, task).strip(), "",
                 "## Project files", "", f"The tracked files of the project's main branch are mounted read-only at /projects/{self._slug(uow, task)} "
                 "(no Git metadata; files the project ignores, such as local secrets, are not there). Read it (structure, code, tests, conventions) before writing requirements or a plan; give each subtask "
                 "accurate `files`.", ""]
        uow.cur.execute("SELECT data FROM events WHERE task_id = %s AND type = 'TASK_REPAIR_REQUESTED' ORDER BY seq DESC LIMIT 1",
                        (task["id"],))
        repair = uow.cur.fetchone()
        if repair:
            lines += ["## Recovery requested by the person", "", json.dumps(repair["data"], default=str),
                      "Diagnose this recorded blockage using the current state and rejected actions below. "
                      "Preserve accepted work. Use REJECT_SUBTASK with concrete guidance before restarting accepted or blocked work. "
                      "If all work is accepted, SUBMIT_FOR_QUALITY_GATE reintegrates it, including from FIX_REQUIRED. "
                      "Do not repeat an unchanged rejected action. If credentials, approval or budget need the person, "
                      "report the exact dependency and stop; do not bypass it.", ""]
        if task.get("delivery_mode") == "FEATURE":
            from .delivery import PLANNING_INSTRUCTIONS
            lines = [line.replace("Plan small, independent subtasks", "Plan one complete implementation assignment") for line in lines]
            lines += ["## Feature delivery mode", "", PLANNING_INSTRUCTIONS, ""]
        uow.cur.execute("SELECT name FROM task_attachments WHERE task_id = %s ORDER BY position", (task["id"],))
        attached = [r["name"] for r in uow.cur.fetchall()]
        if attached:
            lines += ["## Attachments", "", f"The person attached {len(attached)} file(s): {', '.join(attached)} (listed with "
                      "their paths below the assignment). Developers and reviewers of this task receive the same files: name the "
                      "ones each subtask should follow in its description.", ""]
        if task["current_requirements_version"]:
            uow.cur.execute("SELECT a.path FROM requirement_versions r JOIN artifacts a ON a.id = r.artifact_id "
                            "WHERE r.task_id = %s ORDER BY r.version DESC LIMIT 1", (task["id"],))
            row = uow.cur.fetchone()
            text = self.ctx.artifacts.read(row["path"]).decode("utf-8", "replace") if row else ""
            lines += [f"## Requirements (version {task['current_requirements_version']})", "", (text if task.get("delivery_mode") == "FEATURE" else text[:5000]), ""]
        else:
            lines += ["## Requirements", "", "None yet: start with SET_REQUIREMENTS, then SET_PLAN.", ""]
        # The person's answers, in full and outside the requirements' cut above (docs/design/clarifications.md).
        episode = self._episode(uow, task)
        uow.cur.execute("SELECT questions, answers, episode FROM clarifications WHERE task_id = %s AND state = 'ANSWERED' "
                        "ORDER BY asked_at", (task["id"],))
        answered = uow.cur.fetchall()

        def answer_lines(rounds: list[Row]) -> list[str]:
            return [f"- {q['text']} — {((r['answers'] or {}).get(q['id']) or {}).get('label') or ((r['answers'] or {}).get(q['id']) or {}).get('text') or '(no answer)'}"
                    for r in rounds for q in r["questions"]]
        current = [r for r in answered if r["episode"] == episode]
        earlier = [r for r in answered if r["episode"] != episode]
        if current:
            lines += ["## Clarifications answered by the person (authoritative: plan with them)", "", *answer_lines(current), ""]
        if earlier:
            lines += ["## Earlier answers (before the person revised the request: the revision takes precedence)", "",
                      *answer_lines(earlier), ""]
        if task["current_plan_version"] and self._supervised(uow, task) and not (
                task.get("plan_approval_state") == "APPROVED" and task.get("plan_approval_version") == task["current_plan_version"]) \
                and task.get("plan_approval_state") != "PENDING":
            lines += ["## Plan approval", "", "The current plan is not approved for the current requirements: submit SET_PLAN (the same "
                      "plan if it still fits) to ask the person; no subtask starts before they approve it.", ""]
        if task["state"] == S.PLANNING:
            # T-15: "discard only when the offer actually requires it, in any wording" never converged; T-18's closed
            # list with tables of cases passed its first review.
            lines += ["## Closed acceptance criteria", "",
                      "Every acceptance criterion must be checkable by a finite set of cases. When a requirement admits "
                      "unbounded inputs or wording (text matching, heuristics, 'any phrasing', 'exact behaviour'), write "
                      "into SET_REQUIREMENTS an explicit list of what is in scope and a table of cases that must and must "
                      "not pass, or ask the person with ASK_QUESTIONS. Reviews judge the work against those tables: a "
                      "case outside them is a follow-up, not a defect.", ""]
            left = self._rounds_left(uow, task)
            lines += ["## Questions for the person", "",
                      ("Before SET_PLAN you may ask ONE round of ASK_QUESTIONS (1 to 5 questions), and only when an answer would "
                       "change what is built or how it is tested. Never ask what the request, the attachments, or the repository "
                       "already answer. Each question: 2 to 4 short options with exactly one recommended, a `why` saying what "
                       "the answer changes, and allow_other when a free answer makes sense. Return ASK_QUESTIONS alone in that "
                       "step: the task waits for the answers. If nothing is ambiguous, plan directly."
                       if left > 0 else "No more questions in this planning episode: plan with what you know; record "
                       "assumptions (RECORD_ASSUMPTION) for anything still unclear."), ""]
        uow.cur.execute("SELECT level, assumption, status FROM assumptions WHERE task_id = %s ORDER BY created_at", (task["id"],))
        assumptions = uow.cur.fetchall()
        if assumptions:
            lines += ["## Assumptions", ""] + [f"- [{a['level']}, {a['status']}] {a['assumption'][:300]}" for a in assumptions] + [""]
        subtasks = self._subtasks(uow, task)
        if subtasks:
            lines += ["## Plan (refer to subtasks by their own key, the first word; keep these keys in a revised plan)", ""]
            for s in subtasks:
                uow.cur.execute("SELECT key FROM subtasks WHERE id IN (SELECT depends_on_subtask_id FROM subtask_dependencies "
                                "WHERE subtask_id = %s)", (s["id"],))
                deps = [d["key"] for d in uow.cur.fetchall()]
                lines.append(f"- {s['local_key']} [{s['key']}] {s['state']} {s['kind']} risk {s['risk']}"
                             f"{' dev ' + s['developer_provider'] if s['developer_provider'] else ''}"
                             f"{' deps ' + ','.join(deps) if deps else ''}: {s['title']}"
                             f"{' — ' + s['state_reason'] if s['state_reason'] else ''}")
            lines.append("")
            blocked = [s for s in subtasks if s["state"] == "BLOCKED"]
            if blocked:
                lines += ["## Blocked subtasks: how to continue", "",
                          f"Blocked: {', '.join(s['local_key'] for s in blocked)}. A blocked subtask never runs again on its own, and "
                          "resubmitting an unchanged plan does nothing (it is refused). Choose one, per subtask:",
                          "- SET_PLAN with that subtask's description (or title) revised so it resolves the reason: it becomes ready "
                          "for a new attempt (a supervised plan asks the person first);",
                          "- REJECT_SUBTASK with `text` = the guidance that resolves it: it goes to FIX_REQUIRED, then REQUEST_EXECUTION;",
                          "- REPORT_BLOCKED when only the person can resolve it.", ""]
            for s in subtasks:
                last = self._last_subtask_review(uow, s) if s["state"] in ("BLOCKED", "FIX_REQUIRED") else None
                if last is not None and not self._approving(last):
                    # Base REJECT_SUBTASK guidance on these, not only on the gate's (T-15); the fix run receives them too.
                    lines += [f"## Latest review of {s['local_key']} [{s['key']}] (its fix run receives these findings)", "",
                              *self._review_feedback(uow, last, limit=15).splitlines()[1:], ""]
        if task["state"] in (S.FIX_REQUIRED, S.RUNNING, S.PLANNING):
            # The gate's reasons stay in view until the fixes pass a new evaluation: the event that announced them is
            # read once, and a step that could not act on it (an assumption made the task wait) would lose them (T-6).
            # PLANNING too: a task blocked after a failed gate and retried by the person resumes there (T-13).
            uow.cur.execute("SELECT * FROM quality_gate_evaluations WHERE task_id = %s "
                            "ORDER BY evaluated_at DESC LIMIT 1", (task["id"],))
            evaluation = uow.cur.fetchone()
            if evaluation is not None and evaluation["outcome"] == "FAIL":
                # APPROVAL_REQUIRED counts too: a rejected gate exception leaves the task FIX_REQUIRED with it.
                failing = [f"- {r['name']}: {r['detail']}" for r in evaluation["requirements"]
                           if r.get("status") in ("FAIL", "APPROVAL_REQUIRED")]
                lines += ["## What the last Quality Gate evaluation requires", "", *[f[:1500] for f in failing], ""]
                findings = self._gate_findings(uow, task, evaluation)
                if findings:  # the gate counts them; the fix needs their text (T-13)
                    lines += ["Its open blocking findings (a fix run of a FIX_REQUIRED subtask receives this list too):", "",
                              *findings, ""]
                if subtasks and all(x["state"] in ("ACCEPTED", "INTEGRATED", "CANCELLED") for x in subtasks):
                    lines += ["Every subtask is accepted, so starting them again does nothing. If the accepted work fixes the findings, use SUBMIT_FOR_QUALITY_GATE for fresh verification. Otherwise add new subtasks (new keys) with "
                              "SET_PLAN that fix these points, then REQUEST_EXECUTION; or REJECT_SUBTASK one whose work must "
                              "change.", ""]
        uow.cur.execute("SELECT type, summary FROM events WHERE task_id = %s AND seq > %s AND type NOT IN "
                        "('GRANT_ISSUED', 'GRANT_REVOKED', 'WORKER_CREATED', 'AGENT_ASSIGNED') "
                        "ORDER BY seq DESC LIMIT 40", (task["id"], task["orchestrator_cursor_seq"]))
        recent = list(reversed(uow.cur.fetchall()))
        if recent:
            lines += ["## Since your last step", ""] + [f"- {e['type']}: {e['summary'][:240]}" for e in recent] + [""]
        uow.cur.execute("SELECT type, reason, payload FROM orchestrator_actions WHERE task_id = %s AND outcome = 'REJECTED' "
                        "AND created_at > now() - interval '1 day' ORDER BY created_at DESC LIMIT 10", (task["id"],))
        rejected = uow.cur.fetchall()
        if rejected:
            lines += ["## Your rejected actions (fix and retry if still needed)", ""] + \
                     [f"- {r['type']}: {r['reason']}" + _deferred(r) for r in rejected] + [""]
        budget = budgets.state(uow, task)
        if budget:
            lines += ["## Budget", "", f"state {budget['state']}; consumed {json.dumps(budget['consumed'])}; "
                      f"limits {json.dumps(budget['limits'])}" + ("; work efficiently" if budget["state"] == "OPTIMIZE" else ""), ""]
        uow.cur.execute("SELECT category, trust, title, body FROM knowledge_items WHERE project_id = %s AND trust IN "
                        "('CONFIRMED', 'OBSERVED') ORDER BY updated_at DESC LIMIT 10", (task["project_id"],))
        knowledge = uow.cur.fetchall()
        if knowledge:
            lines += ["## Project knowledge", ""] + [f"- [{k['category']}, {k['trust']}] {k['title']}: {k['body'][:200]}"
                                                     for k in knowledge] + [""]
        design_required = self.ui_designs.required(uow, task)
        design = self.ui_designs.current(uow, task)
        if not design_required:
            lines.insert(0, 'No UI design is required for the current scope. Start READY implementation subtasks with '
                         'REQUEST_EXECUTION. Do not request design images for backend-only work.')
        elif design:
            lines.insert(0, f"UI design v{design['version']}: {design['state']}; "
                         f"current requirements: {bool(self.ui_designs.matches(design, task))}. "
                         + (f"Feedback: {design['feedback']}" if design.get('feedback') else ''))
            lines.insert(1, "Design files are delivered by the platform as attachments, not necessarily tracked on main. "
                         "Do not change requirements merely to record an approval or repair artifact delivery. "
                         "Only the current design state above establishes visual approval; earlier versions and events "
                         "do not approve a newer requirements version.")
        return "\n".join(lines)[:20000]

    def _on_agent_result(self, uow: UnitOfWork, execution: Row, result: Any) -> None:
        purpose = (execution["spec"] or {}).get("purpose") or {}
        if not purpose.get("orchestrator_step"):
            return
        task = self._task(uow, execution["task_id"])
        lease = self.leases.get(uow, task["id"], lock=True)
        actions = (result.structured or {}).get("actions") or [] if result.ok else []
        if lease is None or int(lease["epoch"]) != int(purpose["epoch"]):
            for seq, action in enumerate(actions[:MAX_ACTIONS]):
                self._record_action(uow, task, execution, purpose["epoch"], seq, action, "REJECTED", "stale lease epoch")
            return
        if not result.ok:
            return  # handled in _on_execution_finished
        if S(task["state"]) not in STEP_STATES:  # paused or waiting meanwhile: decide again when it resumes
            for seq, action in enumerate(actions[:MAX_ACTIONS]):
                self._record_action(uow, task, execution, purpose["epoch"], seq, action, "REJECTED", f"task is {task['state']}")
            uow.cur.execute("UPDATE tasks SET step_requested = true WHERE id = %s", (task["id"],))
            return
        uow.cur.execute("UPDATE tasks SET orchestrator_cursor_seq = GREATEST(orchestrator_cursor_seq, %s) "
                        "WHERE id = %s", (purpose["cursor"], task["id"]))
        self._event(uow, task, "ORCHESTRATOR_STEP", (result.structured or {}).get("summary", "")[:300] or "step completed",
                    {"execution_id": str(execution["id"]), "actions": [a.get("type") for a in actions[:MAX_ACTIONS]]})
        rejected = False
        plan_refused: str | None = None  # why this step's SET_PLAN was rejected
        started = False  # work this step set in motion (integration, executions)
        for seq, action in enumerate(actions[:MAX_ACTIONS]):
            task = self._task(uow, task["id"])
            try:
                if S(task["state"]) not in STEP_STATES:
                    # An earlier action of this step made the task wait for a person (questions, a supervised plan).
                    raise ValueError(f"task is {task['state']}: waiting for the person")
                if action.get("type") == "REPORT_BLOCKED" and started:
                    # A block "in case it fails" would cancel the work just started; report it if that work fails.
                    raise ValueError("this step already started work; report blocked only if that work fails")
                with uow.cur.connection.transaction():
                    reason = self._apply(uow, task, int(purpose["epoch"]), action)
                outcome = "ACCEPTED"
                started = started or (action.get("type") in ("SUBMIT_FOR_QUALITY_GATE", "REQUEST_EXECUTION") and reason is not None)
            except (ApiError, ValueError) as exc:
                outcome, reason = "REJECTED", str(getattr(exc, "message", exc))[:300]
                if plan_refused and reason.startswith("unknown subtask"):
                    # Most "unknown subtask" refusals followed a refused SET_PLAN in the same step that would have created
                    # the key (T-7, T-9, T-10): name that cause, or the orchestrator keeps inventing keys.
                    reason = f"{reason}: this step's SET_PLAN was rejected ({plan_refused[:160]}); fix the plan first"[:300]
                if action.get("type") == "SET_PLAN":
                    plan_refused = reason
            self._record_action(uow, task, execution, purpose["epoch"], seq, action, outcome, reason)
            rejected = rejected or outcome == "REJECTED"
        self._after_step(uow, task["id"], rejected)
        recovery.checkpoint(uow, self._task(uow, task["id"]), "orchestrator step applied")

    def _integration_due(self, uow: UnitOfWork, task: Row) -> bool:
        """All subtasks accepted on a RUNNING task: integration starts after this transaction commits."""
        subtasks = self._subtasks(uow, task)
        return task["state"] == S.RUNNING and bool(subtasks) and all(
            s["state"] in ("ACCEPTED", "INTEGRATED", "CANCELLED") for s in subtasks)

    def _after_step(self, uow: UnitOfWork, task_id: UUID, rejected: bool) -> None:
        """A step whose actions were rejected and that left nothing running would stall the task: decide again
        with the rejections as feedback, a bounded number of times (they count as orchestrator failures)."""
        task = self._task(uow, task_id)
        if S(task["state"]) not in STEP_STATES or self._integration_due(uow, task):
            uow.cur.execute("UPDATE tasks SET orchestrator_failures = 0 WHERE id = %s", (task_id,))
            return
        if self._in_flight(uow, task):
            uow.cur.execute("UPDATE tasks SET orchestrator_failures = 0 WHERE id = %s", (task_id,))
            return  # something is in flight; its result will trigger the next step
        self._event(uow, task, "STEP_STALLED", "your last step left nothing running" + (" (some actions were rejected)" if rejected
                    else "") + ": start READY and FIX_REQUIRED subtasks with REQUEST_EXECUTION (a subtask sent back with REJECT_SUBTASK "
                    "needs it too), fix the plan, or REPORT_BLOCKED")
        uow.cur.execute("UPDATE tasks SET orchestrator_failures = orchestrator_failures + 1 WHERE id = %s "
                        "RETURNING orchestrator_failures", (task["id"],))
        failures = int(uow.cur.fetchone()["orchestrator_failures"])  # type: ignore[index]
        if rejected and failures == 2 and failures < MAX_STEP_FAILURES:
            # The person hears it before the task blocks: two refused steps in a row rarely fix themselves.
            uow.cur.execute("SELECT type, reason FROM orchestrator_actions WHERE task_id = %s AND outcome = 'REJECTED' "
                            "ORDER BY created_at DESC LIMIT 1", (task_id,))
            last = uow.cur.fetchone()
            self._event(uow, task, "ORCHESTRATOR_REJECTED_REPEATEDLY",
                        f"{task['key']}: 2 orchestrator steps in a row were refused and left nothing running"
                        + (f"; last: {last['type']}: {last['reason']}" if last else ""), {"failures": failures})
        if failures >= MAX_STEP_FAILURES:
            self._move(uow, task, S.BLOCKED, reason=f"{failures} orchestrator steps in a row left nothing running")
        else:
            uow.cur.execute("UPDATE tasks SET step_requested = true WHERE id = %s", (task["id"],))

    def _in_flight(self, uow: UnitOfWork, task: Row) -> bool:
        """Work besides the orchestrator's own step is running or waiting to launch: its result triggers the next step."""
        uow.cur.execute("SELECT 1 FROM executions WHERE task_id = %s AND state = ANY(%s) AND role <> 'ORCHESTRATOR' "
                        "UNION ALL SELECT 1 FROM pending_launches WHERE task_id = %s UNION ALL "
                        "SELECT 1 FROM verifications WHERE task_id = %s AND state IN ('PREPARING', 'RUNNING') LIMIT 1",
                        (task["id"], list(ACTIVE), task["id"], task["id"]))
        return uow.cur.fetchone() is not None

    def _record_action(self, uow: UnitOfWork, task: Row, execution: Row, epoch: int, seq: int, action: dict[str, Any],
                       outcome: str, reason: str | None) -> None:
        payload = {k: v for k, v in action.items() if v not in (None, [], "")}
        if isinstance(payload.get("prompt"), str):
            payload["prompt"] = payload["prompt"][:2000]
        uow.cur.execute("INSERT INTO orchestrator_actions (id, task_id, execution_id, lease_epoch, seq, type, payload, outcome, reason) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (uuid7(), task["id"], execution["id"], epoch, seq, str(action.get("type"))[:40], jsonb(payload), outcome, reason))

    # ------------------------------------------------------------- actions

    def _apply(self, uow: UnitOfWork, task: Row, epoch: int, action: dict[str, Any]) -> str | None:
        kind = action.get("type")
        if kind == "WAIT":
            return None
        if kind == "SET_REQUIREMENTS":
            return self._set_requirements(uow, task, action.get("text") or "", source="ORCHESTRATOR", reason="orchestrator")
        if kind == "RECORD_ASSUMPTION":
            return self._record_assumption(uow, task, action)
        if kind == "ASK_QUESTIONS":
            return self._ask_questions(uow, task, action.get("questions") or [])
        if kind == "SET_PLAN":
            return self._set_plan(uow, task, action.get("subtasks") or [], document=action.get("text"))
        if kind == "REQUEST_UI_DESIGN":
            return self._request_ui_design(uow, task, epoch)
        if kind == "REQUEST_EXECUTION":
            return self._request_execution(uow, task, epoch, action)
        if kind == "ACCEPT_SUBTASK":
            subtask = self._subtask(uow, task, action.get("subtask"))
            if subtask is not None and subtask["kind"] == "RESEARCH" and subtask["state"] in ("FIX_REQUIRED", "IN_REVIEW"):
                uow.cur.execute("SELECT 1 FROM executions WHERE subtask_id = %s AND state = 'SUCCEEDED' "
                                "AND result->>'status' = 'completed'", (subtask["id"],))
                if uow.cur.fetchone() is None:
                    raise Conflict(f"{subtask['key']} has no completed research to accept")
                self._accept_research(uow, task, subtask)
                return "research accepted"
            if subtask is None or subtask["state"] != "ACCEPTED":
                raise Conflict("subtasks are accepted by an approving cross-review, not by the orchestrator")
            return "already accepted"
        if kind == "REJECT_SUBTASK":
            subtask = self._subtask(uow, task, action.get("subtask"))
            if subtask is None or subtask["state"] not in ("ACCEPTED", "IN_REVIEW", "BLOCKED", "FIX_REQUIRED"):
                raise Conflict("unknown subtask or not in a state that can be rejected")
            self._set_subtask(uow, subtask, "FIX_REQUIRED", (action.get("text") or "rejected by the orchestrator")[:300])
            return None
        if kind == "REQUEST_APPROVAL":
            config = self._config(uow, task)
            # One open request per task and action: an earlier request the person already approved was applied
            # when decided (the task resumed); record it as used. One still waiting is the person's to answer first.
            uow.cur.execute("SELECT * FROM approvals WHERE task_id = %s AND action = 'SCOPE_EXPANSION' "
                            "AND state IN ('PENDING', 'APPROVED') FOR UPDATE", (task["id"],))
            for open_approval in uow.cur.fetchall():
                if open_approval["state"] == "APPROVED" and (open_approval["subject"] or {}).get("kind") == "orchestrator_request":
                    self.approvals.mark_applied(uow, open_approval)
                else:
                    raise Conflict(f"approval #{open_approval['number']} for this task is still open; wait for it")
            self.approvals.request(uow, action=ApprovalAction.SCOPE_EXPANSION, project_id=task["project_id"], task_id=task["id"],
                                   subject={"kind": "orchestrator_request", "text": (action.get("text") or "")[:2000]},
                                   config_hash=config["_hash"], summary=f"{task['key']}: {(action.get('text') or '')[:200]}",
                                   requested_by="orchestrator", risk=Risk.HIGH, from_task_state=task["state"])
            self._move(uow, task, S.APPROVAL_REQUIRED, reason="the orchestrator asked for an approval")
            return None
        if kind == "PROPOSE_KNOWLEDGE":
            text = (action.get("text") or "").strip()
            if not text or action.get("category") is None:
                raise ValueError("knowledge needs text and a category")
            title, _, body = text.partition("\n")
            uow.cur.execute("INSERT INTO knowledge_items (id, project_id, category, trust, title, body, provenance, anchors) "
                            "VALUES (%s, %s, %s, 'HYPOTHESIS', %s, %s, %s, %s)",
                            (uuid7(), task["project_id"], action["category"], title[:200], (body or title)[:2000],
                             jsonb({"task": task["key"], "source": "orchestrator"}), list(action.get("anchors") or [])[:20]))
            return None
        if kind == "SUBMIT_FOR_QUALITY_GATE":
            return self._integrate_if_ready(uow, task, explicit=True)
        if kind == "REPORT_BLOCKED":
            if self._in_flight(uow, task):
                # T-7 (perk-pass): a step decided on a budget the person had just raised blocked the task while the launch
                # that raise released was starting; its developer then finished "while the task was BLOCKED" and was lost.
                # Waits for capacity, quota or budget are the platform's to report (it pauses the task for budget itself).
                raise ValueError("work is running or waiting to launch for this task: its result triggers your next step; "
                                 "report blocked only if that work fails")
            ready = [x["local_key"] for x in self._subtasks(uow, task) if x["state"] == "READY"]
            if ready and not self._refused_since_retry(uow, task, "REQUEST_EXECUTION"):
                # T-50: blocked on a conflict the platform now reconciles, without ever asking to start the work.
                raise ValueError(f"{', '.join(ready)} {'is' if len(ready) == 1 else 'are'} READY: request the execution first. "
                                 "The platform prepares its base from the accepted work it depends on, reconciling conflicts "
                                 "between those dependencies through its developer; report blocked only if that request fails")
            if self._integration_pending(uow, task) and not self._tried_since_retry(uow, task, "SUBMIT_FOR_QUALITY_GATE"):
                # T-53: every subtask accepted, blocked on an integration conflict the platform resolves itself.
                raise ValueError("every subtask is ACCEPTED: use SUBMIT_FOR_QUALITY_GATE. Integrating onto the target and "
                                 "resolving its conflicts (through an agent, within the task's budget) is the platform's job; "
                                 "report blocked only if that submission does not get the task integrated")
            self._move(uow, task, S.BLOCKED, reason=(action.get("text") or "reported blocked by the orchestrator")[:300])
            return None
        raise ValueError(f"unknown action {kind!r}")

    def _refused_since_retry(self, uow: UnitOfWork, task: Row, action: str) -> bool:
        """Whether an action of this type was refused since the person last retried or resumed the task (or ever)."""
        return self._tried_since_retry(uow, task, action, outcome="REJECTED")

    def _tried_since_retry(self, uow: UnitOfWork, task: Row, action: str, *, outcome: str | None = None) -> bool:
        """Whether the orchestrator proposed this action (with this outcome) since the person last retried or resumed
        the task (or ever). A submission's integration runs after it is accepted, so its failure is not an outcome."""
        uow.cur.execute(
            "SELECT 1 FROM orchestrator_actions WHERE task_id = %s AND type = %s AND (%s::text IS NULL OR outcome = %s) "
            "AND created_at > coalesce((SELECT max(occurred_at) FROM events WHERE task_id = %s AND type = 'TASK_STATE_CHANGED' "
            "AND data->>'trigger' = 'USER'), '-infinity') LIMIT 1", (task["id"], action, outcome, outcome, task["id"]))
        return uow.cur.fetchone() is not None

    def _integration_pending(self, uow: UnitOfWork, task: Row) -> bool:
        """Every subtask is accepted and agent-assisted conflict resolutions remain: integration is still possible."""
        states = {x["state"] for x in self._subtasks(uow, task)}
        if "ACCEPTED" not in states or not states <= {"ACCEPTED", "INTEGRATED", "CANCELLED"}:
            return False
        uow.cur.execute("SELECT count(*) AS n FROM executions WHERE task_id = %s AND spec->'purpose'->>'kind' = 'RESOLVE' "
                        "AND (started_at IS NOT NULL OR state = ANY(%s))",
                        (task["id"], list(ACTIVE)))
        return int(uow.cur.fetchone()["n"]) < RESOLVE_ATTEMPTS  # type: ignore[index]

    def _set_requirements(self, uow: UnitOfWork, task: Row, text: str, *, source: str, reason: str) -> str:
        if not text.strip():
            raise ValueError("requirements text is empty")
        if len(text) > REQUIREMENTS_LIMIT:
            raise ValueError(f"requirements are longer than {REQUIREMENTS_LIMIT} characters")
        version = int(task["current_requirements_version"] or 0) + 1
        artifact = self.ctx.artifacts.write(uow.cur, project_id=task["project_id"], task_id=task["id"], kind="requirements",
                                            name=f"requirements-v{version}.md", content=text.encode(), media_type="text/markdown")
        uow.cur.execute("INSERT INTO requirement_versions (id, task_id, version, artifact_id, source, change_reason) "
                        "VALUES (%s, %s, %s, %s, %s, %s)", (uuid7(), task["id"], version, artifact.id, source, reason[:300]))
        uow.cur.execute("UPDATE tasks SET current_requirements_version = %s WHERE id = %s", (version, task["id"]))
        task['current_requirements_version'] = version
        self.ui_designs.required(uow, task, text)
        if task.get('ui_design_required'):
            uow.cur.execute("SELECT id FROM executions WHERE task_id = %s AND role = 'DEVELOPER' AND state = ANY(%s)",
                            (task['id'], list(ACTIVE)))
            for execution in uow.cur.fetchall():
                self.executions.stop(uow, execution['id'], actor='control-plane', reason='requirements changed; UI design approval must be renewed')
        self.approvals.invalidate_open(uow, project_id=task["project_id"], task_id=task["id"],
                                       action=ApprovalAction.UI_DESIGN, reason="requirements revised")
        self._event(uow, task, "REQUIREMENTS_VERSIONED", f"requirements version {version} ({source.lower()})", {"version": version})
        return f"version {version}"

    def _renew_assumption(self, uow: UnitOfWork, expired: Row, principal: Principal) -> Row:
        uow.cur.execute("SELECT id, status FROM assumptions WHERE approval_id = %s FOR UPDATE", (expired["id"],))
        assumption = uow.cur.fetchone()
        if assumption is None or assumption["status"] != "PENDING_APPROVAL":
            raise Conflict("this assumption is no longer open: it was resolved or the task was planned again")
        renewed = self.approvals.request(uow, action=ApprovalAction.ASSUMPTION, project_id=expired["project_id"],
                                         task_id=expired["task_id"], subject=expired["subject"], config_hash=expired["config_hash"],
                                         summary=expired["summary"], requested_by=principal.value, risk=Risk(expired["risk"]),
                                         from_task_state=expired["from_task_state"])
        uow.cur.execute("UPDATE assumptions SET approval_id = %s WHERE id = %s", (renewed["id"], assumption["id"]))
        return renewed

    def _record_assumption(self, uow: UnitOfWork, task: Row, action: dict[str, Any]) -> str | None:
        level, text = action.get("level") or "MEDIUM", (action.get("text") or "").strip()
        if not text:
            raise ValueError("assumption text is empty")
        needs_approval = level == "HIGH" or action.get("reversible") is False
        assumption_id = uuid7()
        approval_id = None
        if needs_approval:
            config = self._config(uow, task)
            approval = self.approvals.request(uow, action=ApprovalAction.ASSUMPTION, project_id=task["project_id"], task_id=task["id"],
                                              subject={"assumption": text[:2000], "level": level}, config_hash=config["_hash"],
                                              summary=f"{task['key']}: confirm assumption: {text[:200]}", requested_by="orchestrator",
                                              risk=Risk.HIGH, from_task_state=task["state"])
            approval_id = approval["id"]
        uow.cur.execute("INSERT INTO assumptions (id, task_id, level, assumption, reason, impact, reversible, status, approval_id) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (assumption_id, task["id"], level, text[:2000], "", None, action.get("reversible") is not False,
                         "PENDING_APPROVAL" if needs_approval else "RECORDED", approval_id))
        self._event(uow, task, "ASSUMPTION_RECORDED", f"[{level}] {text[:250]}", {"needs_approval": needs_approval})
        if needs_approval:
            self._move(uow, task, S.APPROVAL_REQUIRED, reason="a high-impact assumption needs a human decision")
        return None

    def _keep_feature_key(self, uow: UnitOfWork, task: Row, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """A FEATURE task has one implementation assignment, revised under its existing local key. A revision under a
        new key (T-11's orchestrator renamed `T11-notifications` to an invalid `wallet-notifications-v1` three times
        and was blocked) is the same assignment: it keeps the existing key, and references to it follow."""
        unfinished = [s for s in self._subtasks(uow, task)
                      if s["kind"] == "IMPLEMENT" and s["state"] not in ("ACCEPTED", "INTEGRATED", "CANCELLED")]
        implement = [i for i in items if i.get("kind", "IMPLEMENT") == "IMPLEMENT"]
        if len(unfinished) != 1 or len(implement) != 1:
            return items
        old, new = unfinished[0]["local_key"], str(implement[0].get("key") or "").strip()
        if new == old or any(str(i.get("key") or "").strip() == old for i in items):
            return items
        return [{**i, **({"key": old} if i is implement[0] else {}),
                 "depends_on": [old if d == new else d for d in (i.get("depends_on") or [])]} for i in items]

    def _set_plan(self, uow: UnitOfWork, task: Row, items: list[dict[str, Any]], *, document: str | None = None) -> str:
        if task.get("delivery_mode") == "FEATURE":
            from .delivery import validate_feature_plan
            validate_feature_plan(items, document)
        if not items:
            raise ValueError("a plan needs at least one subtask")
        self.ui_designs.required(uow, task, "\n".join(str(i.get('title', '')) + ' ' + str(i.get('description', '')) for i in items),
                                [p for i in items for p in (i.get('files') or [])])
        if task.get("delivery_mode") == "FEATURE":
            items = self._keep_feature_key(uow, task, items)
        keys = [str(i.get("key") or "").strip() for i in items]
        # Say which key and why: a bare "invalid keys" made T-6's orchestrator retry blindly until it was blocked.
        invalid = [k for k in keys if not re.match(r"^[A-Za-z0-9_-]{1,20}$", k)]
        duplicated = sorted({k for k in keys if keys.count(k) > 1})
        if invalid or duplicated:
            raise ValueError("subtask keys must be unique, 1 to 20 characters of letters, digits, _ or -"
                             + (f"; invalid: {', '.join(repr(k) for k in invalid)}" if invalid else "")
                             + (f"; repeated: {', '.join(duplicated)}" if duplicated else ""))
        if any(re.match(r"^T-[0-9]+-[0-9]+$", k) for k in keys):
            raise ValueError("subtask keys are your own short names (like 'api'); T-n-m keys are assigned by the platform")
        current = {s["local_key"]: s for s in self._subtasks(uow, task)}
        # The context shows each subtask as "local_key [T-n-m]": a dependency named by its platform key means that subtask
        # (T-10's plan depended on T-10-9 and was refused as unknown).
        platform_keys = {s["key"]: k for k, s in current.items()}
        items = [{**i, "depends_on": [platform_keys.get(d, d) for d in (i.get("depends_on") or [])]} for i in items]
        graph = {k: [d for d in (i.get("depends_on") or [])] for k, i in zip(keys, items, strict=True)}
        # Accepted subtasks a new plan leaves out stay in it (below), so new subtasks may build on them (T-6's fixes did).
        kept = {k for k, s in current.items() if k not in graph and s["state"] in ("ACCEPTED", "INTEGRATED")}
        for key, deps in graph.items():
            unknown = [d for d in deps if d not in graph and d not in kept]
            if unknown:
                raise ValueError(f"{key} depends on unknown subtasks {unknown}"
                                 + (f" (accepted subtasks you can depend on: {', '.join(sorted(kept))})" if kept else ""))
        kept_deps: dict[str, list[str]] = {}
        for k in kept:  # their existing dependencies stay too, so they count for cycles
            uow.cur.execute("SELECT x.local_key FROM subtask_dependencies d JOIN subtasks x ON x.id = d.depends_on_subtask_id "
                            "WHERE d.subtask_id = %s", (current[k]["id"],))
            kept_deps[k] = [r["local_key"] for r in uow.cur.fetchall()]
        _check_acyclic({**graph, **kept_deps})
        # Accepted subtasks a plan leaves out are kept either way: they do not make a resubmitted plan a new one.
        document_changed = False
        if document and task.get("delivery_mode") == "FEATURE" and task["current_plan_version"]:
            uow.cur.execute("SELECT a.sha256 FROM feature_plans p JOIN artifacts a ON a.id = p.document_artifact_id "
                            "WHERE p.task_id = %s AND p.version = %s", (task["id"], task["current_plan_version"]))
            previous_document = uow.cur.fetchone()
            document_changed = not previous_document or previous_document["sha256"] != hashlib.sha256(document.encode()).hexdigest()
        if task["current_plan_version"] and not document_changed and self._same_plan(uow, {k: v for k, v in current.items() if k not in kept}, keys, items, graph):
            # Only an approval that was cleared (a revision, a stale consumption) is asked for again: a rejected plan resent
            # unchanged is refused like any unchanged plan, so a rejection never comes back as the same question.
            if self._supervised(uow, task) and task.get("plan_approval_state") is None:
                # The same plan, whose approval no longer holds (the requirements were revised): ask again, same version.
                self.approvals.invalidate_open(uow, project_id=task["project_id"], task_id=task["id"], action=ApprovalAction.PLAN,
                                               reason="asked again")
                return self._request_plan_approval(uow, task, items, int(task["current_plan_version"]))
            blocked = [s["local_key"] for s in current.values() if s["state"] == "BLOCKED"]
            raise ValueError("the plan is unchanged, so nothing happens"
                             + (f"; {', '.join(blocked)} stays BLOCKED: revise its description in the plan, REJECT_SUBTASK it with "
                                "guidance, or REPORT_BLOCKED" if blocked else ""))
        churn = self._plan_churn(uow, task)
        if churn is not None:
            self._move(uow, task, S.BLOCKED, reason=churn)
            return churn
        busy = [s["key"] for s in current.values() if s["state"] in ("IN_PROGRESS", "IN_REVIEW") and s["local_key"] not in graph]
        if busy:
            raise Conflict(f"the new plan drops subtasks that are running ({', '.join(busy)}); revise them instead")
        new_keys = [k for k in keys if k not in current]
        expansion = self._expansion_limit(uow, task)
        if task["current_plan_version"] and expansion is not None and len(new_keys) > expansion:
            if not self._expansion_approved(uow, task, items, len(new_keys), expansion):
                return f"adds {len(new_keys)} subtasks (limit {expansion}): SCOPE_EXPANSION approval requested; resubmit this plan once approved"
        budgets.charge(uow, task, "subtasks", len(new_keys))
        version = int(task["current_plan_version"] or 0) + 1
        uow.cur.execute("SELECT count(*) AS n FROM subtasks WHERE task_id = %s", (task["id"],))
        counter = int(uow.cur.fetchone()["n"])  # type: ignore[index]
        mapping: dict[str, UUID] = {}
        for key, item in zip(keys, items, strict=True):
            existing = current.get(key)
            if existing is not None:
                title, description = item.get("title", existing["title"])[:200], (item.get("description") or existing["description"])[:8000]
                uow.cur.execute("SELECT x.local_key FROM subtask_dependencies d JOIN subtasks x ON x.id = d.depends_on_subtask_id "
                                "WHERE d.subtask_id = %s", (existing["id"],))
                rebased = sorted(r["local_key"] for r in uow.cur.fetchall()) != sorted(graph[key])
                if existing["state"] == "BLOCKED" and (title != existing["title"] or description != existing["description"] or rebased):
                    # A revised assignment is a new attempt: the subtask becomes ready again once its dependencies are met.
                    self._set_subtask(uow, existing, "PENDING", None)
                    if rebased:
                        # New dependencies mean a new starting point: the next attempt gets a fresh workspace on them. Reusing
                        # the old one kept T-7-7 (perk-pass) on the scaffold after its plan made it depend on the accepted
                        # work. Only then: a blocked developer's commits are never collected, so the stored head cannot tell
                        # an empty workspace from one with partial work worth keeping for a revised description.
                        self._retire_workspace(uow, existing)
                    self._event(uow, task, "SUBTASK_UNBLOCKED", f"{existing['key']}: its assignment changed in the new plan; ready for a new attempt")
                uow.cur.execute("UPDATE subtasks SET plan_version = %s, title = %s, description = %s, estimated_scope = %s, "
                                "risk = %s, preferred_provider = %s, updated_at = now() WHERE id = %s",
                                (version, item.get("title", existing["title"])[:200], (item.get("description") or existing["description"])[:8000],
                                 jsonb({"files": list(item.get("files") or [])[:100]}), item.get("risk") or existing["risk"],
                                 item.get("preferred_provider"), existing["id"]))
                uow.cur.execute("DELETE FROM subtask_dependencies WHERE subtask_id = %s", (existing["id"],))
                mapping[key] = existing["id"]
                continue
            counter += 1
            subtask_id = uuid7()
            uow.cur.execute(
                "INSERT INTO subtasks (id, task_id, key, local_key, plan_version, kind, title, description, state, estimated_scope, "
                "risk, preferred_provider) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'PENDING', %s, %s, %s)",
                (subtask_id, task["id"], f"{task['key']}-{counter}", key, version, item.get("kind") or "IMPLEMENT",
                 str(item.get("title") or key)[:200], str(item.get("description") or "")[:8000],
                 jsonb({"files": list(item.get("files") or [])[:100]}), item.get("risk") or "MEDIUM", item.get("preferred_provider")))
            mapping[key] = subtask_id
        mapping.update({k: current[k]["id"] for k in kept})
        for key, deps in graph.items():
            for dep in deps:
                uow.cur.execute("INSERT INTO subtask_dependencies (subtask_id, depends_on_subtask_id) VALUES (%s, %s)",
                                (mapping[key], mapping[dep]))
        for old_key, old in current.items():
            if old_key not in graph and old["state"] not in ("ACCEPTED", "INTEGRATED"):
                self._set_subtask(uow, old, "CANCELLED", "dropped from the plan")
                self._retire_workspace(uow, old)
            elif old_key not in graph:
                uow.cur.execute("UPDATE subtasks SET plan_version = %s WHERE id = %s", (version, old["id"]))
        uow.cur.execute("UPDATE tasks SET current_plan_version = %s WHERE id = %s", (version, task["id"]))
        self._refresh_ready(uow, task)
        artifact = self.ctx.artifacts.write(uow.cur, project_id=task["project_id"], task_id=task["id"], kind="plan",
                                            name=f"plan-v{version}.json", content=json.dumps(items, indent=2).encode()[:200_000],
                                            media_type="application/json")
        if document:
            artifact = self.ctx.artifacts.write(uow.cur, project_id=task["project_id"], task_id=task["id"],
                                                kind="plan", name=f"plan-v{version}.md",
                                                content=document.encode(), media_type="text/markdown")
            uow.cur.execute("INSERT INTO feature_plans (document_artifact_id, task_id, version) VALUES (%s, %s, %s)",
                            (artifact.id, task["id"], version))
        self._event(uow, task, "PLAN_VERSIONED", f"plan version {version}: {len(items)} subtask(s), {len(new_keys)} new",
                    {"version": version, "artifact": str(artifact.id)})
        task = self._task(uow, task["id"])  # the new plan version
        # Visual approval follows requirements/configuration (UIDesigns.matches), not implementation plan versions.
        # Invalidating only the approval here strands the unchanged PENDING design with an unusable decision.
        self.approvals.invalidate_open(uow, project_id=task["project_id"], task_id=task["id"], action=ApprovalAction.PLAN,
                                       reason="superseded by a new plan")
        if self._supervised(uow, task):
            return self._request_plan_approval(uow, task, items, version)
        uow.cur.execute("UPDATE tasks SET plan_approval_version = NULL, plan_approval_state = NULL WHERE id = %s", (task["id"],))
        if task["state"] == S.PLANNING:
            task = self._move(uow, task, S.QUEUED, reason="plan accepted")
        subtasks = self._subtasks(uow, task)
        if subtasks and all(x["state"] in ("ACCEPTED", "INTEGRATED", "CANCELLED") for x in subtasks) \
                and task["state"] in (S.QUEUED, S.RUNNING):
            # Nothing left to develop (for example a plan that dropped its last open subtask): integrate now.
            task = self._move(uow, task, S.RUNNING, reason="every subtask accepted; integrating")
            self._integrate_if_ready(uow, task)
        return f"version {version}"

    # ------------------------------------------------- clarifying questions and supervised plans

    def _planning(self, uow: UnitOfWork, task: Row) -> dict[str, Any]:
        return {"questions": True, "max_question_rounds": 1, "approve_plan": False, **(self._config(uow, task).get("planning") or {})}

    def _supervised(self, uow: UnitOfWork, task: Row) -> bool:
        return bool(task.get("approve_plan")) or bool(self._planning(uow, task)["approve_plan"])

    def _episode(self, uow: UnitOfWork, task: Row) -> int:
        """The person's requirements version that opened the current planning episode (0: the original request).
        Versions created from answers do not open a new one, so answering never re-arms another round."""
        uow.cur.execute("SELECT coalesce(max(version), 0) AS v FROM requirement_versions WHERE task_id = %s AND source = 'USER'",
                        (task["id"],))
        return int(uow.cur.fetchone()["v"])  # type: ignore[index]

    def _rounds_left(self, uow: UnitOfWork, task: Row) -> int:
        planning = self._planning(uow, task)
        if not planning["questions"]:
            return 0
        uow.cur.execute("SELECT count(*) AS n FROM clarifications WHERE task_id = %s AND episode = %s AND state <> 'CANCELLED'",
                        (task["id"], self._episode(uow, task)))
        return max(0, int(planning["max_question_rounds"]) - int(uow.cur.fetchone()["n"]))  # type: ignore[index]

    def _ask_questions(self, uow: UnitOfWork, task: Row, questions: list[dict[str, Any]]) -> str | None:
        if task["state"] != S.PLANNING:
            raise Conflict("questions are asked while planning, before the plan")
        if self._rounds_left(uow, task) <= 0:
            raise Conflict("no more questions in this planning episode: plan with what you know, recording assumptions")
        if not 1 <= len(questions) <= 5:
            raise ValueError("ask between 1 and 5 questions")
        clean = []
        for n, q in enumerate(questions, start=1):
            options = [o for o in (q.get("options") or []) if str(o.get("label") or "").strip()]
            if not str(q.get("text") or "").strip() or not 2 <= len(options) <= 4:
                raise ValueError(f"question {n} needs a text and 2 to 4 options")
            if sum(1 for o in options if o.get("recommended")) != 1:
                raise ValueError(f"question {n} must mark exactly one recommended option")
            clean.append({"id": f"q{n}", "text": str(q["text"]).strip()[:300], "why": str(q.get("why") or "").strip()[:300],
                          "allow_other": bool(q.get("allow_other")),
                          "options": [{"key": "abcd"[i], "label": str(o["label"]).strip()[:150], "recommended": bool(o.get("recommended"))}
                                      for i, o in enumerate(options)]})
        uow.cur.execute("INSERT INTO clarifications (id, task_id, episode, requirements_version, questions, state) "
                        "VALUES (%s, %s, %s, %s, %s, 'PENDING') RETURNING id, number",
                        (uuid7(), task["id"], self._episode(uow, task), task["current_requirements_version"], jsonb(clean)))
        row = uow.cur.fetchone()
        self._event(uow, task, "QUESTIONS_ASKED", f"{len(clean)} question(s) before planning; answer with #{row['number']}",  # type: ignore[index]
                    {"clarification_id": str(row["id"]), "number": int(row["number"])})  # type: ignore[index]
        self._move(uow, task, S.APPROVAL_REQUIRED, reason=f"waiting for your answers to {len(clean)} question(s)")
        return None

    def answer_questions(self, uow: UnitOfWork, task_key: str, reference: str, *, principal: Principal,
                         answers: dict[str, dict[str, str]] | None = None, use_recommended: bool = False) -> dict[str, Any]:
        """A person's answers (never an agent's, AD-10): stored structured, appended to the requirements as a new
        version, and the task goes back to planning in the same transaction."""
        if principal.value not in self.ctx.platform["platform"]["approvers"]:
            raise Forbidden(f"{principal.value} may not answer questions")
        task = self.tasks.get(uow, task_key, lock=True)
        number = reference.lstrip("#")
        uow.cur.execute("SELECT * FROM clarifications WHERE task_id = %s AND (id::text = %s OR number::text = %s) FOR UPDATE",
                        (task["id"], reference, number))
        round_ = uow.cur.fetchone()
        if round_ is None:
            raise NotFound("question round not found")
        if round_["state"] != "PENDING":
            raise Conflict(f"these questions are {round_['state'].lower()}")
        if task["state"] != S.APPROVAL_REQUIRED or task["resume_state"] != S.PLANNING:
            raise Conflict(f"{task_key} is {task['state']}, not waiting for these answers")
        if round_["requirements_version"] != task["current_requirements_version"]:
            raise Conflict("the requirements changed since these questions were asked")
        chosen: dict[str, dict[str, str]] = {}
        for q in round_["questions"]:
            given = {} if use_recommended else (answers or {}).get(q["id"]) or {}
            if not given:
                if not use_recommended:
                    raise BadRequest(f"{q['id']} has no answer (or answer with the recommended options)")
                option = next(o for o in q["options"] if o["recommended"])
                chosen[q["id"]] = {"option": option["key"], "label": option["label"]}
            elif given.get("option"):
                option = next((o for o in q["options"] if o["key"] == given["option"]), None)
                if option is None:
                    raise BadRequest(f"{q['id']} has no option {given['option']!r}")
                chosen[q["id"]] = {"option": option["key"], "label": option["label"]}
            elif given.get("text"):
                if not q["allow_other"]:
                    raise BadRequest(f"{q['id']} takes one of its options, not free text")
                chosen[q["id"]] = {"text": str(given["text"]).strip()[:1000]}
            else:
                raise BadRequest(f"{q['id']} needs an option or a text")
        lines = [f"## Clarifications (answered by {principal.value})", ""]
        for q in round_["questions"]:
            a = chosen[q["id"]]
            lines.append(f"- {q['text']} — {a.get('label') or a.get('text')}")
        version = None
        if task["current_requirements_version"]:
            base = self._requirements_text(uow, task)
            text = base.rstrip() + "\n\n" + "\n".join(lines) + "\n"
            if len(text) > REQUIREMENTS_LIMIT:
                raise Conflict("the requirements would exceed their size limit; revise the request to shorten them first")
            version = self._set_requirements(uow, task, text, source="CLARIFICATION", reason=f"answers from {principal.value}")
        uow.cur.execute("UPDATE clarifications SET state = 'ANSWERED', answers = %s, answered_by = %s, answered_at = now() "
                        "WHERE id = %s", (jsonb(chosen), principal.value, round_["id"]))
        task = self.tasks.transition(uow, self._task(uow, task["id"]), S.PLANNING, trigger=Trigger.APPROVAL, actor=principal.value,
                                     reason="questions answered")
        self._event(uow, task, "QUESTIONS_ANSWERED", f"{len(chosen)} answer(s) from {principal.value}", {"clarification_id": str(round_["id"])},
                    actor=principal.value)
        self._input(uow, task, "the person answered your questions: plan with the answers (see Clarifications)")
        return {"task": task_key, "number": int(round_["number"]), "answers": chosen, "requirements": version}

    def _requirements_text(self, uow: UnitOfWork, task: Row) -> str:
        uow.cur.execute("SELECT a.path FROM requirement_versions r JOIN artifacts a ON a.id = r.artifact_id "
                        "WHERE r.task_id = %s ORDER BY r.version DESC LIMIT 1", (task["id"],))
        row = uow.cur.fetchone()
        return self.ctx.artifacts.read(row["path"]).decode("utf-8", "replace") if row else ""

    def _requirements_digest(self, uow: UnitOfWork, task: Row) -> str:
        return hashlib.sha256(self._requirements_text(uow, task).encode()).hexdigest()

    def _plan_subject(self, uow: UnitOfWork, task: Row, version: int) -> dict[str, Any]:
        uow.cur.execute("SELECT s.local_key, s.title, s.kind, s.risk, s.preferred_provider, s.estimated_scope, "
                        "(SELECT array_agg(x.local_key ORDER BY x.local_key) FROM subtask_dependencies d JOIN subtasks x "
                        "ON x.id = d.depends_on_subtask_id WHERE d.subtask_id = s.id) AS depends_on "
                        "FROM subtasks s WHERE s.task_id = %s AND s.plan_version = %s AND s.state <> 'CANCELLED' ORDER BY s.key",
                        (task["id"], version))
        items = [{k: (list(v) if isinstance(v, list) else v) for k, v in r.items()} for r in uow.cur.fetchall()]
        document_metadata = {}
        if task.get("delivery_mode") == "FEATURE":
            uow.cur.execute("SELECT a.sha256 FROM feature_plans p JOIN artifacts a ON a.id = p.document_artifact_id "
                            "WHERE p.task_id = %s AND p.version = %s", (task["id"], version))
            document = uow.cur.fetchone()
            if document:
                document_metadata["plan_document_sha256"] = document["sha256"]
        return {"kind": "plan", "plan_version": version, **document_metadata,
                "plan_digest": hashlib.sha256(json.dumps(items, sort_keys=True, default=str).encode()).hexdigest(),
                "requirements_version": task["current_requirements_version"], "requirements_digest": self._requirements_digest(uow, task),
                "subtasks": items}

    def _request_plan_approval(self, uow: UnitOfWork, task: Row, items: list[dict[str, Any]], version: int) -> str:
        subject = self._plan_subject(uow, task, version)
        uow.cur.execute("UPDATE tasks SET plan_approval_version = %s, plan_approval_state = 'PENDING' WHERE id = %s", (version, task["id"]))
        # Developer launches queued under an earlier plan wait for this one's decision: they are dropped.
        uow.cur.execute("DELETE FROM pending_launches WHERE task_id = %s AND kind IN ('DEVELOP', 'FIX')", (task["id"],))
        self.approvals.request(uow, action=ApprovalAction.PLAN, project_id=task["project_id"], task_id=task["id"], subject=subject,
                               config_hash=self._config(uow, task)["_hash"], risk=Risk.MEDIUM, requested_by="orchestrator",
                               summary=f"{task['key']}: review plan v{version} ({len(subject['subtasks'])} subtask(s)) before work starts",
                               from_task_state=task["state"])
        if S(task["state"]) in STEP_STATES:
            self._move(uow, task, S.APPROVAL_REQUIRED, reason=f"plan v{version} waits for your approval")
        return f"version {version}: waiting for the person's approval"

    def _request_ui_design(self, uow: UnitOfWork, task: Row, epoch: int) -> str:
        if not task["current_plan_version"] or not task["current_requirements_version"]:
            raise Conflict("set requirements and a plan before requesting a UI design")
        self._check_plan_approved(uow, task)
        if not self.ui_designs.required(uow, task):
            return 'no UI design required for the current backend scope; request the READY implementation instead'
        design, created = self.ui_designs.prepare(uow, task)
        if not created:
            return f"UI design v{design['version']} is {design['state'].lower()}"
        config = self._config(uow, task)
        if not any(s['name'] == 'PEN_CLI_KEY' and s['environment'] in ('local', 'test') for s in config.get('secrets', [])):
            reason = "pen.dev needs PEN_CLI_KEY configured as a local/test project secret; frontend implementation is blocked"
            uow.cur.execute("UPDATE ui_designs SET state = 'FAILED', feedback = %s WHERE id = %s", (reason, design['id']))
            self._move(uow, task, S.BLOCKED, reason=reason)
            return reason
        provider = self._route(uow, task, 'RESEARCH')
        if provider is None:
            raise Conflict("no provider is available for UI design")
        from .ui_designs import DESIGN_INSTRUCTIONS, LANGUAGE_NAMES
        from .delivery import feature_context
        from .notify_text import language
        reviewer_language = LANGUAGE_NAMES[language(self.ctx.platform["platform"].get("notification_language"))]
        previous_feedback = ''
        uow.cur.execute("SELECT feedback FROM ui_designs WHERE task_id = %s AND feedback IS NOT NULL ORDER BY version DESC LIMIT 1",
                        (task['id'],))
        previous = uow.cur.fetchone()
        if previous:
            previous_feedback = "\n\nHuman feedback or previous failure: " + previous['feedback']
        prompt = (DESIGN_INSTRUCTIONS + f"Write the `## Summary for the reviewer` section in {reviewer_language}.\n"
                  + "\n\n" + feature_context(self.ctx, uow, task, self.reviews._request_text(uow, task), design_only=True)
                  + previous_feedback)
        self.launch(uow, task, 'UI_DESIGN', {"role": "DEVELOPER", "provider": provider, "prompt": prompt,
                    "capabilities": {"project_read": True, "egress": "STANDARD", "artifacts": "WRITE"},
                    "max_turns": UI_DESIGN_MAX_TURNS,
                    "secrets": ["PEN_CLI_KEY"], "env": {"NODE_USE_ENV_PROXY": "1"}, "lease_epoch": epoch,
                    "purpose": {"ui_design": str(design['id']), "kind": "UI_DESIGN", "fenced": True}})
        return f"UI design v{design['version']} requested; no frontend implementation before image approval"

    def _recover_design_assignment(self, uow: UnitOfWork, task: Row, design: Row, execution: Row, reason: str) -> bool:
        """One corrected design assignment per requirements/configuration, never an approval or budget bypass."""
        spec = execution.get('spec') or {}
        if execution.get('state') != 'SUCCEEDED' or (execution.get('result') or {}).get('status') != 'blocked':
            return False
        text = reason.lower()
        workspace_confusion = ('workspace' in text or 'checkout' in text or 'mount' in text) and (
            'read-only' in text or 'read only' in text or 'writable' in text)
        package_confusion = 'missing' in text and ('artifact' in text or 'design' in text) and spec.get('design_package_id')
        if not (workspace_confusion or package_confusion):
            return False
        # A cancelled/stale execution, missing key, export failure or genuine missing package is not repaired by retrying.
        lease = self.leases.get(uow, task['id'], lock=True)
        if not lease or int(lease['epoch']) != execution.get('lease_epoch'):
            return False
        if package_confusion:
            uow.cur.execute('SELECT * FROM ui_designs WHERE id = %s AND task_id = %s',
                            (spec['design_package_id'], task['id']))
            reference = uow.cur.fetchone()
            if not reference:
                return False
            try:
                self.ui_designs.package(uow, reference)
            except (ApiError, ValueError, OSError):
                return False
        uow.cur.execute("SELECT 1 FROM events WHERE task_id = %s AND type = 'UI_DESIGN_RECOVERY' "
                        "AND data->>'requirements_version' = %s AND data->>'config_id' = %s LIMIT 1",
                        (task['id'], str(design['requirements_version']), str(task['config_id'])))
        if uow.cur.fetchone():
            return False
        self._event(uow, task, 'UI_DESIGN_RECOVERY', 'retrying the design-only assignment with verified platform inputs',
                    {'requirements_version': design['requirements_version'], 'config_id': str(task['config_id']),
                     'failed_design_id': str(design['id'])})
        self._request_ui_design(uow, task, int(lease['epoch']))
        return True

    def _check_plan_approved(self, uow: UnitOfWork, task: Row) -> None:
        """A supervised task starts work only on a plan explicitly approved: missing approval state is not permission
        (a revision or a failed consumption clears it, and the plan must be approved again)."""
        if not task["current_plan_version"]:
            return
        approved = task.get("plan_approval_state") == "APPROVED" and task.get("plan_approval_version") == task["current_plan_version"]
        if not approved and (self._supervised(uow, task) or task.get("plan_approval_state") in ("PENDING", "REJECTED")):
            raise Conflict(f"plan v{task['current_plan_version']} is not approved; no subtask starts before it is")

    def _on_plan_decision(self, uow: UnitOfWork, approval: Row, approved: bool, principal: Principal) -> None:
        task = self._task(uow, approval["task_id"])
        uow.cur.execute("SELECT * FROM tasks WHERE id = %s FOR UPDATE", (task["id"],))
        task = uow.cur.fetchone()
        subject = approval["subject"] or {}
        current = task["plan_approval_state"] == "PENDING" and task["plan_approval_version"] == subject.get("plan_version") \
            and task["current_plan_version"] == subject.get("plan_version")
        if not current:
            return  # superseded meanwhile (a new plan or a revision); its own decision is requested
        resume = S(task["resume_state"]) if task["state"] == S.APPROVAL_REQUIRED and task["resume_state"] else None
        if not approved:
            uow.cur.execute("UPDATE tasks SET plan_approval_state = 'REJECTED' WHERE id = %s", (task["id"],))
            if resume is not None:
                task = self.tasks.transition(uow, task, resume, trigger=Trigger.APPROVAL, actor=principal.value,
                                             reason=f"plan v{subject.get('plan_version')} rejected")
            note = (approval.get("decision_note") or "").strip()
            self._input(uow, task, f"the person rejected plan v{subject.get('plan_version')}: write a new plan"
                        + (f". Their note: {note[:500]}" if note else ""))
            return
        if not self.approvals.consume(uow, approval, subject=self._plan_subject(uow, task, int(subject["plan_version"])),
                                      config_hash=self._config(uow, task)["_hash"]):
            uow.cur.execute("UPDATE tasks SET plan_approval_state = NULL, plan_approval_version = NULL WHERE id = %s", (task["id"],))
            if resume is not None:
                task = self.tasks.transition(uow, task, resume, trigger=Trigger.APPROVAL, actor=principal.value,
                                             reason="the plan or requirements changed after the approval was requested")
            self._input(uow, task, "the approved plan no longer matches the task: submit the plan again")
            return
        uow.cur.execute("UPDATE tasks SET plan_approval_state = 'APPROVED' WHERE id = %s", (task["id"],))
        if resume is not None:
            task = self.tasks.transition(uow, task, resume, trigger=Trigger.APPROVAL, actor=principal.value,
                                         reason=f"plan v{subject.get('plan_version')} approved")
        if task["state"] == S.PLANNING:
            task = self._move(uow, task, S.QUEUED, reason="plan approved")
        self._input(uow, task, f"the person approved plan v{subject.get('plan_version')}: request executions for READY subtasks")

    def _cancel_planning_waits(self, uow: UnitOfWork, task: Row, reason: str) -> bool:
        """A revision supersedes pending questions and plan approvals. Returns whether the task was waiting on them."""
        uow.cur.execute("UPDATE clarifications SET state = 'CANCELLED', cancel_reason = %s WHERE task_id = %s AND state = 'PENDING' "
                        "RETURNING id", (reason, task["id"]))
        waited = uow.cur.fetchone() is not None
        uow.cur.execute("SELECT 1 FROM ui_designs WHERE task_id = %s AND state = 'PENDING'", (task['id'],))
        waited = uow.cur.fetchone() is not None or waited
        self.approvals.invalidate_open(uow, project_id=task['project_id'], task_id=task['id'],
                                       action=ApprovalAction.UI_DESIGN, reason=reason)
        uow.cur.execute("UPDATE ui_designs SET state = 'SUPERSEDED' WHERE task_id = %s AND state IN ('PREPARING', 'PENDING', 'APPROVED')",
                        (task['id'],))
        if task.get("plan_approval_state") == "PENDING":
            waited = True
        self.approvals.invalidate_open(uow, project_id=task["project_id"], task_id=task["id"], action=ApprovalAction.PLAN, reason=reason)
        # An approval (pending or given) was bound to the old requirements: the plan must be approved again.
        uow.cur.execute("UPDATE tasks SET plan_approval_state = NULL, plan_approval_version = NULL "
                        "WHERE id = %s AND plan_approval_state IN ('PENDING', 'APPROVED')", (task["id"],))
        return waited

    def _same_plan(self, uow: UnitOfWork, current: dict[str, Row], keys: list[str], items: list[dict[str, Any]],
                   graph: dict[str, list[str]]) -> bool:
        """Whether a submitted plan is the current one again (same subtasks, assignments, dependencies, and scope)."""
        live = {k: s for k, s in current.items() if s["state"] != "CANCELLED"}
        if set(live) != set(keys):
            return False
        for key, item in zip(keys, items, strict=True):
            s = live[key]
            uow.cur.execute("SELECT x.local_key FROM subtask_dependencies d JOIN subtasks x ON x.id = d.depends_on_subtask_id "
                            "WHERE d.subtask_id = %s", (s["id"],))
            deps = sorted(r["local_key"] for r in uow.cur.fetchall())
            if (str(item.get("title") or key)[:200] != s["title"] or str(item.get("description") or "")[:8000] != s["description"]
                    or (item.get("kind") or "IMPLEMENT") != s["kind"] or (item.get("risk") or "MEDIUM") != s["risk"]
                    or item.get("preferred_provider") != s["preferred_provider"] or sorted(graph[key]) != deps
                    or list(item.get("files") or [])[:100] != list((s["estimated_scope"] or {}).get("files") or [])):
                return False
        return True

    def _plan_churn(self, uow: UnitOfWork, task: Row) -> str | None:
        """A safety stop: several plan versions in a short time since the last developer start means the plan is going
        in circles (each one may also ask the person for an approval)."""
        uow.cur.execute(
            "SELECT count(*) AS n FROM events WHERE task_id = %s AND type = 'PLAN_VERSIONED' AND occurred_at > now() - %s "
            "AND occurred_at > coalesce((SELECT max(created_at) FROM executions WHERE task_id = %s AND role = 'DEVELOPER'), '-infinity') "
            # A person's retry or revision starts the count again.
            "AND occurred_at > coalesce((SELECT max(occurred_at) FROM events WHERE task_id = %s AND (type = 'REQUIREMENTS_REVISED' "
            "OR (type = 'TASK_STATE_CHANGED' AND data->>'trigger' = 'USER'))), '-infinity')",
            (task["id"], PLAN_CHURN_WINDOW, task["id"], task["id"]))
        count = int(uow.cur.fetchone()["n"])  # type: ignore[index]
        if count < PLAN_CHURN_LIMIT:
            return None
        return (f"{count} plan versions in a row without any work starting: the plan is going in circles. "
                "Look at the blocked subtasks and the plan, then retry the task or revise the request")

    def _expansion_approved(self, uow: UnitOfWork, task: Row, items: list[dict[str, Any]], added: int, limit: int) -> bool:
        """A plan beyond the expansion profile needs a human approval bound to that exact plan (design change)."""
        config = self._config(uow, task)
        digest = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()
        subject = {"kind": "plan_expansion", "plan": digest, "added": added, "limit": limit}
        uow.cur.execute("SELECT * FROM approvals WHERE task_id = %s AND action = 'SCOPE_EXPANSION' AND state = 'APPROVED' "
                        "AND subject->>'plan' = %s ORDER BY decided_at DESC LIMIT 1", (task["id"], digest))
        approval = uow.cur.fetchone()
        if approval is not None and self.approvals.consume(uow, approval, subject=subject, config_hash=config["_hash"]):
            return True
        uow.cur.execute("SELECT 1 FROM approvals WHERE task_id = %s AND action = 'SCOPE_EXPANSION' AND state = 'PENDING' "
                        "AND subject->>'plan' = %s", (task["id"], digest))
        if uow.cur.fetchone() is None:
            self.approvals.request(uow, action=ApprovalAction.SCOPE_EXPANSION, project_id=task["project_id"], task_id=task["id"],
                                   subject=subject, config_hash=config["_hash"], requested_by="orchestrator", risk=Risk.HIGH,
                                   summary=f"{task['key']}: revised plan adds {added} subtasks (expansion limit {limit})",
                                   from_task_state=task["state"])
            self._move(uow, task, S.APPROVAL_REQUIRED, reason="plan expansion needs approval")
        return False

    def _expansion_limit(self, uow: UnitOfWork, task: Row) -> int | None:
        profile = (self._config(uow, task).get("expansion") or {}).get("profile", "NORMAL")
        return {"SMALL": 1, "NORMAL": 3, "LARGE": 10}.get(profile)

    def _refresh_ready(self, uow: UnitOfWork, task: Row) -> None:
        """PENDING subtasks whose dependencies are all accepted become READY."""
        uow.cur.execute(
            """
            UPDATE subtasks s SET state = 'READY', updated_at = now()
            WHERE s.task_id = %s AND s.state = 'PENDING' AND NOT EXISTS (
                SELECT 1 FROM subtask_dependencies d JOIN subtasks x ON x.id = d.depends_on_subtask_id
                WHERE d.subtask_id = s.id AND x.state NOT IN ('ACCEPTED', 'INTEGRATED'))
            """, (task["id"],))

    def _request_execution(self, uow: UnitOfWork, task: Row, epoch: int, action: dict[str, Any]) -> str:
        subtask = self._subtask(uow, task, action.get("subtask"))
        if subtask is None and task.get("delivery_mode") == "FEATURE":
            # The plan keeps the single assignment's key when it is revised under a new one (_keep_feature_key); the
            # request in the same step still names the new key (T-11, plan v16), and a gate fix of the accepted
            # assignment was requested under invented keys (T-11), so an unknown key means that one assignment.
            # A later assignment starts from the accepted work of the earlier ones (T-11-6 from T-11-5), so the
            # latest one holds the whole feature.
            live = [s for s in self._subtasks(uow, task) if s["kind"] == "IMPLEMENT" and s["state"] != "CANCELLED"]
            latest = max(live, key=lambda s: (s["created_at"], len(s["key"]), s["key"]), default=None)
            subtask = self._subtask(uow, task, latest["key"]) if latest else None
        if subtask is None:
            raise Conflict(f"unknown subtask {action.get('subtask')!r}")
        # Writing tests is development work: a TESTER request for a TEST_AUTHORING subtask runs as DEVELOPER.
        if action.get("role") not in (None, "DEVELOPER") and not (action.get("role") == "TESTER" and subtask["kind"] == "TEST_AUTHORING"):
            raise Conflict("only DEVELOPER executions are requested by the orchestrator (TEST_AUTHORING subtasks included); "
                           "verification and reviews run automatically")
        # IN_PROGRESS with nothing running or waiting is work that was lost (a task stuck that way before _release):
        # it starts again as a fix of its developer's attempt, or as new work when it had none.
        if subtask["state"] == "IN_PROGRESS" and self._idle(uow, subtask):
            self._set_subtask(uow, subtask, "FIX_REQUIRED" if subtask["developer_provider"] else "READY", "its work was lost")
            subtask = self._subtask(uow, task, subtask["key"])  # by its own key: the request may name it otherwise
        # After a failed gate, asking for a fix run of accepted work with guidance sends it back, as REJECT_SUBTASK does.
        # Refused for the missing REJECT_SUBTASK, the orchestrator repeated the request until the task blocked (T-9).
        if subtask["state"] == "ACCEPTED" and task["state"] == S.FIX_REQUIRED and (action.get("prompt") or "").strip():
            self._set_subtask(uow, subtask, "FIX_REQUIRED", (action.get("text") or "sent back after a failed Quality Gate")[:300])
            # By its own key: an unknown FEATURE key resolved above re-read as None and failed the sync in a loop (T-11).
            subtask = self._subtask(uow, task, subtask["key"])
        if subtask["state"] not in ("READY", "FIX_REQUIRED"):
            raise Conflict(f"{subtask['key']} is {subtask['state']}")
        self._check_plan_approved(uow, task)
        if self.ui_designs.required(uow, task, subtask["title"] + " " + subtask["description"],
                                   (subtask["estimated_scope"] or {}).get("files") or []):
            design = self.ui_designs.current(uow, task)
            if not self.ui_designs.matches(design, task) or design["state"] != "APPROVED":
                return self._request_ui_design(uow, task, epoch)
        if task["state"] == S.PLANNING and task["current_plan_version"]:
            task = self._move(uow, task, S.QUEUED, reason="plan accepted")  # a plan exists (for example after a release)
        if task["state"] not in (S.QUEUED, S.RUNNING, S.FIX_REQUIRED):
            raise Conflict(f"{task['key']} is {task['state']}")
        provider = action.get("provider") or subtask["preferred_provider"]
        suggested = provider
        new_assignment = subtask["state"] != "FIX_REQUIRED"
        gave_up = self._gave_up_twice(uow, subtask)
        feature_owner = self._feature_developer(uow, task, subtask) if new_assignment else None
        if gave_up is not None:
            # Two attempts in a row by the same developer ended "blocked" or "failed" (incomplete): a third costs the
            # same and ends the same (Codex on T-11: eleven 2-minute "incomplete" runs). The other developer takes over.
            provider = OTHER[gave_up]
            self._event(uow, task, "AGENT_ROUTED", f"{subtask['key']}: {gave_up} gave up twice in a row; {provider} takes over",
                        {"provider": provider, "reason": "gave_up_twice", "from": gave_up})
        elif subtask["state"] == "FIX_REQUIRED" and subtask["developer_provider"]:
            provider = subtask["developer_provider"]  # fixes stay with the developer of the attempt
        elif feature_owner is not None:
            provider = feature_owner
            self._event(uow, task, "AGENT_ROUTED", f"{subtask['key']}: the complete feature goes to {provider}",
                        {"provider": provider, "reason": "feature_developer"})
        else:
            provider = self._route(uow, task, subtask["kind"], suggested=provider, quota_aware=True)
        if provider is None:
            # A new assignment with both agents held must wait without spending a launch or
            # making the orchestrator retry its decision. launch() records the existing hold.
            allowed = self._config(uow, task)["agents"]["allowed_providers"]
            provider = next((p for p in allowed if self._held(uow, p)), None)
            if provider is None:
                raise Conflict("no provider is available")
        # A chosen owner must not be re-routed by quota while its launch waits (launch() and queued launches re-route
        # new assignments that carry new_assignment_routing).
        pinned = feature_owner is not None or gave_up is not None
        self._develop(uow, task, subtask, provider, extra=action.get("prompt") or "", epoch=epoch,
                      kind="FIX" if subtask["state"] == "FIX_REQUIRED" else "DEVELOP",
                      new_assignment=new_assignment and not pinned, suggested=suggested)
        return f"{subtask['key']} -> {provider}"

    def _feature_developer(self, uow: UnitOfWork, task: Row, subtask: Row) -> str | None:
        """The developer of a whole FEATURE implementation: `agents.feature_developer` (default claude), which delivered
        T-9 and T-11 while Codex ended most such runs "incomplete" within minutes. Held for quota, it is still chosen:
        the launch waits for its credit instead of handing the feature to a developer that gives up."""
        if task.get("delivery_mode") != "FEATURE" or subtask["kind"] != "IMPLEMENT":
            return None
        agents = self._config(uow, task).get("agents") or {}
        chosen = agents.get("feature_developer", "claude")
        if not chosen or chosen not in agents.get("allowed_providers", ("claude", "codex")):
            return None
        if chosen not in self._available(uow) and not self._held(uow, chosen):
            return None  # not logged in at all: route normally
        return str(chosen)

    def _gave_up_twice(self, uow: UnitOfWork, subtask: Row) -> str | None:
        """The provider whose last two developer runs on this subtask both ended blocked or failed, if the other one can
        take over."""
        # The same assignment across plan revisions: its local key, or in FEATURE mode any IMPLEMENT row (T-11's
        # assignment was re-created four times under new keys while Codex gave up on each).
        uow.cur.execute("SELECT e.provider, e.state, e.result->>'status' AS status FROM executions e "
                        "JOIN subtasks s ON s.id = e.subtask_id JOIN tasks t ON t.id = s.task_id "
                        "WHERE s.task_id = %s AND e.role = 'DEVELOPER' AND e.state = ANY(%s) "
                        "AND (s.local_key = %s OR (t.delivery_mode = 'FEATURE' AND s.kind = 'IMPLEMENT')) "
                        "ORDER BY e.created_at DESC LIMIT 2",
                        (subtask["task_id"], ["SUCCEEDED", "FAILED"], subtask["local_key"]))
        last = uow.cur.fetchall()
        if len(last) < 2 or last[0]["provider"] != last[1]["provider"]:
            return None
        if not all(r["status"] in ("blocked", "failed") for r in last):
            return None
        other = OTHER[last[0]["provider"]]
        return last[0]["provider"] if other in self._available(uow) or self._held(uow, other) else None

    # ------------------------------------------------------------ pipeline

    def _gate_findings(self, uow: UnitOfWork, task: Row, evaluation: Row | None = None) -> list[str]:
        """The open findings that failed the task's last Quality Gate evaluation, as lines: the gate's own selection
        (the latest integration review per reviewer of the evaluated commit): blocking severities, and every finding
        of a review whose BLOCKED verdict failed cross_review. Without the latter a gate failed by "blocked by codex"
        over MEDIUM findings reached the orchestrator with no finding text, and it blocked the task as one only a
        person could fix (T-1, commercial-properties)."""
        if evaluation is None:
            uow.cur.execute("SELECT * FROM quality_gate_evaluations WHERE task_id = %s ORDER BY evaluated_at DESC LIMIT 1",
                            (task["id"],))
            evaluation = uow.cur.fetchone()
        failed = {r["name"] for r in (evaluation or {}).get("requirements") or [] if r.get("status") == "FAIL"}
        if evaluation is None or evaluation["outcome"] != "FAIL" or not failed & {"no_blocking_findings", "cross_review"}:
            return []
        blocking = sorted(BLOCKING_ALWAYS) if "no_blocking_findings" in failed else []
        uow.cur.execute("SELECT r.reviewer_provider, f.severity, f.path, f.line, f.description FROM review_findings f "
                        "JOIN (SELECT DISTINCT ON (reviewer_provider) * FROM reviews WHERE task_id = %s AND commit_sha = %s "
                        "AND subtask_id IS NULL ORDER BY reviewer_provider, created_at DESC) r ON r.id = f.review_id "
                        "WHERE f.status = 'OPEN' AND (f.severity = ANY(%s) OR (%s AND r.outcome = 'BLOCKED')) "
                        "ORDER BY r.reviewer_provider, f.path, f.line",
                        (task["id"], evaluation["commit_sha"], blocking, "cross_review" in failed))
        return [f"- [{f['severity']}] {f['path'] or ''}{':' + str(f['line']) if f['line'] else ''} {f['description'][:1500]} "
                f"(review by {f['reviewer_provider']})" for f in uow.cur.fetchall()[:20]]

    def _develop(self, uow: UnitOfWork, task: Row, subtask: Row, provider: str, *, extra: str, epoch: int | None,
                 kind: str, fresh: bool = False, retry: bool = False,
                 new_assignment: bool = False, suggested: str | None = None) -> Row | None:
        """Launch a developer execution for a subtask in its workspace (a fresh one for a new attempt)."""
        self._check_plan_approved(uow, self._task(uow, task["id"]))  # no subtask starts before its supervised plan is approved
        self.ui_designs.ensure_approved(uow, self._task(uow, task["id"]),
                                       subtask["title"] + " " + subtask["description"],
                                       (subtask["estimated_scope"] or {}).get("files") or [])
        workspace = None
        if subtask["workspace_id"] and not fresh:
            uow.cur.execute("SELECT * FROM workspaces WHERE id = %s AND status = 'ACTIVE'", (subtask["workspace_id"],))
            workspace = uow.cur.fetchone()
        if workspace is None:
            self._retire_workspace(uow, subtask)
            attempt = int(subtask["attempts"]) + 1
            base, incoming, conflicts = self._dependency_base(uow, task, subtask)
            workspace = self.git.workspace(uow, task["key"], principal=CONTROL_PLANE,
                                           suffix=f"{subtask['key'].split('-')[-1]}a{attempt}".lower(),
                                           base_ref=base, incoming_ref=incoming)
            if incoming:
                extra = ("FIRST, before your assignment: /workspace holds an unfinished merge of the accepted work this "
                         f"subtask depends on, with conflicts in: {', '.join(conflicts[:12])}. Both sides were accepted: "
                         "keep both (for example both models in models/__init__.py, both entries in the manifest's data, "
                         "the access lines of both). Run the project's tests, then commit the merge with "
                         "`git commit --no-edit`. Then do the assignment below.\n\n" + extra)
            uow.cur.execute("UPDATE subtasks SET workspace_id = %s, attempts = %s WHERE id = %s",
                            (workspace["id"], attempt, subtask["id"]))
        if kind == "FIX":
            last = self._last_subtask_review(uow, subtask)
            if last is not None and not self._approving(last) and "## Review feedback" not in extra:
                # A fix the orchestrator starts (after REJECT_SUBTASK) needs the reviewer's findings in full too, not only
                # the gate's: given only already-fixed gate findings, the developer changed nothing (T-15).
                extra = "\n".join([extra.strip(), "", self._review_feedback(uow, last)]).strip()
            findings = self._gate_findings(uow, task)
            if findings:  # the orchestrator's guidance is short; the fix needs the gate's findings in full (T-13)
                extra = "\n".join([extra.strip(), "", "## Open findings from the last Quality Gate evaluation (fix these; "
                                   "some may already be fixed in your workspace)", *findings]).strip()
        knowledge = self._knowledge_for(uow, task, list((subtask["estimated_scope"] or {}).get("files") or []))
        prompt = "\n".join([f"Subtask {subtask['key']}: {subtask['title']}", "", subtask["description"].strip(),
                            *(["", extra.strip()] if extra.strip() else []),
                            *(["", "## Project knowledge for these files"] + [f"- [{k['trust']}] {k['title']}: {k['body'][:300]}"
                                                                             for k in knowledge] if knowledge else []), "",
                            "Work only on this subtask. Run the relevant tests, fix failures, and commit locally when done.",
                            "Start from the files named above and in the findings; read other files only when the change needs "
                            "them, not to survey the repository.",
                            "When instructions conflict on a detail you can undo (whether to commit, a name, how a test asserts "
                            "something), take the safer reasonable option, state it as an assumption in your summary, and "
                            "finish. Report blocked only for an irreversible choice or a conflict with a stated requirement."])
        if task.get("delivery_mode") == "FEATURE":
            from .delivery import feature_context
            prompt = feature_context(self.ctx, uow, task, self.reviews._request_text(uow, task)) + "\n\n" + prompt
        capabilities = {"workspace": "WRITE", "git": "LOCAL_COMMIT", "tests": "EXECUTE", "egress": "STANDARD"}
        services = testenv.request_body(self.git._context(uow, task["key"])[1], self._config(uow, task), workspace["path"])
        if services:
            capabilities["test_services"] = True  # the project's tests may need them (an Odoo module's PostgreSQL)
        request = {"role": "DEVELOPER", "provider": provider, "prompt": prompt, "workspace": workspace["path"],
                   "capabilities": capabilities, "inputs": self._preflight_inputs(uow, task, subtask),
                   "subtask_id": str(subtask["id"]), "lease_epoch": epoch,
                   "purpose": {"subtask": str(subtask["id"]), "kind": kind, "fenced": epoch is not None, "retry": retry,
                               **({"test_environment": services} if services else {})}}
        routing_policy = ((self._config(uow, task).get("agents") or {}).get("routing") or {}).get("policy")
        if new_assignment and routing_policy == "MOST_REMAINING_QUOTA":
            request["purpose"]["new_assignment_routing"] = {"kind": subtask["kind"], "suggested": suggested}
        if task.get("delivery_mode") == "FEATURE":
            # A session is resumed once (executions_one_resume). When its continuation ended before it had a session of
            # its own (cancelled before starting, as in T-10), start fresh in the same workspace instead.
            uow.cur.execute("SELECT id, EXISTS (SELECT 1 FROM executions r WHERE r.resume_of = e.id) AS resumed "
                            "FROM executions e WHERE task_id = %s AND subtask_id = %s AND role = 'DEVELOPER' "
                            "AND provider = %s AND workspace = %s AND provider_session_id IS NOT NULL "
                            "AND state IN ('SUCCEEDED', 'FAILED', 'CANCELLED', 'LOST') ORDER BY created_at DESC LIMIT 1",
                            (task["id"], subtask["id"], provider, f"{self.git._context(uow, task['key'])[1]['relative_path']}/{workspace['path']}"))
            previous = uow.cur.fetchone()
            if previous and not previous["resumed"]:
                # Each resumed round re-reads the whole conversation (T-9..T-11 spent most tokens there): after
                # MAX_SESSION_ROUNDS rounds start a fresh session in the same workspace, whose commits carry the work.
                if self._session_rounds(uow, previous["id"]) < MAX_SESSION_ROUNDS:
                    request["resume"] = str(previous["id"])
                else:
                    request["prompt"] += ("\n\nEarlier sessions already worked in this workspace: read `git log` and "
                                          "`git status` first to see what is done, then continue from there.")
                    self._event(uow, task, "SESSION_REFRESHED", f"{subtask['key']}: fresh {provider} session after "
                                f"{MAX_SESSION_ROUNDS} resumed rounds", {"previous": str(previous["id"])})
        if task["state"] == S.QUEUED:
            task = self._move(uow, task, S.RUNNING, reason="subtask work started")
        elif task["state"] == S.FIX_REQUIRED:
            task = self._move(uow, task, S.RUNNING, reason="fixes started")
        uow.cur.execute("UPDATE subtasks SET developer_provider = %s, state = 'IN_PROGRESS', updated_at = now() WHERE id = %s",
                        (provider, subtask["id"]))
        return self.launch(uow, task, kind, request, subtask=subtask)

    @staticmethod
    def _session_rounds(uow: UnitOfWork, execution_id: Any) -> int:
        """How many executions the provider session of this one has run: it and the chain it resumed."""
        uow.cur.execute("WITH RECURSIVE chain AS (SELECT id, resume_of, 1 AS n FROM executions WHERE id = %s "
                        "UNION ALL SELECT e.id, e.resume_of, c.n + 1 FROM executions e JOIN chain c ON e.id = c.resume_of "
                        "WHERE c.n < 100) SELECT max(n) AS n FROM chain", (execution_id,))
        return int(uow.cur.fetchone()["n"] or 0)  # type: ignore[index]

    def _preflight_inputs(self, uow: UnitOfWork, task: Row, subtask: Row) -> dict[str, str]:
        """The integration verification's steps, for the developer's preflight (`ho-verify` in its workspace)."""
        from ho_core.verification import plan_verification
        config = self._config(uow, task)
        plan = plan_verification(config, list((subtask["estimated_scope"] or {}).get("files") or []))
        steps = {f"step-{i * 10 + 10:02d}-{name}.sh": command for i, (name, command) in enumerate(plan.steps)}
        return {**steps, "retries": "1"} if steps else {}

    def _dependency_base(self, uow: UnitOfWork, task: Row, subtask: Row) -> tuple[str | None, str | None, list[str]]:
        """Where a dependent subtask starts: the accepted work it depends on, merged. When that work conflicts, the base
        is the rest of it and the conflicting dependency is returned as incoming (its developer reconciles it first)."""
        uow.cur.execute("SELECT w.name FROM subtask_dependencies d JOIN subtasks x ON x.id = d.depends_on_subtask_id "
                        "JOIN workspaces w ON w.id = x.workspace_id WHERE d.subtask_id = %s AND w.collected_at IS NOT NULL "
                        "ORDER BY x.key", (subtask["id"],))
        heads = [f"refs/hermes/workspaces/{r['name']}" for r in uow.cur.fetchall()]
        if not heads:
            uow.cur.execute("SELECT integration_sha FROM git_changes WHERE task_id = %s", (task["id"],))
            changes = uow.cur.fetchone()
            if changes and changes["integration_sha"]:
                # A subtask added once the accepted work was integrated (a fix after a failed Quality Gate) starts from that
                # work, not from the task's base: T-7 (perk-pass) gave its backend fix only the scaffold, without the
                # files to fix. Independent subtasks of a plan not yet integrated still start from the base, in parallel.
                uow.cur.execute("SELECT w.name FROM subtasks s JOIN workspaces w ON w.id = s.workspace_id "
                                "WHERE s.task_id = %s AND s.id <> %s AND s.state IN ('ACCEPTED', 'INTEGRATED') "
                                "AND w.collected_at IS NOT NULL AND w.head_sha IS DISTINCT FROM w.base_sha "
                                "ORDER BY w.created_at", (task["id"], subtask["id"]))
                heads = [f"refs/hermes/workspaces/{r['name']}" for r in uow.cur.fetchall()]
        if not heads:
            return None, None, []
        if len(heads) == 1:
            return heads[0], None, []
        _, project, _ = self.git._context(uow, task["key"])
        target = task["target_branch"] or project["default_branch"] or "main"
        merged = self.ctx.git.integrate(project["relative_path"], task["key"], target, heads)
        if merged.get("ok"):
            return merged["integration_ref"], None, []
        incoming = merged["conflicting_ref"]
        rest = [h for h in heads if h != incoming]
        if len(rest) == 1:
            return rest[0], incoming, list(merged.get("conflicts") or [])
        partial = self.ctx.git.integrate(project["relative_path"], task["key"], target, rest)
        if not partial.get("ok"):
            raise Conflict(f"the dependencies of {subtask['key']} conflict among themselves in more than one place: "
                           f"{', '.join(partial.get('conflicts') or [])}; make them depend on each other in the plan")
        return partial["integration_ref"], incoming, list(merged.get("conflicts") or [])

    def _retire_workspace(self, uow: UnitOfWork, subtask: Row) -> None:
        if subtask["workspace_id"]:
            uow.cur.execute("UPDATE workspaces SET status = 'RETAINED' WHERE id = %s AND status = 'ACTIVE'", (subtask["workspace_id"],))

    def _on_execution_finished(self, uow: UnitOfWork, execution: Row, state: str, failure: str | None) -> None:
        purpose = (execution["spec"] or {}).get("purpose") or {}
        if purpose.get("review") and purpose.get("subtask"):
            if state != "SUCCEEDED":
                self._subtask_review_failed(uow, execution["task_id"], UUID(purpose["subtask"]),
                                            f"review by {execution['provider']} {state.lower()}")
            return
        if purpose.get("review"):
            if state != "SUCCEEDED":
                reason = f"integration review by {execution['provider']} {state.lower()}" + (f": {failure}" if failure else "")
                self._integration_review_failed(uow, execution["task_id"], execution["provider"], reason[:300])
            return
        if not (purpose.get("orchestrator_step") or purpose.get("kind")):
            return
        uow.cur.execute("SELECT * FROM executions WHERE id = %s", (execution["id"],))
        execution = uow.cur.fetchone()  # the row as finished (result, failure reason)
        assert execution is not None
        if purpose.get("orchestrator_step"):
            if state != "SUCCEEDED":
                self._step_failed(uow, execution, failure)
            return
        if purpose.get("kind") in ("DEVELOP", "FIX") and purpose.get("subtask"):
            self._developer_finished(uow, execution, state, failure)
        elif purpose.get("kind") == "RESOLVE":
            task = self._task(uow, execution["task_id"])
            result = execution.get("result") or {}
            if state == "SUCCEEDED" and result.get("status") not in ("blocked", "failed"):
                uow.after_commit.append(lambda key=task["key"]: self._integrate_later(key))
            else:
                reason = f"conflict resolution blocked: {result.get('blocked_reason') or execution['failure_reason'] or state.lower()}"
                if S(task["state"]) in ACTIVE_STATES:  # also PLANNING (the accepted-plan recovery path integrates)
                    task = self._move(uow, task, S.BLOCKED, reason=reason[:300])
                self._input(uow, task, reason)

    def _step_failed(self, uow: UnitOfWork, execution: Row, failure: str | None) -> None:
        task = self._task(uow, execution["task_id"])
        if execution.get("state") == "CANCELLED" and S(task["state"]) not in STEP_STATES:
            # Stopped because the task was paused (_on_paused): not the orchestrator's failure; resuming decides again.
            uow.cur.execute("UPDATE tasks SET step_requested = true WHERE id = %s", (task["id"],))
            return
        lease = self.leases.get(uow, task["id"], lock=True)
        if execution.get("state") == "FAILED" and not execution.get("started_at") and (failure == "POLICY"
                                               or (execution.get("spec") or {}).get("image_wait_since")):
            # A refused launch is not an agent reasoning failure; switching providers cannot repair policy.
            if S(task["state"]) in STEP_STATES:
                self._move(uow, task, S.BLOCKED, reason=(execution.get("failure_reason") or "worker launch refused")[:300])
            return
        if failure == FailureClass.QUOTA.value and lease and OTHER[lease["provider"]] not in self._available(uow):
            # Both agents are out of credit (or the other is paused): the next step waits for the credit (launch holds
            # it) instead of counting towards blocking the task.
            if S(task["state"]) in STEP_STATES:
                uow.cur.execute("UPDATE tasks SET step_requested = true WHERE id = %s", (task["id"],))
            return
        uow.cur.execute("UPDATE tasks SET orchestrator_failures = orchestrator_failures + 1 WHERE id = %s RETURNING orchestrator_failures",
                        (task["id"],))
        failures = int(uow.cur.fetchone()["orchestrator_failures"])  # type: ignore[index]
        lease = self.leases.get(uow, task["id"], lock=True)
        unavailable = failure in (FailureClass.QUOTA.value, FailureClass.AUTH.value)
        if lease and (unavailable or failures >= 2) and OTHER[lease["provider"]] in self._available(uow):
            recovery.checkpoint(uow, task, f"failover from {lease['provider']}")
            epoch = self.leases.acquire(uow, task["id"], OTHER[lease["provider"]])  # failover at a step boundary
            self._event(uow, task, "FAILOVER_COMPLETED", f"orchestration moved to {OTHER[lease['provider']]} (epoch {epoch})",
                        {"from": lease["provider"], "to": OTHER[lease["provider"]], "epoch": epoch})
            if task["state"] == S.AUTH_REQUIRED and failure == FailureClass.AUTH.value:
                # The other provider leads now: the task need not wait for this login.
                task = self.tasks.transition(uow, task, S(task["resume_state"]), trigger=Trigger.SYSTEM, actor="orchestration",
                                             reason=f"orchestration continues with {OTHER[lease['provider']]}")
                uow.cur.execute("UPDATE tasks SET waiting_on_credential = NULL WHERE id = %s", (task["id"],))
        if failures >= MAX_STEP_FAILURES:
            if S(task["state"]) in STEP_STATES:
                self._move(uow, task, S.BLOCKED, reason=f"the orchestrator failed {failures} times in a row")
            return
        if S(task["state"]) in STEP_STATES:
            uow.cur.execute("UPDATE tasks SET step_requested = true WHERE id = %s", (task["id"],))

    def _developer_finished(self, uow: UnitOfWork, execution: Row, state: str, failure: str | None) -> None:
        task = self._task(uow, execution["task_id"])
        uow.cur.execute("SELECT * FROM subtasks WHERE id = %s FOR UPDATE", (execution["subtask_id"],))
        subtask = uow.cur.fetchone()
        if subtask is None or subtask["state"] != "IN_PROGRESS":
            return
        if S(task["state"]) not in (S.RUNNING, S.FIX_REQUIRED, S.QUEUED):
            if S(task["state"]) not in WAITING_STATES or failure == "AUTH":
                return  # AUTH: the Phase 4 flow continues this execution after the login
            self._set_subtask(uow, subtask, "FIX_REQUIRED", f"developer {state.lower()} while the task was {task['state']}")
            uow.cur.execute("UPDATE tasks SET step_requested = true WHERE id = %s", (task["id"],))
            return
        config = self._config(uow, task)
        retries = config.get("retries") or {}
        result = execution["result"] or {}
        if state == "CANCELLED":
            self._set_subtask(uow, subtask, "FIX_REQUIRED", "the developer execution was cancelled")
            return
        if state != "SUCCEEDED":
            if failure == "TRANSIENT" and self._transient_failures(uow, subtask) <= int(retries.get("transient", 2)):
                self._event(uow, task, "RETRY_SCHEDULED", f"{subtask['key']}: transient failure, retrying")
                self._develop(uow, task, subtask, execution["provider"], extra="", epoch=None, kind="DEVELOP", retry=True)
                return
            if failure == "QUOTA" and retries.get("alternate_developer", True) and OTHER[execution["provider"]] in self._available(uow):
                self._event(uow, task, "PROVIDER_FALLBACK", f"{subtask['key']}: {execution['provider']} is out of quota; "
                            f"{OTHER[execution['provider']]} starts a fresh attempt")
                self._develop(uow, task, subtask, OTHER[execution["provider"]], extra="", epoch=None, kind="DEVELOP", fresh=True, retry=True)
                return
            self._set_subtask(uow, subtask, "FIX_REQUIRED", f"developer {state.lower()}: {(execution['failure_reason'] or '')[:200]}")
            self._input(uow, task, f"{subtask['key']} developer execution {state.lower()} ({failure}): "
                        f"{(execution['failure_reason'] or '')[:200]}", {"subtask": subtask["key"]})
            return
        if result.get("status") in ("blocked", "failed"):
            self._set_subtask(uow, subtask, "BLOCKED", (result.get("blocked_reason") or result.get("summary") or "")[:300])
            self._input(uow, task, f"{subtask['key']} reported {result['status']}: "
                        f"{(result.get('blocked_reason') or result.get('summary') or '')[:200]}", {"subtask": subtask["key"]})
            return
        uow.after_commit.append(lambda key=task["key"], sid=subtask["id"], dev=execution["provider"]:
                                self._review_subtask_later(key, sid, dev))

    def _transient_failures(self, uow: UnitOfWork, subtask: Row) -> int:
        """Developer runs of the subtask that failed for a transient reason since its last run that ended otherwise. Not
        `attempts`: that counts workspaces, and a retry stays in the same one, so it never bounded anything."""
        uow.cur.execute("SELECT count(*) AS n FROM executions e WHERE e.subtask_id = %(s)s AND e.role = 'DEVELOPER' "
                        "AND e.failure_class = 'TRANSIENT' AND e.created_at > coalesce((SELECT max(o.created_at) FROM executions o "
                        "WHERE o.subtask_id = %(s)s AND o.role = 'DEVELOPER' AND o.ended_at IS NOT NULL "
                        "AND o.failure_class IS DISTINCT FROM 'TRANSIENT'), '-infinity')", {"s": subtask["id"]})
        return int(uow.cur.fetchone()["n"])  # type: ignore[index]

    def _review_subtask_later(self, task_key: str, subtask_id: UUID, developer: str) -> None:
        """Collect the subtask's commits and ask the other provider to review them (section 9)."""
        try:
            with self.ctx.unit_of_work() as uow:
                task = self.tasks.get(uow, task_key, lock=True)
                uow.cur.execute("SELECT * FROM subtasks WHERE id = %s FOR UPDATE", (subtask_id,))
                subtask = uow.cur.fetchone()
                assert subtask is not None
                collected = {c["workspace"]: c for c in self.git.collect(uow, task_key)}
                uow.cur.execute("SELECT * FROM workspaces WHERE id = %s", (subtask["workspace_id"],))
                workspace = uow.cur.fetchone()
                assert workspace is not None
                result = collected.get(workspace["name"])
                if (result is None or not result["commits"]) and subtask["kind"] == "RESEARCH":
                    self._accept_research(uow, task, subtask)
                    return
                if result is None or not result["commits"]:
                    self._set_subtask(uow, subtask, "FIX_REQUIRED", "the developer made no commits")
                    self._input(uow, task, f"{subtask['key']}: the developer finished without committing", {"subtask": subtask["key"]})
                    return
                last = self._last_subtask_review(uow, subtask)
                if last is not None and last["commit_sha"] == result["head_sha"]:
                    self._fix_without_changes(uow, task, subtask, last)
                    return
                if self._preflight_sent_back(uow, task, subtask, developer):
                    return
                self._request_subtask_review(uow, task, subtask, developer, workspace, result["head_sha"])
        except ApiError as exc:
            log.warning("review of %s not started: %s", task_key, exc)

    def _preflight_failures(self, uow: UnitOfWork, subtask: Row) -> list[str]:
        """What the developer's last run left failing in its preflight (`ho-verify` with the gate's steps); empty when
        it passed or none was asked for."""
        uow.cur.execute("SELECT * FROM executions WHERE subtask_id = %s AND role = 'DEVELOPER' AND state = 'SUCCEEDED' "
                        "ORDER BY ended_at DESC NULLS LAST LIMIT 1", (subtask["id"],))
        execution = uow.cur.fetchone()
        expected = sorted(k for k in ((execution or {}).get("spec") or {}).get("inputs", {}) if k.startswith("step-"))
        if execution is None or not expected:
            return []
        artifacts = self.verifications._artifacts(uow, execution)
        report = artifacts.get("test_results.json")
        if report is None:
            return ["no preflight results: run `cd /workspace && ho-verify` and fix every failing step before reporting completed"]
        try:
            steps = json.loads(self.ctx.artifacts.read(report["path"]))["steps"]
        except (ValueError, KeyError, OSError):
            return ["unreadable /output/test_results.json: run `cd /workspace && ho-verify` again"]
        names = {str(s.get("name")) for s in steps}
        failures = []
        for step in steps[:20]:
            if step.get("status") == "PASSED":
                continue
            name = str(step.get("name"))[:40]
            line = f"- {name}: {step.get('status')} (exit {step.get('exit_code')})"
            log = artifacts.get(f"steps__{name}.log")
            if log is not None:
                try:
                    tail = self.ctx.artifacts.read(log["path"]).decode("utf-8", "replace").splitlines()[-30:]
                    line += "\n  " + "\n  ".join(t[:300] for t in tail)
                except OSError:
                    pass
            failures.append(line)
        for name in expected:
            step = name.removesuffix(".sh").split("-", 2)[-1]
            if step not in names:
                failures.append(f"- {step}: not run")
        return failures

    def _preflight_sent_back(self, uow: UnitOfWork, task: Row, subtask: Row, developer: str) -> bool:
        """A run whose preflight failed goes back to its developer before any review, without a review cycle, at most
        MAX_PREFLIGHT_FIXES times in a row; after that the reviewer sees the change anyway (no new loop)."""
        failures = self._preflight_failures(uow, subtask)
        if not failures:
            return False
        uow.cur.execute("SELECT count(*) AS n FROM events WHERE task_id = %s AND type = 'PREFLIGHT_FAILED' "
                        "AND data->>'subtask' = %s AND occurred_at > coalesce((SELECT max(created_at) FROM reviews "
                        "WHERE subtask_id = %s), '-infinity')", (task["id"], subtask["key"], subtask["id"]))
        earlier = int(uow.cur.fetchone()["n"])  # type: ignore[index]
        self._event(uow, task, "PREFLIGHT_FAILED", f"{subtask['key']}: the developer's preflight did not pass "
                    f"({len(failures)} problem(s))" + ("; reviewing it anyway" if earlier >= MAX_PREFLIGHT_FIXES else
                                                       "; back to the developer before review"),
                    {"subtask": subtask["key"], "failures": [f.splitlines()[0][:200] for f in failures]})
        if earlier >= MAX_PREFLIGHT_FIXES:
            return False
        feedback = "\n".join(["## Preflight failed (fix before review)", "Your run ended with these Quality Gate steps failing "
                              "or missing. Fix them, run `cd /workspace && ho-verify` until every step passes, and commit.",
                              *failures])
        self._set_subtask(uow, subtask, "FIX_REQUIRED", "preflight failed")
        self._develop(uow, task, {**subtask, "state": "FIX_REQUIRED"}, developer, extra=feedback, epoch=None, kind="FIX")
        return True

    def _fix_without_changes(self, uow: UnitOfWork, task: Row, subtask: Row, review: Row) -> None:
        """The developer left the reviewed commit unchanged. Reviewing it again only draws new findings from the
        reviewer, never progress: T-15 reviewed one commit nine times. The orchestrator gets the open findings once;
        a second unchanged run on the same commit (since the person last acted) blocks the task for the person."""
        head = review["commit_sha"]
        uow.cur.execute("SELECT count(*) AS n FROM events WHERE task_id = %s AND type = 'FIX_WITHOUT_CHANGES' "
                        "AND data->>'subtask' = %s AND data->>'commit' = %s AND occurred_at > coalesce((SELECT max(occurred_at) "
                        "FROM events WHERE task_id = %s AND type = 'TASK_STATE_CHANGED' AND data->>'trigger' = 'USER'), '-infinity')",
                        (task["id"], subtask["key"], head, task["id"]))
        repeated = int(uow.cur.fetchone()["n"])  # type: ignore[index]
        verdict = "approved it" if self._approving(review) else f"{review['outcome'].lower()} by {review['reviewer_provider']}"
        self._event(uow, task, "FIX_WITHOUT_CHANGES", f"{subtask['key']}: the fix left {head[:12]} unchanged ({verdict}); "
                    "not reviewed again", {"subtask": subtask["key"], "commit": head, "review": str(review["id"])})
        reason = f"fix made no changes to {head[:12]}, last reviewed {verdict}"
        self._set_subtask(uow, subtask, "BLOCKED", reason[:300])
        if repeated:
            self._move(uow, task, S.BLOCKED, reason=f"{subtask['key']}: two fix runs left {head[:12]} unchanged while its review "
                       "findings stay open; the developer and the reviewer disagree, so the person decides (revise the request "
                       "or the acceptance criteria, then retry)")
            return
        self._input(uow, task, f"{subtask['key']}: the fix left {head[:12]} unchanged, so it was not reviewed again; its latest "
                    "review findings are still open (listed under 'Latest review'). REJECT_SUBTASK with guidance that addresses "
                    "them, or REPORT_BLOCKED if they need the person", {"subtask": subtask["key"]})

    def _accept_research(self, uow: UnitOfWork, task: Row, subtask: Row) -> None:
        """Research produces findings, not code: there is nothing to cross-review, so a completed run is accepted
        and its summary goes to the orchestrator."""
        uow.cur.execute("SELECT result->>'summary' AS summary FROM executions WHERE subtask_id = %s AND state = 'SUCCEEDED' "
                        "ORDER BY ended_at DESC LIMIT 1", (subtask["id"],))
        row = uow.cur.fetchone()
        self._set_subtask(uow, subtask, "ACCEPTED", "research completed (no code to review)")
        self._refresh_ready(uow, task)
        self._input(uow, task, f"{subtask['key']} research findings: {((row or {}).get('summary') or '')[:600]}",
                    {"subtask": subtask["key"]})

    def _request_subtask_review(self, uow: UnitOfWork, task: Row, subtask: Row, developer: str, workspace: Row, head: str) -> None:
        reviewer = OTHER[developer]  # an agent never approves its own work
        ref = f"refs/hermes/workspaces/{workspace['name']}"
        request = {"kind": "SUBTASK_REVIEW", "reviewer": reviewer, "developer": developer, "ref": ref, "head": head,
                   "subtask": str(subtask["id"])}
        self._set_subtask(uow, subtask, "IN_REVIEW", None)
        held = self._held(uow, reviewer)  # queued before any Git work while paused or out of credit
        if not held and self._blocker(uow, task, "SUBTASK_REVIEW", subtask) is None:
            try:
                with uow.cur.connection.transaction():
                    self._launch_review(uow, task, subtask, request)
                return
            except BudgetExhausted as exc:
                uow.after_commit.append(lambda key=task["key"], reason=str(exc): self.executions.pause_for_budget(key, reason))
            except (Conflict, UpstreamError):
                pass  # queued below; a service outage must not undo the finished execution being recorded
        uow.cur.execute("INSERT INTO pending_launches (id, task_id, subtask_id, kind, request, reason) VALUES (%s, %s, %s, %s, %s, %s)",
                        (uuid7(), task["id"], subtask["id"], "SUBTASK_REVIEW", jsonb(request), (held or "waiting for capacity")[:300]))
        if held:
            self._note_waiting(uow, task, "SUBTASK_REVIEW", held)

    def _subtask_review_failed(self, uow: UnitOfWork, task_id: UUID, subtask_id: UUID, reason: str) -> None:
        """A subtask review that failed or was lost is retried (bounded); then the orchestrator decides."""
        task = self._task(uow, task_id)
        uow.cur.execute("SELECT * FROM subtasks WHERE id = %s FOR UPDATE", (subtask_id,))
        subtask = uow.cur.fetchone()
        if subtask is None or subtask["state"] != "IN_REVIEW" or S(task["state"]) not in (S.RUNNING, S.FIX_REQUIRED):
            return
        # A reviewer out of credit is not a failed review: it waits for the credit (_request_subtask_review holds it).
        uow.cur.execute("SELECT count(*) AS n FROM executions WHERE subtask_id = %s AND role = 'REVIEWER' AND state <> 'SUCCEEDED' "
                        "AND state <> ALL(%s) AND failure_class IS DISTINCT FROM 'QUOTA'", (subtask_id, list(ACTIVE)))
        failed = int(uow.cur.fetchone()["n"])  # type: ignore[index]
        uow.cur.execute("SELECT * FROM workspaces WHERE id = %s", (subtask["workspace_id"],))
        workspace = uow.cur.fetchone()
        if failed > MAX_REVIEW_RETRIES or workspace is None or not workspace["head_sha"] or not subtask["developer_provider"]:
            self._set_subtask(uow, subtask, "FIX_REQUIRED", f"{reason}; review not completed")
            self._input(uow, task, f"{subtask['key']}: the cross-review could not be completed ({reason})", {"subtask": subtask["key"]})
            return
        if self._held(uow, subtask["developer_provider"] and OTHER[subtask["developer_provider"]]) is None:
            self._event(uow, task, "RETRY_SCHEDULED", f"{subtask['key']}: {reason}; reviewing again")
        self._request_subtask_review(uow, task, subtask, subtask["developer_provider"], workspace, workspace["head_sha"])

    def _integration_review_failed(self, uow: UnitOfWork, task_id: UUID, provider: str, reason: str) -> None:
        """An integration review that failed or was lost is requested again (bounded); then the task blocks with the
        reason instead of waiting in REVIEW for a verdict that will never come (T-53)."""
        task = self._task(uow, task_id)
        if task["state"] != S.REVIEW:
            return
        uow.cur.execute("SELECT integration_sha FROM git_changes WHERE task_id = %s", (task["id"],))
        commit = (uow.cur.fetchone() or {}).get("integration_sha")
        held = self._held(uow, provider)
        if held:
            # Not a failure: the review waits for its reviewer (heal_reviews asks again each pass; it starts once back).
            self._note_waiting(uow, task, "INTEGRATION_REVIEW", held)
            return
        # A person's retry or resume starts the count again: failures before it already blocked the task once.
        uow.cur.execute("SELECT count(*) AS n FROM executions WHERE task_id = %s AND role = 'REVIEWER' AND subtask_id IS NULL "
                        "AND provider = %s AND spec->'purpose'->>'commit' = %s AND state <> 'SUCCEEDED' AND state <> ALL(%s) "
                        "AND failure_class IS DISTINCT FROM 'QUOTA' AND created_at > coalesce((SELECT max(occurred_at) "
                        "FROM events WHERE task_id = %s AND type = 'TASK_STATE_CHANGED' AND data->>'trigger' = 'USER'), "
                        "'-infinity')",
                        (task["id"], provider, commit, list(ACTIVE), task["id"]))
        failed = int(uow.cur.fetchone()["n"])  # type: ignore[index]
        if failed > MAX_REVIEW_RETRIES:
            self._move(uow, task, S.BLOCKED, reason=f"{reason}; the integration review failed {failed} times (retry the task)")
            return
        self._event(uow, task, "RETRY_SCHEDULED", f"{reason}; reviewing the integrated change again")
        uow.after_commit.append(lambda key=task["key"], p=provider: self._integration_review_later(key, p))

    def heal_reviews(self) -> int:
        """Subtasks waiting for a review that nothing is running or queued for (a review lost before this
        control plane could react) get their review requested again."""
        with self.ctx.unit_of_work() as uow:
            uow.cur.execute(
                "SELECT s.id, s.task_id FROM subtasks s JOIN tasks t ON t.id = s.task_id WHERE s.state = 'IN_REVIEW' "
                "AND t.state IN ('RUNNING', 'FIX_REQUIRED') AND s.updated_at < now() - interval '2 minutes' "
                "AND NOT EXISTS (SELECT 1 FROM events r WHERE r.task_id = t.id AND r.type = 'RETRY_SCHEDULED' "
                "AND r.occurred_at > now() - interval '5 minutes') "
                "AND NOT EXISTS (SELECT 1 FROM executions e WHERE e.subtask_id = s.id AND e.role = 'REVIEWER' AND e.state = ANY(%s)) "
                "AND NOT EXISTS (SELECT 1 FROM pending_launches p WHERE p.subtask_id = s.id)", (list(ACTIVE),))
            stuck = uow.cur.fetchall()
        for row in stuck:
            with self.ctx.unit_of_work() as uow:
                self._subtask_review_failed(uow, row["task_id"], row["id"], "no review was running")
        # Tasks in REVIEW with a required integration review that nothing is running, queued, or recorded for.
        with self.ctx.unit_of_work() as uow:
            uow.cur.execute(
                "SELECT t.id FROM tasks t JOIN git_changes g ON g.task_id = t.id WHERE t.state = 'REVIEW' "
                "AND t.updated_at < now() - interval '2 minutes' "
                # One attempt every few minutes at most: a review that cannot start must not flood the task (T-56).
                "AND NOT EXISTS (SELECT 1 FROM events r WHERE r.task_id = t.id AND r.type = 'RETRY_SCHEDULED' "
                "AND r.occurred_at > now() - interval '5 minutes') AND NOT EXISTS (SELECT 1 FROM executions e WHERE e.task_id = t.id "
                "AND e.role = 'REVIEWER' AND e.subtask_id IS NULL AND e.state = ANY(%s)) "
                "AND NOT EXISTS (SELECT 1 FROM pending_launches p WHERE p.task_id = t.id AND p.kind = 'INTEGRATION_REVIEW')", (list(ACTIVE),))
            waiting = [r["id"] for r in uow.cur.fetchall()]
        for task_id in waiting:
            with self.ctx.unit_of_work() as uow:
                task = self._task(uow, task_id)  # locked: recheck what a concurrent finish or heal may have started
                if task["state"] != S.REVIEW or self._integration_review_pending(uow, task_id):
                    continue
                done = self._integration_reviewers_done(uow, task)
                needed = required_reviewer_set(self.reviews.developer_providers(uow, task))
                if not needed and not done:  # no agent developed the change: the fallback reviewer, as in _on_verification
                    needed = {self._route(uow, task, "IMPLEMENT") or "claude"}
                if not needed - done:
                    # Every review this pass needs is recorded, but nothing moved the task on (its handler ran while
                    # the task waited elsewhere): evaluate the gate now instead of waiting in REVIEW for ever.
                    self._integration_review_recorded(uow, task)
                for provider in sorted(needed - done):
                    self._integration_review_failed(uow, task_id, provider, f"no integration review by {provider} was running")
        return len(stuck) + len(waiting)

    def _integration_reviewers_done(self, uow: UnitOfWork, task: Row) -> set[str]:
        """Reviewers whose integration review of the integrated commit was recorded since verification last passed
        (the task's latest TESTING -> REVIEW). A retry that integrates the same commit again verifies and reviews it
        again: reviews from before it no longer count, or the task waits in REVIEW for ever (no review missing, none
        requested) and the gate reads a verdict the retry was meant to replace."""
        uow.cur.execute(
            "SELECT DISTINCT r.reviewer_provider FROM reviews r JOIN git_changes g ON g.task_id = r.task_id "
            "WHERE r.task_id = %s AND r.commit_sha = g.integration_sha AND r.subtask_id IS NULL "
            "AND r.created_at >= coalesce((SELECT max(occurred_at) FROM events WHERE task_id = %s "
            "AND type = 'TASK_STATE_CHANGED' AND data->>'from' = 'TESTING' AND data->>'to' = 'REVIEW'), '-infinity')",
            (task["id"], task["id"]))
        done = {r["reviewer_provider"] for r in uow.cur.fetchall()}
        uow.cur.execute("SELECT integration_sha FROM git_changes WHERE task_id = %s", (task["id"],))
        changes = uow.cur.fetchone()
        if changes and changes["integration_sha"]:
            done |= set(self.reviews.reused_approvals(uow, task, changes["integration_sha"]))
        return done

    def _launch_review(self, uow: UnitOfWork, task: Row, subtask: Row, request: dict[str, Any]) -> Row:
        # Review the subtask's own changes: from where its workspace started (its dependencies' work, if any).
        uow.cur.execute("SELECT base_sha FROM workspaces WHERE id = %s", (subtask["workspace_id"],))
        base = uow.cur.fetchone()["base_sha"]  # type: ignore[index]
        return self.reviews.request_review(uow, task, provider=request["reviewer"], principal=ORCHESTRATOR, ref=request["ref"],
                                           commit=request["head"], base=base, developers=[request["developer"]],
                                           scope=f"subtask {subtask['key']} ({subtask['title']})", subtask=subtask)

    def _on_review(self, uow: UnitOfWork, review: Row, execution: Row) -> None:
        task = self._task(uow, review["task_id"])
        if review["subtask_id"] is None:
            self._integration_review_recorded(uow, task)
            return
        uow.cur.execute("SELECT * FROM subtasks WHERE id = %s FOR UPDATE", (review["subtask_id"],))
        subtask = uow.cur.fetchone()
        if subtask is None or subtask["state"] != "IN_REVIEW":
            return
        if S(task["state"]) in WAITING_STATES:  # no launches now; the orchestrator decides when the task resumes
            approved = review["outcome"] == "APPROVED" and review["requirements_met"]
            self._set_subtask(uow, subtask, "ACCEPTED" if approved else "FIX_REQUIRED",
                              f"review by {review['reviewer_provider']}: {review['outcome'].lower()} (task was {task['state']})")
            if approved:
                self._refresh_ready(uow, task)
            uow.cur.execute("UPDATE tasks SET step_requested = true WHERE id = %s", (task["id"],))
            return
        config = self._config(uow, task)
        uow.cur.execute("SELECT severity, path, line, description FROM review_findings WHERE review_id = %s", (review["id"],))
        found = uow.cur.fetchall()
        blocking = [f for f in found if f["severity"] in BLOCKING_ALWAYS]
        follow_ups = review["outcome"] == "CHANGES_REQUESTED" and review["requirements_met"] and not blocking
        if follow_ups:
            # Only MEDIUM or LOW findings with the requirements met: accepted, the findings kept as follow-ups.
            self._event(uow, task, "REVIEW_FOLLOW_UPS", f"{subtask['key']}: {len(found)} non-blocking finding(s) by "
                        f"{review['reviewer_provider']} kept as follow-ups",
                        {"subtask": subtask["key"], "review": str(review["id"]),
                         "findings": [f"[{f['severity']}] {f['path'] or ''} {f['description'][:200]}" for f in found[:20]]})
        if (review["outcome"] == "APPROVED" and review["requirements_met"]) or follow_ups:
            self._set_subtask(uow, subtask, "ACCEPTED", f"approved by {review['reviewer_provider']}"
                              + (" (MEDIUM/LOW findings kept as follow-ups)" if follow_ups else ""))
            files = list((subtask["estimated_scope"] or {}).get("files") or [])
            if files:  # knowledge anchored to code this subtask changed must be re-confirmed
                uow.cur.execute("UPDATE knowledge_items SET trust = 'STALE', updated_at = now() WHERE project_id = %s "
                                "AND trust IN ('CONFIRMED', 'OBSERVED') AND anchors && %s", (task["project_id"], files))
            self._event(uow, task, "SUBTASK_ACCEPTED", f"{subtask['key']} approved by {review['reviewer_provider']}")
            self._refresh_ready(uow, task)
            if self._integrate_if_ready(uow, task) is None:
                ready = [s["key"] for s in self._subtasks(uow, task) if s["state"] in ("READY", "FIX_REQUIRED")]
                if ready:  # the orchestrator decides what starts next
                    self._input(uow, task, f"{subtask['key']} accepted; ready to start: {', '.join(ready)}",
                                {"subtask": subtask["key"], "ready": ready})
            return
        feedback = self._review_feedback(uow, review)
        cycles = int(subtask["review_cycles"]) + 1
        try:
            budgets.charge(uow, task, "review_cycles")
        except BudgetExhausted as exc:
            self._set_subtask(uow, subtask, "FIX_REQUIRED", "review-cycle budget exhausted", review_cycles=cycles)
            uow.after_commit.append(lambda key=task["key"], reason=str(exc): self.executions.pause_for_budget(key, reason))
            return
        uow.cur.execute("UPDATE subtasks SET review_cycles = %s, state = 'FIX_REQUIRED' WHERE id = %s", (cycles, subtask["id"]))
        subtask = {**subtask, "review_cycles": cycles, "state": "FIX_REQUIRED"}
        limit = int((config.get("review") or {}).get("cycle_limit", 2))
        developer = subtask["developer_provider"]
        if cycles <= limit:
            self._event(uow, task, "REVIEW_FIX_REQUESTED", f"{subtask['key']}: review cycle {cycles}/{limit}, back to {developer}")
            self._develop(uow, task, subtask, developer, extra=feedback, epoch=None, kind="FIX")
            return
        on_limit = (config.get("review") or {}).get("on_limit", "ALTERNATE_DEVELOPER")
        alternate = OTHER[developer]
        if on_limit == "ALTERNATE_DEVELOPER" and int(subtask["attempts"]) < 2 and alternate in self._available(uow):
            if task.get("delivery_mode") == "FEATURE":
                # One assignment holds the whole feature: rebuilding it from the base for the findings of one review lost
                # T-11's reviewed work (6,000 lines, one finding left). The alternate fixes the reviewed work instead.
                self._event(uow, task, "ALTERNATE_DEVELOPER",
                            f"{subtask['key']}: review limit reached; {alternate} continues on the reviewed work")
                uow.cur.execute("UPDATE subtasks SET review_cycles = 0, attempts = attempts + 1 WHERE id = %s", (subtask["id"],))
                self._develop(uow, task, {**subtask, "review_cycles": 0, "attempts": int(subtask["attempts"]) + 1},
                              alternate, extra=feedback, epoch=None, kind="FIX", retry=True)
                return
            self._event(uow, task, "ALTERNATE_DEVELOPER", f"{subtask['key']}: review limit reached; {alternate} starts a fresh attempt")
            uow.cur.execute("UPDATE subtasks SET review_cycles = 0 WHERE id = %s", (subtask["id"],))
            self._develop(uow, task, {**subtask, "review_cycles": 0}, alternate, extra=feedback, epoch=None, kind="DEVELOP", fresh=True, retry=True)
            return
        self._set_subtask(uow, subtask, "BLOCKED", f"review limit reached ({limit} cycles)")
        self._input(uow, task, f"{subtask['key']} is blocked: the review-cycle limit was reached", {"subtask": subtask["key"]})

    # ------------------------------------------------- integration and gate

    def _gate_failed_since_acceptance(self, uow: UnitOfWork, task: Row) -> bool:
        """The last Quality Gate failed and no subtask was accepted since: integrating again would verify, review and
        fail the same work. T-7 (perk-pass) was retried with its gate findings still open and spent a verification on
        the failed commit; a step decides instead (its context asks for fixes of the findings)."""
        uow.cur.execute("SELECT outcome, evaluated_at FROM quality_gate_evaluations WHERE task_id = %s "
                        "ORDER BY evaluated_at DESC LIMIT 1", (task["id"],))
        evaluation = uow.cur.fetchone()
        if evaluation is None or evaluation["outcome"] != "FAIL":
            return False
        uow.cur.execute("SELECT 1 FROM events WHERE task_id = %s AND type = 'SUBTASK_ACCEPTED' AND occurred_at > %s LIMIT 1",
                        (task["id"], evaluation["evaluated_at"]))
        return uow.cur.fetchone() is None

    def _integrate_if_ready(self, uow: UnitOfWork, task: Row, *, explicit: bool = False) -> str | None:
        subtasks = self._subtasks(uow, task)
        open_ = [s["key"] for s in subtasks if s["state"] not in ("ACCEPTED", "INTEGRATED", "CANCELLED")]
        if not subtasks or open_:
            if explicit:
                raise Conflict(f"not all subtasks are accepted: {', '.join(open_) or 'no plan'}")
            return None
        if task["state"] == S.FIX_REQUIRED:
            task = self._move(uow, task, S.RUNNING, reason="accepted corrections; reintegrating for verification")
        if task["state"] in (S.PLANNING, S.QUEUED):  # an accepted plan, re-planned or retried: nothing to develop
            task = self._move(uow, task, S.QUEUED, S.RUNNING, reason="every subtask accepted; integrating")
        if task["state"] != S.RUNNING:
            if explicit:
                raise Conflict(f"{task['key']} is {task['state']}")
            return None
        uow.cur.execute("SELECT 1 FROM executions WHERE task_id = %s AND spec->'purpose'->>'kind' = 'RESOLVE' "
                        "AND state = ANY(%s) LIMIT 1", (task["id"], list(ACTIVE)))
        if uow.cur.fetchone() is not None:
            return "conflict resolution running"
        uow.after_commit.append(lambda key=task["key"]: self._integrate_later(key))
        return "integration started"

    def integrate_again(self, uow: UnitOfWork, task_key: str) -> None:
        """Integrate an accepted plan again (its target moved): the same path as when its last subtask was accepted."""
        self._integrate_if_ready(uow, self.tasks.get(uow, task_key, lock=True))

    def _integrate_later(self, task_key: str) -> None:
        try:
            with self.ctx.unit_of_work() as uow:
                task = self.tasks.get(uow, task_key, lock=True)
                if task["state"] != S.RUNNING:
                    return
                if any(x["state"] not in ("ACCEPTED", "INTEGRATED", "CANCELLED") for x in self._subtasks(uow, task)):
                    return  # the plan changed since: unfinished work is not integrated
                result = self.git.integrate(uow, task_key)
                if not result["ok"]:
                    self._resolve_conflict(uow, self.tasks.get(uow, task_key, lock=True), result)
                    return
                self._move(uow, self.tasks.get(uow, task_key, lock=True), S.TESTING, reason="integrated; verifying")
        except ApiError as exc:
            with self.ctx.unit_of_work() as uow:
                task = self.tasks.get(uow, task_key, lock=True)
                self._input(uow, task, f"integration failed: {exc}")

    def _resolve_conflict(self, uow: UnitOfWork, task: Row, result: dict[str, Any]) -> None:
        """One agent-assisted resolution attempt per conflicting workspace (several subtasks may each conflict with
        the target), at most RESOLVE_ATTEMPTS per task, then block for intervention."""
        ref = result["conflicting_ref"]
        uow.cur.execute("SELECT count(*) AS n, count(*) FILTER (WHERE spec->'purpose'->>'ref' = %s) AS same FROM executions "
                        # Only resolutions that ran count: one that never started (no image, Docker error) is no attempt.
                        "WHERE task_id = %s AND spec->'purpose'->>'kind' = 'RESOLVE' AND (started_at IS NOT NULL OR state = ANY(%s))",
                        (ref, task["id"], list(ACTIVE)))
        attempts = uow.cur.fetchone()
        if int(attempts["same"]) or int(attempts["n"]) >= RESOLVE_ATTEMPTS:  # type: ignore[index]
            if S(task["state"]) in ACTIVE_STATES:
                task = self._move(uow, task, S.BLOCKED,
                                  reason="integration conflict persists after resolution; intervention required")
            self._input(uow, task, f"integration conflict in {', '.join(result['conflicts'][:5])} after a resolution attempt")
            return
        name = ref.rsplit("/", 1)[-1]
        uow.cur.execute("SELECT s.developer_provider FROM subtasks s JOIN workspaces w ON w.id = s.workspace_id WHERE w.name = %s",
                        (name,))
        row = uow.cur.fetchone()
        provider = (row or {}).get("developer_provider") or self._route(uow, task, "IMPLEMENT")
        try:
            with uow.cur.connection.transaction():  # a launch refused (budget, capacity) swaps no workspace (T-53)
                resolved = self.git.resolve_conflicts(uow, task["key"], provider=provider, principal=ORCHESTRATOR)
            uow.cur.execute("UPDATE executions SET spec = jsonb_set(spec, '{purpose}', coalesce(spec->'purpose', '{}'::jsonb) || %s) WHERE id = %s",
                            (jsonb({"kind": "RESOLVE", "ref": ref}), resolved["execution"]))
        except ApiError as exc:
            self._input(uow, task, f"integration conflict could not be handed to an agent: {exc}")

    def _on_verification(self, uow: UnitOfWork, verification: Row, state: str) -> None:
        if verification["purpose"] != "INTEGRATION":
            return
        task = self._task(uow, verification["task_id"])
        if task["state"] != S.TESTING:
            return
        if state != "PASSED":
            self._move(uow, task, S.FIX_REQUIRED, reason=f"verification {state.lower()}")
            self._input(uow, task, f"verification of the integrated change {state.lower()}: {(verification['error'] or '')[:200]}")
            return
        task = self._move(uow, task, S.REVIEW, reason="verification passed; integration review")
        developers = self.reviews.developer_providers(uow, task)
        for provider in sorted(required_reviewer_set(developers) or {self._route(uow, task, "IMPLEMENT") or "claude"}):
            uow.after_commit.append(lambda key=task["key"], p=provider: self._integration_review_later(key, p))

    def _on_paused(self, uow: UnitOfWork, task: Row, previous: str) -> None:
        """A step still running when its task is paused can only have its actions refused ("task is PAUSED": 14 whole
        steps thrown away in T-9 to T-11). Stop it now; the resumed task asks for a fresh step."""
        if task["state"] not in (S.PAUSED, S.PAUSED_BUDGET) or previous in (S.PAUSED, S.PAUSED_BUDGET):
            return
        uow.cur.execute("SELECT id FROM executions WHERE task_id = %s AND role = 'ORCHESTRATOR' AND state = ANY(%s)",
                        (task["id"], list(ACTIVE)))
        stopped = [row["id"] for row in uow.cur.fetchall()]
        for execution_id in stopped:
            self.executions.stop(uow, execution_id, actor="orchestration", reason="task paused: the step resumes with the task")
        if stopped:
            uow.cur.execute("UPDATE tasks SET step_requested = true WHERE id = %s", (task["id"],))

    def _on_resumed(self, uow: UnitOfWork, task: Row, previous: str) -> None:
        """A verification that finished while the task was paused found it outside TESTING and was not applied, so a
        resume into TESTING waited for a result that had already arrived (T-8, perk-pass: 88 minutes, nothing
        running). Resuming applies the latest one now if it verified the current integrated commit."""
        if previous not in (S.PAUSED, S.PAUSED_BUDGET) or task["state"] != S.TESTING:
            return
        uow.cur.execute("SELECT v.*, g.integration_sha FROM verifications v JOIN git_changes g ON g.task_id = v.task_id "
                        "WHERE v.task_id = %s AND v.purpose = 'INTEGRATION' ORDER BY v.created_at DESC LIMIT 1", (task["id"],))
        latest = uow.cur.fetchone()
        if latest is not None and latest["state"] in ("PASSED", "FAILED") and latest["commit_sha"] == latest["integration_sha"]:
            self._on_verification(uow, latest, latest["state"])

    def _integration_review_pending(self, uow: UnitOfWork, task_id: UUID, provider: str | None = None) -> bool:
        uow.cur.execute("SELECT (EXISTS (SELECT 1 FROM executions WHERE task_id = %s AND role = 'REVIEWER' AND subtask_id IS NULL "
                        "AND state = ANY(%s) AND (%s::text IS NULL OR provider = %s)) OR EXISTS (SELECT 1 FROM pending_launches "
                        "WHERE task_id = %s AND kind = 'INTEGRATION_REVIEW')) AS busy",
                        (task_id, list(ACTIVE), provider, provider, task_id))
        return bool(uow.cur.fetchone()["busy"])  # type: ignore[index]

    def _integration_review_later(self, task_key: str, provider: str) -> None:
        try:
            with self.ctx.unit_of_work() as uow:
                if self._held(uow, provider):
                    return  # no Git work while its reviewer is paused or out of credit; heal_reviews asks again later
                task = self.tasks.get(uow, task_key, lock=True)  # one request per provider, however many paths ask
                if task["state"] != S.REVIEW or self._integration_review_pending(uow, task["id"], provider):
                    return
                if provider in self._integration_reviewers_done(uow, task):
                    # Its approval of this same commit stands (FEATURE): no second identical review.
                    self._event(uow, task, "REVIEW_REUSED", f"{provider} already approved this commit; its review stands",
                                {"provider": provider})
                    self._integration_review_recorded(uow, task)
                    return
                self.reviews.request(uow, task_key, provider=provider, principal=ORCHESTRATOR)
        except CapacityFull as exc:
            # Temporary: every agent worker is busy (T-8, perk-pass: another task's orchestrator held a slot and the
            # task went back to FIX_REQUIRED, which re-plans). It waits in REVIEW; heal_reviews asks again later.
            with self.ctx.unit_of_work() as uow:
                self._note_waiting(uow, self.tasks.get(uow, task_key), "INTEGRATION_REVIEW", str(exc))
        except BudgetExhausted as exc:
            # The person decides whether to give it more (T-56): the task waits in PAUSED_BUDGET, which notifies them
            # and offers Raise budget; the raise returns it to REVIEW and the review is requested again.
            self.executions.pause_for_budget(task_key, str(exc))
        except ApiError as exc:
            with self.ctx.unit_of_work() as uow:
                task = self.tasks.get(uow, task_key, lock=True)
                self._input(uow, task, f"integration review by {provider} could not start: {exc}")
                if not isinstance(exc, UpstreamError) and task["state"] == S.REVIEW:
                    # The platform refused it (T-1, commercial-properties: the UI design of revised requirements was
                    # missing): asking again changes nothing. The orchestrator steps only in FIX_REQUIRED, not REVIEW;
                    # left here, the heal asked every 5 minutes for 15 hours and the runtime budget ran out twice.
                    self._move(uow, task, S.FIX_REQUIRED, reason=f"integration review by {provider} could not start: {exc}"[:300])

    def _integration_review_recorded(self, uow: UnitOfWork, task: Row) -> None:
        if task["state"] != S.REVIEW:
            return
        done = self._integration_reviewers_done(uow, task)
        needed = required_reviewer_set(self.reviews.developer_providers(uow, task))
        if needed and not needed <= done:
            return
        task = self._move(uow, task, S.QUALITY_GATE, reason="integration reviewed")
        uow.after_commit.append(lambda key=task["key"]: self._evaluate_later(key))

    def _evaluate_later(self, task_key: str) -> None:
        with self.ctx.unit_of_work() as uow:
            task = self.tasks.get(uow, task_key, lock=True)
            if task["state"] != S.QUALITY_GATE:
                return
            uow.cur.execute("SELECT * FROM git_changes WHERE task_id = %s", (task["id"],))
            changes = uow.cur.fetchone()
            remote = self.ctx.git.refs(self.git._context(uow, task_key)[1]["relative_path"], [changes["target_branch"]])["remote"]  # type: ignore[index]
            if remote["kind"] == "github" and changes["pushed_sha"] != changes["integration_sha"]:  # type: ignore[index]
                self.git.pull_request(uow, task_key)  # CI needs the PR (ARCHITECTURE.md section 6.4 step 5)
            self.gate.evaluate(uow, task_key)

    def _on_gate(self, uow: UnitOfWork, task: Row, evaluation: Row) -> None:
        task = self._task(uow, task["id"])
        if evaluation["outcome"] == "PASS" and task["state"] == S.READY_FOR_MERGE:
            try:
                with uow.cur.connection.transaction():
                    manifests.store(uow, self.ctx, task, "READY_FOR_MERGE")
            except Exception:  # noqa: BLE001 - the gate decision stands even if its manifest cannot be built
                log.exception("ready-for-merge manifest for %s failed", task["key"])
        if evaluation["outcome"] == "FAIL" and task["state"] == S.FIX_REQUIRED:
            failing = [f"{r['name']}: {r['detail']}" for r in evaluation["requirements"] if r["status"] == "FAIL"]
            self._input(uow, task, "Quality Gate failed: " + "; ".join(failing)[:250], {"evaluation": str(evaluation["id"])})
            uow.cur.execute("SELECT count(*) AS n FROM quality_gate_evaluations WHERE task_id = %s AND outcome = 'FAIL'",
                            (task["id"],))
            failures = int(uow.cur.fetchone()["n"])  # type: ignore[index]
            if failures % GATE_FAILURES_NOTICE == 0:
                # The loop is fixing the wrong thing or cannot fix it (T-9: 11 failed gates before it passed).
                self._event(uow, task, "GATE_FAILING_REPEATEDLY",
                            f"{task['key']}: Quality Gate failed {failures} times; last: " + "; ".join(failing)[:220],
                            {"failures": failures, "failing": [r["name"] for r in evaluation["requirements"] if r["status"] == "FAIL"]})

    # ----------------------------------------------------------- approvals

    def _on_waiting_approval(self, uow: UnitOfWork, approval: Row, approved: bool, principal: Principal) -> None:
        if approval["task_id"] is None:
            return
        task = self._task(uow, approval["task_id"])
        uow.cur.execute("UPDATE assumptions SET status = %s WHERE approval_id = %s RETURNING id",
                        ("APPROVED" if approved else "REJECTED", approval["id"]))
        if approved and (uow.cur.fetchone() is not None or (approval["subject"] or {}).get("kind") == "orchestrator_request"):
            # An assumption confirmed, or the orchestrator's question answered: nothing uses the approval later.
            # (A plan expansion stays APPROVED until the plan it is bound to is resubmitted.)
            self.approvals.mark_applied(uow, approval)
        if task["state"] != S.APPROVAL_REQUIRED:
            return
        if approved:
            self.tasks.transition(uow, task, S(task["resume_state"]), trigger=Trigger.APPROVAL, actor=principal.value,
                                  reason=f"{approval['action'].lower()} approved")
        else:
            self.tasks.transition(uow, task, S.BLOCKED, trigger=Trigger.APPROVAL, actor=principal.value,
                                  reason=f"{approval['action'].lower()} rejected")

    def _on_budget_increase(self, uow: UnitOfWork, approval: Row, approved: bool, principal: Principal) -> None:
        if approval["task_id"] is None or not approved:
            return
        task = self._task(uow, approval["task_id"])
        uow.cur.execute("SELECT * FROM budgets WHERE task_id = %s FOR UPDATE", (task["id"],))
        budget = uow.cur.fetchone()
        limits = dict(budget["limits"])  # type: ignore[index]
        for counter, amount in (approval["subject"].get("add") or {}).items():
            if counter in budgets.COUNTERS and limits.get(counter) is not None:
                limits[counter] = int(limits[counter]) + int(amount)
        uow.cur.execute("UPDATE budgets SET limits = %s, state = 'OK' WHERE task_id = %s", (jsonb(limits), task["id"]))
        self._event(uow, task, "BUDGET_RAISED", f"budget raised by {principal.value}: {approval['subject'].get('add')}")
        self.approvals.mark_applied(uow, approval)
        if task["state"] == S.PAUSED_BUDGET:
            task = self.tasks.transition(uow, task, S(task["resume_state"]), trigger=Trigger.APPROVAL, actor=principal.value,
                                         reason="budget raised")
        if S(task["state"]) not in WAITING_STATES:
            self.verifications.relaunch_waiting(uow, task)

    def request_budget_increase(self, uow: UnitOfWork, task_key: str, add: dict[str, int], *, principal: Principal) -> Row:
        task = self.tasks.get(uow, task_key, lock=True)
        unknown = set(add) - set(budgets.COUNTERS)
        if unknown or not add or any(int(v) <= 0 for v in add.values()):
            raise Conflict(f"budget increases name counters from {', '.join(budgets.COUNTERS)} with positive amounts")
        config = self._config(uow, task)
        return self.approvals.request(uow, action=ApprovalAction.BUDGET_INCREASE, project_id=task["project_id"], task_id=task["id"],
                                      subject={"add": {k: int(v) for k, v in add.items()}}, config_hash=config["_hash"],
                                      summary=f"{task_key}: raise budget by {add}", requested_by=principal.value, risk=Risk.MEDIUM,
                                      from_task_state=task["state"])

    # ------------------------------------------------------------ revisions

    def revise(self, uow: UnitOfWork, task_key: str, text: str, *, principal: Principal) -> dict[str, Any]:
        """Live requirement revision (section 43): a new USER version; the orchestrator analyses the impact."""
        task = self.tasks.get(uow, task_key, lock=True)
        if S(task["state"]) in (S.DONE, S.CANCELLED, S.FAILED, S.MERGING, S.VERIFYING):
            raise Conflict(f"{task_key} is {task['state']}")
        version = self._set_requirements(uow, task, text, source="USER", reason=f"revised by {principal.value}")
        if self._cancel_planning_waits(uow, task, "requirements revised") and task["state"] == S.APPROVAL_REQUIRED \
                and task["resume_state"]:
            # Back to where the wait started (PLANNING, or active work for a re-plan); the revision event makes the
            # orchestrator plan again, and a supervised plan asks for a new decision.
            task = self.tasks.transition(uow, self._task(uow, task["id"]), S(task["resume_state"]), trigger=Trigger.USER,
                                         actor=principal.value, reason="requirements revised: planning again")
        self._event(uow, task, "REQUIREMENTS_REVISED", f"requirements revised by {principal.value} ({version}); impact analysis "
                    "follows: keep, replan, cancel, or add subtasks", {"version": version}, actor=principal.value)
        if task["state"] == S.READY_FOR_MERGE:
            self.approvals.invalidate_open(uow, project_id=task["project_id"], task_id=task["id"], action=ApprovalAction.MERGE,
                                           reason="requirements revised")
            self._move(uow, task, S.RUNNING, reason="requirements revised")
        elif task["state"] in (S.TESTING, S.REVIEW, S.QUALITY_GATE):
            # The orchestrator only steps in PLANNING/QUEUED/RUNNING/FIX_REQUIRED: left here, the revision was never
            # analysed and the old requirements could still reach READY_FOR_MERGE (T-1, commercial-properties). The
            # verification, review, or gate in flight finds the task moved on and is not applied.
            self._move(uow, task, S.FIX_REQUIRED, reason="requirements revised: impact analysis")
        return {"task": task_key, "requirements": version}

    # ------------------------------------------------------------ inspection

    def inspect(self, uow: UnitOfWork, task_key: str) -> dict[str, Any]:
        task = self.tasks.get(uow, task_key)
        lease = self.leases.get(uow, task["id"])
        uow.cur.execute("SELECT type, outcome, reason, lease_epoch, created_at FROM orchestrator_actions WHERE task_id = %s "
                        "ORDER BY created_at DESC, seq DESC LIMIT 50", (task["id"],))
        recent = uow.cur.fetchall()
        uow.cur.execute("SELECT level, assumption, status FROM assumptions WHERE task_id = %s ORDER BY created_at", (task["id"],))
        assumptions = uow.cur.fetchall()
        uow.cur.execute("SELECT kind, reason, requested_at FROM pending_launches WHERE task_id = %s ORDER BY requested_at",
                        (task["id"],))
        pending = uow.cur.fetchall()
        return {"task": task_key, "state": task["state"],
                "lease": {k: lease[k] for k in ("holder", "provider", "epoch", "expires_at")} if lease else None,
                "requirements_version": task["current_requirements_version"], "plan_version": task["current_plan_version"],
                "subtasks": [{k: s[k] for k in ("key", "local_key", "kind", "title", "state", "state_reason", "risk",
                                                "developer_provider", "review_cycles", "attempts")} for s in self._subtasks(uow, task)],
                "assumptions": assumptions, "actions": recent, "pending_launches": pending, "budget": budgets.state(uow, task)}

    def decide_knowledge(self, uow: UnitOfWork, item_id: UUID, *, confirm: bool, principal: Principal) -> Row:
        uow.cur.execute("UPDATE knowledge_items SET trust = %s, updated_at = now(), provenance = provenance || %s "
                        "WHERE id = %s RETURNING *",
                        ("CONFIRMED" if confirm else "REJECTED", jsonb({"decided_by": principal.value}), item_id))
        item = uow.cur.fetchone()
        if item is None:
            raise NotFound("knowledge item not found")
        record_event(uow.cur, "KNOWLEDGE_DECIDED", actor=principal.value, project_id=item["project_id"],
                     summary=f"knowledge {'confirmed' if confirm else 'rejected'}: {item['title'][:200]}",
                     data={"id": str(item_id)}, pending=uow.events)
        return item

    # ----------------------------------------------------------------- sync

    def adopt_orphans(self) -> int:
        """Lead again the orchestrated tasks whose lease is missing or expired (a restarted or lost control plane),
        so they never wait forever; acquiring bumps the epoch, which fences anything decided under the old one."""
        adopted = 0
        with self.ctx.unit_of_work() as uow:
            uow.cur.execute(
                "SELECT t.* FROM tasks t LEFT JOIN task_leases l ON l.task_id = t.id WHERE t.state = ANY(%s) "
                "AND t.started_at IS NOT NULL AND (l.task_id IS NULL OR l.expires_at < now()) "
                "AND EXISTS (SELECT 1 FROM executions e WHERE e.task_id = t.id AND e.role = 'ORCHESTRATOR') FOR UPDATE OF t",
                ([s.value for s in STEP_STATES],))
            for task in uow.cur.fetchall():
                provider = self._route(uow, task, "PLANNING")
                if provider is None:
                    continue
                epoch = self.leases.acquire(uow, task["id"], provider)
                uow.cur.execute("UPDATE tasks SET step_requested = true WHERE id = %s", (task["id"],))
                self._event(uow, task, "LEASE_ADOPTED", f"orchestration resumed by {self.ctx.instance_id} with {provider} "
                            f"(epoch {epoch})", {"provider": provider, "epoch": epoch})
                adopted += 1
        return adopted

    def failback(self) -> int:
        """Return the lead to Claude (the preferred orchestrator) once it is available again, only at a safe
        checkpoint and not within FAILBACK_HOLD of the last failover (no flapping)."""
        if not (self.ctx.platform.get("orchestration") or {}).get("failback", True):
            return 0
        moved = 0
        with self.ctx.unit_of_work() as uow:
            if "claude" not in self._available(uow) or "codex" in paused(uow, self.ctx.provider_identity):
                return 0  # a person paused the current lead: its tasks wait for it, the lead never moves
            uow.cur.execute(
                "SELECT t.* FROM tasks t JOIN task_leases l ON l.task_id = t.id WHERE l.provider = 'codex' AND t.state = ANY(%s) "
                "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.task_id = t.id AND e.type = 'FAILOVER_COMPLETED' "
                "AND e.occurred_at > now() - %s) FOR UPDATE OF t", ([s.value for s in STEP_STATES], FAILBACK_HOLD))
            for task in uow.cur.fetchall():
                if not recovery.at_safe_checkpoint(uow, task):
                    continue
                recovery.checkpoint(uow, task, "failback to claude")
                epoch = self.leases.acquire(uow, task["id"], "claude")
                self._event(uow, task, "ORCHESTRATOR_FAILBACK", f"orchestration returned to claude (epoch {epoch})",
                            {"from": "codex", "to": "claude", "epoch": epoch})
                moved += 1
        return moved

    def watch_stalls(self) -> int:
        """Tell the person once when a working task has had nothing running and no event for STALL_MINUTES: every
        recovery path missed it (T-8 waited 88 minutes in TESTING with nothing running before anyone noticed)."""
        with self.ctx.unit_of_work() as uow:
            uow.cur.execute(
                "SELECT t.* FROM tasks t WHERE t.state = ANY(%s) "
                "AND NOT EXISTS (SELECT 1 FROM executions e WHERE e.task_id = t.id AND e.state = ANY(%s)) "
                "AND NOT EXISTS (SELECT 1 FROM pending_launches p WHERE p.task_id = t.id) "
                "AND NOT EXISTS (SELECT 1 FROM verifications v WHERE v.task_id = t.id AND v.state IN ('PREPARING', 'RUNNING')) "
                "AND (SELECT max(occurred_at) FROM events e WHERE e.task_id = t.id) < now() - make_interval(mins => %s) "
                "AND (SELECT type FROM events e WHERE e.task_id = t.id ORDER BY seq DESC LIMIT 1) <> 'TASK_STALLED'",
                (list(WORKING_STATES), list(ACTIVE), STALL_MINUTES))
            stalled = uow.cur.fetchall()
            for task in stalled:
                self._event(uow, task, "TASK_STALLED", f"{task['key']} has been in {task['state']} for over {STALL_MINUTES} "
                            f"minutes with nothing running; `ho recovery run` or `ho task retry {task['key']}` may move it",
                            {"state": task["state"], "idle_minutes": STALL_MINUTES}, actor="control-plane")
        return len(stalled)

    def sync(self) -> dict[str, int]:
        stats = {"steps": 0, "adopted": self.adopt_orphans(), "failback": self.failback(), "reviews_healed": self.heal_reviews(),
                 "launched": self.process_pending(), "stalled": self.watch_stalls()}
        with self.ctx.unit_of_work() as uow:
            uow.cur.execute(
                """
                SELECT t.id FROM tasks t JOIN task_leases l ON l.task_id = t.id
                WHERE t.state = ANY(%s) AND (t.step_requested OR EXISTS (
                    SELECT 1 FROM events e WHERE e.task_id = t.id AND e.seq > t.orchestrator_cursor_seq AND e.type = ANY(%s)))
                """,
                ([s.value for s in STEP_STATES], list(TRIGGERS)),
            )
            candidates = [r["id"] for r in uow.cur.fetchall()]
            uow.cur.execute("SELECT task_id FROM task_leases WHERE holder = %s", (self.ctx.instance_id,))
            for row in uow.cur.fetchall():
                self.leases.renew(uow, row["task_id"])
        with self.ctx.unit_of_work() as uow:  # final manifests for tasks that ended since the last pass
            uow.cur.execute("SELECT t.* FROM tasks t WHERE t.state IN ('DONE', 'CANCELLED', 'FAILED') AND t.started_at IS NOT NULL "
                            "AND NOT EXISTS (SELECT 1 FROM manifests m WHERE m.task_id = t.id AND m.kind = 'FINAL') LIMIT 20")
            for task in uow.cur.fetchall():
                try:
                    with uow.cur.connection.transaction():
                        manifests.store(uow, self.ctx, task, "FINAL")
                except Exception:  # noqa: BLE001 - a broken manifest must not stop orchestration
                    log.exception("final manifest for %s failed", task["key"])
        for task_id in candidates:
            with self.ctx.unit_of_work() as uow:
                task = self._task(uow, task_id)
                if S(task["state"]) in STEP_STATES and self.request_step(uow, task) is not None:
                    stats["steps"] += 1
        return stats


def _check_acyclic(graph: dict[str, list[str]]) -> None:
    seen: dict[str, int] = {}

    def visit(node: str) -> None:
        if seen.get(node) == 1:
            raise ValueError(f"the plan has a dependency cycle through {node}")
        if seen.get(node) == 2:
            return
        seen[node] = 1
        for dep in graph.get(node, []):  # a kept subtask may depend on one outside the new plan
            visit(dep)
        seen[node] = 2

    for node in graph:
        visit(node)


DUPLICATE_SIMILARITY = 0.8
RELATED_SIMILARITY = 0.4


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", text.lower())}


def _similarity(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0
