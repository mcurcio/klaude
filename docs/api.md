# The control API, v1

The API runs as the `api` sidecar beside the Claude Code server. It has two listeners:

| Listener | Default port | Chart value | Serves |
|---|---|---|---|
| API | 8080 | `api.port` (the Service's `service.port`, default 80, forwards to it) | health, status and, when enabled, the sign-in routes |
| Metrics | 9090 | `metrics.port` | `/metrics` only, so a NetworkPolicy can admit a scraper and nothing else |

Every body is JSON (`application/json`) unless a route says otherwise. Every error is
`{"error": "<code>"}` with the status below. Every response carries `Content-Security-Policy` (scripts, styles
and connections from the page's own origin only, no framing), `Cache-Control: no-store`,
`X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`.

## Routes that are always on

| Method | Path | Answer |
|---|---|---|
| GET | `/healthz` | 200 `{"status": "ok"}`. The pod's readiness. Runs nothing. |
| GET | `/api/v1/status` | 200 `{"setup": Setup}`, plus `"login": Attempt` when sign-in is enabled. 500 `setup_check_failed` when the setup check could not run. |

`Setup` is `{"ready": bool, "next_step": "login" | "remote-control" | "workspace-trust" | null}`. `next_step`
is the first step still needed, in that order, and `null` when `ready` is true:

| `next_step` | Meaning | How to finish it |
|---|---|---|
| `login` | Claude Code holds no login | `claude auth login` in the server container, or the sign-in page |
| `remote-control` | "Enable Remote Control?" has not been answered | [Finishing the setup](../README.md#finishing-the-setup) |
| `workspace-trust` | The workspace directory is not trusted | Restart the pod: the server declares it at start |

## Sign-in routes (`api.signIn.enabled: true` only)

Off by default. While off they are not registered and answer 404 `not_found`. Read
[Enabling the sign-in page](../README.md#enabling-the-sign-in-page) before turning them on.

| Method | Path | Answer |
|---|---|---|
| GET | `/`, `/app.js`, `/app.css` | The sign-in page (HTML, script and style; no inline script or style, no external asset) |
| POST | `/api/v1/login` | Starts a sign-in, or returns the one already running. Body `{}` or empty. 202 `Attempt` when started, 200 `Attempt` when one was already running. 409 `already_logged_in`; 400 `bad_request` (a body that is not a JSON object); 500 `setup_check_failed`. |
| GET | `/api/v1/login/{attempt}` | 200 `Attempt`. With `?after=<state>`, waits until the attempt's state differs from `<state>`, for up to 10 seconds, then answers either way. 400 `bad_request` (an unknown state); 404 `unknown_attempt` (not the current attempt). |
| POST | `/api/v1/login/{attempt}/code` | Body `{"code": "<the code the sign-in page showed>"}`. 202 `Attempt`. 400 `bad_request` (no string `code`) or `invalid_code` (not in the shape Claude Code accepts: the attempt keeps waiting, so the code can be corrected); 404 `unknown_attempt`; 409 `not_awaiting_code`. |

`Attempt`:

```json
{
  "attempt": "string or null",
  "state": "idle | starting | awaiting_code | submitting | succeeded | failed | expired",
  "url": "the sign-in link, only in awaiting_code",
  "reason": "spawn_error | no_link | exited | timeout | still_logged_out | shutdown, only in failed",
  "exit_status": "integer or null",
  "detail": "the tail of Claude Code's output, only in failed",
  "expires_in_s": "seconds left in the current state while it is active, else null"
}
```

One attempt runs at a time:

```
 idle --start--> starting --link seen--> awaiting_code --code--> submitting --signed in--> succeeded
                   | 30 s, no link         | 10 min, no code       | 60 s, no exit, a failed exit, or still signed out
                   v                       v                       v
                 failed (no_link)        expired                 failed (timeout | exited | still_logged_out)

 succeeded | failed | expired --start--> starting
```

A sign-in succeeds only when `claude auth login` exits 0 **and** the setup check no longer reports `login`. A
link is shown only when it points at Anthropic's own sign-in hosts; any other is treated as no link.

### Requests that change state

Every request other than GET and HEAD must:

- carry an `Origin` whose host equals the `Host` header (else 403 `bad_origin`);
- not carry `Sec-Fetch-Site` with a value other than `same-origin` (else 403 `cross_site`);
- carry `Content-Type: application/json` (else 415 `json_required`);
- carry a `Content-Length` (else 411 `length_required`) of at most 4096 bytes (else 413 `payload_too_large`).

These defend a signed-in browser against requests from other sites. They are **not** authentication: put your
own sign-in in front of the API.

## Errors from any route

| Status | Code | When |
|---|---|---|
| 403 | `bad_host` | The request came from the pod's loopback (kubectl port-forward, an in-pod caller) and its `Host` is not `localhost` or a loopback address: a DNS-rebinding page sends its own name |
| 404 | `not_found` | No route has this path |
| 405 | `method_not_allowed` | The path exists for other methods (listed in `Allow`) |
| 500 | `internal_error` | An unexpected failure; the log names its type |

## Metrics (`GET /metrics` on the metrics port)

`text/plain; version=0.0.4` (the Prometheus text exposition). Each scrape runs the setup check once.

```
# HELP klaude_setup_ready 1 when the one-time setup is done; next_step names the step still needed.
# TYPE klaude_setup_ready gauge
klaude_setup_ready{next_step="login"} 0
# HELP klaude_setup_check_success 1 when the setup check ran and answered, 0 when it failed.
# TYPE klaude_setup_check_success gauge
klaude_setup_check_success 1
```

- `klaude_setup_ready{next_step}`: one series. 1 with `next_step=""` when set up; 0 with `next_step` naming the
  step still needed. Absent when the check failed.
- `klaude_setup_check_success`: always present. 1 when the check answered, 0 when it failed.

## Logs

One line per request (method, route name, status) and one per sign-in state change. No log line carries a sign-in
link, a code, a token or Claude Code's output.
