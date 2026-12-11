"""Provider logins started from the Dashboard (docs/design/web-login.md, SECURITY_MODEL.md section 7.1).

The same login `make auth-<provider>` runs (`ho-auth-login` from the pinned generic provider image, with only the
identity's credential volume mounted), driven over the container's attached stdin/stdout instead of a terminal:

- Claude prints an authorization URL and reads the code the sign-in page shows; the operator pastes it in the
  Dashboard and it reaches the CLI's stdin.
- Codex prints a device URL and a one-time code and finishes by itself once the operator approves it.

Only an allowlisted URL and the device code leave this module; everything else the CLI prints is discarded. The
container logs nothing (log driver `none`), reaches only the provider's domains through its own egress proxy, and
sessions live in memory only: a restart abandons them and the reaper removes their containers.
"""

from __future__ import annotations

import re
import struct
import threading
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from docker.errors import DockerException, NotFound
from docker.types import LogConfig, Mount
from requests.exceptions import ConnectionError as RequestsConnectionError, Timeout

from . import stack
from .plan import ContainerPlan, Rejected, WORKER_UID

LOGIN_SECONDS = 15 * 60  # the Codex device code expires after 15 minutes; Claude gets the same bound
KEEP_FINISHED_SECONDS = 10 * 60  # how long a finished session's outcome stays readable
LOGIN_MEMORY = 512 * 1024**2
MAX_OUTPUT = 64 * 1024
PROVIDERS = ("claude", "codex")
_IDENTITY = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
# Hosts whose URLs may be shown to the operator; anything else the CLI prints is dropped.
URL_HOSTS = {"claude": {"claude.com", "claude.ai", "platform.claude.com", "console.anthropic.com"},
             "codex": {"auth.openai.com"}}
# Query parameters a usable sign-in URL carries: a URL cut short (wrapped output) is never shown.
URL_PARAMS = {"claude": ("client_id", "redirect_uri", "state"), "codex": ()}
# What a Claude sign-in page hands back: the authorization code and its state, joined by '#'.
CODE = re.compile(r"^[A-Za-z0-9._~#-]{8,512}$")
_DEVICE_CODE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4,6})\b")
_URL = re.compile(r"https://[^\s\"'<>\x00-\x1f\x7f]{1,4096}")
_ESCAPES = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")

ACTIVE = ("STARTING", "WAITING", "VERIFYING")
REASONS = {
    "CODE_REJECTED": "The provider did not accept that code. Start the login again and paste the newest code.",
    "NO_PROFILE_ACCESS": "The login lacks subscription profile access; nothing was saved. Start again and allow every permission.",
    "EXPIRED": "The login was not finished within 15 minutes. Start it again.",
    "CANCELLED": "The login was cancelled. Nothing changed.",
    "START_FAILED": "The login could not start. Check that the platform images are built, then try again.",
    "LOGIN_FAILED": "The provider ended the login without saving it. Start it again.",
    "ABANDONED": "The platform restarted during the login. Start it again.",
}


class LoginNotFound(LookupError):
    pass


class LoginConflict(RuntimeError):
    pass


def clean(text: str) -> str:
    """Terminal output without colour, cursor, or hyperlink escape sequences."""
    return _ESCAPES.sub("", text).replace("\r", "")


def find_url(provider: str, text: str) -> str | None:
    for match in _URL.finditer(text):
        url = match.group(0).rstrip(".,;)")
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme == "https" and parts.hostname in URL_HOSTS[provider] and not parts.username and parts.port is None:
            query = {key for key, _ in parse_qsl(parts.query, keep_blank_values=True)}
            if all(param in query for param in URL_PARAMS[provider]):
                return url
    return None


def find_device_code(text: str, after: int) -> str | None:
    match = _DEVICE_CODE.search(text, after)
    return match.group(1) if match else None


@dataclass
class Session:
    id: str
    provider: str
    identity: str
    created_at: datetime
    expires_at: datetime
    state: str = "STARTING"  # STARTING | WAITING | VERIFYING | SUCCEEDED | FAILED
    reason: str | None = None
    url: str | None = None
    user_code: str | None = None
    code_sent: bool = False
    acknowledged: bool = False
    finished_at: datetime | None = None
    output: str = ""
    container: Any = None
    socket: Any = None
    cancel: threading.Event = field(default_factory=threading.Event)

    @property
    def needs_code(self) -> bool:
        return self.provider == "claude"

    def view(self) -> dict[str, Any]:
        waiting = self.state == "WAITING"
        return {"id": self.id, "provider": self.provider, "identity": self.identity, "state": self.state,
                "reason": self.reason, "message": REASONS.get(self.reason or ""),
                "needs_code": self.needs_code and waiting and not self.code_sent,
                # The URL and the device code are shown only while the operator can still use them.
                "url": self.url if waiting else None, "user_code": self.user_code if waiting else None,
                "created_at": self.created_at.isoformat(), "expires_at": self.expires_at.isoformat(),
                "finished_at": self.finished_at.isoformat() if self.finished_at else None,
                "acknowledged": self.acknowledged}


class Logins:
    def __init__(self, ops) -> None:
        self.ops = ops
        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}

    # ------------------------------------------------------------------ API

    def start(self, provider: str, identity: str) -> dict[str, Any]:
        if provider not in PROVIDERS or not _IDENTITY.match(identity):
            raise Rejected("unknown provider or invalid identity")
        with self._lock:
            self._forget_old()
            for session in self._sessions.values():
                if session.provider == provider and session.identity == identity and session.state in ACTIVE:
                    return session.view()  # one login per identity: a reloaded page gets the same one back
            now = datetime.now(timezone.utc)
            session = Session(str(uuid.uuid4()), provider, identity, now, now + timedelta(seconds=LOGIN_SECONDS))
            self._sessions[session.id] = session
        threading.Thread(target=self._run, args=(session,), name=f"login-{provider}", daemon=True).start()
        return session.view()

    def get(self, session_id: str) -> dict[str, Any]:
        return self._get(session_id).view()

    def submit_code(self, session_id: str, code: str) -> dict[str, Any]:
        session = self._get(session_id)
        if not session.needs_code:
            raise LoginConflict("this login does not take a code")
        if not CODE.match(code):
            raise Rejected("that does not look like the code the sign-in page shows")
        with self._lock:
            if session.state != "WAITING" or session.code_sent:
                raise LoginConflict("the login is not waiting for a code")
            session.code_sent = True
            session.state = "VERIFYING"
            sock = session.socket
        try:
            if sock is None:  # the login ended at this moment (expired or the CLI exited)
                raise OSError("login container is gone")
            sock.sendall(code.encode() + b"\n")
        except OSError:
            self._finish(session, "FAILED", "LOGIN_FAILED")
        return session.view()

    def cancel(self, session_id: str) -> dict[str, Any]:
        session = self._get(session_id)
        if session.state in ACTIVE:
            session.cancel.set()
            self._finish(session, "FAILED", "CANCELLED")
            self._stop(session)
        return session.view()

    def finished(self) -> list[dict[str, Any]]:
        """Finished logins the control plane has not acknowledged yet (its scheduler records their outcome)."""
        with self._lock:
            return [s.view() for s in self._sessions.values() if s.state not in ACTIVE and not s.acknowledged]

    def acknowledge(self, session_id: str) -> dict[str, Any]:
        """The control plane has recorded a finished login's outcome (PostgreSQL deduplicates; this only stops
        `finished` from listing it again). `first` is true for exactly one caller."""
        session = self._get(session_id)
        with self._lock:
            first = session.state not in ACTIVE and not session.acknowledged
            if first:
                session.acknowledged = True
        return {**session.view(), "first": first}

    def reap(self) -> None:
        """Remove login containers, proxies and networks no live session owns (an Agent Manager restart abandons
        them) and stop sessions past their deadline. Credential volumes are never removed."""
        now = datetime.now(timezone.utc)
        with self._lock:
            self._forget_old()
            sessions = list(self._sessions.values())
        for session in sessions:
            if session.state in ACTIVE and session.expires_at <= now:
                self._finish(session, "FAILED", "EXPIRED")
                self._stop(session)
        filters = {"label": ["ho.managed=true", "ho.login", stack.LABEL]}
        for container in self.ops.client.containers.list(all=True, filters=filters):
            if not self._owned(container.labels.get("ho.login")):
                with suppress(DockerException):
                    container.remove(force=True, v=True)
        for network in self.ops.client.networks.list(filters=filters):
            if not self._owned((network.attrs.get("Labels") or {}).get("ho.login")):
                with suppress(DockerException):
                    network.remove()

    def _owned(self, session_id: str | None) -> bool:
        """Whether a login resource still belongs to a session in progress, decided now (not from an earlier
        snapshot), so a login started while the reaper runs keeps its containers."""
        with self._lock:
            session = self._sessions.get(session_id or "")
            return session is not None and session.state in ACTIVE

    # ------------------------------------------------------------- internals

    def _get(self, session_id: str) -> Session:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise LoginNotFound(f"no login {session_id}")
        return session

    def _forget_old(self) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=KEEP_FINISHED_SECONDS)
        for key in [k for k, s in self._sessions.items() if s.finished_at and s.finished_at < cutoff]:
            del self._sessions[key]

    def _finish(self, session: Session, state: str, reason: str | None) -> None:
        with self._lock:
            if session.state not in ACTIVE:
                return
            session.state, session.reason = state, reason
            session.finished_at = datetime.now(timezone.utc)
            session.url = session.user_code = None
            session.output = ""

    def _stop(self, session: Session) -> None:
        if session.container is not None:
            with suppress(DockerException):
                session.container.kill()

    def _labels(self, session: Session) -> dict[str, str]:
        return {"ho.managed": "true", "ho.stack": stack.NAME, "ho.login": session.id, "ho.provider": session.provider,
                "ho.identity": session.identity, "ho.expires_at": session.expires_at.isoformat()}

    def _volume(self, session: Session, image_id: str) -> str:
        """The identity's credential volume, created as `make auth-<provider>` creates it and owned by the worker user."""
        name = f"cred-{session.provider}-{session.identity}"
        label = f"{session.provider}/{session.identity}"
        try:
            volume = self.ops.client.volumes.get(name)
        except NotFound:
            volume = self.ops.client.volumes.create(name, labels={"ho.credential": label})
        if (volume.attrs.get("Labels") or {}).get("ho.credential") != label:
            raise Rejected(f"volume {name} is not a platform credential volume")
        prepare = self.ops.client.containers.create(
            image_id, entrypoint=["/bin/sh", "-c", f"chmod 700 /c && chown {WORKER_UID}:{WORKER_UID} /c"],
            user="0", network_mode="none", mounts=[Mount("/c", name, type="volume")],
            labels={**self._labels(session), "ho.kind": "login-prepare"}, read_only=True, cap_drop=["ALL"],
            cap_add=["CHOWN", "FOWNER"], security_opt=["no-new-privileges:true"], mem_limit=64 * 1024**2,
            pids_limit=16, log_config=LogConfig(type="none"))
        try:
            prepare.start()
            if prepare.wait(timeout=30).get("StatusCode") != 0:
                raise RuntimeError("could not prepare the credential volume")
        finally:
            with suppress(DockerException):
                prepare.remove(force=True)
        return name

    def _run(self, session: Session) -> None:
        network = proxy = None
        provider = session.provider
        labels = self._labels(session)
        short = session.id.replace("-", "")[-12:]
        plan = ContainerPlan(session.id, short, "", "", "LOGIN", f"{provider}-generic", [], {}, labels, [],
                             0.5, LOGIN_MEMORY, 128, session.expires_at, "PROVIDER_ONLY",
                             allowed_domains=list(self.ops.platform["machine"]["provider_domains"][provider]))
        # One name per session: a cancelled login still preparing can never touch a newer login's container.
        name = "ho-l-" + sha256(f"{stack.NAME}/{session.id}".encode()).hexdigest()[:16]
        try:
            image = self.ops.ensure_image(f"{provider}-generic")
            if image.labels.get("org.hermes-orchestrator.provider") != provider:
                raise Rejected("login image does not match the provider")
            volume = self._volume(session, image.id)
            with self.ops._lock:
                if session.cancel.is_set():  # cancelled while preparing: start nothing
                    return
                self.ops._check_capacity(plan)
                network = self.ops._ensure_network(plan.execution_network, {**labels, "ho.kind": "login-network"}, internal=True)
                proxy = self.ops._start_proxy(plan)
                proxy.reload()
                url = f"http://{proxy.attrs['NetworkSettings']['Networks'][plan.execution_network]['IPAddress']}:3128"
                env = {"HTTPS_PROXY": url, "HTTP_PROXY": url, "https_proxy": url, "http_proxy": url,
                       "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1",
                       "COLUMNS": "4096"}  # no TTY: keep the sign-in URL on one line
                session.container = self.ops.client.containers.create(
                    image.id, entrypoint=["/opt/ho/bin/ho-auth-login"], name=name, user=f"{WORKER_UID}:{WORKER_UID}",
                    working_dir="/tmp", environment=env, labels={**labels, "ho.kind": "login"},
                    stdin_open=True, tty=False,
                    mounts=[Mount(f"/run/ho-credentials/{provider}", volume, type="volume")],
                    tmpfs={"/tmp": "rw,nosuid,nodev,size=64m", "/home/agent": f"rw,nosuid,size=128m,uid={WORKER_UID},gid={WORKER_UID}"},
                    nano_cpus=500_000_000, mem_limit=LOGIN_MEMORY, memswap_limit=LOGIN_MEMORY, pids_limit=128,
                    network_mode=plan.execution_network, dns=["127.0.0.1"], ipc_mode="private",
                    read_only=True, cap_drop=["ALL"], security_opt=["no-new-privileges:true"], privileged=False,
                    # The URL, the device code and the pasted code must not reach a log file.
                    log_config=LogConfig(type="none"),
                )
                # Attach before starting, so the first line is not missed.
                session.socket = session.container.attach_socket(
                    params={"stdin": 1, "stdout": 1, "stderr": 1, "stream": 1})._sock
                session.container.start()
            if session.cancel.is_set():
                return
            reader = threading.Thread(target=self._read, args=(session,), name=f"login-read-{provider}", daemon=True)
            reader.start()
            remaining = (session.expires_at - datetime.now(timezone.utc)).total_seconds()
            try:
                exit_code = session.container.wait(timeout=max(1, remaining)).get("StatusCode")
            except (Timeout, RequestsConnectionError):
                # docker-py reports a read timeout on its unix socket as a ConnectionError.
                expired = datetime.now(timezone.utc) >= session.expires_at - timedelta(seconds=5)
                self._finish(session, "FAILED", "EXPIRED" if expired else "LOGIN_FAILED")
                return
            reader.join(timeout=5)
            if exit_code == 0:
                self._finish(session, "SUCCEEDED", None)
            elif exit_code == 4:
                self._finish(session, "FAILED", "NO_PROFILE_ACCESS")
            elif session.code_sent:
                self._finish(session, "FAILED", "CODE_REJECTED")
            else:
                self._finish(session, "FAILED", "LOGIN_FAILED")
        except (DockerException, Timeout, RuntimeError, Rejected, OSError, KeyError):
            # Never forward a Docker exception or provider output: either can carry untrusted content.
            self._finish(session, "FAILED", "START_FAILED")
        except Exception:  # noqa: BLE001 - every outcome must end the session
            self._finish(session, "FAILED", "START_FAILED")
        finally:
            if session.socket is not None:
                with suppress(OSError):
                    session.socket.close()
            if proxy is None and network is not None:
                proxy = self.ops._find(plan.proxy_name)
            for item in (session.container, proxy):
                if item is not None:
                    with suppress(DockerException):
                        item.remove(force=True, v=True)
            if network is not None:
                with suppress(DockerException):
                    network.remove()
            session.container = session.socket = None

    def _read(self, session: Session) -> None:
        """Demultiplex the attached stream and pick out the URL and the device code; drop everything else."""
        buffer = b""
        while True:
            try:
                data = session.socket.recv(4096)
            except OSError:
                return
            if not data:
                return
            buffer += data
            while len(buffer) >= 8:
                size = struct.unpack(">I", buffer[4:8])[0]
                if len(buffer) < 8 + size:
                    break
                chunk, buffer = buffer[8:8 + size], buffer[8 + size:]
                self._observe(session, chunk.decode("utf-8", "replace"))

    def _observe(self, session: Session, text: str) -> None:
        with self._lock:
            if session.state != "STARTING":
                return
            session.output = (session.output + text)[-MAX_OUTPUT:]
            # Only complete lines: a URL split across two reads must not be taken half-way.
            lines = clean(session.output[:session.output.rfind("\n") + 1])
            if session.url is None:
                session.url = find_url(session.provider, lines)
            if session.url is None:
                return
            if session.provider == "codex":
                session.user_code = find_device_code(lines, lines.find(session.url) + len(session.url))
                if session.user_code is None:
                    return
            session.state = "WAITING"
            session.output = ""
