// klaude's sign-in page. It follows the sign-in by waiting on the API
// (GET ...?after=<state> returns when the state changes), never on a timer.
// Every server string is set with textContent. The only address it opens is
// the API's `url`, which the API has checked against Anthropic's sign-in hosts.
"use strict";

const SECTIONS = [
  "checking",
  "ready",
  "ended",
  "grant", // what approving grants: shown with every way to open Claude's page
  "signed-out",
  "starting",
  "awaiting",
  "submitting",
  "problem",
];
const ACTIVE = new Set(["starting", "awaiting_code", "submitting"]);
const REASONS = {
  spawn_error: "The Claude Code CLI could not be started.",
  no_link: "The CLI did not print a sign-in link in time.",
  exited: "The CLI stopped before the sign-in finished.",
  timeout: "The CLI did not finish after the code was submitted.",
  still_logged_out: "The CLI finished, but Claude Code is still signed out.",
  shutdown: "The server stopped during the sign-in.",
};

// Bumped by every new flow, so an older wait loop stops rendering.
let generation = 0;
let attemptId = null;
// The tab a click on "Sign in" opened, until it is sent to the link; null when there is none (or it was blocked).
let claudeTab = null;

function $(id) {
  return document.getElementById(id);
}

function show(...names) {
  for (const section of SECTIONS) {
    $(section).hidden = !names.includes(section);
  }
  if (!names.includes("starting") && !names.includes("awaiting")) {
    closeTab(); // no link is coming for it
  }
}

// Called in the click itself: a tab opened later, when the link has arrived, would be blocked as a popup.
function openTab() {
  claudeTab = window.open("", "_blank");
  if (claudeTab !== null) {
    claudeTab.opener = null; // Claude's page gets no handle on this one
    claudeTab.document.title = "Opening Claude…";
  }
}

function sendTab(url) {
  if (claudeTab !== null && !claudeTab.closed) {
    claudeTab.location.replace(url);
  }
  claudeTab = null;
}

function closeTab() {
  if (claudeTab !== null) {
    claudeTab.close();
  }
  claudeTab = null;
}

function problem(text) {
  $("problem-text").textContent = text;
  show("problem");
}

async function api(method, path, body) {
  const init = { method, credentials: "same-origin", headers: {} };
  if (method !== "GET") {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body === undefined ? {} : body);
  }
  const response = await fetch(path, init);
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  return { status: response.status, data };
}

function failed(error) {
  // A fetch that fails outright is most often an expired session at the installer's authenticating proxy.
  problem(`The server could not be reached (${error}). Reload the page to sign in again.`);
}

async function load() {
  const mine = ++generation;
  show("checking");
  const result = await api("GET", "/api/v1/status");
  if (result.status !== 200 || result.data === null) {
    problem("The setup check failed. See the control API's logs.");
    return;
  }
  const { setup, login } = result.data;
  if (setup.ready) {
    show("ready");
  } else if (ACTIVE.has(login.state)) {
    // A reload, or a phone that dropped the page while Claude's was in front: take the code for the same sign-in.
    const running = await api("GET", `/api/v1/login/${encodeURIComponent(login.attempt)}`);
    if (running.status !== 200 || running.data === null) {
      problem("The sign-in was lost. Reload the page to start again.");
      return;
    }
    await follow(running.data, mine);
  } else {
    show("grant", "signed-out");
  }
}

// The click on "Sign in".
async function signIn() {
  openTab();
  const mine = ++generation;
  show("starting");
  const result = await api("POST", "/api/v1/login");
  if (result.status === 409) {
    await load();
    return;
  }
  if ((result.status !== 200 && result.status !== 202) || result.data === null) {
    problem("The sign-in could not be started.");
    return;
  }
  await follow(result.data, mine);
}

// Renders `view`, then waits for each change until a state that needs the
// person signing in (awaiting_code) or an end state.
async function follow(view, mine) {
  let current = view;
  for (;;) {
    if (mine !== generation) {
      return;
    }
    render(current);
    if (!ACTIVE.has(current.state)) {
      return;
    }
    const path = `/api/v1/login/${encodeURIComponent(current.attempt)}?after=${encodeURIComponent(current.state)}`;
    const result = await api("GET", path);
    if (mine !== generation) {
      return;
    }
    if (result.status !== 200 || result.data === null) {
      problem("The sign-in was lost. Reload the page to start again.");
      return;
    }
    current = result.data;
  }
}

function render(view) {
  attemptId = view.attempt;
  switch (view.state) {
    case "starting":
      show("starting");
      break;
    case "awaiting_code":
      if ($("awaiting").hidden) {
        $("login-link").href = view.url;
        $("code").value = "";
        $("code-error").hidden = true;
        show("grant", "awaiting");
        $("code").focus();
        sendTab(view.url);
      }
      $("expires").textContent = view.expires_in_s === null ? "" : `The link expires in about ${Math.ceil(view.expires_in_s / 60)} min.`;
      break;
    case "submitting":
      show("submitting");
      break;
    case "succeeded":
      load().catch(failed);
      break;
    case "expired":
      ended("The sign-in link expired before a code was submitted.", null);
      break;
    case "failed":
      ended(REASONS[view.reason] || `The sign-in failed (${view.reason}).`, view.detail, view.exit_status);
      break;
    default:
      problem(`Unexpected sign-in state: ${view.state}`);
  }
}

function ended(reason, detail, exitStatus) {
  const suffix = exitStatus === null || exitStatus === undefined ? "" : ` Exit status ${exitStatus}.`;
  $("ended-reason").textContent = reason + suffix;
  const pre = $("ended-detail");
  pre.textContent = detail || "";
  pre.hidden = !detail;
  show("ended", "grant", "signed-out");
}

async function submitCode(event) {
  event.preventDefault();
  if ($("code-submit").disabled) {
    return; // already being submitted: a paste submits without the button
  }
  const code = $("code").value.trim();
  $("code-submit").disabled = true;
  try {
    const result = await api("POST", `/api/v1/login/${encodeURIComponent(attemptId)}/code`, { code });
    if (result.status === 400 && result.data && result.data.error === "invalid_code") {
      $("code-error").textContent = "That is not a whole code. Paste all of it, including the part after #.";
      $("code-error").hidden = false;
      $("code").select(); // the next paste replaces it
      return;
    }
    if (result.status !== 202 || result.data === null) {
      problem("The code could not be submitted. Reload the page to start again.");
      return;
    }
    const mine = ++generation;
    await follow(result.data, mine);
  } finally {
    $("code-submit").disabled = false;
  }
}

document.addEventListener("DOMContentLoaded", () => {
  $("code-form").addEventListener("submit", (event) => {
    submitCode(event).catch(failed);
  });
  $("code").addEventListener("input", (event) => {
    if (event.inputType === "insertFromPaste") {
      $("code-form").requestSubmit();
    }
  });
  $("sign-in").addEventListener("click", () => {
    signIn().catch(failed);
  });
  $("reload").addEventListener("click", () => {
    window.location.reload();
  });
  load().catch(failed);
});
