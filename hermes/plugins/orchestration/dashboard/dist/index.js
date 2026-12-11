(function () {
  "use strict";
  // hermes-orchestrator Dashboard tab (docs/design/phase-10.md, docs/hermes.md). What needs a person comes first;
  // tasks move through five plain columns; a side panel shows one task without leaving the board. State changes
  // only through the platform. Data comes from /api/plugins/orchestration/, which proxies the orchestrator Task API
  // behind Hermes's login. Colors come from the Hermes theme variables, so the tab follows the active theme.
  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK || !window.__HERMES_PLUGINS__) return;
  const React = SDK.React;
  const h = React.createElement;
  const { useState, useEffect, useCallback, useRef, useContext, Fragment } = React;

  // Mirrors ho_core.attachments; the server checks everything again.
  const ATTACH = { maxFiles: 10, maxFile: 10 * 1024 * 1024, maxTotal: 25 * 1024 * 1024,
    accept: ".txt,.md,.csv,.tsv,.json,.yaml,.yml,.xml,.py,.js,.ts,.sql,.log,.png,.jpg,.jpeg,.gif,.webp,.pdf" };
  const POLL_MS = 10000;

  const VIEW_KEY = "hermes.orchestration.view.v1";
  const ViewContext = React.createContext({ mode: "simple", change: function () {}, notify: function () {} });
  function storedView() {
    try { return window.localStorage.getItem(VIEW_KEY) === "advanced" ? "advanced" : "simple"; }
    catch (e) { return "simple"; }
  }
  function ViewSwitch() {
    const view = useContext(ViewContext);
    return h("div", { className: "orch-view-switch", role: "group", "aria-label": "Information view" },
      ["simple", "advanced"].map(function (mode) {
        return h("button", { key: mode, type: "button", "aria-pressed": view.mode === mode,
          className: cx("orch-view-option", view.mode === mode && "orch-view-selected"),
          onClick: function () { view.change(mode); } }, capital(mode));
      }));
  }
  const SIMPLE_STATUS = {
    BACKLOG: "Waiting to start", READY: "Ready to start", QUEUED: "Waiting for an agent", PLANNING: "Preparing your request",
    RUNNING: "In progress", FIX_REQUIRED: "Corrections needed", TESTING: "Checking the change", REVIEW: "Reviewing the change",
    QUALITY_GATE: "Final checks", READY_FOR_MERGE: "Ready to apply", MERGING: "Applying the change", VERIFYING: "Checking the result",
    APPROVAL_REQUIRED: "Decision needed", AUTH_REQUIRED: "An operator needs to reconnect the agent", PAUSED_BUDGET: "Allowance needed",
    PAUSED: "Paused", BLOCKED: "Work is on hold", DONE: "Complete", CANCELLED: "Stopped", FAILED: "Did not complete"
  };
  function plainStatus(task) {
    if (["RUNNING", "PLANNING", "REVIEW", "TESTING", "QUALITY_GATE"].indexOf(task.state) >= 0 && task.running === 0) return "Waiting for the next step";
    return SIMPLE_STATUS[task.state] || "Status needs checking";
  }
  function StaleNotice(props) {
    if (!props.error) return null;
    return h("div", { className: "orch-alert", role: "alert" },
      h("strong", null, "The current status could not be checked. "),
      "The information below may be out of date. Refresh before acting.",
      h(Button, { small: true, onClick: props.reload }, "Refresh status"));
  }
  function Guidance(props) {
    const d = props.data, g = d.guidance;
    const view = useContext(ViewContext);
    if (!g) return h("div", { className: "orch-alert", role: "status" }, "The task explanation is unavailable. Refresh or open Advanced.");
    return h("section", { className: "orch-guidance", "aria-label": "Current situation" },
      h("h3", null, g.title), h("p", null, g.explanation),
      g.blockers.length ? h("ol", { className: "orch-next-steps" }, g.blockers.map(function (b) {
        return h("li", { key: b.code }, h("strong", null, b.title),
          view.mode === "advanced" ? h("p", null, b.detail) : null, h("p", null, b.next_step), h("span", { className: "orch-muted orch-small" }, "Who acts: " + b.owner));
      })) : h("p", { className: "orch-muted" }, g.pending_decisions ? "Review the decision below." :
        FINISHED.indexOf(d.task.state) >= 0 ? "Review the result and original request below." :
          g.can_resume ? "You can resume this task from Task controls below." : "No action is needed from you at this step."),
      view.mode === "simple" && g.blockers.length ? h(Button, { onClick: function () { view.change("advanced"); } }, "View technical details") : null,
      view.mode === "advanced" && g.waiting_details.length ? h("details", null, h("summary", null, "Queue evidence"),
        g.waiting_details.map(function (q, i) { return h("p", { key: i, className: "orch-muted" }, q.reason); })) : null,
      h(RecoveryAction, { task: d.task.key, allowed: !!g.can_repair, reload: props.reload }),
      !g.can_repair && !g.can_retry && d.task.state === "BLOCKED" ? h("p", { className: "orch-muted orch-small" }, "Check the blockers before retrying. Extra runs alone may not resolve the problem.") : null);
  }
  function RecoveryAction(props) {
    const [busy, setBusy] = useState(false);
    const [requested, setRequested] = useState(false);
    const [error, setError] = useState(null);
    useEffect(function () { setRequested(false); setError(null); }, [props.task]);
    if (!props.allowed && !requested && !error) return null;
    function repair() {
      if (busy || requested) return;
      setBusy(true); setError(null);
      post("/tasks/" + props.task + "/repair").then(function () {
        setRequested(true);
        if (props.reload) props.reload();
      }).catch(function (e) { setError("Could not request recovery. " + message(e)); })
        .finally(function () { setBusy(false); });
    }
    return h("section", { className: "orch-simple-section", "aria-label": "Hermes recovery" },
      requested ? h("p", { role: "status" }, "Recovery requested. Check the refreshed task status.") : h(Fragment, null,
        h("h3", null, "Let Hermes resolve the blockage"),
        h("p", { className: "orch-muted" }, "Hermes will check the blockage and try to continue using the remaining allowance."),
        h(Button, { kind: "primary", icon: "wrench", disabled: busy || !props.allowed, onClick: repair },
          busy ? "Requesting recovery…" : "Resolve with Hermes"),
        h("p", { className: "orch-muted orch-small" }, "Approvals and allowance limits still apply. Hermes will ask when it needs your help.")),
      error ? h("p", { className: "orch-alert", role: "alert" }, error) : null);
  }
  function SimpleTask(props) {
    const d = props.data, g = d.guidance || {}, t = d.task;
    const [requestOpen, setRequestOpen] = useState(false);
    const latest = g.latest;
    const decisions = d.approvals.filter(function (a) { return a.state === "PENDING" && (!a.expires_at || Date.parse(a.expires_at) > Date.now()); });
    const questions = (d.clarifications || []).filter(function (c) { return c.state === "PENDING"; });
    return h("div", { className: "orch-stack orch-simple-task" },
      h(Guidance, { data: d, reload: props.reload }),
      g.preview_ready ? h(HumanTest, { data: d, reload: props.reload, simple: true }) : null,
      questions.map(function (c) { return h(QuestionCard, { key: c.id, round: Object.assign({ task: t.key }, c), done: props.reload }); }),
      decisions.map(function (a) { return h(ApprovalCard, { key: a.id, approval: Object.assign({ task_title: t.title }, a),
        hidePreviewOpen: !!g.preview_ready, done: props.reload }); }),
      g.expired_decisions && !decisions.length && FINISHED.indexOf(t.state) < 0 ? h("section", { className: "orch-simple-section" },
        h("h3", null, "A previous decision expired"), h("p", { className: "orch-muted" }, "Open Advanced and review the Decisions list to request a current approval. An expired decision cannot authorize work.")) : null,
      latest ? h("section", { className: "orch-simple-section" }, h("h3", null, "Latest progress"),
        h("p", null, latest.label), h("span", { className: "orch-muted orch-small" }, when(latest.at))) : null,
      h("section", { className: "orch-simple-section" }, h("h3", null, "Your request"),
        h("p", { className: "orch-muted" }, t.title),
        h(Button, { small: true, onClick: function () { setRequestOpen(!requestOpen); }, "aria-expanded": requestOpen }, requestOpen ? "Hide request" : "Read request and requirements"),
        requestOpen ? h(RequestView, { task: t.key }) : null),
      t.state === "DONE" && d.git && d.git.pr_url ? h("a", { className: "orch-link", href: d.git.pr_url, target: "_blank", rel: "noopener noreferrer" }, "View delivered change →") : null,
      h("details", { className: "orch-simple-section" }, h("summary", null, "Task controls"),
        h("p", { className: "orch-muted" }, "Pause or stop the work. This does not approve a design, a budget increase or applying a change."),
        h(Actions, { task: t, done: props.reload, guidance: g, simple: true })),
      h("div", { className: "orch-muted orch-small" }, "Status checked " + (g.checked_at ? when(g.checked_at) : "at the last refresh"),
        " · ", h("button", { type: "button", className: "orch-link", onClick: props.reload }, "Refresh")));
  }
  function SimpleList(props) {
    const items = props.tasks || [];
    return h("div", { className: "orch-simple-list" }, items.length ? items.map(function (t) {
      return h("button", { key: t.key, type: "button", className: "orch-simple-taskrow", onClick: function () { props.open(t.key); } },
        h("span", { className: "orch-key" }, t.key), h("strong", null, t.title),
        h("span", { className: "orch-simple-row-status" }, plainStatus(t)),
        h("span", { className: "orch-muted orch-small" }, t.project + " · Updated " + ago(t.updated_at)));
    }) : h("p", { className: "orch-muted" }, "No tasks here."));
  }
  function SimpleHome(props) {
    const summary = usePoll("/summary"), board = usePoll("/board");
    if (!summary.data || !board.data) return h(Loading, { error: summary.error || board.error });
    const actions = summary.data.required_actions;
    const attention = board.data.tasks.filter(function (t) { return ["BLOCKED", "AUTH_REQUIRED", "PAUSED_BUDGET", "FAILED", "PAUSED"].indexOf(t.state) >= 0; });
    const active = board.data.tasks.filter(function (t) { return FINISHED.indexOf(t.state) < 0 && attention.indexOf(t) < 0 && t.state !== "APPROVAL_REQUIRED"; });
    const refresh = function () { summary.reload(); board.reload(); };
    return h("div", { className: "orch-simple-home orch-stack" },
      h(StaleNotice, { error: summary.error || board.error, reload: refresh }),
      h("fieldset", { disabled: !!(summary.error || board.error), className: "orch-fresh-actions" },
        h("section", { className: "orch-simple-section" }, h("h2", null, "Needs a decision"),
          h("p", { className: "orch-muted" }, "Review a design, answer a question or approve a change."),
          actions.approvals.length || (actions.clarifications || []).length ? h("div", { className: "orch-stack" },
            actions.approvals.map(function (a) { return h(ApprovalCard, { key: a.id, approval: a, done: refresh, open: props.open }); }),
            (actions.clarifications || []).map(function (c) { return h(QuestionCard, { key: c.id, round: c, done: refresh, open: props.open }); }))
            : h("p", null, "No decisions are waiting for you."))),
      h("section", { className: "orch-simple-section" }, h("h2", null, "Needs attention"),
        h("p", { className: "orch-muted" }, "Open a task to see who needs to act and what must happen next."),
        h(SimpleList, { tasks: attention, open: props.open })),
      h("section", { className: "orch-simple-section" }, h("h2", null, "Tasks in progress"), h(SimpleList, { tasks: active, open: props.open })),
      h("section", { className: "orch-simple-section" }, h("h2", null, "Recently finished"),
        h(SimpleList, { tasks: board.data.tasks.filter(function (t) { return FINISHED.indexOf(t.state) >= 0; }).slice(0, 5), open: props.open })));
  }

  // ------------------------------------------------------------ vocabulary

  const COLUMNS = [
    { id: "todo", title: "To do", hint: "Waiting for an agent", states: ["BACKLOG", "READY", "QUEUED"] },
    { id: "working", title: "Working", hint: "Agents are on it", states: ["PLANNING", "RUNNING", "FIX_REQUIRED"] },
    { id: "checking", title: "Checking", hint: "Tests, reviews, and merge", states: ["TESTING", "REVIEW", "QUALITY_GATE", "READY_FOR_MERGE", "MERGING", "VERIFYING"] },
    { id: "you", title: "Needs you", hint: "Waiting for a person", states: ["APPROVAL_REQUIRED", "AUTH_REQUIRED", "PAUSED_BUDGET", "PAUSED", "BLOCKED"] },
    { id: "done", title: "Done", hint: "Last 7 days", states: ["DONE", "CANCELLED", "FAILED"] },
  ];
  const STATUS = {
    BACKLOG: "Waiting to start", READY: "Ready to start", QUEUED: "In the queue for an agent",
    PLANNING: "Planning the work", RUNNING: "Agents are working", FIX_REQUIRED: "Fixing what the checks found",
    TESTING: "Running the tests", REVIEW: "Being reviewed by another agent", QUALITY_GATE: "Final quality check",
    READY_FOR_MERGE: "Ready to merge", MERGING: "Merging", VERIFYING: "Checking the merged result",
    APPROVAL_REQUIRED: "Waiting for your decision", AUTH_REQUIRED: "An agent needs to sign in again",
    PAUSED_BUDGET: "Out of budget", PAUSED: "Paused", BLOCKED: "Stuck: needs a look",
    DONE: "Done", CANCELLED: "Cancelled", FAILED: "Failed",
  };
  const WAITING = ["APPROVAL_REQUIRED", "AUTH_REQUIRED", "PAUSED_BUDGET", "PAUSED", "BLOCKED"];
  const FINISHED = ["DONE", "CANCELLED", "FAILED"];
  const STAGES = ["Plan", "Build", "Test", "Review", "Merge"];
  const STAGE_OF = { PLANNING: 0, RUNNING: 1, FIX_REQUIRED: 1, TESTING: 2, REVIEW: 3, QUALITY_GATE: 3,
    READY_FOR_MERGE: 4, MERGING: 4, VERIFYING: 4, DONE: 5 };
  const COUNTERS = { runtime_minutes: "Working time (min)", agent_launches: "Agent runs", retries: "Retries",
    review_cycles: "Review rounds", subtasks: "Subtasks", provider_usage_units: "Usage units" };
  const REQUIREMENTS = { tests: "Tests pass", verification: "Tests pass", review: "Independent review",
    cross_review: "Independent review", requirements: "Requirements met", no_blocking_findings: "No blocking findings",
    no_conflicts: "Up to date with the target branch", no_policy_violations: "No risky commands",
    ci_checks: "CI checks", docs_updated: "Documentation updated", exception_approval: "Your approval for exceptions" };
  const KEY_EVENTS = ["TASK_CREATED", "PLAN_VERSIONED", "SUBTASK_ACCEPTED", "INTEGRATION_COMPLETED", "INTEGRATION_CONFLICT",
    "TEST_PASSED", "TEST_FAILED", "REVIEW_PASSED", "REVIEW_FAILED", "QUALITY_GATE_EVALUATED", "READY_FOR_MERGE", "PR_CREATED",
    "MERGE_COMPLETED", "TASK_COMPLETED", "TASK_FAILED", "TASK_CANCELLED", "BLOCKED", "PAUSED_BUDGET", "AUTH_REQUIRED",
    "APPROVAL_REQUIRED", "APPROVAL_DECIDED", "BUDGET_RAISED", "REQUIREMENTS_REVISED", "TASK_REPAIR_REQUESTED", "TASK_STATE_CHANGED"];
  const EVENT_TONE = { SUBTASK_ACCEPTED: "good", INTEGRATION_COMPLETED: "good", TEST_PASSED: "good", REVIEW_PASSED: "good",
    READY_FOR_MERGE: "good", MERGE_COMPLETED: "good", TASK_COMPLETED: "good", TEST_FAILED: "bad", TASK_FAILED: "bad",
    BLOCKED: "bad", INTEGRATION_CONFLICT: "warn", REVIEW_FAILED: "warn", PAUSED_BUDGET: "warn", AUTH_REQUIRED: "warn",
    APPROVAL_REQUIRED: "warn", TASK_CANCELLED: "muted" };

  // ------------------------------------------------------------ helpers

  function api(path, options) {
    // The host SDK handles Dashboard authentication in both loopback and gated modes.
    return SDK.fetchJSON("/api/plugins/orchestration" + path, options);
  }
  function post(path, body) {
    return api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  }
  function message(e) { return String((e && e.message) || e); }
  function cx() { return Array.prototype.filter.call(arguments, Boolean).join(" "); }
  function count(n) { return n === undefined || n === null ? "0" : Number(n).toLocaleString(); }
  function capital(text) { return text ? text.charAt(0).toUpperCase() + text.slice(1) : text; }
  function when(value) { return value ? new Date(value).toLocaleString() : "—"; }
  function ago(value) {
    if (!value) return "—";
    const s = Math.max(0, (Date.now() - new Date(value).getTime()) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + " min ago";
    if (s < 86400) return Math.floor(s / 3600) + " h ago";
    return Math.floor(s / 86400) + " d ago";
  }
  function left(value) {
    if (!value) return null;
    const s = (new Date(value).getTime() - Date.now()) / 1000;
    if (s <= 0) return "expired";
    if (s < 3600) return "expires in " + Math.max(1, Math.floor(s / 60)) + " min";
    if (s < 2 * 86400) return "expires in " + Math.floor(s / 3600) + " h";
    return "expires in " + Math.floor(s / 86400) + " days";
  }
  function minutes(value) {
    if (value === null || value === undefined) return "—";
    return value < 1 ? "<1 min" : value < 90 ? Math.round(value) + " min" : (value / 60).toFixed(1) + " h";
  }
  function bytes(value) { return value ? (value / 1073741824 >= 1 ? (value / 1073741824).toFixed(1) + " GB" : (value / 1048576).toFixed(0) + " MB") : "—"; }
  function size(n) { return n >= 1048576 ? (n / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1024)) + " KB"; }
  function columnOf(state) { return COLUMNS.find(function (c) { return c.states.indexOf(state) >= 0; }) || COLUMNS[0]; }
  function tone(state) {
    if (state === "DONE") return "good";
    if (state === "BLOCKED" || state === "FAILED") return "bad";
    if (WAITING.indexOf(state) >= 0) return "warn";
    if (state === "CANCELLED") return "muted";
    return "info";
  }
  function matches(task, query) {
    if (!query) return true;
    const q = query.toLowerCase();
    return [task.key, task.title, task.project].some(function (v) { return v && String(v).toLowerCase().indexOf(q) >= 0; });
  }

  // Polls a path while the view is shown; an answer for a path no longer asked for is dropped.
  function usePoll(path) {
    const [state, setState] = useState({ path: null, data: null, error: null });
    const latestPath = useRef(path), serial = useRef(0), mounted = useRef(false), flight = useRef(null);
    latestPath.current = path;
    const load = useCallback(function (force) {
      if (!path) return Promise.resolve();
      if (force !== true && flight.current && flight.current.path === path) return flight.current.promise;
      const request = ++serial.current;
      const promise = api(path).then(function (d) {
        if (mounted.current && latestPath.current === path && serial.current === request) setState({ path: path, data: d, error: null });
      }).catch(function (e) {
        if (mounted.current && latestPath.current === path && serial.current === request)
          setState(function (s) { return { path: path, data: s.path === path ? s.data : null, error: message(e) }; });
      }).finally(function () {
        if (flight.current && flight.current.request === request) flight.current = null;
      });
      flight.current = { path: path, request: request, promise: promise };
      return promise;
    }, [path]);
    useEffect(function () {
      mounted.current = true; load(); const timer = setInterval(load, POLL_MS);
      return function () { mounted.current = false; ++serial.current; flight.current = null; clearInterval(timer); };
    }, [load]);
    const current = state.path === path;
    return { data: current ? state.data : null, error: current ? state.error : null, reload: function () { return load(true); } };
  }

  // ------------------------------------------------------------ small pieces

  const ICONS = {
    wrench: "M8.98926 0.58789q-0.71436 0.07178-1.36719 0.37256-0.64941 0.30078-1.15527 0.78955-1.0083 1.0083-1.18946 2.45068-0.05469 0.38965-0.01367 0.86133 0.04102 0.46826 0.16748 0.78955l0.02735 0.1128-2.21143 2.21142q-2.21143 2.21143-2.29346 2.32422-0.25293 0.33496-0.33838 0.74854-0.08203 0.41357 0.02735 0.82031 0.12646 0.46143 0.4751 0.81347 0.35205 0.34863 0.81347 0.4751 0.67334 0.18115 1.28858-0.14013 0.15381-0.07178 0.28027-0.18458 0.18115-0.15381 0.67334-0.64257l3.87598-3.84864 0.07177 0.02735q0.2085 0.06836 0.58789 0.14013 0.18115 0.02734 0.60157 0.02735 0.42041 0 0.61523-0.02735 1.12109-0.18457 1.97559-0.86816 0.92285-0.7417 1.30566-1.87646 0.38623-1.13477 0.09229-2.29688-0.08203-0.29395-0.26661-0.4751-0.2085-0.22559-0.50244-0.25976-0.29394-0.03418-0.58789 0.10595-0.08545 0.04102-0.25293 0.20166-0.16748 0.16064-0.82715 0.82032l-0.95019 0.93652-0.90918-0.90918 0.93652-0.95019q0.93994-0.93994 0.99463-1.02198 0.12646-0.22559 0.14014-0.4751 0.01367-0.25293-0.11279-0.47851-0.05469-0.11279-0.16065-0.2085-0.10596-0.09912-0.21191-0.15381-0.10254-0.05811-0.32813-0.10595-0.22217-0.05127-0.43408-0.07862-0.15381-0.02734-0.42041-0.02734-0.26318 0-0.41699 0.01367l0-0.01367z m0.60156 1.17578q0.02734 0 0 0.04444-0.02734 0.04102-0.18115 0.19482l-0.54688 0.56055q-0.78613 0.78271-0.85449 0.88183-0.16748 0.26318-0.18115 0.57422-0.01367 0.30762 0.12646 0.58789 0.04102 0.0957 0.13672 0.20166 0.09912 0.10596 0.54688 0.56055 0.44775 0.45459 0.54687 0.54687 0.09912 0.08887 0.2085 0.12989 0.29395 0.14014 0.59472 0.12646 0.3042-0.01367 0.56739-0.18115 0.08545-0.06836 0.88183-0.85449l0.79981-0.78272 0 0.08203q0.01367 0.09912 0.00683 0.35205-0.00684 0.25293-0.03418 0.40674-0.02734 0.15381-0.10595 0.38623-0.07861 0.229-0.16065 0.38282-0.21191 0.43408-0.57763 0.79296-0.36231 0.35547-0.78955 0.5503-0.42383 0.19482-0.90918 0.25293-0.48193 0.05469-0.92969-0.04102-0.22559-0.04443-0.62891-0.19824-0.11279-0.04102-0.25293-0.04102l-0.04101 0q-0.09912 0.01367-0.19825 0.08203-0.15381 0.11279-0.58789 0.53321l-3.7666 3.75293q-0.42041 0.42041-0.57422 0.51611-0.0957 0.07178-0.19482 0.08545l-0.04102 0q-0.21191 0.01367-0.37939-0.08887-0.16748-0.10596-0.25293-0.29053-0.04102-0.08203-0.04785-0.12304-0.00684-0.04443-0.00684-0.15723l0-0.05468q-0.01367-0.08203 0.01367-0.14014 0.04102-0.09912 0.2085-0.28028 0.1709-0.18115 0.57764-0.58789l1.67822-1.67822q1.45605-1.46973 1.92432-1.95166 0.47168-0.48535 0.49902-0.54004 0.04102-0.08545 0.05469-0.22558 0-0.09912-0.00684-0.14698-0.00684-0.04785-0.06152-0.18798-0.12646-0.30762-0.17774-0.56055-0.04785-0.25293-0.04785-0.54688 0-0.58789 0.21192-1.12109 0.18115-0.4751 0.55029-0.87842 0.37256-0.40674 0.83398-0.6289 0.46143-0.22559 0.95362-0.29737 0.10938-0.01367 0.33154-0.01367 0.22559 0 0.28369 0.01367z",
    plus: "M12 5v14M5 12h14", search: "M11 19a8 8 0 1 1 0-16 8 8 0 0 1 0 16zM21 21l-4.3-4.3", x: "M18 6 6 18M6 6l12 12",
    check: "M20 6 9 17l-5-5", info: "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20zM12 16v-4M12 8h.01", alert: "M12 9v4M12 17h.01M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z",
    clock: "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20zM12 6v6l4 2", play: "M6 4l14 8-14 8z", pause: "M6 4h4v16H6zM14 4h4v16h-4z",
    retry: "M3 12a9 9 0 1 0 3-6.7L3 8M3 3v5h5", file: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8zM14 2v6h6",
    link: "M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7",
    folder: "M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z", branch: "M6 3v12M18 9a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM6 21a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM18 9a9 9 0 0 1-9 9",
    cpu: "M9 2v2M15 2v2M9 20v2M15 20v2M2 9h2M2 15h2M20 9h2M20 15h2M6 4h12a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z",
    inbox: "M22 12h-6l-2 3h-4l-2-3H2M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.9A2 2 0 0 0 16.8 4H7.2a2 2 0 0 0-1.7 1.1z",
    home: "M3 10.5 12 3l9 7.5V20a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z", kanban: "M5 3h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2zM8 7v7M12 7v4M16 7v9",
    approve: "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20zM8 12l3 3 5-6", activity: "M22 12h-4l-3 9L9 3l-3 9H2",
    image: "M5 3h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2zM8.5 10a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zM21 15l-5-5L5 21",
    maximize: "M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7", download: "M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3",
    message: "M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z",
    login: "M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4M10 17l5-5-5-5M15 12H3",
    external: "M15 3h6v6M10 14 21 3M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6",
    copy: "M10 8h10a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H10a2 2 0 0 1-2-2V10a2 2 0 0 1 2-2zM4 16a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2",
  };
  function Icon(props) {
    return h("svg", { className: cx("orch-icon", props.className), viewBox: props.name === "wrench" ? "0 0 14 14" : "0 0 24 24", width: props.size || 16, height: props.size || 16,
      fill: props.name === "wrench" ? "currentColor" : "none", stroke: props.name === "wrench" ? "none" : "currentColor", strokeWidth: 2, strokeLinecap: "round", strokeLinejoin: "round", "aria-hidden": "true" },
    h("path", { d: ICONS[props.name] }));
  }
  function Pill(props) {
    return h("span", { className: cx("orch-pill", "orch-tone-" + (props.tone || "muted"), props.className), title: props.title }, props.children);
  }
  function StatusPill(props) {
    return h(Pill, { tone: tone(props.state), title: props.state }, STATUS[props.state] || props.state);
  }
  function Button(props) {
    return h("button", { type: props.type || "button", className: cx("orch-btn", "orch-btn-" + (props.kind || "ghost"), props.small && "orch-btn-sm"),
      disabled: props.disabled, onClick: props.onClick, title: props.title, "aria-label": props.label, "aria-expanded": props["aria-expanded"] },
    props.icon ? h(Icon, { name: props.icon, size: props.small ? 14 : 16 }) : null, props.children);
  }
  function Empty(props) {
    return h("div", { className: "orch-empty" }, h(Icon, { name: props.icon || "inbox", size: 28 }),
      h("div", { className: "orch-empty-title" }, props.title), props.text ? h("div", { className: "orch-muted" }, props.text) : null);
  }
  function Loading(props) {
    return props.error ? h("div", { className: "orch-alert" }, h(Icon, { name: "alert" }), props.error)
      : h("div", { className: "orch-loading" }, h("span", { className: "orch-spinner" }), "Loading…");
  }
  function Card(props) {
    return h("section", { className: cx("orch-card", props.className) },
      props.title ? h("header", { className: "orch-card-head" }, h("h3", null, props.title),
        props.count !== undefined ? h("span", { className: "orch-count" }, props.count) : null,
        props.action ? h("div", { className: "orch-card-action" }, props.action) : null) : null,
      props.children);
  }
  function TaskLink(props) {
    if (!props.task) return null;
    if (!props.open) return h("span", { className: "orch-key" }, props.task);
    return h("button", { type: "button", className: "orch-tasklink", onClick: function (e) { e.stopPropagation(); props.open(props.task); } }, props.task);
  }
  function Table(props) {
    if (!props.rows || props.rows.length === 0) return h("p", { className: "orch-muted orch-pad" }, props.empty || "Nothing to show.");
    return h("div", { className: "orch-scroll" }, h("table", { className: "orch-table" },
      h("thead", null, h("tr", null, props.columns.map(function (c) { return h("th", { key: c[0] }, c[0]); }))),
      h("tbody", null, props.rows.map(function (row, i) {
        return h("tr", { key: row.id || row.key || row.seq || i }, props.columns.map(function (c) { return h("td", { key: c[0] }, c[1](row)); }));
      }))));
  }
  function Meter(props) {
    const pct = props.max ? Math.min(100, Math.round(100 * (props.value || 0) / props.max)) : 0;
    const level = props.max === null || props.max === undefined ? "info" : pct >= 100 ? "bad" : pct >= 80 ? "warn" : "good";
    return h("div", { className: "orch-meter", title: props.title },
      h("div", { className: "orch-meter-fill orch-fill-" + (props.tone || level), style: { width: (props.max ? pct : 0) + "%" } }));
  }

  // The five stages of a task; a waiting task shows where it stopped.
  function Stepper(props) {
    const state = props.state;
    const at = STAGE_OF[WAITING.indexOf(state) >= 0 ? props.resume || "" : state];
    const current = at === undefined ? (FINISHED.indexOf(state) >= 0 && state !== "DONE" ? -2 : -1) : at;
    const stopped = WAITING.indexOf(state) >= 0 || state === "FAILED";
    return h("ol", { className: cx("orch-stepper", props.compact && "orch-stepper-compact"), "aria-label": "Progress" },
      STAGES.map(function (name, i) {
        const status = current === -2 ? "off" : i < current ? "done" : i === current ? (stopped ? (state === "BLOCKED" || state === "FAILED" ? "bad" : "wait") : "now") : "todo";
        return h("li", { key: name, className: "orch-step orch-step-" + status, title: name },
          h("span", { className: "orch-step-dot" }, status === "done" ? h(Icon, { name: "check", size: 10 }) : null),
          props.compact ? null : h("span", { className: "orch-step-name" }, name));
      }));
  }
  function Progress(props) {
    const t = props.task;
    if (!t.subtasks) return null;
    return h("div", { className: "orch-progress" },
      h(Meter, { value: t.subtasks_done, max: t.subtasks, tone: t.subtasks_done === t.subtasks ? "good" : "info" }),
      h("span", { className: "orch-muted" }, t.subtasks_done + " of " + t.subtasks + " subtasks"));
  }

  // ------------------------------------------------------------ approvals

  function openTestVersion(preview) {
    const opened = window.open("about:blank", "_blank");
    if (opened) opened.opener = null;
    return post("/previews/" + (preview.candidate_id || preview.id) + "/begin", {}).then(function () {
      if (opened) opened.location.href = preview.url;
      else window.location.assign(preview.url);
    }).catch(function (error) { if (opened) opened.close(); throw error; });
  }

  // One decision, explained the way the chat explains it, with the two outcomes as the buttons.
  const CHANGE_MARK = { "+": ["+", "good"], "-": ["−", "bad"], "~": ["~", "info"], "!": ["!", "warn"], "?": ["?", "info"] };
  const RISK_TONE = { low: "muted", medium: "info", high: "warn", critical: "bad" };
  const REQUESTERS = { "quality-gate": "the quality gate", orchestrator: "the orchestrator", "control-plane": "the platform" };
  function requester(value) {
    if (!value) return null;
    const who = String(value).split(":").pop();
    return REQUESTERS[who] || REQUESTERS[value] || who;
  }

  // What a decision changes, why it needs you, and what each answer does (approval_details on the server).
  function ApprovalDetails(props) {
    const d = props.details;
    const [all, setAll] = useState(false);
    if (!d) return null;
    const changes = d.changes || [];
    const shown = all ? changes : changes.slice(0, 5);
    return h("div", { className: "orch-approval-details" },
      changes.length ? h("div", null,
        h("div", { className: "orch-approval-label" }, "What changes"),
        h("ul", { className: "orch-changes" }, shown.map(function (c, i) {
          const mark = CHANGE_MARK[c.kind] || ["•", "muted"];
          return h("li", { key: i }, h("span", { className: "orch-change-mark orch-tone-" + mark[1] }, mark[0]), h("span", null, c.text));
        })),
        changes.length > 5 ? h("button", { type: "button", className: "orch-disclosure", onClick: function () { setAll(!all); } },
          all ? "▾ Show fewer" : "▸ Show all " + changes.length + " changes") : null) : null,
      (d.commands || []).length ? h("div", null,
        h("div", { className: "orch-approval-label" }, "Commands flagged (" + d.commands.length + ")"),
        h("ul", { className: "orch-commands" }, d.commands.map(function (c, i) {
          return h("li", { key: i },
            h("span", { className: "orch-muted orch-small" }, capital(c.who) + " · tried to " + c.meaning + (c.rule ? " (" + c.rule + ")" : "")),
            h("code", null, c.command));
        }))) : null,
      d.why ? h("div", { className: "orch-approval-why" }, h("span", { className: "orch-approval-label" }, "Why you"), h("span", null, d.why)) : null,
      (d.if_yes || d.if_no) && !d.reasons ? h("div", { className: "orch-outcomes" },  // a gate exception shows them on the card
        d.if_yes ? h("div", { className: "orch-outcome orch-outcome-yes" }, h("strong", null, "If yes"), h("span", null, d.if_yes)) : null,
        d.if_no ? h("div", { className: "orch-outcome orch-outcome-no" }, h("strong", null, "If no"), h("span", null, d.if_no)) : null) : null,
      (d.facts || []).length || (d.links || []).length ? h("div", { className: "orch-approval-facts" },
        (d.facts || []).filter(function (f) { return f[1] && f[1] !== "—"; }).map(function (f) {
          return h("span", { key: f[0] }, h("span", { className: "orch-muted" }, f[0] + ": "), f[1]);
        }),
        (d.links || []).map(function (l) {
          return h("a", { key: l.url, href: l.url, target: "_blank", rel: "noopener noreferrer", className: "orch-link" }, h(Icon, { name: "link", size: 13 }), l.label);
        })) : null);
  }

  // Whether the person keeps technical details open (this browser only; the page works without storage).
  const DETAILS_KEY = "orch.approval.details";
  function detailsOpen() { try { return window.localStorage.getItem(DETAILS_KEY) === "open"; } catch (e) { return false; } }
  function rememberDetails(open) { try { window.localStorage.setItem(DETAILS_KEY, open ? "open" : "closed"); } catch (e) { /* none */ } }

  // The platform's advice, from fixed rules on the server (approval_details.recommendation), never a model's.
  const ADVICE = { approve: ["good", "check", "Recommended: "], reject: ["bad", "x", "Recommended: "], look: ["warn", "alert", ""] };
  function Advice(props) {
    const r = props.recommendation;
    if (!r || !ADVICE[r.action]) return null;
    const style = ADVICE[r.action];
    const lead = r.action === "look" ? "Look at the details before deciding" : style[2] + capital(r.action === "approve" ? props.yes : props.no);
    return h("div", { className: cx("orch-advice orch-advice-" + style[0], props.keep && "orch-advice-keep") },
      h(Icon, { name: style[1], size: 15 }),
      h("div", null, h("strong", null, lead), r.text ? h("span", null, " — " + r.text) : null));
  }

  // A quality gate exception (ui/hermes-dashboard.pen, "Approval card #138 · v1 · After"): what already passed, each
  // reason the person is asked in plain words, the reviewer's problems that block the change whatever they decide, and
  // what yes and no do. Shown in both views: this is the decision itself, not a technical detail.
  function GateException(props) {
    const d = props.details;
    const blockers = d.blockers || [];
    // "yes, continue" → "If you continue": the answer without its yes/no.
    function outcome(answer) { return "If you " + String(answer).replace(/^(yes|no),\s*/i, ""); }
    return h("div", { className: "orch-gate" },
      (d.passed || []).length ? h("div", { className: "orch-gate-passed" }, h(Icon, { name: "check", size: 15 }),
        h("span", null, "Already passed: " + d.passed.join(", "))) : null,
      h("div", { className: "orch-stack" },
        h("div", { className: "orch-approval-label" }, "Why your OK is needed"),
        h("ol", { className: "orch-gate-reasons" }, (d.reasons || []).map(function (r, i) {
          return h("li", { key: i },
            h("span", { className: "orch-gate-number" }, i + 1),
            h("div", { className: "orch-stack orch-gate-reason" },
              h("strong", null, r.title),
              r.detail ? h("span", { className: "orch-muted" }, r.detail) : null,
              (r.items || []).length ? h("ul", null, r.items.map(function (item, j) {
                const match = /^(.*?): the check matched "(.*)"$/.exec(item);
                return h("li", { key: j }, match ? [match[1] + ": the check matched", h("code", { key: "c" }, match[2])] : item);
              })) : null));
        }))),
      blockers.length ? h("div", { className: "orch-gate-blockers" },
        h("strong", null, "Must be fixed first — found by the reviewer"),
        h("ul", null, blockers.map(function (b, i) {
          return h("li", { key: i }, h(Pill, { tone: "warn" }, b.severity + (b.category ? " · " + b.category : "")),
            h("div", null, h("div", null, b.text), b.path ? h("div", { className: "orch-muted orch-small" }, b.path) : null));
        })),
        d.minor_findings ? h("span", { className: "orch-muted orch-small" }, "+ " + d.minor_findings + " minor suggestion"
          + (d.minor_findings === 1 ? "" : "s") + " that do not block it (in the technical details)") : null) : null,
      d.note ? h("div", { className: "orch-gate-note" }, h(Icon, { name: "info", size: 15 }), h("span", null, d.note)) : null,
      h(Advice, { recommendation: d.recommendation, yes: props.yes, no: props.no, keep: true }),
      d.if_yes || d.if_no ? h("div", { className: "orch-outcomes" },
        d.if_yes ? h("div", { className: "orch-outcome orch-outcome-yes" }, h("strong", null, outcome(props.yes)), h("span", null, d.if_yes)) : null,
        d.if_no ? h("div", { className: "orch-outcome orch-outcome-no" }, h("strong", null, outcome(props.no)), h("span", null, d.if_no)) : null) : null);
  }

  // ------------------------------------------------------------ UI design proposals (ui/hermes-dashboard.pen,
  // "Orchestration — Approvals · UI design" and "UI design · Full size")

  const DESIGN_VIEWS = [["desktop.png", "Desktop", "1440 px"], ["mobile.png", "Mobile", "390 px"]];
  // The designer's marked-up changes (ui/hermes-dashboard.pen, "UI design review · v1 · After"): shown first, for the
  // person only. Designs made before it have none.
  const CHANGES_VIEW = ["changes.png", "Changes", "numbered, for you only (not built)"];
  function designViews(design) {
    return (design && design.manifest && design.manifest["changes.png"] ? [CHANGES_VIEW] : []).concat(DESIGN_VIEWS);
  }
  const CHANNELS = { whatsapp: "WhatsApp", telegram: "Telegram", slack: "Slack", discord: "Discord", signal: "Signal" };

  function designFile(task, design, name) {
    // Through the Dashboard's own authentication; the page shows a local copy, never the API URL.
    return SDK.authedFetch("/api/plugins/orchestration/tasks/" + task + "/ui-design/" + design.id + "/" + name).then(function (r) {
      if (!r.ok) throw new Error("unavailable (" + r.status + ")");
      return r.blob();
    }).then(function (blob) {
      if (design.state !== "PENDING" || !/^(changes|desktop|mobile)\.png$/.test(name)) return blob;
      return post("/tasks/" + task + "/ui-design/" + design.id + "/delivered/" + name, {}).then(function () { return blob; });
    });
  }
  function useDesignImages(task, design) {
    const [images, setImages] = useState({});
    const id = design && design.id;
    useEffect(function () {
      if (!id) return undefined;
      setImages({});
      const urls = [];
      let live = true;
      designViews(design).forEach(function (v) {
        designFile(task, design, v[0]).then(function (blob) {
          const url = URL.createObjectURL(blob);
          urls.push(url);
          if (live) setImages(function (s) { const n = Object.assign({}, s); n[v[0]] = { url: url }; return n; });
        }).catch(function (e) {
          if (live) setImages(function (s) { const n = Object.assign({}, s); n[v[0]] = { error: message(e) }; return n; });
        });
      });
      return function () { live = false; urls.forEach(function (u) { URL.revokeObjectURL(u); }); };
    }, [task, id]);
    return images;
  }
  // The reviewer summary as plain lines, without list markers or markdown emphasis.
  function summaryLines(text) {
    return String(text || "").split(/\r?\n/).map(function (line) {
      return line.replace(/^\s*(?:[-*•]|\d+[.)])\s+/, "").replace(/\*\*|__|`/g, "").trim();
    }).filter(Boolean);
  }
  function saveDesignNotes(task, design) {
    return designFile(task, design, "design.md").then(function (blob) {
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = task + "-ui-v" + design.version + "-design.md";
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(function () { URL.revokeObjectURL(url); }, 10000);
    });
  }

  function DesignViewer(props) {
    const [view, setView] = useState(props.start);
    const close = props.close;
    useEffect(function () {
      function onKey(e) { if (e.key === "Escape") close(); }
      window.addEventListener("keydown", onKey);
      return function () { window.removeEventListener("keydown", onKey); };
    }, [close]);
    const views = props.views || DESIGN_VIEWS;
    const current = views.find(function (v) { return v[0] === view; }) || views[0];
    const image = props.images[view] || {};
    return h("div", { className: "orch-viewer", role: "dialog", "aria-modal": "true", "aria-label": props.title },
      h("div", { className: "orch-viewer-bar" },
        h("div", { className: "orch-viewer-title" }, h("strong", null, props.title),
          h("div", { className: "orch-segments", role: "tablist" }, views.map(function (v) {
            return h("button", { key: v[0], type: "button", role: "tab", "aria-selected": v[0] === view,
              className: cx("orch-segment", v[0] === view && "orch-segment-on"), onClick: function () { setView(v[0]); } }, v[1]);
          }))),
        h("div", { className: "orch-viewer-tools" },
          image.url ? h("a", { className: "orch-link", href: image.url, download: props.name + "-" + view },
            h(Icon, { name: "download", size: 14 }), "Download PNG") : null,
          h(Button, { small: true, icon: "x", onClick: close }, "Close"))),
      h("div", { className: "orch-viewer-stage" }, image.url ? h("img", { src: image.url, alt: current[1] + " design" })
        : h(Loading, { error: image.error })),
      h("div", { className: "orch-muted orch-small" }, "Scroll to see the whole proposal · Esc closes"));
  }

  // What a UI design proposal changes and both images, inside its UI_DESIGN decision.
  function DesignReview(props) {
    const [state, setState] = useState({ data: null, error: null });
    const [viewer, setViewer] = useState(null);
    const [notesError, setNotesError] = useState(null);
    useEffect(function () {
      let live = true;
      api("/tasks/" + props.task + "/ui-design").then(function (d) { if (live) setState({ data: d, error: null }); })
        .catch(function (e) { if (live) setState({ data: null, error: message(e) }); });
      return function () { live = false; };
    }, [props.task, props.approval]);
    const design = state.data && state.data.design;
    const images = useDesignImages(props.task, design);
    useEffect(function () {
      if (props.ready) props.ready(!!design && design.approval_id === props.approval && design.current && design.state === "PENDING" &&
        designViews(design).every(function (v) { return !!(images[v[0]] && images[v[0]].url); }));
    }, [design, images, props.approval, props.ready]);
    const closeViewer = useCallback(function () { setViewer(null); }, []);
    if (state.error) return h("div", { className: "orch-alert" }, h(Icon, { name: "alert" }), "The design could not be loaded: " + state.error);
    if (!design) return h(Loading, null);
    const lines = summaryLines(design.summary);
    const views = designViews(design);
    const marked = views[0] === CHANGES_VIEW;
    const delivered = views.every(function (v) { return (design.delivered_images || []).indexOf(v[0]) >= 0; });
    function shot(v) {
      const image = images[v[0]] || {};
      // "orch-design-changes" is the summary list: the changes image has its own class.
      return h("figure", { key: v[0], className: "orch-design-shot " + (v === CHANGES_VIEW ? "orch-design-marked-shot" : "orch-design-" + v[1].toLowerCase()) },
        h("button", { type: "button", className: "orch-design-frame", disabled: !image.url,
          "aria-label": "Open the " + v[1].toLowerCase() + " design at full size", onClick: function () { setViewer(v[0]); } },
        image.url ? h("img", { src: image.url, alt: v[1] + " design" })
          : h("span", { className: "orch-muted orch-small" }, image.error ? "Image " + image.error : "Loading…")),
        h("figcaption", null, h("span", null, v[1] + " · " + v[2]),
          h("button", { type: "button", className: "orch-link", disabled: !image.url, onClick: function () { setViewer(v[0]); } },
            h(Icon, { name: "maximize", size: 13 }), "Full size")));
    }
    const channel = CHANNELS[state.data.delivery_platform] || capital(state.data.delivery_platform) || "chat";
    return h("div", { className: "orch-design" },
      h("div", { className: "orch-stack orch-design-summary" },
        h("div", { className: "orch-approval-label" }, marked ? "What changes — each number is marked in the first image" : "What changes"),
        lines.length ? h(marked ? "ol" : "ul", { className: cx("orch-design-changes", marked && "orch-design-numbered") },
          lines.map(function (line, i) { return h("li", { key: i }, line); }))
          : h("p", { className: "orch-muted orch-small" }, "This design has no summary of changes; review the images.")),
      marked ? h("div", { className: "orch-stack orch-design-marked" },
        h("div", { className: "orch-approval-label" }, "What changed, marked"), shot(CHANGES_VIEW)) : null,
      h("div", { className: "orch-stack" },
        marked ? h("div", { className: "orch-approval-label" }, "Clean design — what gets built") : null,
        h("div", { className: "orch-design-shots" }, DESIGN_VIEWS.map(shot))),
      h("div", { className: "orch-design-facts" },
        h("span", null, h(Icon, { name: "message", size: 13 }), delivered ? "Sent to " + channel : "Not sent to " + channel + " yet"),
        design.designer_model ? h("span", null, h(Icon, { name: "cpu", size: 13 }), "Designed by " + design.designer_model) : null,
        h("button", { type: "button", className: "orch-link", onClick: function () {
          setNotesError(null);
          saveDesignNotes(props.task, design).catch(function (e) { setNotesError(message(e)); });
        } }, h(Icon, { name: "file", size: 13 }), "design.md"),
        notesError ? h("span", { className: "orch-bad" }, "design.md " + notesError) : null),
      viewer ? h(DesignViewer, { title: props.task + " · UI design v" + design.version, name: props.task + "-ui-v" + design.version,
        images: images, views: views, start: viewer, close: closeViewer }) : null);
  }

  // One decision, explained the way the chat explains it, with the two outcomes as the buttons.
  function ApprovalCard(props) {
    const a = props.approval;
    const view = useContext(ViewContext);
    const [designReady, setDesignReady] = useState(false);
    useEffect(function () { setDesignReady(false); }, [a.id]);
    const plain = a.plain || { question: a.summary, yes: "approve", no: "reject", reasons: [] };
    const d = a.details;
    const [busy, setBusy] = useState(null);
    const [error, setError] = useState(null);
    const [rejecting, setRejecting] = useState(false);
    const [note, setNote] = useState("");
    const [technical, setTechnical] = useState(detailsOpen);
    function toggleTechnical() { setTechnical(!technical); rememberDetails(!technical); }
    function decide(decision) {
      setBusy(decision);
      setError(null);
      const body = { decision: decision };
      if (decision === "REJECT" && note.trim()) body.note = note.trim();
      post("/approvals/" + a.id, body).then(function () {
        view.notify(decision === "APPROVE" ? "Your approval was recorded." : "Your request for changes was recorded.");
        return props.done && props.done();
      })
        .catch(function (e) { setError(message(e)); }).finally(function () { setBusy(null); });
    }
    const expires = left(a.expires_at);
    const risk = d && d.risk;
    const who = d && requester(d.requested_by);
    const preview = (a.subject || {}).human_test;
    const human = d && d.human_test;
    const canApprove = !preview || !!(human && human.can_approve);
    function openPreview() {
      setBusy("PREVIEW"); setError(null);
      openTestVersion(preview).then(props.done)
        .catch(function (e) { setError(message(e)); }).finally(function () { setBusy(null); });
    }

    const design = a.action === "UI_DESIGN" && a.task;
    return h("article", { className: cx("orch-approval", design && "orch-approval-design") },
      h("div", { className: "orch-approval-head" },
        h("span", { className: "orch-approval-icon" }, h(Icon, { name: "alert", size: 16 })),
        h("strong", null, "Decision needed"),
        a.number !== undefined && a.number !== null ? h("span", { className: "orch-muted" }, "#" + a.number) : null,
        risk ? h(Pill, { tone: RISK_TONE[risk] || "muted", title: "risk" }, risk + " risk") : null,
        expires ? h("span", { className: "orch-approval-expiry" }, h(Icon, { name: "clock", size: 13 }), expires) : null),
      a.task ? h("div", { className: "orch-approval-task" }, h(TaskLink, { task: a.task, open: props.open }),
        a.task_title ? h("span", null, a.task_title) : null, a.project ? h(Pill, null, a.project) : null)
        : a.project ? h("div", { className: "orch-approval-task" }, h(Pill, null, a.project)) : null,
      h("p", { className: "orch-approval-question" }, design ? "Review the proposed screens before any code is written." : (d && d.headline) || plain.question),
      design ? h(DesignReview, { task: a.task, approval: a.id, ready: setDesignReady }) : null,
      d && !design && (d.highlights || []).length ? h("ul", { className: "orch-highlights" },
        d.highlights.map(function (x, i) { return h("li", { key: i }, x); })) : null,
      d && d.reasons ? h(GateException, { details: d, yes: plain.yes, no: plain.no })
        : d ? h(Advice, { recommendation: d.recommendation, yes: plain.yes, no: plain.no }) : null,
      preview && !props.hidePreviewOpen ? h("div", { className: "orch-stack" },
        h("p", { className: "orch-muted orch-small" }, "Test version " + preview.version + " before authorizing this merge. Opening it does not approve anything."),
        h(Button, { disabled: !!busy || !(human && human.available), onClick: openPreview }, "Open test environment"),
        !canApprove ? h("p", { className: "orch-muted orch-small" }, "Open the current test version first. Unavailable or expired versions cannot be approved.") : null) : null,
      design ? h("div", { className: "orch-stack" },
        h("label", { className: "orch-reject-label" }, "What should change? Only needed to send it back.",
          h("textarea", { value: note, rows: 2, maxLength: 1000,
            placeholder: "For example: show the contracts as a list inside the tenant page",
            onChange: function (e) { setNote(e.target.value); } })),
        h("div", { className: "orch-approval-actions" },
          h(Button, { kind: "good", icon: "check", disabled: !!busy || !designReady, onClick: function () { decide("APPROVE"); } }, busy === "APPROVE" ? "Saving…" : "Approve design"),
          h(Button, { kind: "bad-outline", icon: "x", disabled: !!busy || !note.trim(), title: note.trim() ? null : "Write what should change first",
            onClick: function () { decide("REJECT"); } }, busy === "REJECT" ? "Saving…" : "Send back with changes"),
          props.open ? h(Button, { kind: "ghost", small: true, onClick: function () { props.open(a.task); } }, "Open task") : null))
      : rejecting ? h("div", { className: "orch-reject" },
        h("label", { className: "orch-reject-label" }, "Why? (optional — the agents read it and act on it)",
          h("textarea", { value: note, rows: 3, maxLength: 1000, autoFocus: true,
            placeholder: "For example: each implementation subtask must write its own tests",
            onChange: function (e) { setNote(e.target.value); } })),
        h("div", { className: "orch-approval-actions" },
          h(Button, { kind: "bad", icon: "x", disabled: !!busy, onClick: function () { decide("REJECT"); } }, busy === "REJECT" ? "Saving…" : capital(plain.no)),
          h(Button, { disabled: !!busy, onClick: function () { setRejecting(false); setNote(""); } }, "Back")))
        : h("div", { className: "orch-approval-actions" },
          h(Button, { kind: "good", icon: "check", disabled: !!busy || !canApprove, onClick: function () { decide("APPROVE"); } }, busy === "APPROVE" ? "Saving…" : capital(plain.yes)),
          h(Button, { kind: "bad-outline", icon: "x", disabled: !!busy, onClick: function () { setRejecting(true); } }, capital(plain.no) + "…"),
          a.task && props.open ? h(Button, { kind: "ghost", small: true, onClick: function () { props.open(a.task); } }, "Open task") : null),
      error ? h("div", { className: "orch-alert" }, error) : null,
      d && view.mode === "advanced" ? h("button", { type: "button", className: "orch-disclosure", "aria-expanded": technical, onClick: toggleTechnical },
        technical ? "▾ Hide technical details" : "▸ Show technical details") : null,
      d && technical && view.mode === "advanced" ? h("div", { className: "orch-technical" },
        d.headline && d.headline !== plain.question ? h("p", { className: "orch-muted orch-small" }, plain.question) : null,
        h(ApprovalDetails, { details: d }),
        who || d.requested_at ? h("div", { className: "orch-muted orch-small" },
          "Asked" + (who ? " by " + who : "") + (d.requested_at ? " · " + ago(d.requested_at) : "")) : null) : null);
  }

  // A round of planning questions: pick an option per question (the recommended one is preselected), or write
  // your own answer where allowed. The answers become part of the task's requirements.
  function QuestionCard(props) {
    const c = props.round;
    const initial = {};
    (c.questions || []).forEach(function (q) {
      const rec = q.options.find(function (o) { return o.recommended; });
      initial[q.id] = { option: rec ? rec.key : q.options[0].key, text: "" };
    });
    const [picked, setPicked] = useState(initial);
    const [busy, setBusy] = useState(null);
    const [error, setError] = useState(null);
    function choose(qid, value) { setPicked(function (p) { const n = Object.assign({}, p); n[qid] = Object.assign({}, p[qid], value); return n; }); }
    function send(recommended) {
      const answers = {};
      Object.keys(picked).forEach(function (qid) {
        const a = picked[qid];
        answers[qid] = a.option === "other" ? { text: a.text.trim() } : { option: a.option };
      });
      const missing = Object.keys(answers).find(function (qid) { return answers[qid].text !== undefined && !answers[qid].text; });
      if (!recommended && missing) { setError("Write your answer for " + missing.replace("q", "question ") + ", or pick an option."); return; }
      setBusy(recommended ? "rec" : "send");
      setError(null);
      post("/tasks/" + c.task + "/clarifications/" + c.id + "/answer", recommended ? { use_recommended: true } : { answers: answers })
        .then(props.done).catch(function (e) { setError(message(e)); }).finally(function () { setBusy(null); });
    }
    return h("article", { className: "orch-approval orch-questions" },
      h("div", { className: "orch-approval-head" },
        h("span", { className: "orch-approval-icon" }, h(Icon, { name: "alert", size: 16 })),
        h("strong", null, (c.questions || []).length + " question" + ((c.questions || []).length === 1 ? "" : "s") + " before planning"),
        c.number !== undefined && c.number !== null ? h("span", { className: "orch-muted" }, "#" + c.number) : null,
        c.asked_at ? h("span", { className: "orch-approval-expiry" }, h(Icon, { name: "clock", size: 13 }), "asked " + ago(c.asked_at)) : null),
      c.task ? h("div", { className: "orch-approval-task" }, h(TaskLink, { task: c.task, open: props.open }),
        c.task_title ? h("span", null, c.task_title) : null, c.project ? h(Pill, null, c.project) : null) : null,
      h("p", { className: "orch-muted orch-small", style: { margin: 0 } }, "Your answers become part of the task's requirements; nothing is planned until you answer."),
      h("ol", { className: "orch-question-list" }, (c.questions || []).map(function (q) {
        const value = picked[q.id] || {};
        return h("li", { key: q.id, className: "orch-question" },
          h("div", { className: "orch-question-text" }, q.text),
          q.why ? h("div", { className: "orch-muted orch-small" }, q.why) : null,
          h("div", { className: "orch-options", role: "radiogroup", "aria-label": q.text },
            q.options.map(function (o) {
              return h("label", { key: o.key, className: cx("orch-option", value.option === o.key && "orch-option-on") },
                h("input", { type: "radio", name: c.id + q.id, checked: value.option === o.key, onChange: function () { choose(q.id, { option: o.key }); } }),
                h("span", null, o.label), o.recommended ? h(Pill, { tone: "good" }, "recommended") : null);
            }),
            q.allow_other ? h("label", { className: cx("orch-option", value.option === "other" && "orch-option-on") },
              h("input", { type: "radio", name: c.id + q.id, checked: value.option === "other", onChange: function () { choose(q.id, { option: "other" }); } }),
              h("span", null, "Other")) : null),
          q.allow_other && value.option === "other" ? h("input", { className: "orch-other", value: value.text, maxLength: 1000, autoFocus: true,
            placeholder: "Your answer", onChange: function (e) { choose(q.id, { text: e.target.value }); } }) : null);
      })),
      h("div", { className: "orch-approval-actions" },
        h(Button, { kind: "good", icon: "check", disabled: !!busy, onClick: function () { send(false); } }, busy === "send" ? "Sending…" : "Send answers"),
        h(Button, { disabled: !!busy, onClick: function () { send(true); } }, busy === "rec" ? "Sending…" : "Use the recommended answers"),
        c.task && props.open ? h(Button, { kind: "ghost", small: true, onClick: function () { props.open(c.task); } }, "Open task") : null),
      error ? h("div", { className: "orch-alert" }, error) : null);
  }

  // An expired approval requested again: the platform checks it still applies and says why when it does not.
  function Renew(props) {
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    function renew() {
      setBusy(true);
      setError(null);
      post("/approvals/" + props.id + "/renew").then(props.done)
        .catch(function (e) { setError(message(e)); }).finally(function () { setBusy(false); });
    }
    return h("span", null, h(Button, { small: true, icon: "retry", disabled: busy, onClick: renew }, busy ? "Requesting…" : "Request again"),
      error ? h("div", { className: "orch-alert" }, error) : null);
  }

  // ------------------------------------------------------------ task actions

  function available(state) {
    return {
      pause: FINISHED.indexOf(state) < 0 && WAITING.indexOf(state) < 0,
      resume: state === "PAUSED" || state === "PAUSED_BUDGET",
      retry: state === "BLOCKED" || state === "FAILED" || state === "CANCELLED",
      cancel: FINISHED.indexOf(state) < 0,
    };
  }
  function Actions(props) {
    const t = props.task;
    const can = available(t.state);
    if (props.guidance) {
      can.retry = can.retry && props.guidance.can_retry && !props.simple;
      can.resume = can.resume && props.guidance.can_resume;
    }
    const [busy, setBusy] = useState(null);
    const [confirming, setConfirming] = useState(false);
    const [error, setError] = useState(null);
    function act(verb) {
      setBusy(verb);
      setError(null);
      post("/tasks/" + t.key + "/" + verb).then(function () { setConfirming(false); return props.done && props.done(); })
        .catch(function (e) { setError(message(e)); }).finally(function () { setBusy(null); });
    }
    return h("div", { className: "orch-actions" },
      can.resume ? h(Button, { kind: "primary", small: props.small, icon: "play", disabled: !!busy, onClick: function () { act("resume"); } }, busy === "resume" ? "Resuming…" : "Resume") : null,
      can.retry ? h(Button, { kind: "primary", small: props.small, icon: "retry", disabled: !!busy, onClick: function () { act("retry"); } }, busy === "retry" ? "Retrying…" : "Retry") : null,
      can.pause && !props.compact ? h(Button, { small: props.small, icon: "pause", disabled: !!busy, onClick: function () { act("pause"); } }, busy === "pause" ? "Pausing…" : "Pause") : null,
      can.cancel && !props.compact ? (confirming
        ? h("span", { className: "orch-confirm" }, "Cancel this task?",
          h(Button, { kind: "bad", small: true, disabled: !!busy, onClick: function () { act("cancel"); } }, busy === "cancel" ? "Cancelling…" : "Yes, cancel"),
          h(Button, { small: true, onClick: function () { setConfirming(false); } }, "Keep it"))
        : h(Button, { kind: "bad-outline", small: props.small, icon: "x", onClick: function () { setConfirming(true); } }, "Cancel")) : null,
      error ? h("div", { className: "orch-alert" }, error) : null);
  }

  // What a waiting task needs from a person, in one sentence.
  function nextStep(t) {
    switch (t.state) {
      case "BLOCKED": return "The agents could not continue. Read the reason, then retry it (or revise the request from chat).";
      case "PAUSED": return "Paused by a person. Resume it when you are ready.";
      case "PAUSED_BUDGET": return "It used up its budget. Raise it here (Raise budget), then approve the increase: the task resumes on its own.";
      case "AUTH_REQUIRED": return "A provider login expired. Log in again under System → Agents; the task resumes on its own.";
      case "FAILED": return "It failed. Retry it to start again from where it stopped.";
      default: return null;
    }
  }
  // More budget for a task that ran out: the exhausted counters, with their limit as the suggested increase. The
  // request becomes a decision card (shown here) that you approve like any other.
  function RaiseBudget(props) {
    const view = usePoll("/tasks/" + props.task);
    const [amounts, setAmounts] = useState(null);
    const [approval, setApproval] = useState(null);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    const budget = view.data && view.data.budget;
    useEffect(function () {
      if (!budget || amounts) return;
      const out = {};
      // The counter the pause names first ("would exceed its <counter> budget"), then any at or past its limit
      // counting what running launches reserved.
      const named = /exceed its ([a-z_]+) budget/.exec((view.data.task && view.data.task.state_reason) || "");
      const blockers = named && budget.limits[named[1]] !== undefined ? [named[1]] : [];
      Object.keys(budget.limits).forEach(function (k) {
        const limit = budget.limits[k];
        const used = (budget.consumed[k] || 0) + ((budget.reserved || {})[k] || 0);
        if (limit !== null && limit !== undefined && used >= limit && blockers.indexOf(k) < 0) blockers.push(k);
      });
      blockers.forEach(function (k) { out[k] = String(Math.max(1, budget.limits[k] || 1)); });
      if (!Object.keys(out).length) out.agent_launches = String(Math.max(1, budget.limits.agent_launches || 10));
      setAmounts(out);
    }, [budget]);
    if (approval) return h(ApprovalCard, { approval: approval, done: props.done });
    if (!budget || !amounts) return h(Loading, { error: view.error });
    function submit() {
      const add = {};
      Object.keys(amounts).forEach(function (k) { const n = parseInt(amounts[k], 10); if (n > 0) add[k] = n; });
      if (!Object.keys(add).length) { setError("Enter at least one increase."); return; }
      setBusy(true);
      setError(null);
      post("/tasks/" + props.task + "/budget", { add: add })
        .then(function () { return api("/summary"); })
        .then(function (s) {
          const found = s.required_actions.approvals.find(function (a) { return a.task === props.task && a.action === "BUDGET_INCREASE"; });
          if (found) setApproval(found); else props.done();
        })
        .catch(function (e) { setError(message(e)); }).finally(function () { setBusy(false); });
    }
    return h("div", { className: "orch-raise" },
      h("div", { className: "orch-approval-label" }, "Raise the budget"),
      h("ul", { className: "orch-budget" }, Object.keys(amounts).map(function (k) {
        return h("li", { key: k }, h("div", { className: "orch-row" }, h("span", null, COUNTERS[k] || k),
          h("span", { className: "orch-muted orch-small orch-right" }, count(Math.round(budget.consumed[k] || 0)) + " / " + count(budget.limits[k]) + " used"),
          h("span", { className: "orch-small" }, "add"),
          h("input", { className: "orch-other orch-number", type: "number", min: 1, value: amounts[k],
            onChange: function (e) { const v = e.target.value; setAmounts(function (a) { const n = Object.assign({}, a); n[k] = v; return n; }); } })));
      })),
      Object.keys(budget.limits).some(function (k) { return amounts[k] === undefined && budget.limits[k] !== null; })
        ? h("select", { className: "orch-other", value: "", onChange: function (e) { const k = e.target.value; if (k) setAmounts(function (a) {
            const n = Object.assign({}, a); n[k] = String(Math.max(1, budget.limits[k] || 1)); return n; }); } },
          h("option", { value: "" }, "+ Another counter…"),
          Object.keys(budget.limits).filter(function (k) { return amounts[k] === undefined && budget.limits[k] !== null; })
            .map(function (k) { return h("option", { key: k, value: k }, COUNTERS[k] || k); })) : null,
      error ? h("div", { className: "orch-alert" }, error) : null,
      h("div", { className: "orch-approval-actions" },
        h(Button, { kind: "primary", small: true, icon: "plus", disabled: busy, onClick: submit }, busy ? "Requesting…" : "Request the increase"),
        h(Button, { small: true, disabled: busy, onClick: props.cancel }, "Cancel")));
  }

  function WaitingCard(props) {
    const t = props.task;
    const [raising, setRaising] = useState(false);
    return h("article", { className: "orch-waiting orch-tone-border-" + tone(t.state) },
      h("div", { className: "orch-waiting-head" }, h(TaskLink, { task: t.key, open: props.open }), h(StatusPill, { state: t.state }),
        h("span", { className: "orch-muted orch-right" }, ago(t.updated_at))),
      h("div", { className: "orch-waiting-title" }, t.title),
      t.state_reason ? h("p", { className: "orch-reason" }, t.state_reason) : null,
      nextStep(t) ? h("p", { className: "orch-next" }, nextStep(t)) : null,
      raising ? h(RaiseBudget, { task: t.key, done: function () { setRaising(false); props.done(); }, cancel: function () { setRaising(false); } }) : null,
      h("div", { className: "orch-row" },
        t.state === "PAUSED_BUDGET" && !raising ? h(Button, { kind: "primary", small: true, icon: "plus", onClick: function () { setRaising(true); } }, "Raise budget") : null,
        h(Actions, { task: t, compact: true, small: true, done: props.done }),
        h(Button, { small: true, onClick: function () { props.open(t.key); } }, "Open")));
  }

  // ------------------------------------------------------------ agents (shared header line and System cards)

  // Each agent's color; a future agent gets a stable one from its name.
  const AGENT_COLOR = { claude: "#d97757", codex: "#5bb8e8" };
  function agentColor(name) {
    if (AGENT_COLOR[name]) return AGENT_COLOR[name];
    let n = 0;
    for (let i = 0; i < (name || "").length; i++) n = (n * 31 + name.charCodeAt(i)) % 360;
    return "hsl(" + n + ", 55%, 62%)";
  }
  const AGENT_STATUS = { available: ["Available", "good"], near_limit: ["Near limit", "warn"], limited: ["Limited", "bad"],
    paused: ["Paused", "muted"], login_needed: ["Authentication needed", "bad"] };
  function resetIn(value) {
    if (!value) return null;
    const ms = new Date(value).getTime() - Date.now();
    if (ms <= 0) return "reset";
    const m = Math.round(ms / 60000);
    if (m < 60) return m + "m";
    const hrs = Math.floor(m / 60);
    if (hrs < 48) return hrs + "h " + (m % 60) + "m";
    return new Date(value).toLocaleDateString(undefined, { weekday: "short" }) + " " + new Date(value).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  }
  function resetPhrase(value) {
    const r = resetIn(value);
    return !r ? "" : r === "reset" ? "Reset" : /^[0-9]/.test(r) ? "Resets in " + r : "Resets " + r;
  }
  function windowText(w) {
    if (!w) return "no data yet";
    return (w.reset ? "reset" : Math.round(w.used_percent) + "% used") + " · as of " + ago(w.observed_at);
  }

  // The compact line in the shared header: every agent's session use and when it resets, on every tab.
  function AgentLine(props) {
    const agents = usePoll("/agents");
    if (!agents.data) return null;
    return h("div", { className: "orch-agentline" },
      agents.data.agents.map(function (a) {
        const s = a.session;
        const tone = a.status === "near_limit" ? "warn" : a.status === "limited" || a.status === "login_needed" ? "bad" : null;
        const label = a.status === "paused" ? "paused" : a.status === "login_needed" ? "log in" : s ? Math.round(s.used_percent) + "%" : "—";
        const tip = capital(a.provider) + " — session: " + windowText(s) + (s && !s.reset ? ", " + resetPhrase(s.resets_at).toLowerCase() : "")
          + "; this week: " + windowText(a.week) + (a.week && !a.week.reset ? ", " + resetPhrase(a.week.resets_at).toLowerCase() : "");
        return h("button", { key: a.provider, type: "button", className: "orch-agentline-item", title: tip, onClick: function () { props.go("system"); } },
          h("span", { className: "orch-agent-dot", style: { background: agentColor(a.provider) } }),
          h("span", { className: "orch-agentline-name" }, capital(a.provider)),
          h("span", { className: "orch-agentline-track" }, h("span", { style: { width: (s ? Math.min(100, s.used_percent) : 0) + "%",
            background: tone ? "var(--o-" + tone + ")" : agentColor(a.provider) } })),
          h("span", { className: cx("orch-agentline-pct", tone && "orch-text-" + tone) }, label),
          s && !s.reset ? h("span", { className: "orch-agentline-reset" }, "↻ " + resetIn(s.resets_at)) : null);
      }),
      );
  }

  function UsageMeter(props) {
    const w = props.window;
    const pct = w ? Math.min(100, w.used_percent) : 0;
    const tone = pct >= 100 ? "bad" : pct >= 80 ? "warn" : null;
    return h("div", { className: "orch-usage" },
      h("div", { className: "orch-usage-row" },
        h("span", { className: "orch-muted" }, props.label + (w ? " · " + (w.reset ? "reset" : Math.round(w.used_percent) + "% used") : "")),
        h("span", { className: tone ? "orch-text-" + tone : null }, w ? (w.reset ? "Reset" : resetPhrase(w.resets_at)) : "No data yet")),
      h("div", { className: "orch-usage-track" }, h("div", { style: { width: pct + "%", background: tone ? "var(--o-" + tone + ")" : agentColor(props.agent) } })));
  }
  const MODEL_ROLES = [["ORCHESTRATOR", "Planning"], ["DEVELOPER", "Implementation"], ["REVIEWER", "Review"]];
  function ModelSelect(props) {
    const options = props.agent.model_options || [];
    const known = options.some(function (m) { return m.id === props.value; });
    return h("select", { className: "orch-input orch-select", value: props.value || "", disabled: props.disabled,
      onChange: function (e) { props.change(e.target.value); }, "aria-label": props.label },
      h("option", { value: "" }, props.fallback || "Use provider default"),
      props.value && !known ? h("option", { value: props.value }, props.value) : null,
      options.map(function (m) { return h("option", { key: m.id, value: m.id }, m.label || m.id); }));
  }
  function RoleModel(props) {
    const a = props.agent, role = props.role;
    const configured = (a.role_models || {})[role[0]] || "";
    const [value, setValue] = useState(configured);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    useEffect(function () { setValue(configured); }, [configured]);
    function save() {
      setBusy(true); setError(null);
      post("/agents/" + a.provider + "/models/" + role[0], { model: value || null }).then(props.done)
        .catch(function (e) { setError(message(e)); }).finally(function () { setBusy(false); });
    }
    return h("div", { className: "orch-stack" },
      h("label", null, role[1], h(ModelSelect, { agent: a, value: value, change: setValue, disabled: busy,
        label: capital(a.provider) + " " + role[1] + " model", fallback: "Provider default" + (a.model ? " · " + a.model : "") })),
      h(Button, { small: true, onClick: save, disabled: busy || value === configured }, busy ? "Saving…" : "Save " + role[1].toLowerCase()),
      error ? h("div", { className: "orch-alert" }, error) : null);
  }

  // Log an agent in from here (docs/design/web-login.md). The platform runs the provider's own login in an isolated
  // container: Claude shows a sign-in page whose code is pasted back here; Codex shows a one-time device code that is
  // approved on the provider's page. The login is saved in the agent's protected volume and waiting tasks resume.
  const LOGIN_ACTIVE = { STARTING: true, WAITING: true, VERIFYING: true };
  const LOGIN_SITE = { claude: "Claude", codex: "ChatGPT" };
  function LoginPanel(props) {
    const provider = props.provider;
    const site = LOGIN_SITE[provider] || capital(provider);
    const [login, setLogin] = useState(null);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    const [code, setCode] = useState("");
    const [copied, setCopied] = useState(false);
    const [now, setNow] = useState(Date.now());
    const base = "/agents/" + provider + "/login";
    const active = login && LOGIN_ACTIVE[login.state];
    useEffect(function () {
      if (!active) return undefined;
      let stopped = false;
      const timer = setInterval(function () {
        setNow(Date.now());
        api(base + "/" + login.id).then(function (next) {
          if (stopped) return;
          setLogin(next);
          if (next.state === "SUCCEEDED" && props.done) props.done();
        }).catch(function (e) { if (!stopped) setError(message(e)); });
      }, 2000);
      return function () { stopped = true; clearInterval(timer); };
    }, [active, login && login.id]);
    function run(promise) {
      setBusy(true); setError(null);
      return promise.then(setLogin).catch(function (e) { setError(message(e)); }).finally(function () { setBusy(false); });
    }
    function start() { setCode(""); setCopied(false); run(post(base, {})); }
    function submit(e) {
      if (e) e.preventDefault();
      if (code.trim()) run(post(base + "/" + login.id + "/code", { code: code.trim() })).then(function () { setCode(""); });
    }
    function cancel() { run(api(base + "/" + login.id, { method: "DELETE" })); }
    function copy() {
      if (navigator.clipboard) navigator.clipboard.writeText(login.user_code).then(function () { setCopied(true); });
    }
    const left = login && login.expires_at ? Math.max(0, Math.round((new Date(login.expires_at).getTime() - now) / 1000)) : 0;
    const clock = Math.floor(left / 60) + ":" + String(left % 60).padStart(2, "0");
    const errorLine = error ? h("div", { className: "orch-alert" }, h(Icon, { name: "alert" }), error) : null;

    if (!login || (login.state === "FAILED" && login.reason === "CANCELLED")) {
      return h("div", { className: "orch-stack orch-login" },
        h("p", { className: "orch-small orch-muted" }, props.relogin
          ? "Sign in with another " + site + " account, or renew this one. Running work is not interrupted."
          : "This agent has no verified login. Sign in with your " + site + " plan; waiting tasks resume on their own."),
        h("div", null, h(Button, { small: true, kind: "primary", icon: "login", disabled: busy, onClick: start }, busy ? "Starting…" : "Log in to " + site)),
        errorLine);
    }
    if (login.state === "SUCCEEDED") {
      return h("div", { className: "orch-stack orch-login" },
        h("div", { className: "orch-login-ok" }, h(Icon, { name: "check" }), "Connected. Waiting tasks resume on their own."));
    }
    if (login.state === "FAILED") {
      return h("div", { className: "orch-stack orch-login" },
        h("div", { className: "orch-alert" }, h(Icon, { name: "alert" }), login.message || "The login did not finish."),
        h("div", null, h(Button, { small: true, kind: "primary", disabled: busy, onClick: start }, "Try again")), errorLine);
    }
    const cancelButton = h(Button, { small: true, disabled: busy, onClick: cancel }, "Cancel");
    if (login.state === "STARTING") {
      return h("div", { className: "orch-stack orch-login" },
        h("div", { className: "orch-loading" }, h("span", { className: "orch-spinner" }), "Preparing the login…"),
        h("div", null, cancelButton), errorLine);
    }
    if (login.state === "VERIFYING") {
      return h("div", { className: "orch-stack orch-login" },
        h("div", { className: "orch-loading" }, h("span", { className: "orch-spinner" }), "Checking the code with " + site + "…"),
        errorLine);
    }
    const open = h("a", { className: "orch-btn orch-btn-primary orch-btn-sm", href: login.url, target: "_blank", rel: "noopener noreferrer" },
      "Open the " + site + " sign-in page", h(Icon, { name: "external", size: 14 }));
    if (login.needs_code) {
      return h("form", { className: "orch-stack orch-login", onSubmit: submit },
        h("ol", { className: "orch-login-steps" },
          h("li", null, h("span", null, "Sign in and allow access."), h("div", null, open)),
          h("li", null, h("label", { className: "orch-stack" }, h("span", null, "Paste the code the page shows."),
            h("input", { className: "orch-input orch-login-code", value: code, autoComplete: "off", spellCheck: false,
              placeholder: "Code from the sign-in page", onChange: function (e) { setCode(e.target.value); }, disabled: busy })))),
        h("div", { className: "orch-row" }, h(Button, { small: true, kind: "primary", type: "submit", disabled: busy || !code.trim() }, "Confirm"),
          cancelButton, h("span", { className: "orch-small orch-muted orch-right" }, "Expires in " + clock)),
        errorLine);
    }
    return h("div", { className: "orch-stack orch-login" },
      h("ol", { className: "orch-login-steps" },
        h("li", null, h("span", null, "Open the page and sign in."), h("div", null, open)),
        h("li", null, h("span", null, "Enter this one-time code."),
          h("div", { className: "orch-row" }, h("code", { className: "orch-login-device" }, login.user_code),
            h(Button, { small: true, icon: copied ? "check" : "copy", onClick: copy }, copied ? "Copied" : "Copy")))),
      h("div", { className: "orch-row" }, h("span", { className: "orch-spinner" }),
        h("span", { className: "orch-small orch-muted" }, "Waiting for your approval · expires in " + clock),
        h("span", { className: "orch-right" }, cancelButton)),
      errorLine);
  }

  function AgentCard(props) {
    const a = props.agent;
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    const [model, setModel] = useState(a.model || "");
    const [savingModel, setSavingModel] = useState(false);
    const st = AGENT_STATUS[a.status] || [a.status, "muted"];
    const modelOptions = a.model_options || [];
    const authReady = a.login === "READY";
    // A login that just succeeded: the card switches to usage at once, so the confirmation stays on it.
    const [connected, setConnected] = useState(false);
    function loggedIn() { setConnected(true); if (props.done) props.done(); }
    function toggle() {
      setBusy(true); setError(null);
      post("/agents/" + a.provider + "/" + (a.enabled ? "pause" : "resume"), {}).then(props.done)
        .catch(function (e) { setError(message(e)); }).finally(function () { setBusy(false); });
    }
    function saveModel() {
      setSavingModel(true); setError(null);
      post("/agents/" + a.provider + "/model", { model: model.trim() || null }).then(props.done)
        .catch(function (e) { setError(message(e)); }).finally(function () { setSavingModel(false); });
    }
    const seen = (a.session || a.week || {}).observed_at;
    return h("article", { className: "orch-agentcard" },
      h("div", { className: "orch-agentcard-head" },
        h("span", { className: "orch-agent-dot", style: { background: agentColor(a.provider) } }),
        h("strong", null, capital(a.provider)),
        h("span", { className: "orch-muted orch-small" }, a.running ? a.running + " running" : "idle"),
        h(Pill, { tone: st[1], className: "orch-right" }, st[0])),
      !authReady ? h(LoginPanel, { provider: a.provider, done: loggedIn }) : null,
      authReady && connected ? h("div", { className: "orch-login-ok orch-login" }, h(Icon, { name: "check" }),
        "Connected. Waiting tasks resume on their own.") : null,
      authReady ? h("div", { className: "orch-stack orch-agent-controls" },
        h(UsageMeter, { label: "Session", window: a.session, agent: a.provider }),
        h(UsageMeter, { label: "This week", window: a.week, agent: a.provider }),
        h("div", { className: "orch-agentcard-foot" },
          h("span", { className: "orch-muted orch-small" }, seen ? "Updated " + ago(seen) + ", when it last worked" : "Usage appears after its first run"),
          h(Button, { small: true, icon: a.enabled ? "pause" : "play", disabled: busy, onClick: toggle,
            title: a.enabled ? "New work goes to the other agents; running work finishes; tasks it leads wait until you resume it" : "Give it new work again" }, a.enabled ? "Pause" : "Resume")),
        h("label", { className: "orch-small orch-muted" }, "Default model",
          modelOptions.length ? h("select", { className: "orch-input orch-select", value: model, onChange: function (e) { setModel(e.target.value); }, disabled: savingModel },
            h("option", { value: "" }, "Provider default"), modelOptions.map(function (option) {
              return h("option", { key: option.id, value: option.id }, option.label && option.label !== option.id ? option.label + " (" + option.id + ")" : option.id);
            })) : h("input", { className: "orch-input", value: model, placeholder: "Provider default", onChange: function (e) { setModel(e.target.value); },
              onKeyDown: function (e) { if (e.key === "Enter") saveModel(); }, disabled: savingModel })),
        h("div", { className: "orch-muted orch-small" }, a.model_catalog_status === "CATALOG" ? "Models this agent offers" : a.model_catalog_status === "OBSERVED" ? "Models reported by completed runs" : "Model catalog unavailable until this agent reports a model"),
        h(Button, { small: true, kind: "primary", disabled: savingModel || model === (a.model || "") , onClick: saveModel }, savingModel ? "Saving…" : "Save model")) : null,
      authReady ? h("details", null, h("summary", { className: "orch-disclosure" }, "Account"),
        h(LoginPanel, { provider: a.provider, done: loggedIn, relogin: true })) : null,
      h("details", null, h("summary", { className: "orch-disclosure" }, "Models by role"),
        h("div", { className: "orch-stack" }, MODEL_ROLES.map(function (role) {
          return h(RoleModel, { key: role[0], agent: a, role: role, done: props.done });
        }))),
      error ? h("div", { className: "orch-alert" }, error) : null);
  }
  function ConnectAgent() {
    const [open, setOpen] = useState(false);
    return h("article", { className: "orch-agentcard orch-agentcard-add" },
      open ? h("div", { className: "orch-stack" },
        h("strong", null, "Connect an agent"),
        h("p", { className: "orch-muted orch-small" }, "Log in once with your plan; the login stays in its own protected volume."),
        h("p", { className: "orch-muted orch-small" }, "Use Log in on the agent's card, or Account to change it. From a terminal: make auth-claude or make auth-codex."),
        h(Button, { small: true, onClick: function () { setOpen(false); } }, "Close"))
        : h("button", { type: "button", className: "orch-agentcard-addbtn", onClick: function () { setOpen(true); } },
          h(Icon, { name: "plus", size: 18 }), h("span", null, "Connect an agent")));
  }

  // ------------------------------------------------------------ home

  function Activity(props) {
    const items = props.items || [];
    if (!items.length) return h(Empty, { title: "No activity yet", text: "What the agents do shows up here." });
    return h("ul", { className: "orch-feed" }, items.slice(0, props.limit || 12).map(function (e) {
      return h("li", { key: e.seq, className: "orch-feed-item" },
        h("span", { className: "orch-dot orch-tone-" + e.tone }),
        h("div", { className: "orch-feed-body" },
          h("div", null, e.task ? h(TaskLink, { task: e.task, open: props.open }) : null, " ", h("strong", null, e.label)),
          h("div", { className: "orch-muted orch-ellipsis" }, e.task_title || e.project || e.summary)),
        h("span", { className: "orch-muted orch-feed-time" }, ago(e.occurred_at)));
    }));
  }
  function AgentTag(props) {
    if (!props.agent) return null;
    return h("span", { className: "orch-agenttag" }, h("span", { className: "orch-agent-dot", style: { background: agentColor(props.agent) } }),
      capital(props.agent));
  }
  function TaskRow(props) {
    const t = props.task;
    const waiting = WAITING.indexOf(t.state) >= 0;
    return h("button", { type: "button", className: "orch-taskrow", onClick: function () { props.open(t.key); } },
      h("div", { className: "orch-taskrow-top" }, h("span", { className: "orch-key" }, t.key), h("span", { className: "orch-ellipsis orch-taskrow-title" }, t.title),
        h(AgentTag, { agent: t.agent })),
      h(Stepper, { state: t.state, resume: t.resume_state, compact: true }),
      h("div", { className: cx("orch-small", waiting ? "orch-text-warn" : "orch-muted") }, STATUS[t.state] || t.state,
        t.subtasks ? " · " + t.subtasks_done + " of " + t.subtasks + " parts" : ""));
  }

  function Home(props) {
    const summary = usePoll("/summary");
    const board = usePoll("/board");
    if (!summary.data || !board.data) return h(Loading, { error: summary.error || board.error });
    const s = summary.data;
    const tasks = board.data.tasks.filter(function (t) { return matches(t, props.query); });
    const approvals = s.required_actions.approvals.filter(function (a) { return !props.query || matches({ key: a.task, title: a.task_title, project: a.project }, props.query); });
    const rounds = (s.required_actions.clarifications || []).filter(function (c) { return !props.query || matches({ key: c.task, title: c.task_title, project: c.project }, props.query); });
    const waiting = tasks.filter(function (t) { return WAITING.indexOf(t.state) >= 0 && t.state !== "APPROVAL_REQUIRED"; });
    const active = tasks.filter(function (t) { return FINISHED.indexOf(t.state) < 0 && WAITING.indexOf(t.state) < 0; });
    const needs = rounds.length + approvals.length + waiting.length;
    function reload() { summary.reload(); board.reload(); }
    return h(Fragment, null, h(StaleNotice, { error: summary.error || board.error, reload: reload }),
      h("div", { className: "orch-grid" },
      h("div", { className: "orch-main" },
        h("div", { className: "orch-section-head" },
          h("div", null, h("h2", null, "Needs you"), h("p", { className: "orch-muted" }, needs
            ? needs + (needs === 1 ? " thing waits" : " things wait") + " for your decision. Everything else runs on its own."
            : "Nothing is waiting for you. Everything runs on its own.")),
          approvals.length ? h("button", { type: "button", className: "orch-link", onClick: function () { props.go("approvals"); } }, "All approvals →") : null),
        needs === 0 ? h(Empty, { icon: "check", title: "All clear", text: "When an agent needs you, it appears here and in your chat." })
          : h("fieldset", { className: "orch-fresh-actions orch-stack", disabled: !!(summary.error || board.error) },
            approvals.map(function (a) { return h(ApprovalCard, { key: a.id, approval: a, done: reload, open: props.open }); }),
            rounds.map(function (c) { return h(QuestionCard, { key: c.id, round: c, done: reload, open: props.open }); }),
            waiting.map(function (t) { return h(WaitingCard, { key: t.key, task: t, open: props.open, done: reload }); }))),
      h("aside", { className: "orch-side" },
        h("section", { className: "orch-side-section" },
          h("div", { className: "orch-section-head" }, h("h3", null, "In progress"),
            h("button", { type: "button", className: "orch-link", onClick: function () { props.go("board"); } }, "Open board →")),
          active.length === 0 ? h("p", { className: "orch-muted" }, "No task in progress. Create one with New task.")
            : h("div", { className: "orch-list" }, active.map(function (t) { return h(TaskRow, { key: t.key, task: t, open: props.open }); }))),
        h("section", { className: "orch-side-section" }, h("div", { className: "orch-section-head" }, h("h3", null, "Recent activity")),
          h(Activity, { items: s.recent_activity, open: props.open, limit: 6 })))));
  }

  // ------------------------------------------------------------ board

  function SearchBox(props) {
    return h("label", { className: "orch-search orch-right" }, h(Icon, { name: "search", size: 15 }),
      h("input", { ref: props.search, value: props.query, autoFocus: props.focus, onChange: function (e) { props.setQuery(e.target.value); },
        placeholder: "Search tasks", "aria-label": "Search" }),
      props.query ? h("button", { type: "button", className: "orch-search-clear", "aria-label": "Clear search", onClick: function () { props.setQuery(""); } }, h(Icon, { name: "x", size: 13 }))
        : h("kbd", null, "/"));
  }
  function BoardCard(props) {
    const t = props.task;
    return h("button", { type: "button", className: cx("orch-tile", "orch-tone-border-" + tone(t.state)), onClick: function () { props.open(t.key); } },
      h("div", { className: "orch-tile-top" }, h("span", { className: "orch-key" }, t.key),
        t.priority === "HIGH" || t.priority === "CRITICAL" ? h(Pill, { tone: t.priority === "CRITICAL" ? "bad" : "warn" }, t.priority.toLowerCase()) : null,
        t.pending_approvals ? h(Pill, { tone: "warn" }, "decision") : null,
        h("span", { className: "orch-right" }, h(AgentTag, { agent: t.agent }))),
      h("div", { className: "orch-tile-title" }, t.title),
      h("div", { className: "orch-tile-status" }, STATUS[t.state] || t.state),
      h(Stepper, { state: t.state, resume: t.resume_state, compact: true }),
      h(Progress, { task: t }),
      h("div", { className: "orch-tile-foot" }, h(Pill, null, t.project), h("span", { className: "orch-muted orch-right" }, ago(t.updated_at))));
  }
  function Board(props) {
    const board = usePoll("/board");
    const [project, setProject] = useState("");
    if (!board.data) return h(Loading, { error: board.error });
    const all = board.data.tasks;
    const projects = Array.from(new Set(all.map(function (t) { return t.project; }))).sort();
    const tasks = all.filter(function (t) { return matches(t, props.query) && (!project || t.project === project); });
    return h("div", null,
      h("div", { className: "orch-toolbar" },
        h("div", { className: "orch-chips" }, ["", ...projects].map(function (p) {
          return h("button", { key: p || "all", type: "button", className: cx("orch-chip", project === p && "orch-chip-on"), onClick: function () { setProject(p); } }, p || "All projects");
        })),
        h(SearchBox, { query: props.query, setQuery: props.setQuery, search: props.search, focus: props.focusSearch })),
      props.simple ? h(SimpleList, { tasks: tasks, open: props.open }) : h("div", { className: "orch-board" }, COLUMNS.map(function (c) {
        const items = tasks.filter(function (t) { return c.states.indexOf(t.state) >= 0; });
        return h("div", { key: c.id, className: cx("orch-column", c.id === "you" && items.length && "orch-column-attention") },
          h("div", { className: "orch-column-head" }, h("strong", null, c.title), h("span", { className: "orch-count" }, items.length),
            h("div", { className: "orch-muted orch-small" }, c.hint)),
          items.length ? items.map(function (t) { return h(BoardCard, { key: t.key, task: t, open: props.open }); })
            : h("div", { className: "orch-column-empty" }, "Nothing here"));
      })));
  }

  // ------------------------------------------------------------ approvals view

  function Decided(props) {
    const items = props.items || [];
    return h("aside", { className: "orch-side" }, h("section", { className: "orch-side-section" },
      h("div", { className: "orch-section-head" }, h("h3", null, "Decided recently")),
      items.length === 0 ? h("p", { className: "orch-muted" }, "Your decisions appear here.")
        : h("ul", { className: "orch-decided" }, items.map(function (d, i) {
          return h("li", { key: i },
            h("span", { className: d.rejected ? "orch-text-warn" : "orch-text-good" }, h(Icon, { name: d.rejected ? "retry" : "check", size: 14 })),
            h("span", { className: "orch-decided-text" }, d.task ? h(TaskLink, { task: d.task, open: props.open }) : null, " ",
              (d.rejected ? "sent back · " : "") + d.summary.replace(/^T-[0-9]+:\s*/, "")),
            h("span", { className: "orch-muted orch-small" }, ago(d.decided_at)));
        }))));
  }
  function Approvals(props) {
    const [tab, setTab] = useState("PENDING");
    const summary = usePoll("/summary");
    const expired = usePoll(tab === "EXPIRED" ? "/approvals?state=EXPIRED" : null);
    const rounds = summary.data ? summary.data.required_actions.clarifications || [] : [];
    const waiting = summary.data ? summary.data.required_actions.approvals.length + rounds.length : 0;
    const tabs = h("div", { className: "orch-segments" }, [["PENDING", "Waiting" + (waiting ? " · " + waiting : "")], ["EXPIRED", "Expired"]].map(function (x) {
      return h("button", { key: x[0], type: "button", className: cx("orch-segment", tab === x[0] && "orch-segment-on"), onClick: function () { setTab(x[0]); } }, x[1]);
    }));
    let body;
    if (tab === "PENDING") {
      body = !summary.data ? h(Loading, { error: summary.error })
        : waiting === 0 ? h(Empty, { icon: "check", title: "No decisions waiting", text: "When an agent needs you, it appears here and in your chat." })
          : h("fieldset", { className: "orch-fresh-actions orch-stack", disabled: !!summary.error },
            summary.data.required_actions.approvals.map(function (a) {
              return h(ApprovalCard, { key: a.id, approval: a, done: summary.reload, open: props.open });
            }),
            rounds.map(function (c) { return h(QuestionCard, { key: c.id, round: c, done: summary.reload, open: props.open }); }));
    } else {
      body = !expired.data ? h(Loading, { error: expired.error }) : h(Card, null, h(Table, { rows: expired.data.approvals, empty: "No expired approvals.", columns: [
        ["Decision", function (a) { return a.summary; }],
        ["Task", function (a) { return a.task ? h(TaskLink, { task: a.task, open: props.open }) : "—"; }],
        ["Expired", function (a) { return ago(a.expires_at); }],
        ["", function (a) { return h(Renew, { id: a.id, done: expired.reload }); }]] }));
    }
    return h("div", { className: "orch-grid" }, h("div", { className: "orch-main" }, tabs,
      h(StaleNotice, { error: summary.error || expired.error, reload: function () { summary.reload(); expired.reload(); } }),
      h("fieldset", { className: "orch-fresh-actions", disabled: !!(summary.error || expired.error) }, body)),
      h(Decided, { items: summary.data ? summary.data.decided_recently : [], open: props.open }));
  }

  // ------------------------------------------------------------ projects view

  const PROJECT_STATUS = { PROJECT_READY: ["Ready", "good"], PROPOSED: ["Needs your approval", "warn"], REGISTERED: ["Registered", "info"],
    DRIFT_DETECTED: ["Configuration changed", "warn"], SUSPENDED: ["Suspended", "bad"], UNREGISTERED: ["Removed", "muted"] };
  const CREATION = { AWAITING_APPROVAL: ["Waiting for your approval", "warn"], RUNNING: ["Creating…", "info"],
    NEEDS_RECOVERY: ["Stopped: needs you", "bad"], DONE: ["Created", "good"], REJECTED: ["Rejected", "muted"],
    INVALIDATED: ["Request again: the parent changed", "muted"], FAILED: ["Abandoned", "muted"] };

  // Creations of a parent's children: waiting for approval, running, or stopped for a person.
  function Creations(props) {
    const list = usePoll("/projects/" + props.slug + "/children");
    const [busy, setBusy] = useState(null);
    const [error, setError] = useState(null);
    if (!list.data) return list.error ? h("div", { className: "orch-alert" }, list.error) : null;
    const live = list.data.creations.filter(function (c) { return ["AWAITING_APPROVAL", "RUNNING", "NEEDS_RECOVERY"].indexOf(c.state) >= 0; });
    if (!live.length) return null;
    function act(c, verb) {
      setBusy(c.id + verb);
      setError(null);
      post("/projects/" + props.slug + "/children/" + c.id + "/" + verb).then(list.reload)
        .catch(function (e) { setError(message(e)); }).finally(function () { setBusy(null); });
    }
    return h("ul", { className: "orch-creations" }, live.map(function (c) {
      const expired = c.state === "AWAITING_APPROVAL" && (c.approval_state === "EXPIRED" || c.approval_state === "INVALIDATED");
      const st = expired ? ["Approval expired", "muted"] : CREATION[c.state] || [c.state, "muted"];
      return h("li", { key: c.id, className: "orch-creation" },
        h("div", { className: "orch-row" }, h("strong", null, c.name), c.title ? h("span", { className: "orch-muted" }, c.title) : null,
          h(Pill, { tone: st[1], className: "orch-right" }, st[0])),
        h("div", { className: "orch-muted orch-small" }, c.destination + " · " + c.github_repo +
          (c.state === "AWAITING_APPROVAL" && !expired ? " · approve it in Needs you" + (c.approval_number ? " (#" + c.approval_number + ")" : "") : "")),
        c.error ? h("div", { className: "orch-reason" }, c.error) : null,
        expired ? h("div", { className: "orch-row" },
          h("span", { className: "orch-small" }, "Request it again from Approvals › Expired, or abandon it to free the name."),
          h(Button, { kind: "bad-outline", small: true, disabled: !!busy, onClick: function () { act(c, "abandon"); } }, "Abandon")) : null,
        c.state === "NEEDS_RECOVERY" ? h("div", { className: "orch-row" },
          h("span", { className: "orch-small" }, "Move or remove what is in the way, then retry. Nothing was deleted."),
          h(Button, { kind: "primary", small: true, icon: "retry", disabled: !!busy, onClick: function () { act(c, "retry"); } }, "Retry"),
          h(Button, { kind: "bad-outline", small: true, disabled: !!busy, onClick: function () { act(c, "abandon"); } }, "Abandon")) : null);
    }), error ? h("div", { className: "orch-alert" }, error) : null);
  }

  const STACK = { odoo: "Odoo", node: "Node", python: "Python", generic: "Generic", flutter: "Flutter" };
  function projectStats(tasks, slug) {
    const mine = tasks.filter(function (t) { return t.project === slug; });
    const last = mine.reduce(function (m, t) { return !m || t.updated_at > m ? t.updated_at : m; }, null);
    return { active: mine.filter(function (t) { return FINISHED.indexOf(t.state) < 0; }).length,
      done: mine.filter(function (t) { return t.state === "DONE"; }).length,
      needs: mine.filter(function (t) { return WAITING.indexOf(t.state) >= 0; }).length, last: last };
  }
  function ProjectRow(props) {
    const p = props.project;
    const st = PROJECT_STATUS[p.status] || [p.status, "muted"];
    const stats = projectStats(props.tasks, p.slug);
    const ready = p.status === "PROJECT_READY";
    return h("div", { className: cx("orch-prow", props.child && "orch-prow-child") },
      h("div", { className: "orch-prow-name" }, h(Icon, { name: props.child ? "branch" : "folder", size: 16 }),
        h("div", { className: "orch-ellipsis" }, h("strong", null, p.slug), h("div", { className: "orch-muted orch-small orch-ellipsis" }, p.host_path || p.name))),
      h("div", { className: "orch-prow-stack" }, (p.toolchain || []).length ? p.toolchain.map(function (t) { return h(Pill, { key: t }, STACK[t] || t); }) : h("span", { className: "orch-muted" }, "—")),
      h("div", { className: "orch-row orch-prow-status" }, h("span", { className: "orch-dot orch-tone-" + st[1] }), h("span", { className: st[1] === "warn" ? "orch-text-warn" : null }, st[0])),
      h("div", { className: "orch-muted" }, stats.active + " open · " + stats.done + " done" + (stats.needs ? " · " : ""), stats.needs ? h("span", { className: "orch-text-warn" }, stats.needs + " need you") : null),
      h("div", { className: "orch-muted" }, stats.last ? ago(stats.last) : "—"),
      h("div", { className: "orch-row orch-prow-actions" },
        p.status === "PROPOSED" ? h(Button, { small: true, kind: "primary", icon: "approve", onClick: function () { props.go("approvals"); } }, "Review setup") : null,
        props.label && ready ? h(Button, { small: true, icon: "plus", onClick: function () { props.newChild(p); } }, "New " + props.label) : null,
        ready ? h(Button, { small: true, icon: "plus", onClick: function () { props.create(p.slug); } }, "Task") : null,
        h(Button, { small: true, onClick: function () { props.filter(p.slug); } }, "Tasks")));
  }
  function Projects(props) {
    const projects = usePoll("/projects");
    const board = usePoll("/board");
    const creating = usePoll("/project-creations");
    const [newChild, setNewChild] = useState(null);
    const [newProject, setNewProject] = useState(false);
    if (!projects.data) return h(Loading, { error: projects.error });
    const list = (projects.data.projects || []).filter(function (p) { return p.status !== "UNREGISTERED"; });
    const creations = creating.data || {};
    const setup = list.filter(function (p) { return p.status === "PROPOSED"; }).length;
    const head = h("div", { className: "orch-section-head" },
      h("p", { className: "orch-muted" }, list.length + (list.length === 1 ? " project" : " projects") +
        (setup ? " · " + setup + " need" + (setup === 1 ? "s" : "") + " setup" : "")),
      h(Button, { kind: "primary", icon: "plus", onClick: function () { setNewProject(true); } }, "New project"));
    const dialog = newProject ? h(NewProject, { owner: creations.github_owner, private: creations.private, close: function () { setNewProject(false); },
      done: function () { setNewProject(false); creating.reload(); props.go("home"); } }) : null;
    if (!list.length) return h("div", { className: "orch-stack" }, head, h(ProjectCreations, { creations: creations.creations, reload: creating.reload }),
      h(Empty, { icon: "folder", title: "No projects yet", text: "Create one with New project, or register an existing folder: ho project register <path>." }), dialog);
    const tasks = (board.data && board.data.tasks) || [];
    const slugs = list.map(function (p) { return p.slug; });
    const top = list.filter(function (p) { return !p.parent || slugs.indexOf(p.parent) < 0; });
    const rowProps = { tasks: tasks, create: props.create, filter: props.filter, go: props.go, newChild: setNewChild };
    return h("div", { className: "orch-stack" },
      head,
      h(ProjectCreations, { creations: creations.creations, reload: creating.reload }),
      h("div", { className: "orch-card orch-ptable" },
        h("div", { className: "orch-prow orch-prow-head" }, ["Project", "Stack", "Status", "Tasks", "Last activity", ""].map(function (c, i) { return h("div", { key: i }, c); })),
        top.map(function (p) {
          const kids = list.filter(function (c) { return c.parent === p.slug; });
          const label = p.children ? p.children.label : null;
          return h(Fragment, { key: p.slug },
            h(ProjectRow, Object.assign({ project: p, label: label }, rowProps)),
            kids.map(function (c) { return h(ProjectRow, Object.assign({ key: c.slug, project: c, child: true }, rowProps)); }),
            label ? h(Creations, { slug: p.slug }) : null);
        })),
      list.some(function (p) { return p.children; }) ? h("p", { className: "orch-muted orch-small" },
        "Modules created from a parent start with its skeleton, its rules, and real tests.") : null,
      newChild ? h(NewChild, { parent: newChild, close: function () { setNewChild(null); }, done: function () { setNewChild(null); projects.reload(); props.go("home"); } }) : null,
      dialog);
  }

  // A child project from the parent's template. The control plane asks for an approval before anything is created.
  function NewChild(props) {
    const p = props.parent;
    const label = p.children.label;
    const [form, setForm] = useState({ name: "", title: "", description: "" });
    const [key] = useState(newKey);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    const valid = /^[a-z][a-z0-9_]{1,40}$/.test(form.name);
    function field(name) {
      return function (e) { const value = e.target.value; setForm(function (f) { const n = Object.assign({}, f); n[name] = value; return n; }); };
    }
    function submit(e) {
      e.preventDefault();
      setBusy(true);
      setError(null);
      post("/projects/" + p.slug + "/children", { name: form.name, title: form.title, description: form.description, idempotency_key: key })
        .then(props.done).catch(function (e) { setError(message(e)); setBusy(false); });
    }
    return h("div", { className: "orch-overlay orch-overlay-center", onClick: function () { if (!busy) props.close(); } },
      h("div", { className: "orch-modal", role: "dialog", "aria-label": "New " + label, onClick: function (e) { e.stopPropagation(); } },
        h("header", { className: "orch-panel-head" }, h("div", { className: "orch-panel-title" }, h("h2", null, "New " + label + " in " + p.slug),
          h("div", { className: "orch-muted orch-small" }, "Created from the template " + p.slug + " versions, with its development rules, as its own private repository.")),
        h(Button, { kind: "ghost", icon: "x", label: "Close", onClick: props.close })),
        h("form", { className: "orch-form", onSubmit: submit },
          h("label", null, h("span", null, "Technical name"), h("input", { value: form.name, onChange: field("name"), required: true, autoFocus: true,
            maxLength: 41, placeholder: "job_alerts", pattern: "[a-z][a-z0-9_]{1,40}" }),
          h("span", { className: cx("orch-small", form.name && !valid ? "orch-text-warn" : "orch-muted") },
            "Lowercase letters, digits, and underscores, starting with a letter. It names the folder and the repository.")),
          h("label", null, h("span", null, "Title"), h("input", { value: form.title, onChange: field("title"), required: true, maxLength: 120, placeholder: "Job alerts" })),
          h("label", null, h("span", null, "Description"), h("textarea", { value: form.description, onChange: field("description"), rows: 3, maxLength: 500,
            placeholder: "What this " + label + " is for, in one or two sentences." })),
          h("div", { className: "orch-callout orch-small" }, "Nothing is created yet: you will get a decision card saying exactly what will be made " +
            "(folder, GitHub repository, template version). Approve it and the " + label + " appears here, ready for its configuration approval."),
          error ? h("div", { className: "orch-alert" }, error) : null,
          h("div", { className: "orch-form-actions" },
            h(Button, { onClick: props.close, disabled: busy }, "Cancel"),
            h(Button, { kind: "primary", type: "submit", icon: "plus", disabled: busy || !valid || !form.title.trim() }, busy ? "Requesting…" : "Request " + label)))));
  }

  // A new project from the platform's generic template (ui/hermes-dashboard.pen, "Projects · New project"). The control
  // plane asks for a CREATE_PROJECT approval before anything is created.
  function NewProject(props) {
    const [form, setForm] = useState({ name: "", description: "", github: true });
    const [key] = useState(newKey);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    const valid = /^[a-z][a-z0-9-]{1,40}$/.test(form.name);
    const owner = props.owner || "your-account";
    function set(name, value) { setForm(function (f) { const n = Object.assign({}, f); n[name] = value; return n; }); }
    function submit(e) {
      e.preventDefault();
      setBusy(true);
      setError(null);
      post("/project-creations", { name: form.name, description: form.description, github: form.github, idempotency_key: key })
        .then(props.done).catch(function (e) { setError(message(e)); setBusy(false); });
    }
    const folder = "~/HermesProjects/" + (form.name || "my-project");
    return h("div", { className: "orch-overlay orch-overlay-center", onClick: function () { if (!busy) props.close(); } },
      h("div", { className: "orch-modal orch-newproject", role: "dialog", "aria-label": "New project", onClick: function (e) { e.stopPropagation(); } },
        h("header", { className: "orch-panel-head" }, h("div", { className: "orch-panel-title" }, h("h2", null, "New project"),
          h("div", { className: "orch-muted orch-small" }, "An empty project with rules for your agents. Its first task picks the stack.")),
        h(Button, { kind: "ghost", icon: "x", label: "Close", onClick: props.close })),
        h("form", { className: "orch-form", onSubmit: submit },
          h("label", null, h("span", null, "Name"), h("input", { className: "orch-mono", value: form.name, required: true, autoFocus: true, maxLength: 41,
            placeholder: "rent-portal", pattern: "[a-z][a-z0-9-]{1,40}", onChange: function (e) { set("name", e.target.value); } }),
            h("span", { className: cx("orch-small", form.name && !valid ? "orch-text-warn" : "orch-muted") },
              "Lowercase letters, numbers and dashes. Folder: " + folder)),
          h("label", null, h("span", null, "Description"), h("textarea", { value: form.description, rows: 3, maxLength: 500, required: true,
            placeholder: "What is it for? Your agents read this first. For example: a web portal where tenants pay rent and download contracts.",
            onChange: function (e) { set("description", e.target.value); } })),
          h("label", { className: "orch-check-option" },
            h("input", { type: "checkbox", checked: form.github, onChange: function (e) { set("github", e.target.checked); } }),
            h("span", null, h("strong", null, "Create a " + (props.private === false ? "public" : "private") + " GitHub repository"),
              h("span", { className: "orch-muted orch-small" }, owner + "/" + (form.name || "my-project") + " · optional, you can connect one later"))),
          h("div", { className: "orch-starts" }, h("div", { className: "orch-label-caps" }, "What it starts with"),
            ["README with your description", "Rules for the agents (AGENTS.md): tests with every change, clear commits, no secrets",
              "Hermes settings; the first task proposes its build and test commands"].map(function (x) {
              return h("div", { key: x, className: "orch-starts-item" }, h("span", { className: "orch-text-good" }, h(Icon, { name: "check", size: 14 })), x);
            })),
          error ? h("div", { className: "orch-alert" }, error) : null,
          h("div", { className: "orch-form-actions orch-newproject-foot" },
            h("span", { className: "orch-muted orch-small" }, "You approve it before anything is created"),
            h(Button, { onClick: props.close, disabled: busy }, "Cancel"),
            h(Button, { kind: "primary", type: "submit", disabled: busy || !valid || !form.description.trim() }, busy ? "Requesting…" : "Create project")))));
  }

  // Project creations still waiting or running: approval pending, creating, or stopped for a person.
  function ProjectCreations(props) {
    const [busy, setBusy] = useState(null);
    const [error, setError] = useState(null);
    const live = props.creations || [];
    if (!live.length) return null;
    function act(c, verb) {
      setBusy(c.id + verb); setError(null);
      post("/project-creations/" + c.id + "/" + verb).then(props.reload)
        .catch(function (e) { setError(message(e)); }).finally(function () { setBusy(null); });
    }
    return h("ul", { className: "orch-card orch-creations orch-project-creations" }, live.map(function (c) {
      const expired = c.state === "AWAITING_APPROVAL" && (c.approval_state === "EXPIRED" || c.approval_state === "INVALIDATED");
      const st = expired ? ["Approval expired", "muted"] : CREATION[c.state] || [c.state, "muted"];
      return h("li", { key: c.id, className: "orch-creation" },
        h("div", { className: "orch-row" }, h(Icon, { name: "folder", size: 15 }), h("strong", null, c.name),
          h("span", { className: "orch-muted orch-ellipsis" }, c.description), h(Pill, { tone: st[1], className: "orch-right" }, st[0])),
        h("div", { className: "orch-muted orch-small" }, (c.github_repo ? "GitHub " + c.github_repo : "No GitHub repository") +
          (c.state === "AWAITING_APPROVAL" && !expired ? " · approve it in Needs you" + (c.approval_number ? " (#" + c.approval_number + ")" : "") : "")),
        c.error ? h("div", { className: "orch-reason" }, c.error) : null,
        c.state === "NEEDS_RECOVERY" || expired || (c.state === "RUNNING" && c.error) ? h("div", { className: "orch-row" },
          c.state === "NEEDS_RECOVERY" ? h("span", { className: "orch-small" }, "Move or remove what is in the way, then retry. Nothing was deleted.")
            : c.state === "RUNNING" ? h("span", { className: "orch-small" }, "It keeps retrying on its own; retry now, or abandon it.") : null,
          c.state !== "AWAITING_APPROVAL" ? h(Button, { kind: "primary", small: true, icon: "retry", disabled: !!busy, onClick: function () { act(c, "retry"); } }, "Retry") : null,
          h(Button, { kind: "bad-outline", small: true, disabled: !!busy, onClick: function () { act(c, "abandon"); } }, "Abandon")) : null);
    }), error ? h("div", { className: "orch-alert" }, error) : null);
  }

  // ------------------------------------------------------------ system view

  const SERVICE_TEXT = { control_plane: "API and scheduler", agent_manager: "Starts isolated workers", git_service: "The only writer of your repositories",
    postgres: "The source of truth", postgresql: "The source of truth", redis: "Wake-ups", hermes: "Chat and this dashboard" };
  function tokens(n) { return !n ? "0" : n >= 1e6 ? (n / 1e6).toFixed(1) + " M" : n >= 1e3 ? Math.round(n / 1e3) + " k" : String(n); }
  function System(props) {
    const workers = usePoll("/workers");
    const summary = usePoll("/summary");
    const agents = usePoll("/agents");
    const [windowKey, setWindowKey] = useState("24_hours");
    if (!workers.data || !summary.data || !agents.data) return h(Loading, { error: workers.error || summary.error || agents.error });
    const w = workers.data;
    const s = summary.data;
    const health = s.health || {};
    const components = health.components || {};
    const usage = (s.provider_usage || {})[windowKey] || {};
    const names = Object.keys(components).sort();
    const down = names.filter(function (n) { return components[n].state !== "HEALTHY"; });
    return h("div", { className: "orch-stack orch-system" },
      h("section", { className: "orch-stack" },
        h("div", { className: "orch-section-head" }, h("div", null, h("h2", null, "Agents"),
          h("p", { className: "orch-muted" }, "Usage of each plan. When a limit is reached, new work waits and resumes on its own after the reset."))),
        h("div", { className: "orch-agentcards" },
          agents.data.agents.map(function (a) { return h(AgentCard, { key: a.provider, agent: a, done: agents.reload }); })),
        h("div", { className: "orch-card" },
          h("header", { className: "orch-card-head" }, h("h3", null, "Activity"),
            h("div", { className: "orch-card-action orch-segments" }, [["24_hours", "24 h"], ["7_days", "7 days"]].map(function (x) {
              return h("button", { key: x[0], type: "button", className: cx("orch-segment", windowKey === x[0] && "orch-segment-on"), onClick: function () { setWindowKey(x[0]); } }, x[1]);
            }))),
          h(Table, { rows: Object.keys(usage).filter(Boolean).map(function (p) { return Object.assign({ id: p, provider: p }, usage[p]); }), empty: "No agent runs in this period.", columns: [
            ["Agent", function (u) { return h(AgentTag, { agent: u.provider }); }],
            ["Model", function (u) { return h("code", null, Object.keys(u.models || {}).filter(function (m) { return m !== "unknown"; }).join(", ") || "—"); }],
            ["Runs", function (u) { return count(u.executions); }],
            ["Success", function (u) {
              const pct = u.executions ? Math.round(100 * u.succeeded / u.executions) : 0;
              return h("span", { className: "orch-row" }, h("span", { className: "orch-usage-track orch-usage-mini" }, h("div", { style: { width: pct + "%", background: "var(--o-good)" } })),
                count(u.succeeded) + " of " + count(u.executions) + " · " + pct + "%");
            }],
            ["Tokens", function (u) { return tokens(u.tokens); }], ["Mean time", function (u) { return minutes(u.mean_minutes); }]] }))),
      h("div", { className: "orch-grid orch-grid-even" },
        h("section", { className: "orch-stack" },
          h("div", { className: "orch-section-head" }, h("div", null, h("h2", null, "Services"),
            h("p", { className: "orch-muted" }, down.length ? down.length + " of " + names.length + " services need attention." : "All platform services are healthy."))),
          h("ul", { className: "orch-card orch-services" }, names.map(function (name) {
            const c = components[name];
            const ok = c.state === "HEALTHY";
            return h("li", { key: name }, h("span", { className: "orch-dot orch-tone-" + (ok ? "good" : "bad") }),
              h("strong", null, capital(name.replace(/_/g, " "))),
              h("span", { className: "orch-muted orch-small orch-ellipsis" }, ok ? SERVICE_TEXT[name] || "" : c.last_error || "not responding"),
              h("span", { className: cx("orch-small orch-right", ok ? "orch-text-good" : "orch-text-bad") }, ok ? "Healthy" : "Down"));
          }))),
        h("section", { className: "orch-stack" },
          h("div", { className: "orch-section-head" }, h("div", null, h("h2", null, "Queue"), h("p", { className: "orch-muted" }, "Work waiting to start, oldest first."))),
          h("div", { className: "orch-card orch-capacity-line" },
            h("div", { className: "orch-capacity-workers" },
              h("div", { className: "orch-usage-row" }, h("span", { className: "orch-muted" }, "Workers busy"),
                h("strong", null, w.capacity.agent_workers + " of " + w.capacity.max_agent_workers)),
              h(Meter, { value: w.capacity.agent_workers, max: w.capacity.max_agent_workers })),
            h("div", null, h("div", { className: "orch-muted orch-small" }, "Memory free"), h("strong", null, bytes(w.capacity.memory_available_for_executions)))),
          h(Card, null, h(Table, { rows: s.queue, empty: "Nothing is waiting.", columns: [
            ["Task", function (q) { return h(TaskLink, { task: q.key, open: props.open }); }], ["Project", function (q) { return q.project; }],
            ["Waiting", function (q) { return minutes(q.waiting_minutes); }]] })))));
  }

  // ------------------------------------------------------------ task panel

  function Plan(props) {
    const dag = props.dag;
    if (!dag.subtasks.length) return h(Empty, { title: "No plan yet", text: "The orchestrator writes the plan when the task starts." });
    const depth = {};
    function level(key, seen) {
      if (depth[key] !== undefined) return depth[key];
      const parents = dag.edges.filter(function (e) { return e.to === key && seen.indexOf(e.from) < 0; });
      depth[key] = parents.length ? 1 + Math.max.apply(null, parents.map(function (e) { return level(e.from, seen.concat([key])); })) : 0;
      return depth[key];
    }
    dag.subtasks.forEach(function (s) { level(s.key, []); });
    const ordered = dag.subtasks.slice().sort(function (a, b) { return depth[a.key] - depth[b.key] || a.key.localeCompare(b.key, undefined, { numeric: true }); });
    const doneN = dag.subtasks.filter(function (s) { return s.state === "ACCEPTED" || s.state === "INTEGRATED"; }).length;
    const live = dag.subtasks.filter(function (s) { return s.state !== "CANCELLED"; }).length;
    return h("div", { className: "orch-stack" },
      h("div", { className: "orch-progress" }, h(Meter, { value: doneN, max: live, tone: doneN === live ? "good" : "info" }),
        h("span", { className: "orch-muted" }, doneN + " of " + live + " subtasks accepted · plan v" + (dag.plan_version || 1))),
      h("ol", { className: "orch-plan" }, ordered.map(function (s) {
        const deps = dag.edges.filter(function (e) { return e.to === s.key; }).map(function (e) { return e.from.split("-").pop(); });
        const st = s.state === "ACCEPTED" || s.state === "INTEGRATED" ? "good" : s.state === "CANCELLED" ? "muted" : s.state === "FAILED" || s.state === "BLOCKED" ? "bad" : "info";
        return h("li", { key: s.key, className: "orch-plan-item" },
          h("span", { className: "orch-dot orch-tone-" + st }),
          h("div", { className: "orch-plan-body" },
            h("div", null, h("strong", null, s.local_key), " ", s.title),
            h("div", { className: "orch-muted orch-small" }, s.state.toLowerCase().replace(/_/g, " "),
              s.developer_provider ? " · " + s.developer_provider : "", s.review_cycles ? " · " + s.review_cycles + " review round(s)" : "",
              deps.length ? " · after " + deps.join(", ") : ""),
            s.state_reason && st !== "good" ? h("div", { className: "orch-muted orch-small" }, s.state_reason) : null));
      })));
  }
  function Quality(props) {
    const d = props.data;
    const gate = d.quality_gate;
    const mark = { PASS: ["check", "good"], FAIL: ["x", "bad"], APPROVAL_REQUIRED: ["alert", "warn"], PENDING: ["clock", "info"], UNAVAILABLE: ["clock", "muted"] };
    return h("div", { className: "orch-stack" },
      h(Card, { title: "Quality gate" }, gate ? h("div", null,
        h("div", { className: "orch-row" }, h(Pill, { tone: gate.outcome === "PASS" ? "good" : "bad" }, gate.outcome === "PASS" ? "Passed" : "Not passed"),
          h("span", { className: "orch-muted orch-small" }, "risk " + String(gate.risk || "").toLowerCase() + " · " + ago(gate.evaluated_at))),
        h("ul", { className: "orch-checklist" }, gate.requirements.map(function (r) {
          const m = mark[r.status] || ["clock", "muted"];
          return h("li", { key: r.name }, h("span", { className: "orch-check orch-tone-" + m[1] }, h(Icon, { name: m[0], size: 12 })),
            h("div", null, h("div", null, REQUIREMENTS[r.name] || capital(r.name.replace(/_/g, " "))), r.detail ? h("div", { className: "orch-muted orch-small" }, r.detail) : null));
        })),
        gate.residual_risk ? h("p", { className: "orch-muted orch-small" }, "Residual risk: " + gate.residual_risk) : null)
        : h("p", { className: "orch-muted" }, "Not evaluated yet: it runs once the work is integrated, tested, and reviewed.")),
      h(Card, { title: "Reviews", count: d.reviews.length }, d.reviews.length === 0 ? h("p", { className: "orch-muted" }, "No reviews yet.") :
        h("div", { className: "orch-stack" }, d.reviews.map(function (r) {
          const ok = r.outcome === "APPROVED" || r.outcome === "PASSED";
          return h("div", { key: r.id, className: "orch-review" },
            h("div", { className: "orch-row" }, h(Pill, { tone: ok ? "good" : "warn" }, r.outcome.toLowerCase().replace(/_/g, " ")),
              h("span", null, r.reviewer_provider + " reviewed " + (r.subtask || "the integrated change")), h("span", { className: "orch-muted orch-right orch-small" }, ago(r.created_at))),
            r.summary ? h("p", { className: "orch-small" }, r.summary) : null,
            r.findings.length ? h("ul", { className: "orch-findings" }, r.findings.map(function (f, i) {
              return h("li", { key: i }, h(Pill, { tone: f.severity === "LOW" || f.severity === "INFO" ? "muted" : f.severity === "MEDIUM" ? "warn" : "bad" }, f.severity.toLowerCase()), " ",
                f.path ? h("code", null, f.path + (f.line ? ":" + f.line : "")) : null, " ", f.description);
            })) : null);
        }))),
      h(Card, { title: "Test runs", count: d.tests.length }, h(Table, { rows: d.tests, empty: "No test runs yet.", columns: [
        ["Purpose", function (v) { return v.purpose.toLowerCase().replace(/_/g, " "); }],
        ["Result", function (v) { return h(Pill, { tone: v.state === "PASSED" ? "good" : v.state === "FAILED" ? "bad" : "info" }, v.state.toLowerCase()); }],
        ["Steps", function (v) { return v.runs.map(function (r) { return r.kind.toLowerCase() + " " + r.status.toLowerCase(); }).join(", ") || "—"; }],
        ["Duration", function (v) { return minutes(v.minutes); }], ["When", function (v) { return ago(v.created_at); }]] })));
  }
  function Timeline(props) {
    const [all, setAll] = useState(false);
    const events = props.events.filter(function (e) { return all || KEY_EVENTS.indexOf(e.type) >= 0; });
    return h("div", null,
      h("div", { className: "orch-toolbar" }, h("label", { className: "orch-toggle" }, h("input", { type: "checkbox", checked: all, onChange: function (e) { setAll(e.target.checked); } }),
        "Show every event (" + props.events.length + ")")),
      events.length === 0 ? h(Empty, { title: "Nothing yet" }) : h("ol", { className: "orch-timeline" }, events.map(function (e) {
        return h("li", { key: e.seq, className: "orch-timeline-item" }, h("span", { className: "orch-dot orch-tone-" + (EVENT_TONE[e.type] || "muted") }),
          h("div", null, h("div", null, e.summary), h("div", { className: "orch-muted orch-small" }, e.type.toLowerCase().replace(/_/g, " ") + " · " + e.actor + " · " + when(e.occurred_at))));
      })));
  }
  function Advanced(props) {
    const d = props.data;
    const t = d.task;
    const [manifest, setManifest] = useState(null);
    const [error, setError] = useState(null);
    function show(promise) { promise.then(setManifest).catch(function (e) { setError(message(e)); }); }
    return h("div", { className: "orch-stack" },
      error ? h("div", { className: "orch-alert" }, error) : null,
      h(Card, { title: "Agent runs", count: d.executions.length }, h(Table, { rows: d.executions, empty: "No agent runs.", columns: [
        ["Role", function (e) { return e.role.toLowerCase(); }], ["Agent", function (e) { return e.provider || "runner"; }],
        ["Model", function (e) { return e.model || "—"; }], ["Subtask", function (e) { return e.subtask || "—"; }],
        ["Result", function (e) { return h(Pill, { tone: e.state === "SUCCEEDED" ? "good" : e.state === "FAILED" || e.state === "LOST" ? "bad" : "info", title: e.failure_reason || "" }, e.state.toLowerCase()); }],
        ["Tokens", function (e) { return e.tokens ? count(e.tokens) : "—"; }], ["Time", function (e) { return minutes(e.minutes); }]] })),
      h(Card, { title: "Decisions", count: d.approvals.length }, h(Table, { rows: d.approvals, empty: "No decisions.", columns: [
        ["Decision", function (a) { return (a.plain && a.plain.question) || a.summary; }],
        ["Result", function (a) { return h(Pill, { tone: a.state === "APPROVED" || a.state === "CONSUMED" ? "good" : a.state === "REJECTED" ? "bad" : a.state === "PENDING" ? "warn" : "muted" }, a.state.toLowerCase()); }],
        ["By", function (a) { return a.decided_by || "—"; }],
        ["", function (a) { return a.state === "EXPIRED" && (!a.decided_by || a.action === "MERGE") ? h(Renew, { id: a.id, done: props.reload }) : null; }]] })),
      d.git ? h(Card, { title: "Git" }, h("ul", { className: "orch-facts" },
        h("li", null, h("span", null, "Base"), h("code", null, (d.git.base_sha || "—").slice(0, 12))),
        h("li", null, h("span", null, "Integrated"), h("code", null, (d.git.integration_sha || "—").slice(0, 12))),
        h("li", null, h("span", null, "Retest"), h("span", null, (d.git.retest_status || "—").toLowerCase())),
        d.git.merge_commit_sha ? h("li", null, h("span", null, "Merged"), h("code", null, d.git.merge_commit_sha.slice(0, 12))) : null,
        d.git.post_merge_status ? h("li", null, h("span", null, "After merge"), h("span", null, d.git.post_merge_status.toLowerCase())) : null)) : null,
      h(Card, { title: "Manifests", action: h(Button, { small: true, onClick: function () { show(post("/tasks/" + t.key + "/manifest")); } }, "Generate now") },
        h(Table, { rows: d.manifests, empty: "No manifest yet.", columns: [["Kind", function (m) { return m.kind.toLowerCase().replace(/_/g, " "); }],
          ["Generated", function (m) { return when(m.generated_at); }], ["SHA-256", function (m) { return h("code", null, m.sha256.slice(0, 16) + "…"); }],
          ["", function (m) { return h(Button, { small: true, onClick: function () { show(api("/tasks/" + t.key + "/manifests/" + m.id)); } }, "View"); }]] }),
        manifest ? h("pre", { className: "orch-pre" }, JSON.stringify(manifest, null, 2)) : null),
      h(Card, { title: "Checkpoints" }, h(Table, { rows: d.checkpoints, empty: "No checkpoints.", columns: [
        ["#", function (c) { return c.seq; }], ["Reason", function (c) { return c.reason; }], ["State", function (c) { return c.state; }],
        ["When", function (c) { return when(c.created_at); }]] })));
  }
  function download(task, a) {
    // Through the Dashboard's own authentication; saved as a file, never opened in this page.
    return SDK.authedFetch("/api/plugins/orchestration/tasks/" + task + "/attachments/" + a.id).then(function (r) {
      if (!r.ok) throw new Error("download failed (" + r.status + ")");
      return r.blob();
    }).then(function (blob) { save(blob, a.name); });
  }
  function save(blob, name) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 10000);
  }

  // ------------------------------------------------------------ request
  const SOURCES = { USER: "Your revision", ORCHESTRATOR: "Written by the orchestrator", CLARIFICATION: "After your answers" };
  const CLIPPED_CHARS = 700;
  function Doc(props) {
    const [open, setOpen] = useState(false);
    const doc = props.doc;
    if (doc.text === null) return h("p", { className: "orch-muted orch-small" }, "The file was removed by retention.");
    const long = doc.text.length > CLIPPED_CHARS;
    return h("div", { className: "orch-stack" },
      h("pre", { className: cx("orch-doc", long && !open && "orch-doc-clip") }, doc.text),
      doc.truncated ? h("p", { className: "orch-muted orch-small" }, "Showing the first 256 KB.") : null,
      long ? h("button", { type: "button", className: "orch-link orch-more", onClick: function () { setOpen(!open); } },
        open ? "Show less" : "Show all") : null);
  }
  function RequestView(props) {
    const view = usePoll("/tasks/" + props.task + "/request");
    const [chosen, setChosen] = useState(null);
    const d = view.data;
    if (!d) return h(Loading, { error: view.error });
    const o = d.original, versions = d.requirements;
    const current = versions.find(function (v) { return v.version === d.current_version; }) || versions[0];
    const shown = versions.find(function (v) { return v.version === chosen; }) || current;
    return h("div", { className: "orch-stack" },
      h(Card, { title: "Original request", action: o && o.text !== null ? h(Button, { small: true, icon: "download",
          onClick: function () { save(new Blob([o.text], { type: "text/markdown" }), props.task + "-request.md"); } }, "Download .md") : null },
        o ? h("div", { className: "orch-stack" },
          h("p", { className: "orch-muted orch-small" }, "Written by " + (requester(o.requested_by) || "—") + " · " + when(o.created_at) + " · " + size(o.size_bytes)),
          h(Doc, { key: "original", doc: o }))
          : h("p", { className: "orch-muted orch-small" }, "No request text was stored for this task.")),
      h(Card, { title: "Requirements", count: versions.length || undefined, action: versions.length > 1 ? h("select", {
          className: "orch-input orch-select", value: shown.version, onChange: function (e) { setChosen(Number(e.target.value)); } },
          versions.map(function (v) { return h("option", { key: v.version, value: v.version }, "v" + v.version + (v === current ? " · current" : "")); })) : null },
        !versions.length ? h(Empty, { icon: "clock", title: "No requirements yet", text: "The orchestrator writes them from this request when the task starts." })
          : h("div", { className: "orch-stack" },
            h("p", { className: "orch-muted orch-small" }, "The version the agents work from."),
            h("ol", { className: "orch-versions" }, versions.map(function (v) {
              return h("li", { key: v.version },
                h("button", { type: "button", className: cx("orch-version", v === shown && "orch-version-on"), onClick: function () { setChosen(v.version); } },
                  h("span", { className: "orch-dot orch-tone-" + (v === current ? "info" : "muted") }),
                  h("strong", { className: "orch-key" }, "v" + v.version),
                  h("span", { className: "orch-version-body" }, h("span", null, SOURCES[v.source] || capital(String(v.source).toLowerCase())),
                    v.change_reason && v.source !== "ORCHESTRATOR" ? h("span", { className: "orch-muted orch-small" }, v.change_reason) : null),
                  h("span", { className: "orch-muted orch-small" }, when(v.created_at))));
            })),
            h(Doc, { key: "v" + shown.version, doc: shown }))));
  }
  function HumanTest(props) {
    const d = props.data, t = d.task;
    const preview = d.preview;
    const [note, setNote] = useState("");
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    if (!t.human_test_required && !preview) return null;
    if (props.simple && (!preview || ["READY", "TESTING"].indexOf(preview.state) < 0 || Date.parse(preview.expires_at) <= Date.now())) return null;
    const available = preview && ["READY", "TESTING"].indexOf(preview.state) >= 0 && Date.parse(preview.expires_at) > Date.now();
    const section = (d.feature_plan || "").match(/^## Human test[ \t]*\r?\n([\s\S]*)/m);
    const instructions = section ? section[1].split(/\r?\n## /)[0].trim() : "";
    function open() {
      setBusy(true); setError(null);
      openTestVersion(preview).then(props.reload)
        .catch(function (e) { setError(message(e)); }).finally(function () { setBusy(false); });
    }

    function retire() {
      setBusy(true); setError(null);
      post("/previews/" + preview.id + "/retire", {}).then(props.reload)
        .catch(function (e) { setError(message(e)); }).finally(function () { setBusy(false); });
    }
    function feedback() {
      setBusy(true); setError(null);
      post("/tasks/" + t.key + "/preview-feedback", { text: note, candidate_id: preview.id }).then(function () {
        setNote(""); props.reload();
      }).catch(function (e) { setError(message(e)); }).finally(function () { setBusy(false); });
    }
    return h(Card, { title: "Test this version" },
      preview ? h("div", { className: "orch-stack" },
        h("div", { className: "orch-row" }, h(Pill, null, preview.state), h("strong", null, preview.environment + " · version " + preview.version)),
        h(Button, { kind: "primary", disabled: busy || !available, onClick: open }, "Open test environment"),
        instructions ? h("div", null, h("strong", null, "What to test"),
          h("pre", { style: { whiteSpace: "pre-wrap", overflowWrap: "anywhere" } }, instructions)) : null,
        h("p", { className: "orch-muted orch-small" }, "Included tasks: " + preview.manifest.tasks.map(function (x) { return x.task; }).join(", ")),
        h("p", { className: "orch-muted orch-small" }, "Available until " + when(preview.expires_at) + ". The final decision below authorizes the merge."),
        d.feature_plan ? h("details", null, h("summary", null, "Plan and test instructions"), h("pre", { style: { whiteSpace: "pre-wrap", overflowWrap: "anywhere" } }, d.feature_plan)) : null,
        h("label", null, "What needs changing?", h("textarea", { value: note, maxLength: 4000, rows: 3,
          onChange: function (e) { setNote(e.target.value); }, placeholder: "Describe what you did, expected and observed." })),
        h(Button, { disabled: busy || !note.trim() || FINISHED.indexOf(t.state) >= 0, onClick: feedback }, busy ? "Sending…" : "Request changes"),
        h("p", { className: "orch-muted orch-small" }, "Requesting changes ends this test session so a corrected version can be prepared."),
        ["PREPARING", "READY", "TESTING"].indexOf(preview.state) >= 0 ? h(Button, { disabled: busy, onClick: retire }, "End testing and allow the next version") : null,
        error ? h("div", { className: "orch-alert" }, error) : null)
        : h("p", { className: "orch-muted" }, "Waiting for a verified test environment. The merge remains blocked until you can test the candidate."));
  }

  function Summary(props) {
    const d = props.data;
    const t = d.task;
    const budget = d.budget;
    const pending = d.approvals.filter(function (a) { return a.state === "PENDING"; });
    const [error, setError] = useState(null);
    const rounds = d.clarifications || [];
    const answered = rounds.filter(function (c) { return c.state === "ANSWERED"; });
    return h("div", { className: "orch-stack" },
      rounds.filter(function (c) { return c.state === "PENDING"; }).map(function (c) {
        return h(QuestionCard, { key: c.id, round: Object.assign({ task: t.key }, c), done: props.reload });
      }),
      h(HumanTest, { data: d, reload: props.reload }),
      pending.map(function (a) { return h(ApprovalCard, { key: a.id, approval: Object.assign({ task_title: t.title }, a), hidePreviewOpen: !!d.preview, done: props.reload }); }),
      answered.length ? h(Card, { title: "Your answers", count: answered.reduce(function (n, c) { return n + c.questions.length; }, 0) },
        h("ul", { className: "orch-facts" }, answered.flatMap(function (c) {
          return c.questions.map(function (q) {
            const a = (c.answers || {})[q.id] || {};
            return h("li", { key: c.id + q.id }, h("span", null, q.text), h("strong", null, a.label || a.text || "—"));
          });
        }))) : null,
      WAITING.indexOf(t.state) >= 0 && nextStep(t) ? h("div", { className: "orch-callout orch-tone-border-" + tone(t.state) }, nextStep(t)) : null,
      (t.state === "PAUSED_BUDGET" || (d.guidance && d.guidance.needs_budget)) ? h(Card, null, h(RaiseBudget, { task: t.key, done: props.reload, cancel: props.reload })) : null,
      h(Card, { title: "About" }, h("ul", { className: "orch-facts" },
        h("li", null, h("span", null, "Project"), h("strong", null, t.project)),
        h("li", null, h("span", null, "Priority"), h("span", null, String(t.priority).toLowerCase())),
        t.risk ? h("li", null, h("span", null, "Risk"), h("span", null, String(t.risk).toLowerCase())) : null,
        h("li", null, h("span", null, "Created"), h("span", null, when(t.created_at))),
        h("li", null, h("span", null, "Last change"), h("span", null, ago(t.updated_at))),
        d.git && d.git.pr_url ? h("li", null, h("span", null, "Pull request"), h("a", { href: d.git.pr_url, target: "_blank", rel: "noopener noreferrer", className: "orch-link" }, h(Icon, { name: "link", size: 13 }), " open on GitHub")) : null)),
      budget ? h(Card, { title: "Budget", action: h(Pill, { tone: budget.state === "EXHAUSTED" ? "bad" : budget.state === "WARNING" ? "warn" : "good" }, budget.profile.toLowerCase() + " · " + budget.state.toLowerCase()) },
        h("ul", { className: "orch-budget" }, Object.keys(budget.limits).map(function (k) {
          const used = budget.consumed[k] || 0;
          const limit = budget.limits[k];
          return h("li", { key: k }, h("div", { className: "orch-row" }, h("span", null, COUNTERS[k] || k),
            h("span", { className: "orch-muted orch-right orch-small" }, count(Math.round(used)) + " / " + (limit === null ? "no limit" : count(limit)))),
          h(Meter, { value: used, max: limit }));
        }))) : null,
      (d.attachments || []).length ? h(Card, { title: "Attachments", count: d.attachments.length },
        h("ul", { className: "orch-files" }, d.attachments.map(function (a) {
          return h("li", { key: a.id }, h(Icon, { name: "file", size: 14 }), h("span", { className: "orch-ellipsis" }, a.name), h("span", { className: "orch-muted orch-small" }, size(a.size_bytes)),
            h(Button, { small: true, onClick: function () { download(t.key, a).catch(function (e) { setError(message(e)); }); } }, "Download"));
        })), error ? h("div", { className: "orch-alert" }, error) : null) : null);
  }

  const PANEL_TABS = [["summary", "Summary"], ["request", "Request"], ["plan", "Plan"], ["quality", "Quality"], ["activity", "Activity"], ["advanced", "Advanced"]];
  function TaskPanel(props) {
    const view = usePoll("/tasks/" + props.task);
    const viewMode = useContext(ViewContext);
    const simple = viewMode.mode === "simple";
    const [tab, setTab] = useState("summary");
    useEffect(function () { setTab("summary"); }, [props.task]);
    const panel = useRef(null);
    useEffect(function () {
      const previous = document.activeElement;
      if (panel.current) panel.current.focus();
      function onKey(e) {
        if (document.querySelector(".orch-viewer")) return;
        if (e.key === "Escape") { e.stopPropagation(); props.close(); }
        if (e.key !== "Tab" || !panel.current) return;
        const controls = Array.from(panel.current.querySelectorAll("button, a[href], input, select, textarea, summary, [tabindex='0']"))
          .filter(function (el) { return !el.matches(":disabled") && el.getClientRects().length; });
        const first = controls[0], last = controls[controls.length - 1];
        if (!first) { e.preventDefault(); panel.current.focus(); }
        else if (e.shiftKey && (document.activeElement === first || document.activeElement === panel.current)) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && (document.activeElement === last || document.activeElement === panel.current)) { e.preventDefault(); first.focus(); }
      }
      window.addEventListener("keydown", onKey);
      return function () { window.removeEventListener("keydown", onKey); if (previous && previous.isConnected) previous.focus(); };
    }, [props.close]);
    const d = view.data;
    const t = d && d.task;
    return h("div", { className: "orch-overlay", onClick: props.close },
      h("aside", { className: "orch-panel", role: "dialog", "aria-modal": true, tabIndex: -1, ref: panel, "aria-label": props.task, onClick: function (e) { e.stopPropagation(); } },
        h("header", { className: "orch-panel-head" },
          h("div", { className: "orch-panel-title" },
            h("div", { className: "orch-row" }, h("span", { className: "orch-key" }, props.task), t ? (simple ? h(Pill, { tone: tone(t.state) }, (d.guidance || {}).title || plainStatus(t)) : h(StatusPill, { state: t.state })) : null, t ? h(Pill, null, t.project) : null),
            h("h2", null, t ? t.title : "Loading…")),
          h(Button, { kind: "ghost", icon: "x", label: "Close", onClick: props.close })),
        !d ? h(Loading, { error: view.error }) : h("div", { className: "orch-panel-body" },
          !simple ? h(Stepper, { state: t.state, resume: t.resume_state }) : null,
          !simple && t.state_reason ? h("p", { className: "orch-reason" }, t.state_reason) : null,
          h(StaleNotice, { error: view.error, reload: view.reload }),
          h(ViewSwitch),
          viewMode.notice ? h("div", { className: "orch-callout", role: "status" }, viewMode.notice) : null,
          simple ? h("fieldset", { className: "orch-fresh-actions", disabled: !!view.error }, h(SimpleTask, { data: d, reload: view.reload })) : h("fieldset", { className: "orch-fresh-actions", disabled: !!view.error },
          h(Guidance, { data: d, reload: view.reload }),
          h(Actions, { task: t, done: view.reload, guidance: d.guidance }),
          h("nav", { className: "orch-tabs" }, PANEL_TABS.map(function (x) {
            const n = x[0] === "plan" ? d.dag.subtasks.length : x[0] === "summary" ? d.approvals.filter(function (a) { return a.state === "PENDING"; }).length : null;
            return h("button", { key: x[0], type: "button", className: cx("orch-tab", tab === x[0] && "orch-tab-on"), onClick: function () { setTab(x[0]); } },
              x[1], n ? h("span", { className: "orch-count" }, n) : null);
          })),
          tab === "summary" ? h(Summary, { data: d, reload: view.reload })
            : tab === "request" ? h(RequestView, { task: props.task })
            : tab === "plan" ? h("div", { className: "orch-stack" }, d.feature_plan ? h(Card, { title: "Implementation plan" },
                h("pre", { style: { whiteSpace: "pre-wrap", overflowWrap: "anywhere" } }, d.feature_plan)) : null, h(Plan, { dag: d.dag }))
              : tab === "quality" ? h(Quality, { data: d })
                : tab === "activity" ? h(Timeline, { events: d.timeline })
                  : h(Advanced, { data: d, reload: view.reload })))));
  }

  // ------------------------------------------------------------ new task

  function readBase64(file) {
    return new Promise(function (resolve, reject) {
      const reader = new FileReader();
      reader.onload = function () { resolve(String(reader.result).split(",", 2)[1] || ""); };
      reader.onerror = function () { reject(new Error("could not read " + file.name)); };
      reader.readAsDataURL(file);
    });
  }
  function attachmentProblem(files) {
    const allowed = ATTACH.accept.split(",");
    if (files.length > ATTACH.maxFiles) return "At most " + ATTACH.maxFiles + " files.";
    for (const f of files) {
      if (allowed.indexOf("." + (f.name.split(".").pop() || "").toLowerCase()) < 0) return f.name + ": this type of file is not allowed.";
      if (f.size === 0) return f.name + " is empty.";
      if (f.size > ATTACH.maxFile) return f.name + " is larger than 10 MB.";
    }
    if (files.reduce(function (n, f) { return n + f.size; }, 0) > ATTACH.maxTotal) return "Attachments are limited to 25 MB in total.";
    return null;
  }
  function newKey() {
    const random = new Uint8Array(12);
    window.crypto.getRandomValues(random);
    return "dash-" + Array.from(random, function (b) { return b.toString(16).padStart(2, "0"); }).join("");
  }

  // A new task: the control plane validates it and records the Dashboard operator as its creator. One
  // idempotency key per form, so a double click or a retried request creates one task.
  function NewTask(props) {
    const [projects, setProjects] = useState(null);
    const [form, setForm] = useState({ project: props.project || "", request: "", title: "", priority: "NORMAL", budget: "", depends_on: "", approve_plan: false, delivery_mode: "FEATURE", human_test_required: true });
    const agents = usePoll("/agents");
    const [models, setModels] = useState({});
    const [key] = useState(newKey);
    const [files, setFiles] = useState([]);
    const [more, setMore] = useState(false);
    const [dragging, setDragging] = useState(false);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    const picker = useRef(null);
    useEffect(function () {
      api("/projects").then(function (d) {
        const ready = (d.projects || []).filter(function (p) { return p.status === "PROJECT_READY"; });
        setProjects(ready);
        if (ready.length === 1) setForm(function (f) { return Object.assign({}, f, { project: f.project || ready[0].slug }); });
      }).catch(function (e) { setError(message(e)); });
    }, []);
    useEffect(function () {
      function onKey(e) { if (e.key === "Escape" && !busy) props.cancel(); }
      window.addEventListener("keydown", onKey);
      return function () { window.removeEventListener("keydown", onKey); };
    }, [busy]);
    function field(name) {
      return function (e) { const value = e.target.value; setForm(function (f) { const n = Object.assign({}, f); n[name] = value; return n; }); };
    }
    function add(chosen) {
      const all = files.concat(chosen.filter(function (f) { return !files.some(function (g) { return g.name === f.name; }); }));
      const problem = attachmentProblem(all);
      setError(problem);
      if (!problem) setFiles(all);
    }
    function submit(e) {
      e.preventDefault();
      const problem = attachmentProblem(files);
      if (problem) { setError(problem); return; }
      setBusy(true);
      setError(null);
      Promise.all(files.map(function (f) { return readBase64(f).then(function (b64) { return { name: f.name, content_base64: b64 }; }); }))
        .then(function (attachments) {
          return post("/tasks", { project: form.project, request: form.request, title: form.title || null, priority: form.priority,
            budget: form.budget || null, idempotency_key: key, attachments: attachments, approve_plan: form.approve_plan,
            delivery_mode: form.delivery_mode, human_test_required: form.human_test_required, model_overrides: models,
            depends_on: form.depends_on.split(/[\s,]+/).filter(function (k) { return k; }) });
        })
        .then(function (t) { props.created(t.key); })
        .catch(function (e) { setError(message(e)); setBusy(false); });
    }
    let body;
    if (projects === null) body = h(Loading, { error: error });
    else if (!projects.length) body = h(Empty, { icon: "folder", title: "No project is ready", text: "Register a project and approve its configuration first." });
    else body = h("form", { className: "orch-form", onSubmit: submit },
      h("label", null, h("span", null, "Project"), h("select", { value: form.project, onChange: field("project"), required: true },
        h("option", { value: "" }, "Choose a project…"),
        projects.map(function (p) { return h("option", { key: p.slug, value: p.slug }, p.slug); }))),
      h("label", null, h("span", null, "What should be done?"), h("textarea", { value: form.request, onChange: field("request"), required: true, rows: 7, autoFocus: true,
        maxLength: 20000, placeholder: "Describe the result you want: what to change, where, and how to tell it works." })),
      h("div", { className: cx("orch-drop", dragging && "orch-drop-on"),
        onDragOver: function (e) { e.preventDefault(); setDragging(true); }, onDragLeave: function () { setDragging(false); },
        onDrop: function (e) { e.preventDefault(); setDragging(false); add(Array.from(e.dataTransfer.files || [])); },
        onClick: function () { picker.current && picker.current.click(); } },
        h(Icon, { name: "file", size: 18 }), h("span", null, "Drop files here or ", h("u", null, "browse")),
        h("span", { className: "orch-muted orch-small" }, "Optional · up to 10 files, 10 MB each"),
        h("input", { ref: picker, type: "file", multiple: true, accept: ATTACH.accept, hidden: true,
          onChange: function (e) { add(Array.from(e.target.files || [])); e.target.value = ""; } })),
      files.length ? h("ul", { className: "orch-files" }, files.map(function (f) {
        return h("li", { key: f.name }, h(Icon, { name: "file", size: 14 }), h("span", { className: "orch-ellipsis" }, f.name), h("span", { className: "orch-muted orch-small" }, size(f.size)),
          h(Button, { small: true, icon: "x", label: "Remove " + f.name, onClick: function () { setFiles(files.filter(function (g) { return g !== f; })); setError(null); } }));
      })) : null,
      h("p", { className: "orch-muted orch-small" }, "The agents read attachments, so they are sent to the AI providers (Anthropic, OpenAI). Do not attach passwords, keys, or personal data."),
      h("label", { className: "orch-check-row" }, h("input", { type: "checkbox", checked: form.approve_plan,
        onChange: function (e) { const v = e.target.checked; setForm(function (f) { return Object.assign({}, f, { approve_plan: v }); }); } }),
        h("span", null, h("strong", null, "Review the plan before work starts"),
          h("span", { className: "orch-muted orch-small" }, " — the plan comes to you as a decision; nothing is built until you approve it."))),
      h("details", null, h("summary", { className: "orch-disclosure" }, "Delivery settings"),
        h("div", { className: "orch-stack" },
          h("label", null, "Delivery", h("select", { value: form.delivery_mode, onChange: field("delivery_mode") },
            h("option", { value: "FEATURE" }, "Complete feature (recommended)"), h("option", { value: "SUBTASKS" }, "Subtasks (advanced)"))),
          h("label", { className: "orch-check-row" }, h("input", { type: "checkbox", checked: form.human_test_required,
            onChange: function (e) { const checked = e.target.checked; setForm(function (f) { return Object.assign({}, f, { human_test_required: checked }); }); } }),
            "Require my test before merge"),
          h("p", { className: "orch-muted orch-small" }, "A verified test environment must be deployed before a human-test task can be merged. Project policy may require this even when unchecked."),
          agents.error ? h("div", { className: "orch-alert" }, message(agents.error)) : null,
          ((agents.data || {}).agents || []).map(function (agent) {
            return h("fieldset", { key: agent.provider, className: "orch-stack" }, h("legend", null, capital(agent.provider) + " models"),
              MODEL_ROLES.map(function (role) {
                return h("label", { key: role[0] }, role[1], h(ModelSelect, { agent: agent,
                  value: (models[agent.provider] || {})[role[0]] || "", label: capital(agent.provider) + " " + role[1] + " task model",
                  fallback: "Use project or role default",
                  change: function (value) { setModels(function (old) {
                    const next = Object.assign({}, old), selected = Object.assign({}, old[agent.provider] || {});
                    if (value) selected[role[0]] = value; else delete selected[role[0]];
                    if (Object.keys(selected).length) next[agent.provider] = selected; else delete next[agent.provider];
                    return next;
                  }); } }));
              }));
          }))),
      h("button", { type: "button", className: "orch-disclosure", onClick: function () { setMore(!more); } }, (more ? "▾ " : "▸ ") + "More options"),
      more ? h("div", { className: "orch-form-row" },
        h("label", null, h("span", null, "Title"), h("input", { value: form.title, onChange: field("title"), maxLength: 200, placeholder: "Written for you if empty" })),
        h("label", null, h("span", null, "Priority"), h("select", { value: form.priority, onChange: field("priority") },
          [["LOW", "Low"], ["NORMAL", "Normal"], ["HIGH", "High"], ["CRITICAL", "Critical"]].map(function (p) { return h("option", { key: p[0], value: p[0] }, p[1]); }))),
        h("label", null, h("span", null, "Budget"), h("select", { value: form.budget, onChange: field("budget") },
          h("option", { value: "" }, "Project default"),
          [["SMALL", "Small"], ["NORMAL", "Normal"], ["LARGE", "Large"]].map(function (b) { return h("option", { key: b[0], value: b[0] }, b[1]); }))),
        h("label", null, h("span", null, "Starts after"), h("input", { value: form.depends_on, onChange: field("depends_on"), placeholder: "T-12, T-13" }))) : null,
      error ? h("div", { className: "orch-alert" }, error) : null,
      h("div", { className: "orch-form-actions" },
        h(Button, { onClick: props.cancel, disabled: busy }, "Cancel"),
        h(Button, { kind: "primary", type: "submit", icon: "plus", disabled: busy || !form.project || !form.request.trim() }, busy ? "Creating…" : "Create task")));
    return h("div", { className: "orch-overlay orch-overlay-center", onClick: function () { if (!busy) props.cancel(); } },
      h("div", { className: "orch-modal", role: "dialog", "aria-label": "New task", onClick: function (e) { e.stopPropagation(); } },
        h("header", { className: "orch-panel-head" }, h("div", { className: "orch-panel-title" }, h("h2", null, "New task"),
          h("div", { className: "orch-muted orch-small" }, "Agents plan it, build it, test it, and ask you before merging.")),
        h(Button, { kind: "ghost", icon: "x", label: "Close", onClick: props.cancel })),
        body));
  }

  // ------------------------------------------------------------ page

  const VIEWS = [["home", "Home", "home"], ["board", "Board", "kanban"], ["approvals", "Approvals", "approve"], ["projects", "Projects", "folder"],
    ["system", "System", "activity"]];
  function OrchestrationPage() {
    const [mode, setMode] = useState(storedView);
    const [notice, setNotice] = useState(null);
    const changeMode = function (next) {
      setMode(next);
      try { window.localStorage.setItem(VIEW_KEY, next); } catch (e) { /* Safe in private mode. */ }
      if (next === "simple" && view === "system") setView("home");
    };
    const [view, setView] = useState("home");
    const [task, setTask] = useState(null);
    const [creating, setCreating] = useState(null); // null, or the project to preselect ("" for none)
    const [query, setQuery] = useState("");
    const [focusSearch, setFocusSearch] = useState(false);
    const counts = usePoll("/summary");
    const search = useRef(null);
    const open = useCallback(function (key) { setCreating(null); setTask(key); }, []);
    const close = useCallback(function () { setTask(null); }, []);
    useEffect(function () {
      function onKey(e) {
        const typing = /INPUT|TEXTAREA|SELECT/.test((e.target && e.target.tagName) || "");
        if (e.key === "/" && !typing) {  // the search lives on the board: focus it now, or when the board has loaded
          e.preventDefault();
          if (search.current) search.current.focus();
          else { setFocusSearch(true); setView("board"); }
        }
      }
      window.addEventListener("keydown", onKey);
      return function () { window.removeEventListener("keydown", onKey); };
    }, []);
    const pending = counts.data ? counts.data.required_actions.approvals.length + (counts.data.required_actions.clarifications || []).length : 0;
    const waiting = counts.data ? counts.data.required_actions.waiting_tasks.filter(function (t) { return t.state !== "APPROVAL_REQUIRED" && t.state !== "FIX_REQUIRED"; }).length : 0;
    const go = function (v) { setView(v); };
    // The search lives on the board and filters only it: other views never hide what needs the person.
    const props = { open: open, query: "", go: go, simple: mode === "simple" };
    let body;
    if (view === "home") body = h(mode === "simple" ? SimpleHome : Home, props);
    else if (view === "board") body = h(Board, Object.assign({}, props, { query: query, setQuery: setQuery, search: search, focusSearch: focusSearch }));
    else if (view === "approvals") body = h(Approvals, props);
    else if (view === "projects") body = h(Projects, Object.assign({}, props, { create: function (p) { setCreating(p); },
      filter: function (p) { setQuery(p); setView("board"); } }));
    else body = h(System, props);
    return h(ViewContext.Provider, { value: { mode: mode, change: changeMode, notify: function (text) { setNotice(text); counts.reload(); }, notice: notice } }, h("div", { className: cx("orch-page", mode === "simple" && "orch-simple") },
      h("header", { className: "orch-top" },
        h("div", { className: "orch-hello" }, h("h1", null, "Orchestration"),
          h("p", { className: "orch-muted" }, "Your agents build, review and test. You decide what ships.")),
        h("div", { className: "orch-top-tools" }, h(ViewSwitch), h(Button, { kind: "primary", icon: "plus", onClick: function () { setCreating(""); } }, "New task"))),
      h("nav", { className: "orch-nav" },
        VIEWS.filter(function (v) { return mode === "advanced" || v[0] !== "system"; }).map(function (v) {
          const badge = v[0] === "approvals" ? pending : v[0] === "home" ? waiting : 0;
          return h("button", { key: v[0], type: "button", className: cx("orch-nav-item", view === v[0] && "orch-nav-on"), onClick: function () { setFocusSearch(false); setView(v[0]); } },
            h(Icon, { name: v[2], size: 15 }), mode === "simple" && v[0] === "board" ? "Tasks" : mode === "simple" && v[0] === "approvals" ? "Decisions" : v[1], badge ? h("span", { className: "orch-badge" }, badge) : null);
        }),
        mode === "advanced" ? h(AgentLine, { go: go }) : null),
      notice && !task ? h("div", { className: "orch-callout orch-row", role: "status" }, h("span", null, notice),
        h(Button, { small: true, label: "Dismiss confirmation", onClick: function () { setNotice(null); } }, "Dismiss")) : null,
      body,
      task ? h(TaskPanel, { task: task, close: close }) : null,
      creating !== null ? h(NewTask, { project: creating, created: function (key) { setCreating(null); setView("board"); setTask(key); }, cancel: function () { setCreating(null); } }) : null));
  }

  window.__HERMES_PLUGINS__.register("orchestration", OrchestrationPage);
})();
