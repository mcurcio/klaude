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

## The Host header

Both listeners answer only a request whose `Host` names the API. A DNS-rebinding page (a site whose own name an
attacker re-pointed at the API's address) sends its own name, which is on no list. A request is answered when its
one `Host` is, with any port or none:

- `localhost` or a loopback address (`kubectl port-forward`, a caller inside the pod);
- one of the pod's own IP addresses (the chart reads them from the downward API's `status.podIPs`): the kubelet's
  probes and a PodMonitor's scrape name the pod's IP;
- one of the Service's names: `<service>`, `<service>.<namespace>.svc` and
  `<service>.<namespace>.svc.<clusterDomain>`. Never `<service>.<namespace>`: when the namespace is a public
  top-level domain (`ai`, `dev`, `io`...), that is a name anyone can register on the internet and point at the
  API's address;
- an entry of the chart value `api.allowedHosts`: every other name or address clients use.

So list in `api.allowedHosts` whatever a client names in its URL to reach the API other than the above: the
Service's ClusterIP, a LoadBalancer Service's IP or host name, and the host name of an Ingress or a Gateway
(HTTPRoute) in front of it, or of your authenticating proxy, when it passes that name on as `Host` (most do by
default). Until you do, those requests get 421 `bad_host`.

Names compare case-insensitively and exactly: no wildcards, and a trailing dot is a different name. Any other
`Host` gets 421 `bad_host` (Misdirected Request: RFC 9110's status for a request this server is not configured to
answer for that host). A request without exactly one well-formed `Host` gets 400 `bad_request`. The check runs
before anything else, on every route and both ports. Without the chart, the API reads the lists from
`KLAUDE_API_POD_IPS` and `KLAUDE_API_ALLOWED_HOSTS` (comma-separated; absent means none).

## Routes that are always on

| Method | Path | Answer |
|---|---|---|
| GET | `/healthz` | 200 `{"status": "ok"}`. The pod's readiness. Runs nothing. |
| GET | `/api/v1/status` | 200 `{"setup": Setup}`, plus `"login"`, the current `Attempt` without its `url`, when sign-in is enabled. 500 `setup_check_failed` when the setup check could not run. |

`Setup` is `{"ready": bool, "next_step": "login" | null}`. Signing in is the only setup step: `next_step` is
`login` while Claude Code holds no login (run `claude auth login` in the server container, or use the sign-in page),
and `null` when `ready` is true. The server then starts Remote Control by itself. `ready` says that the server is
signed in, not that Remote Control is connected.

## Sign-in routes (`api.signIn.enabled: true` only)

Off by default. While off they are not registered and answer 404 `not_found`. Read
[Enabling the sign-in page](../README.md#enabling-the-sign-in-page) before turning them on: signing in also turns on
Remote Control, so whoever approves the link controls the server.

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
  "detail": "the tail of Claude Code's output, every word holding an email address redacted, only in failed",
  "expires_in_s": "seconds left in the current state while it is active, else null"
}
```

With an address configured (`api.signIn.email` or `api.signIn.emailSecret`; `KLAUDE_API_SIGN_IN_EMAIL` without the
chart), the API runs `claude auth login --email <address>`, and the link carries it as `login_hint`, so Claude's page
opens with it filled in. It does not restrict which account approves. Claude's own page sends any sign-in email;
Claude Code cannot, and the code must still be submitted. The address appears in `url` and in no other answer, page,
metric or log line.

The page opens `url` in a new tab on the click on "Sign in", shows it as a link too, and submits a pasted code at once.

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
| 400 | `bad_request` | Not exactly one `Host`, or a malformed one ([The Host header](#the-host-header)) |
| 421 | `bad_host` | The `Host` names none of the allowed hosts ([The Host header](#the-host-header)) |
| 404 | `not_found` | No route has this path |
| 405 | `method_not_allowed` | The path exists for other methods (listed in `Allow`) |
| 500 | `internal_error` | An unexpected failure; the log names its type |

## Metrics (`GET /metrics` on the metrics port)

`text/plain; version=0.0.4` (the Prometheus text exposition). Each scrape runs the setup check once, and reads what the server
recorded last about each repository.

```
# HELP klaude_setup_ready 1 when the server is signed in, its only setup step; next_step names the step still needed.
# TYPE klaude_setup_ready gauge
klaude_setup_ready{next_step=""} 1
# HELP klaude_setup_check_success 1 when the setup check ran and answered, 0 when it failed.
# TYPE klaude_setup_check_success gauge
klaude_setup_check_success 1
# HELP klaude_repository_ready 1 when the repository's last clone, fetch, free space check or new session folder succeeded, 0 when it failed.
# TYPE klaude_repository_ready gauge
klaude_repository_ready{repository="app"} 1
klaude_repository_ready{repository="handbook"} 0
# HELP klaude_kept_sessions Ended sessions' work that is on no remote: folders with uncommitted changes, and branches or commits not pushed.
# TYPE klaude_kept_sessions gauge
klaude_kept_sessions{repository="app"} 2
klaude_kept_sessions{repository="handbook"} 0
```

- `klaude_setup_ready{next_step}`: one series. 1 with `next_step=""` when signed in; 0 with `next_step="login"`
  when not. Absent when the check failed.
- `klaude_setup_check_success`: always present. 1 when the check answered, 0 when it failed.
- `klaude_repository_ready{repository}`: one series for each repository. 1 when the last thing klaude did for it
  succeeded: the clone, a fetch, the free space check, or making a session's folder. 0 when it failed.
- `klaude_kept_sessions{repository}`: one series for each repository. The number of items of kept work: folders of ended
  sessions that are not removed, branches and commits that are on no remote, and stashes. One session can leave several.
  Absent while git cannot read the repository's shared clone: nobody can then say what is kept.

The two repository metrics are the **last recorded state**. The server records it when it starts and when a session starts or
ends, never on a timer. So:

- There is no sample for a repository until the server has first prepared it: not before the sign-in, nor while its first
  clone runs. Without `repositories` neither metric exists. A record that is not readable gives no sample.
- `klaude_repository_ready` stays 0 after you have fixed the cause, until the next session starts in that repository. An
  outage shows only once a session has run into it.
- `klaude_kept_sessions` keeps its old count after you push or delete kept work by hand, until a session in that
  repository starts or ends. `klaude-checkout kept <repository>` shows what is kept now.
- The sessions run as the same user as klaude and can write these records. Do not base a security decision on them.

The chart ships no alert rules. Two examples:

```yaml
groups:
  - name: klaude
    rules:
      - alert: KlaudeRepositoryNotReady
        expr: klaude_repository_ready == 0
        for: 15m
        annotations:
          summary: "klaude cannot start sessions in {{ $labels.repository }}"
      - alert: KlaudeKeptWork
        expr: klaude_kept_sessions > 0
        for: 1w
        annotations:
          summary: "Work in {{ $labels.repository }} has been on no remote for a week"
```

## Logs

One line per request (method, route name, status) and one per sign-in state change. No log line carries a sign-in
link, the configured email address, a code, a token or Claude Code's output.
