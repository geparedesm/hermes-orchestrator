# Provider login from the Dashboard

Status: built. Replaces the paste-a-token plan for Claude in `agents-dashboard.md` ("Connect Claude"): the
pinned CLI's own subscription login runs without a terminal, so no token ever passes through the Dashboard.

UI design: `ui/hermes-dashboard.pen`, frames "Agent login · v1 · Before / After / Changes" (exports in
`ui/exports/agent-login-v1/`).

Until now an agent could only be logged in with `make auth-claude` / `make auth-codex` (`scripts/auth-login.sh`),
an interactive container started on the host. Both commands keep working. The Dashboard runs the same login:

| Provider | What the pinned CLI does | What the Dashboard shows |
| --- | --- | --- |
| Claude | `claude auth login --claudeai` prints an authorization URL, then reads the code the sign-in page shows from stdin ("Paste code here"). | 1. *Open the Claude sign-in page ↗*. 2. A field for the code and **Confirm**. |
| Codex | `codex login --device-auth` prints a device URL and a one-time code that expires after 15 minutes, and exits once the code is approved. | The page link, the code with **Copy**, and "Waiting for your approval" with a countdown. |

Both run `ho-auth-login`, the script `make auth-<provider>` runs: it validates the account (Claude: profile scope,
exit code 4 when missing) and saves the login atomically under the credential lock. No model request is made.

## Flow

```
Dashboard (System → Agents card)
  → plugin  /agents/{provider}/login[/{id}[/code]]          (orch_client, operator session)
  → control plane  /v1/credentials/{provider}/login[...]    (approvers only, this stack's identity)
  → Agent Manager  /v1/logins[...]                          (only service with Docker)
  → login container: ho-auth-login, stdin/stdout attached, no TTY
```

- **Agent Manager** (`services/agent-manager/src/agent_manager/logins.py`) owns the sessions, in memory only.
  `POST /v1/logins` creates `cred-<provider>-<identity>` if missing (label `ho.credential`, owner UID 10001, mode
  0700, as `auth-login.sh` does) and starts the container. `GET /v1/logins/{id}`, `POST …/code`,
  `POST …/acknowledge`, `DELETE …` follow it; `GET /v1/logins` lists finished logins not yet acknowledged. One login per provider and identity: starting again returns the
  running one, so a reloaded page picks it up.
- **States:** `STARTING` → `WAITING` (URL, and for Codex the code, parsed) → `VERIFYING` (Claude code sent) →
  `SUCCEEDED` or `FAILED` with a fixed reason: `CODE_REJECTED`, `NO_PROFILE_ACCESS`, `EXPIRED` (15 minutes),
  `CANCELLED`, `START_FAILED`, `LOGIN_FAILED`, `ABANDONED`. Each reason has a fixed message; provider output is never
  forwarded.
- **Control plane** (`credentials.py`): only principals in `platform.approvers` (AD-10; never a Hermes tool), only
  supported providers, always the stack's `HO_PROVIDER_IDENTITY`. Records `CREDENTIAL_LOGIN_STARTED` with the login
  id. A finished login's outcome is recorded by whichever comes first: the Dashboard's next status read, or the
  scheduler hook `Credentials.sync_logins`, which lists finished logins each pass (so a closed page loses nothing).
  Success runs `mark_ready` (identity `READY`, waiting tasks resumed, interrupted executions continued, as
  `ho auth ready`); failure records `CREDENTIAL_LOGIN_FAILED` with the reason. Both events carry the login id and
  the starter as actor.
- **Recorded once:** PostgreSQL decides, not the Agent Manager. Recording takes a transaction-scoped advisory lock
  on the login id and skips it if an outcome event with that id exists. The acknowledgement is sent after the
  commit and only stops the Agent Manager from listing the login again; if it is lost, the next pass finds the
  event and skips. If recording fails (Agent Manager briefly unreachable), the login stays listed and is retried.
- **Dashboard:** the agent card shows the login panel when the agent is not authenticated, and under *Account* when
  it is (change account or renew; running work is not interrupted). It polls every 2 seconds while active.

## Containment

The login container is the `auth-login.sh` container, tightened:
- pinned `<provider>-generic` image, checked by its provider label; entrypoint `/opt/ho/bin/ho-auth-login`;
- UID 10001, read-only root, `cap_drop ALL`, `no-new-privileges`, tmpfs `/tmp` and home, 0.5 CPU, 512 MiB, 128 pids;
- only `cred-<provider>-<identity>` mounted, at `/run/ho-credentials/<provider>`;
- an internal network whose only exit is a per-login egress proxy allowing `machine.provider_domains[provider]`
  (the quota probe's pattern), instead of the default network `auth-login.sh` uses;
- log driver `none`: the URL, the device code, and the pasted code never reach a Docker log;
- one container name per session (`ho-l-<hash>`), so a login cancelled while preparing never touches a newer
  one; a cancel before the container starts starts nothing;
- labels `ho.login=<session>`; no `ho.execution`, so execution orphan cleanup leaves it alone. The Agent Manager
  reaper removes login containers, proxies, and networks no live session owns (after a restart) and expires
  sessions past their deadline. Whether a resource is still owned is decided at removal time, so a login started
  during a reaper pass keeps its containers. Credential volumes are never removed.

## What leaves the container

The attached stream is demultiplexed and only complete lines are parsed (a URL split across reads is not taken
half-way), after stripping terminal escapes. Only:
- the first `https` URL whose host is on the provider's list (Claude: `claude.com`, `claude.ai`,
  `platform.claude.com`, `console.anthropic.com`; Codex: `auth.openai.com`), with no user info or port; a Claude
  URL must carry `client_id`, `redirect_uri`, and `state`, so a URL cut short by wrapping is never shown (the
  container also gets `COLUMNS=4096`, having no TTY);
- for Codex, the device code (`XXXX-XXXX`) printed after that URL.

Everything else is discarded; at most 64 KiB is buffered, and the buffer is cleared once the URL is found or the
session ends. The URL and code are returned only while the state is `WAITING`.

The Claude code is checked against `^[A-Za-z0-9._~#-]{8,512}$` in the control plane (whose body model is
deliberately unconstrained so a validation error cannot echo it) and again in the Agent Manager. It is written to
the container's stdin and kept nowhere: not in PostgreSQL, events, logs, or responses.

## Limits

- Sessions live in Agent Manager memory. A restart abandons them: the control plane answers a lost login with a
  finished `ABANDONED` view, so the Dashboard stops polling and offers Try again.
- A finished login stays listed for 10 minutes. If the control plane cannot record it in that time (it is down
  throughout), the login is saved in the volume but the identity stays `AUTH_REQUIRED` until
  `ho auth ready <provider>` is run.
- One identity per stack (`HO_PROVIDER_IDENTITY`); other identities still use `make auth-<provider> IDENTITY=<id>`.

## Tests

- Unit (`tests/unit/test_web_login.py`): only allowlisted URLs, the device code after the URL, output split at any
  point, output without a URL bounded and hidden, the code sent once and only in the expected shape, a finished
  login hides its URL and is acknowledged once, fixed failure messages, stream demultiplexing.
- Integration (`tests/integration/test_agents.py`, fake Agent Manager): a success marks the identity `READY` once and
  resumes the waiting task; a malformed code is refused without being echoed; the code never reaches PostgreSQL;
  approvers only, supported providers only, a login read through another provider's route is not found; a failure
  records `CREDENTIAL_LOGIN_FAILED`; an unavailable Agent Manager. A login finished with the page closed is
  recorded by the scheduler once, as its starter, even when the acknowledgement is lost.
- Docker (`tests/docker/test_web_login.py`, `HO_TEST_DOCKER=1`, throwaway identities only): a real Claude login
  reaches `WAITING` with its URL in a hardened container (no logs, read-only, internal network, only its volume),
  a wrong code ends `CODE_REJECTED` and leaves nothing behind; a Codex device login shows its code and cancels
  cleanly; the reaper removes logins no session owns.
