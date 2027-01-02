"""One task's health at a glance: where it is, how long it has waited, what went wrong, and what it cost.

Read-only; built from the durable records (events, executions, reviews, gate evaluations, usage) so the person sees
a stalling or looping task before it blocks (docs/operations.md, "Task health").
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from . import budgets
from .context import UnitOfWork
from .db import Row
from .events import ATTENTION_EVENTS
from .executions import ACTIVE

WAITING = ("BLOCKED", "PAUSED", "PAUSED_BUDGET", "AUTH_REQUIRED", "APPROVAL_REQUIRED")


def _minutes(since: datetime | None, now: datetime) -> float | None:
    return round((now - since).total_seconds() / 60, 1) if since else None


def _waits(changes: list[Row], now: datetime) -> dict[str, dict[str, float]]:
    """Time spent in each waiting state, from the task's state changes in order."""
    totals: dict[str, dict[str, float]] = {}
    for i, change in enumerate(changes):
        state = (change["data"] or {}).get("to")
        if state not in WAITING:
            continue
        end = changes[i + 1]["occurred_at"] if i + 1 < len(changes) else now
        entry = totals.setdefault(state, {"times": 0, "hours": 0.0})
        entry["times"] += 1
        entry["hours"] = round(entry["hours"] + (end - change["occurred_at"]).total_seconds() / 3600, 1)
    return totals


def task_health(uow: UnitOfWork, task: Row) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    tid = task["id"]
    uow.cur.execute("SELECT occurred_at, data FROM events WHERE task_id = %s AND type = 'TASK_STATE_CHANGED' ORDER BY seq", (tid,))
    changes = uow.cur.fetchall()
    uow.cur.execute("SELECT max(occurred_at) AS at FROM events WHERE task_id = %s", (tid,))
    last_event = uow.cur.fetchone()["at"]  # type: ignore[index]
    uow.cur.execute("SELECT role, provider, state, started_at, created_at FROM executions WHERE task_id = %s AND state = ANY(%s) "
                    "ORDER BY created_at", (tid, list(ACTIVE)))
    running = [{"role": r["role"], "provider": r["provider"], "state": r["state"],
                "minutes": _minutes(r["started_at"] or r["created_at"], now)} for r in uow.cur.fetchall()]
    uow.cur.execute("SELECT kind, reason FROM pending_launches WHERE task_id = %s ORDER BY requested_at", (tid,))
    pending = uow.cur.fetchall()
    uow.cur.execute("SELECT role, provider, state, result->>'status' AS status FROM executions WHERE task_id = %s", (tid,))
    agents: dict[str, dict[str, int]] = {}
    for r in uow.cur.fetchall():
        entry = agents.setdefault(f"{r['role'].lower()}:{r['provider']}", {"runs": 0, "blocked_or_failed": 0})
        entry["runs"] += 1
        entry["blocked_or_failed"] += int(r["state"] == "FAILED" or r["status"] in ("blocked", "failed"))
    uow.cur.execute("SELECT reviewer_provider, outcome, count(*) AS n FROM reviews WHERE task_id = %s GROUP BY 1, 2", (tid,))
    reviews: dict[str, dict[str, int]] = {}
    for r in uow.cur.fetchall():
        reviews.setdefault(r["reviewer_provider"], {})[r["outcome"]] = int(r["n"])
    uow.cur.execute("SELECT outcome, count(*) AS n FROM quality_gate_evaluations WHERE task_id = %s GROUP BY 1", (tid,))
    gates = {r["outcome"]: int(r["n"]) for r in uow.cur.fetchall()}
    uow.cur.execute("SELECT outcome, count(*) AS n FROM orchestrator_actions WHERE task_id = %s GROUP BY 1", (tid,))
    actions = {r["outcome"]: int(r["n"]) for r in uow.cur.fetchall()}
    uow.cur.execute("SELECT e.role, u.provider, u.units FROM usage_records u JOIN executions e ON e.id = u.execution_id "
                    "WHERE u.task_id = %s", (tid,))
    usage: dict[str, int] = {}
    for r in uow.cur.fetchall():
        key = f"{r['role'].lower()}:{r['provider']}"
        usage[key] = usage.get(key, 0) + budgets.usage_units(r["units"] or {})
    uow.cur.execute("SELECT type, summary, occurred_at FROM events WHERE task_id = %s AND type = ANY(%s) "
                    "ORDER BY seq DESC LIMIT 5", (tid, list(ATTENTION_EVENTS)))
    attention = [{"type": r["type"], "summary": r["summary"], "minutes_ago": _minutes(r["occurred_at"], now)}
                 for r in uow.cur.fetchall()]
    budget = budgets.state(uow, task)
    return {
        "task": task["key"], "state": task["state"], "state_reason": task.get("state_reason"),
        "minutes_in_state": _minutes(changes[-1]["occurred_at"] if changes else task["created_at"], now),
        "minutes_since_last_event": _minutes(last_event, now),
        "running": running, "pending_launches": pending,
        "waits": _waits(changes, now),
        "agents": agents, "reviews": reviews, "quality_gate": gates, "orchestrator_actions": actions,
        "usage_units": {"total": sum(usage.values()), "by_role": usage},
        "budget": {k: budget.get(k) for k in ("state", "limits", "consumed", "runtime_minutes")},
        "recent_attention": attention,
    }
