"""Dashboard logins in Agent Manager (docs/design/web-login.md): what leaves the CLI output, and session rules.

The output below is what the pinned CLIs print (captured from throwaway containers; the codes are fake)."""

from __future__ import annotations

import socket
import struct
from datetime import datetime, timedelta, timezone

import pytest

from agent_manager import logins
from agent_manager.plan import Rejected

CLAUDE_OUTPUT = (
    "Opening browser to sign in…\n"
    "If the browser didn't open, visit: \x1b]8;;https://claude.com/cai/oauth/authorize?code=true&client_id=abc"
    "&redirect_uri=https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback&state=xyz\x07"
    "https://claude.com/cai/oauth/authorize?code=true&client_id=abc&redirect_uri=https%3A%2F%2Fplatform.claude.com"
    "%2Foauth%2Fcode%2Fcallback&state=xyz\x1b]8;;\x07\n"
    "Paste code here if prompted > "
)
CODEX_OUTPUT = (
    "Welcome to Codex [v\x1b[90m0.159.2\x1b[0m]\n\x1b[90mOpenAI's command-line coding agent\x1b[0m\n\n"
    "Follow these steps to sign in with ChatGPT using device code authorization:\n\n"
    "1. Open this link in your browser and sign in to your account\n   \x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n\n"
    "2. Enter this one-time code \x1b[90m(expires in 15 minutes)\x1b[0m\n   \x1b[94mW6VX-C1Z5S\x1b[0m\n\n"
)


def session(provider: str) -> logins.Session:
    now = datetime.now(timezone.utc)
    return logins.Session("0b6a4c1e-8a57-4f5e-9b1c-2d3e4f5a6b7c", provider, "default", now, now + timedelta(minutes=15))


def test_only_an_allowlisted_https_url_is_taken():
    assert logins.find_url("claude", logins.clean(CLAUDE_OUTPUT)).startswith("https://claude.com/cai/oauth/authorize?")
    assert logins.find_url("codex", logins.clean(CODEX_OUTPUT)) == "https://auth.openai.com/codex/device"
    for text in ("visit http://claude.com/x", "visit https://evil.example/claude.com", "https://claude.com.evil.io/a",
                 "https://user@claude.com/a", "https://claude.com:8443/a", "https://auth.openai.com/codex/device"):
        assert logins.find_url("claude", text) is None, text
    assert logins.find_url("codex", "https://claude.com/cai/oauth/authorize") is None


def test_the_device_code_follows_the_url():
    text = logins.clean(CODEX_OUTPUT)
    url = logins.find_url("codex", text)
    assert logins.find_device_code(text, text.find(url) + len(url)) == "W6VX-C1Z5S"
    assert "\x1b" not in text


def feed(s: logins.Session, text: str, chunk: int) -> logins.Logins:
    manager = logins.Logins(ops=None)
    for i in range(0, len(text), chunk):
        manager._observe(s, text[i:i + chunk])
    return manager


@pytest.mark.parametrize("chunk", [1, 7, 64, 10_000])
def test_output_split_anywhere_still_yields_the_whole_url(chunk):
    s = session("claude")
    feed(s, CLAUDE_OUTPUT, chunk)
    assert s.state == "WAITING" and s.url.endswith("state=xyz") and s.output == ""
    view = s.view()
    assert view["needs_code"] and view["url"] == s.url and view["user_code"] is None
    c = session("codex")
    feed(c, CODEX_OUTPUT, chunk)
    assert c.state == "WAITING" and c.user_code == "W6VX-C1Z5S" and not c.view()["needs_code"]


def test_output_without_a_url_shows_nothing_and_is_bounded():
    s = session("claude")
    feed(s, "error: something went wrong at https://example.com/help\n" * 3000, 4096)
    assert s.state == "STARTING" and s.url is None and len(s.output) <= logins.MAX_OUTPUT
    assert s.view()["url"] is None


class FakeSocket:
    def __init__(self) -> None:
        self.sent = b""

    def sendall(self, data: bytes) -> None:
        self.sent += data


def test_a_code_is_sent_once_and_only_in_the_expected_shape():
    manager = logins.Logins(ops=None)
    s = session("claude")
    manager._sessions[s.id] = s
    s.socket = FakeSocket()
    with pytest.raises(logins.LoginConflict):
        manager.submit_code(s.id, "abcdefgh#state")  # still starting: no URL shown yet
    feed(s, CLAUDE_OUTPUT, 64)
    with pytest.raises(Rejected):
        manager.submit_code(s.id, "abc def; rm -rf /")
    assert manager.submit_code(s.id, "abcdefgh123#state")["state"] == "VERIFYING"
    assert s.socket.sent == b"abcdefgh123#state\n"
    with pytest.raises(logins.LoginConflict):
        manager.submit_code(s.id, "abcdefgh123#state")
    codex = session("codex")
    codex.id = "1b6a4c1e-8a57-4f5e-9b1c-2d3e4f5a6b7c"
    manager._sessions[codex.id] = codex
    with pytest.raises(logins.LoginConflict):
        manager.submit_code(codex.id, "abcdefgh123")


def test_a_finished_login_hides_its_url_and_is_acknowledged_once():
    manager = logins.Logins(ops=None)
    s = session("codex")
    manager._sessions[s.id] = s
    feed(s, CODEX_OUTPUT, 64)
    assert manager.acknowledge(s.id)["first"] is False  # still waiting
    assert manager.finished() == []
    manager._finish(s, "SUCCEEDED", None)
    view = manager.get(s.id)
    assert view["state"] == "SUCCEEDED" and view["url"] is None and view["user_code"] is None
    assert [v["id"] for v in manager.finished()] == [s.id]  # listed for the control plane's scheduler
    assert manager.acknowledge(s.id)["first"] is True
    assert manager.finished() == []
    assert manager.acknowledge(s.id)["first"] is False
    manager._finish(s, "FAILED", "LOGIN_FAILED")  # a finished login does not change again
    assert manager.get(s.id)["state"] == "SUCCEEDED"
    with pytest.raises(logins.LoginNotFound):
        manager.get("2b6a4c1e-8a57-4f5e-9b1c-2d3e4f5a6b7c")


def test_failure_messages_are_fixed_text():
    s = session("claude")
    s.state, s.reason = "FAILED", "CODE_REJECTED"
    assert s.view()["message"] == logins.REASONS["CODE_REJECTED"]


def test_the_attached_stream_is_demultiplexed():
    left, right = socket.socketpair()
    s = session("codex")
    s.socket = left
    payload = CODEX_OUTPUT.encode()
    frames = b"".join(struct.pack(">BxxxI", 1, len(part)) + part for part in (payload[:50], payload[50:]))
    right.sendall(frames)
    right.close()
    logins.Logins(ops=None)._read(s)
    assert s.state == "WAITING" and s.user_code == "W6VX-C1Z5S"


def test_a_claude_url_cut_short_is_not_shown():
    """Wrapped output must not yield half a sign-in URL: a usable one carries its OAuth parameters."""
    cut = "visit: https://claude.com/cai/oauth/authorize?code=true&client_id=abc\n&redirect_uri=x&state=y\n"
    assert logins.find_url("claude", logins.clean(cut)) is None
    s = session("claude")
    feed(s, cut, 16)
    assert s.state == "STARTING" and s.url is None


def test_a_code_sent_as_the_login_ends_fails_cleanly():
    manager = logins.Logins(ops=None)
    s = session("claude")
    manager._sessions[s.id] = s
    feed(s, CLAUDE_OUTPUT, 64)
    s.socket = None  # the login container just went away
    view = manager.submit_code(s.id, "abcdefgh123#state")
    assert view["state"] == "FAILED" and view["reason"] == "LOGIN_FAILED"


def test_the_reaper_keeps_resources_of_a_login_started_after_its_snapshot():
    manager = logins.Logins(ops=None)
    assert manager._owned("nobody") is False and manager._owned(None) is False
    s = session("codex")
    manager._sessions[s.id] = s  # registered while a reaper pass is already running
    assert manager._owned(s.id) is True
    manager._finish(s, "FAILED", "CANCELLED")
    assert manager._owned(s.id) is False
