"""Dashboard logins against the real pinned CLIs (docs/design/web-login.md). Needs Internet: the CLIs reach their
provider through the login's own egress proxy. Throwaway identity only; no real account is signed in: Claude gets a
code the provider refuses, Codex is cancelled while it waits."""

from __future__ import annotations

import time

import pytest

from agent_manager import logins

pytestmark = [pytest.mark.docker, pytest.mark.internet]
IDENTITY = "weblogin"


def wait(manager, session_id, states, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        view = manager.get(session_id)
        if view["state"] in states:
            return view
        time.sleep(0.5)
    raise AssertionError(f"login stayed {manager.get(session_id)['state']}")


def leftovers(client, session_id):
    filters = {"label": f"ho.login={session_id}"}
    return client.containers.list(all=True, filters=filters) + client.networks.list(filters=filters)


@pytest.fixture
def fresh(client):
    for provider in ("claude", "codex"):
        try:
            client.volumes.get(f"cred-{provider}-{IDENTITY}").remove(force=True)
        except Exception:  # noqa: BLE001 - absent
            pass


def test_claude_login_shows_its_url_takes_a_code_and_cleans_up(ops, client, fresh):
    manager = logins.Logins(ops)
    started = manager.start("claude", IDENTITY)
    assert manager.start("claude", IDENTITY)["id"] == started["id"]
    view = wait(manager, started["id"], {"WAITING", "FAILED"})
    assert view["state"] == "WAITING", view
    assert view["url"].startswith("https://claude.com/") and view["needs_code"]
    login = client.containers.list(filters={"label": [f"ho.login={started['id']}", "ho.kind=login"]})[0]
    host = login.attrs["HostConfig"]
    assert host["LogConfig"]["Type"] == "none" and host["ReadonlyRootfs"] and host["CapDrop"] == ["ALL"]
    assert [m["Name"] for m in login.attrs["Mounts"] if m["Type"] == "volume"] == [f"cred-claude-{IDENTITY}"]
    assert client.networks.get(host["NetworkMode"]).attrs["Internal"] is True
    volume = client.volumes.get(f"cred-claude-{IDENTITY}")
    assert volume.attrs["Labels"]["ho.credential"] == f"claude/{IDENTITY}"

    manager.submit_code(started["id"], "not-a-real-code-123#bogus-state")
    done = wait(manager, started["id"], {"SUCCEEDED", "FAILED"})
    assert done["state"] == "FAILED" and done["reason"] == "CODE_REJECTED" and done["url"] is None
    time.sleep(1)
    assert leftovers(client, started["id"]) == []
    assert manager.acknowledge(started["id"])["first"] is True


def test_codex_device_login_can_be_cancelled(ops, client, fresh):
    manager = logins.Logins(ops)
    started = manager.start("codex", IDENTITY)
    view = wait(manager, started["id"], {"WAITING", "FAILED"})
    assert view["state"] == "WAITING", view
    assert view["url"] == "https://auth.openai.com/codex/device" and view["user_code"] and not view["needs_code"]
    assert manager.cancel(started["id"])["reason"] == "CANCELLED"
    deadline = time.monotonic() + 30
    while leftovers(client, started["id"]) and time.monotonic() < deadline:
        time.sleep(0.5)
    assert leftovers(client, started["id"]) == []


def test_the_reaper_removes_logins_no_session_owns(ops, client, fresh):
    first = logins.Logins(ops)
    started = first.start("codex", IDENTITY)
    wait(first, started["id"], {"WAITING", "FAILED"})
    logins.Logins(ops).reap()  # a restarted Agent Manager knows no sessions
    deadline = time.monotonic() + 30
    while leftovers(client, started["id"]) and time.monotonic() < deadline:
        time.sleep(0.5)
    assert leftovers(client, started["id"]) == []
    assert wait(first, started["id"], {"SUCCEEDED", "FAILED"})["state"] == "FAILED"
