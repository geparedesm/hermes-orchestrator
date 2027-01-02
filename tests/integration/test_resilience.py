# ruff: noqa: F811 - the fixtures imported from test_orchestration are requested by name
"""Resilience fixes from the T-1..T-11 review (docs: the January 2027 report): fewer blocked tasks, fewer wasted runs."""

from __future__ import annotations

import pytest

from test_orchestration import (  # type: ignore[import-not-found]  # noqa: F401 - fixtures are used by name
    CHANGES, DONE, active, actions, agents, answer, develop, executions, plan_and_start, plan_item, q, repo, review_verdict,
    state, step, subtasks, task,
)

pytestmark = [pytest.mark.integration, pytest.mark.orchestration]

BLOCKED = {**DONE, "status": "blocked", "summary": "The feature is incomplete.", "blocked_reason": "incomplete"}


def test_a_dependency_named_by_its_platform_key_means_that_subtask(api, services, agents, repo, task):
    """T-10: a plan depending on "T-10-9" was refused as depending on an unknown subtask."""
    plan_and_start(services, agents, task, plan_item("a"), plan_item("c"))
    [dev] = active(services, task, "DEVELOPER")
    develop(services, agents, repo, dev, {"a.py": "a = 1\n"})
    review_verdict(services, agents, active(services, task, "REVIEWER")[0])
    platform_key = subtasks(services, task)["a"]["key"]
    step(services, agents, task, {"type": "SET_PLAN", "subtasks": [plan_item("a"), plan_item("c"),
                                                                    plan_item("b", depends_on=[platform_key])]})
    assert actions(services, task)[-1][1] == "ACCEPTED", actions(services, task)[-1]
    [dep] = q(services, "SELECT x.local_key FROM subtask_dependencies d JOIN subtasks s ON s.id = d.subtask_id "
              "JOIN subtasks x ON x.id = d.depends_on_subtask_id WHERE s.local_key = 'b'")
    assert dep["local_key"] == "a"


def test_an_unknown_key_after_a_refused_plan_names_the_plan_as_the_cause(api, services, agents, task):
    """T-7/T-9: the request for the key a refused SET_PLAN would have created said only "unknown subtask"."""
    step(services, agents, task, {"type": "SET_REQUIREMENTS", "text": "Greeting endpoint returns hello."},
         {"type": "SET_PLAN", "subtasks": [plan_item("api", depends_on=["nothing"])]},
         {"type": "REQUEST_EXECUTION", "subtask": "api", "provider": "codex"})
    plan, request = actions(services, task)[-2:]
    assert plan[1] == "REJECTED" and request[1] == "REJECTED"
    assert "this step's SET_PLAN was rejected" in request[2]


def test_pausing_stops_the_running_step_without_counting_a_failure(api, services, agents, task):
    """T-9..T-11: 14 steps still running at a pause were finished only to have every action refused."""
    [step_run] = active(services, task, "ORCHESTRATOR")
    api.post(f"/v1/tasks/{task}/pause", {})
    assert q(services, "SELECT state FROM executions WHERE id = %s", step_run["id"])[0]["state"] in ("STOPPING", "CANCELLED")
    agents.finish_agent(str(step_run["id"]), b"", exit_code=137)
    services.scheduler.run_once()
    row = q(services, "SELECT orchestrator_failures, step_requested FROM tasks WHERE key = %s", task)[0]
    assert row["orchestrator_failures"] == 0 and row["step_requested"]
    api.post(f"/v1/tasks/{task}/resume", {})
    services.scheduler.run_once()
    assert len(active(services, task, "ORCHESTRATOR")) == 1  # a fresh step after the resume


def test_a_feature_implementation_goes_to_the_feature_developer(api, services, agents, task):
    """T-9/T-11: quota routing gave whole features to Codex, which ended most runs "incomplete" within minutes."""
    step(services, agents, task, {"type": "SET_REQUIREMENTS", "text": "Greeting endpoint returns hello."},
         {"type": "SET_PLAN", "subtasks": [plan_item("a")]})
    q(services, "UPDATE tasks SET delivery_mode = 'FEATURE' WHERE key = %s", task)  # stand-in for a FEATURE task
    step(services, agents, task, {"type": "REQUEST_EXECUTION", "subtask": "a", "provider": "codex"})
    [dev] = active(services, task, "DEVELOPER")
    assert dev["provider"] == "claude"


def test_a_developer_that_gives_up_twice_hands_over_to_the_other(api, services, agents, repo, task):
    plan_and_start(services, agents, task)  # codex develops a
    [dev] = active(services, task, "DEVELOPER")
    answer(services, agents, dev["id"], BLOCKED)
    step(services, agents, task, {"type": "REJECT_SUBTASK", "subtask": "a", "text": "Finish it."},
         {"type": "REQUEST_EXECUTION", "subtask": "a", "prompt": "Finish it."})
    [dev] = active(services, task, "DEVELOPER")
    assert dev["provider"] == "codex"  # one give-up: the fix stays with its developer
    answer(services, agents, dev["id"], BLOCKED)
    step(services, agents, task, {"type": "REJECT_SUBTASK", "subtask": "a", "text": "Finish it."},
         {"type": "REQUEST_EXECUTION", "subtask": "a", "prompt": "Finish it."})
    [dev] = active(services, task, "DEVELOPER")
    assert dev["provider"] == "claude", actions(services, task)[-2:]


def test_a_result_that_cannot_be_applied_fails_after_a_few_passes(api, services, agents, task, monkeypatch):
    """T-11: a TypeError while applying a step's result was retried for over an hour and nobody was told."""
    [step_run] = active(services, task, "ORCHESTRATOR")

    def broken(*_args, **_kwargs):
        raise TypeError("'NoneType' object is not subscriptable")

    monkeypatch.setattr(services.executions, "_record_agent_result", broken)
    agents.finish_agent(str(step_run["id"]), b"{}", exit_code=0)
    for _ in range(6):
        services.scheduler.run_once()
    assert q(services, "SELECT state FROM executions WHERE id = %s", step_run["id"])[0]["state"] == "FAILED"
    assert q(services, "SELECT count(*) AS n FROM events WHERE type = 'TASK_STALLED'")[0]["n"] == 1
    assert q(services, "SELECT count(*) AS n FROM notifications WHERE payload->>'type' = 'TASK_STALLED'")[0]["n"] == 1


def test_an_integration_review_sees_its_previous_round(api, services, agents, repo, task):
    """T-11: each integration round found one new HIGH; the next round now gets what it found and the commit it saw."""
    from test_orchestration import _to_integration_review  # type: ignore[import-not-found]

    first = _to_integration_review(services, agents, repo, task)
    prompt = agents.specs[str(first["id"])]["inputs"]["prompt.md"]
    assert "HIGH or CRITICAL only when" in prompt and "Report every blocking problem in this one review" in prompt
    assert "## Your previous round" not in prompt
    review_verdict(services, agents, first, CHANGES)
    with services.ctx.unit_of_work() as uow:
        row = services.tasks.get(uow, task)
        lines = services.reviews._previous_round(uow, row, first["provider"], "f" * 40)
    text = "\n".join(lines)
    assert "## Your previous round" in text and "No test covers the greeting" in text


def test_a_feature_task_gets_the_feature_budget(api, services, agents, repo, task):
    """T-7..T-11 each needed manual raises: a FEATURE task's one long development now has room for its rounds."""
    key = api.post("/v1/tasks", {"project": "demo", "request": "Add a farewell endpoint", "delivery_mode": "FEATURE"}).json()["key"]
    feature = api.get(f"/v1/tasks/{key}/budget").json()["limits"]
    normal = api.get(f"/v1/tasks/{task}/budget").json()["limits"]
    assert feature["agent_launches"] == 150 and feature["review_cycles"] == 8 and feature["runtime_minutes"] == 900
    assert normal["agent_launches"] == 40 and feature["subtasks"] == normal["subtasks"]


def test_a_budget_near_its_limit_asks_the_person_before_pausing(api, services, agents, task):
    from control_plane import budgets

    with services.ctx.unit_of_work() as uow:
        row = services.tasks.get(uow, task, lock=True)
        budget = q(services, "SELECT * FROM budgets WHERE task_id = %s", row["id"])[0]
        consumed = {**budget["consumed"], "agent_launches": round(budget["limits"]["agent_launches"] * 0.9)}
        assert budgets._save(uow, row, budget, consumed, budget["reserved"] or {}) == "OPTIMIZE"
    [event] = q(services, "SELECT summary, data FROM events WHERE type = 'BUDGET_NEARLY_EXHAUSTED'")
    assert f"ho task budget {task} --add agent_launches=20" in event["summary"]
    assert q(services, "SELECT priority FROM notifications WHERE payload->>'type' = 'BUDGET_NEARLY_EXHAUSTED'")[0]["priority"] == "ATTENTION"


def test_a_long_feature_session_starts_fresh_in_the_same_workspace(api, services, agents, repo, task, monkeypatch):
    """T-9..T-11: each resumed round re-read the whole conversation; after a few rounds a fresh session is cheaper."""
    from control_plane import orchestration

    monkeypatch.setattr(orchestration, "MAX_SESSION_ROUNDS", 1)
    plan_and_start(services, agents, task)
    [dev] = active(services, task, "DEVELOPER")
    q(services, "UPDATE tasks SET delivery_mode = 'FEATURE' WHERE key = %s", task)
    develop(services, agents, repo, dev, {"a.py": "x = 1\n"})
    review_verdict(services, agents, active(services, task, "REVIEWER")[0], CHANGES)
    [fix] = active(services, task, "DEVELOPER")
    assert fix["workspace"] == dev["workspace"] and fix["resume_of"] is None
    assert "Earlier sessions already worked in this workspace" in agents.specs[str(fix["id"])]["inputs"]["prompt.md"]
    assert q(services, "SELECT count(*) AS n FROM events WHERE type = 'SESSION_REFRESHED'")[0]["n"] == 1


def test_a_feature_approval_of_the_same_commit_stands_for_the_integration_review(api, services, agents, repo, task):
    """T-11: Claude approved the same commit at the subtask and at the integration review, 15 minutes apart, 4 times."""
    from test_orchestration import finish_verification  # type: ignore[import-not-found]

    plan_and_start(services, agents, task)
    q(services, "UPDATE tasks SET delivery_mode = 'FEATURE' WHERE key = %s", task)  # stand-in for a FEATURE task
    [dev] = active(services, task, "DEVELOPER")
    develop(services, agents, repo, dev, {"a.py": "print('hello')\n"})
    [review] = active(services, task, "REVIEWER")
    review_verdict(services, agents, review)
    finish_verification(services, agents, task)
    services.scheduler.run_once()
    assert not active(services, task, "REVIEWER")
    assert q(services, "SELECT count(*) AS n FROM events WHERE type = 'REVIEW_REUSED'")[0]["n"] == 1
    [gate] = q(services, "SELECT requirements FROM quality_gate_evaluations ORDER BY evaluated_at DESC LIMIT 1")
    assert {r["name"]: r["status"] for r in gate["requirements"]}["cross_review"] == "PASS"


def test_two_refused_steps_in_a_row_tell_the_person(api, services, agents, task):
    for _ in range(2):
        step(services, agents, task, {"type": "REQUEST_EXECUTION", "subtask": "nope", "provider": "codex"})
    [event] = q(services, "SELECT summary FROM events WHERE type = 'ORCHESTRATOR_REJECTED_REPEATEDLY'")
    assert "REQUEST_EXECUTION" in event["summary"]


def test_a_working_task_with_nothing_running_is_reported_once(api, services, agents, task, monkeypatch):
    from control_plane import orchestration

    monkeypatch.setattr(orchestration, "STALL_MINUTES", 0)  # events are append-only: shorten the wait instead
    [step_run] = active(services, task, "ORCHESTRATOR")
    q(services, "UPDATE executions SET state = 'SUCCEEDED' WHERE id = %s", step_run["id"])  # stand-in: nothing running
    assert services.orchestration.watch_stalls() == 1
    assert services.orchestration.watch_stalls() == 0
    assert q(services, "SELECT priority FROM notifications WHERE payload->>'type' = 'TASK_STALLED'")[0]["priority"] == "ATTENTION"


def test_task_health_summarizes_waits_failures_and_usage(api, services, agents, repo, task):
    plan_and_start(services, agents, task)
    health = api.get(f"/v1/tasks/{task}/health").json()
    assert health["state"] == "RUNNING" and health["running"][0]["role"] == "DEVELOPER"
    assert health["orchestrator_actions"]["ACCEPTED"] >= 3
    assert health["usage_units"]["total"] > 0 and "orchestrator:claude" in health["usage_units"]["by_role"]


def test_a_ui_task_without_a_pen_key_is_flagged_when_created(api, services, agents, task):
    key = api.post("/v1/tasks", {"project": "demo", "request": "Add a settings page", "ui_design_required": True}).json()["key"]
    [event] = q(services, "SELECT summary FROM events WHERE type = 'TASK_PREFLIGHT'")
    assert key in event["summary"] and "PEN_CLI_KEY" in event["summary"]
