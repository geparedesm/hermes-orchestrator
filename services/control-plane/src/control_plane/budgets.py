"""Task budgets (MASTER_SPEC sections 30 and 70; docs/design/phase-7.md, change 3).

Every launch reserves what it may consume, atomically under the budget row lock, so concurrent
launches cannot overshoot a limit: one agent launch, a retry when it is one, and an estimated
provider-usage charge for agent executions. When the execution finishes the estimate is replaced
by the usage the CLI reported; an execution that was lost keeps the full reservation. Review
cycles and subtasks are charged when they happen. Thresholds: warning, optimize, and EXHAUSTED.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .context import UnitOfWork
from .db import Row, jsonb
from .errors import Conflict
from .events import record_event

# Provider units reserved per agent execution until its real usage is known (tokens).
DEFAULT_USAGE_RESERVATION = 200_000
# The least runtime a launch must still have: below it the task pauses for budget instead of starting an execution whose
# grant would expire within minutes (T-7, perk-pass: a tester given the last 3 minutes failed as "verification failed").
MIN_LAUNCH_MINUTES = 10
COUNTERS = ("runtime_minutes", "agent_launches", "retries", "review_cycles", "subtasks", "provider_usage_units")


class BudgetExhausted(Conflict):
    pass


def _lock(uow: UnitOfWork, task: Row) -> Row:
    uow.cur.execute("SELECT * FROM budgets WHERE task_id = %s FOR UPDATE", (task["id"],))
    budget = uow.cur.fetchone()
    assert budget is not None
    return budget


def runtime_minutes(task: Row) -> float:
    """Working time since the task started: waiting for people (approvals, pauses, logins, blocks) is excluded,
    and a finished task stops counting."""
    started = task.get("started_at")
    if not started:
        return 0.0
    end = task.get("completed_at") or datetime.now(timezone.utc)
    waited = float(task.get("waited_seconds") or 0)
    if task.get("waiting_since"):
        waited += max(0.0, (end - max(task["waiting_since"], started)).total_seconds())
    return max(0.0, (end - started).total_seconds() - waited) / 60


def _state(budget: Row, consumed: dict[str, Any], reserved: dict[str, Any], task: Row) -> tuple[str, str | None, float]:
    """Budget state and the counter closest to its limit."""
    limits = budget["limits"]
    usage = {**consumed, "runtime_minutes": runtime_minutes(task)}
    worst, worst_counter = 0.0, None
    for counter in COUNTERS:
        limit = limits.get(counter)
        if not limit:
            continue
        used = float(usage.get(counter, 0)) + float(reserved.get(counter, 0))
        percent = 100 * used / float(limit)
        if percent > worst:
            worst, worst_counter = percent, counter
    thresholds = budget["thresholds"]
    state = ("EXHAUSTED" if worst >= 100 else "OPTIMIZE" if worst >= thresholds["optimize_percent"]
             else "WARNING" if worst >= thresholds["warning_percent"] else "OK")
    return state, worst_counter, worst


def _save(uow: UnitOfWork, task: Row, budget: Row, consumed: dict[str, Any], reserved: dict[str, Any]) -> str:
    state, counter, percent = _state(budget, consumed, reserved, task)
    uow.cur.execute("UPDATE budgets SET consumed = %s, reserved = %s, state = %s, updated_at = now() WHERE task_id = %s",
                    (jsonb(consumed), jsonb(reserved), state, task["id"]))
    if state != budget["state"] and state != "OK":
        record_event(uow.cur, "BUDGET_THRESHOLD", actor="control-plane", project_id=task["project_id"], task_id=task["id"],
                     summary=f"{task['key']} budget {state.lower()}: {counter} at {percent:.0f}%",
                     data={"state": state, "counter": counter, "percent": round(percent)}, pending=uow.events)
    if state == "OPTIMIZE" and budget["state"] in ("OK", "WARNING") and counter:
        # Ask a person before the task pauses: a raise now avoids a PAUSED_BUDGET stop mid-work.
        limit = budget["limits"][counter]
        step = max(1, round(float(limit) / 2))
        record_event(uow.cur, "BUDGET_NEARLY_EXHAUSTED", actor="control-plane", project_id=task["project_id"],
                     task_id=task["id"], summary=f"{task['key']} has used {percent:.0f}% of {counter} ({limit}); "
                     f"to keep it running: ho task budget {task['key']} --add {counter}={step}",
                     data={"counter": counter, "percent": round(percent), "limit": limit,
                           "suggested_add": {counter: step}}, pending=uow.events)
    return state


def reserve(uow: UnitOfWork, task: Row, *, agent: bool, retry: bool = False, timeout_minutes: int,
            usage_estimate: int = DEFAULT_USAGE_RESERVATION) -> tuple[dict[str, int], int]:
    """Reserve one launch. Returns (reservation, timeout capped by the remaining runtime budget);
    raises BudgetExhausted when any limit would be exceeded."""
    budget = _lock(uow, task)
    limits, consumed, reserved = budget["limits"], dict(budget["consumed"]), dict(budget.get("reserved") or {})
    reservation = {"agent_launches": 1, **({"retries": 1} if retry else {}),
                   **({"provider_usage_units": usage_estimate} if agent else {})}
    blocked = _blocking(task, limits, consumed, reserved, reservation, timeout_minutes=timeout_minutes)
    if blocked is not None:
        raise BudgetExhausted(blocked[1])
    remaining = timeout_minutes
    if limits.get("runtime_minutes"):
        left = float(limits["runtime_minutes"]) - runtime_minutes(task)
        remaining = max(1, min(timeout_minutes, int(left)))
    consumed["agent_launches"] = int(consumed.get("agent_launches", 0)) + 1
    for counter, amount in reservation.items():
        if counter != "agent_launches":
            reserved[counter] = int(reserved.get(counter, 0)) + amount
    _save(uow, task, budget, consumed, reserved)
    return {k: v for k, v in reservation.items() if k != "agent_launches"}, remaining


def settle(uow: UnitOfWork, task: Row, reservation: dict[str, int] | None, *, usage_units: int | None, lost: bool) -> None:
    """Replace a reservation by what was really used. Unknown usage of a lost execution is charged in full."""
    if not reservation:
        return
    budget = _lock(uow, task)
    consumed, reserved = dict(budget["consumed"]), dict(budget.get("reserved") or {})
    for counter, amount in reservation.items():
        reserved[counter] = max(0, int(reserved.get(counter, 0)) - amount)
        if counter == "provider_usage_units":
            actual = amount if lost or usage_units is None else usage_units
        else:
            actual = amount
        consumed[counter] = int(consumed.get(counter, 0)) + int(actual)
    _save(uow, task, budget, consumed, reserved)


def release(uow: UnitOfWork, task: Row, reservation: dict[str, int] | None, *, refund_launch: bool = False) -> None:
    """Release a refused launch, including its immediate launch charge; caller clears its reservation atomically."""
    if reservation is None:
        return
    budget = _lock(uow, task)
    consumed, reserved = dict(budget["consumed"]), dict(budget.get("reserved") or {})
    if refund_launch:
        consumed["agent_launches"] = max(0, int(consumed.get("agent_launches", 0)) - 1)
    for counter, amount in reservation.items():
        reserved[counter] = max(0, int(reserved.get(counter, 0)) - amount)
    _save(uow, task, budget, consumed, reserved)


def charge(uow: UnitOfWork, task: Row, counter: str, amount: int = 1) -> None:
    """Charge review cycles or subtasks; raises BudgetExhausted beyond the limit."""
    budget = _lock(uow, task)
    consumed = dict(budget["consumed"])
    used = int(consumed.get(counter, 0)) + amount
    limit = budget["limits"].get(counter)
    if limit is not None and used > int(limit):
        raise BudgetExhausted(f"{task['key']} would exceed its {counter} budget ({limit})")
    consumed[counter] = used
    _save(uow, task, budget, consumed, dict(budget.get("reserved") or {}))


def require_available(uow: UnitOfWork, task: Row) -> None:
    """Check actual counters under lock, rather than trusting a cached threshold label."""
    budget = _lock(uow, task)
    current, counter, _ = _state(budget, budget["consumed"], budget.get("reserved") or {}, task)
    if current == "EXHAUSTED":
        raise BudgetExhausted(f"{task['key']} has exhausted its {counter} budget; request and approve an increase first")


def usage_units(units: dict[str, Any]) -> int:
    """Provider usage in tokens as reported by the CLI (cached reads excluded)."""
    return int(sum(int(units.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens")))


def _launch_minutes(timeout_minutes: int | None) -> int:
    """The runtime a launch needs left: MIN_LAUNCH_MINUTES, or its whole timeout when that is shorter."""
    return min(MIN_LAUNCH_MINUTES, timeout_minutes) if timeout_minutes else MIN_LAUNCH_MINUTES


def _blocking(task: Row, limits: dict[str, Any], consumed: dict[str, Any], reserved: dict[str, Any],
              reservation: dict[str, int], *, timeout_minutes: int | None = None) -> tuple[str, str] | None:
    """(counter, message) for the first limit a launch with `reservation` would exceed, or None."""
    for counter, amount in reservation.items():
        limit = limits.get(counter)
        if counter == "agent_launches":
            used = int(consumed.get(counter, 0)) + amount  # launches are charged immediately
        else:
            used = int(consumed.get(counter, 0)) + int(reserved.get(counter, 0)) + amount
        if limit is not None and used > int(limit):
            return counter, f"{task['key']} would exceed its {counter} budget ({limit})"
    if limits.get("runtime_minutes"):
        left = float(limits["runtime_minutes"]) - runtime_minutes(task)
        if left <= 0:
            return "runtime_minutes", f"{task['key']} used its {limits['runtime_minutes']} minutes of runtime"
        if left < _launch_minutes(timeout_minutes):
            return "runtime_minutes", (f"{task['key']} has {left:.0f} of its {limits['runtime_minutes']} minutes of runtime left, "
                                       f"less than the {_launch_minutes(timeout_minutes)} a launch needs")
    return None


def paused_counter(reason: str | None) -> str | None:
    """The counter a budget pause names ("would exceed its <counter> budget", "used its N minutes of runtime")."""
    text = reason or ""
    if "minutes of runtime" in text:
        return "runtime_minutes"
    return next((c for c in COUNTERS if f"its {c} budget" in text), None)


def still_blocking(uow: UnitOfWork, task: Row) -> str | None:
    """For a task paused for budget: the counter that caused the pause if it still leaves no room for what was being
    started (the same rule that paused it), "unknown" when the pause names no counter, or None when it can resume.
    Other counters are not judged here: if the resumed work hits one, it pauses again naming it."""
    counter = paused_counter(task.get("state_reason"))
    if counter is None:
        return "unknown"
    uow.cur.execute("SELECT * FROM budgets WHERE task_id = %s", (task["id"],))
    budget = uow.cur.fetchone()
    if budget is None:
        return None
    limit = budget["limits"].get(counter)
    if limit is None:
        return None
    if counter == "runtime_minutes":  # as at admission: a launch needs MIN_LAUNCH_MINUTES left
        return counter if float(limit) - runtime_minutes(task) < MIN_LAUNCH_MINUTES else None
    # As at admission (_blocking): launches are charged immediately; other counters also count what running work reserved.
    used = int(budget["consumed"].get(counter, 0))
    if counter != "agent_launches":
        used += int((budget.get("reserved") or {}).get(counter, 0))
    needed = DEFAULT_USAGE_RESERVATION if counter == "provider_usage_units" else 1  # only agent launches reserve usage
    return counter if used + needed > int(limit) else None


def state(uow: UnitOfWork, task: Row) -> dict[str, Any]:
    uow.cur.execute("SELECT * FROM budgets WHERE task_id = %s", (task["id"],))
    budget = uow.cur.fetchone()
    if budget is None:
        return {}
    return {"state": budget["state"], "limits": budget["limits"], "consumed": budget["consumed"],
            "reserved": budget.get("reserved") or {}, "runtime_minutes": round(runtime_minutes(task), 1)}
