# Design: sessions from manifests, and usage as telemetry

**Status: proposed (2026-12-11).** Only slice T1 (usage as telemetry, from today's release) is built. It is a design
record for review: the contracts klaude would offer, the options weighed for each, and the slices that would build them.
When a slice lands, its behaviour moves into the [README](../../README.md), [architecture.md](../architecture.md) or
[api.md](../api.md), and this page shrinks to what is still unbuilt.

## What was asked

The maintainer, 2026-12-11: "i want klaude to support kubernetes-native API operations. A couple of ideas off the top of my
head:

- klaude emitting usage information, either to a kubernetes target or as OTEL
- klaude creating new sessions from kubernetes manifests, e.g. https://github.com/kubernetes-sigs/agent-sandbox"

Both are ideas, not requirements: everything below is revisable guidance until the maintainer says otherwise.

## What klaude is today, in the terms this page uses

The model in [architecture.md](../architecture.md#the-model) holds. Three facts shape every option:

| Fact | Where it comes from | Why it matters here |
|---|---|---|
| A **release** is one pod with one sign-in, and all its sessions run in one container | [architecture.md](../architecture.md#the-main-decisions), "One container for all sessions" | Sessions are not separated. A session from a manifest is the first reason to give a session a pod of its own |
| A **session** is started by a person in the Claude apps, in an entry. klaude acts on it only through Claude Code's hooks | [architecture.md](../architecture.md#a-sessions-life) | klaude has no way today to start a session from the pod's side |
| Remote Control needs a claude.ai sign-in and talks to Anthropic's API directly. It refuses API keys and any `ANTHROPIC_BASE_URL` other than `api.anthropic.com` | Claude Code's [Remote Control requirements](https://code.claude.com/docs/en/remote-control#requirements) | A session cannot be routed through a model gateway. Usage is visible only from inside the pod, or in the claude.ai account |

And one fact about Claude Code: `claude remote-control --spawn session` serves exactly one session, and
`--create-session-in-dir` (on by default) creates it when the server starts, under the title given by `--name`
([server mode flags](https://code.claude.com/docs/en/remote-control#start-a-remote-control-session)). So a pod can open one
session, ready in the apps, without a person starting it. Server mode takes no first message.

## Contract 1: a session from a manifest

### The options

| | A. klaude's own CRD and operator | **B. Adopt agent-sandbox (recommended)** | C. A watcher inside today's pod |
|---|---|---|---|
| What a manifest is | A `KlaudeSession` object, reconciled by a controller klaude ships | A `SandboxClaim` (or `Sandbox`) of [agent-sandbox](https://github.com/kubernetes-sigs/agent-sandbox), against a `SandboxTemplate` the chart renders | A ConfigMap or custom object that the release's pod reads, starting the session in its one container |
| A session's pod | Its own | Its own, one `Sandbox` each | The release's shared pod |
| Isolation between sessions | Yes | Yes, and the runtime is pluggable (`runtimeClassName`, for example a VM runtime) | **No**, as today |
| Lifecycle (expiry, suspend, warm pods, delete) | klaude writes it | agent-sandbox has it: `shutdownTime`, `ttlSecondsAfterFinished`, `operatingMode: Suspended`, `SandboxWarmPool` | klaude writes it |
| Rights klaude needs in the cluster | A controller with rights to create pods, volumes and Services | **None.** The upstream controller holds them | The pod gets a service-account token to read objects; every session can read that token |
| Code klaude owns | A controller, a CRD and its versioning | The session pod's behaviour, and a template in the chart | A watch loop and a way to start a session from outside Claude Code's hooks, which Claude Code does not offer |
| Maturity | New | agent-sandbox is a SIG Apps subproject; its APIs are `v1beta1` (`agents.x-k8s.io`, `extensions.agents.x-k8s.io`) since v1.0.0 | New |

**Why B.** It is the established pattern for exactly this (an isolated, stateful, single-tenant pod per agent session, with
lifecycle and warm pools), it is the prior art the maintainer named, and it lets klaude stay a chart with no rights in the
cluster: the main decision "the pod no rights in your cluster" survives. A is B's controller rewritten. C keeps sessions
unseparated, gives the pod an API token that every session can read, and needs a way to start a session that Claude Code
does not provide.

**What B costs.** An installer must run agent-sandbox's controller and its extensions before turning this on. A claim's
status says whether its pod is Ready, not whether Claude Code connected: that answer stays in klaude's API (below). And it
rests on two premises that must be proven first (the next section).

### Premises that must hold before anything is built

| Premise | Why it is load-bearing | How slice 0 proves it |
|---|---|---|
| **P1. Several pods can use one claude.ai sign-in at once.** | If each session pod needs its own sign-in, B is unusable. A long-lived token from `claude setup-token` (`CLAUDE_CODE_OAUTH_TOKEN`) is ruled out: Claude Code's [Remote Control troubleshooting](https://code.claude.com/docs/en/remote-control) says such tokens "can't establish Remote Control sessions", and the chart already refuses that variable. A copy of `.credentials.json` per pod is ruled out too: the first refresh leaves the other copies stale. What is left is one sign-in folder on a volume shared (`ReadWriteMany`) by the release's pod and the session pods, so that every process reads and refreshes one file, as the many `claude` processes in today's one container already do | On a real account, by hand: a session pod mounting the release's config volume through a `ReadWriteMany` claim, both serving sessions across a token refresh (hours). Record whether both keep working. If it holds, the chart's config volume gains a shared mode, and the cost is a storage class with `ReadWriteMany` and working file locks |
| **P2. A warm pod can learn its parameters after it is claimed.** | Parameters passed as a claim's `spec.env` force a cold start and need the template to allow environment injection (below). Annotations from `additionalPodMetadata` reach a running pod, and the downward API shows them as a file | On kind: claim a warm `Sandbox` with an annotation, and watch the file change in the pod |

If P1 fails, B and A both fail for the same reason (a sign-in per pod), and the next design is C or nothing; that decision goes back to the
maintainer with the evidence.

### The contract klaude would own

A **session pod** is the server image run in single-session mode. Its whole input is a small set of pod annotations, read
from a downward-API file; nothing else a claim can set changes what it runs.

| Annotation (`klaude.mcurcio.github.io/` prefix) | Meaning | Required |
|---|---|---|
| `repository` | The name of one of the release's `repositories`. The pod clones that repository's URL from the chart's values, never a URL from the claim | Yes |
| `title` | The session's title in the Claude apps (`--name`). Defaults to `<release name> <repository>` | No |
| `branch` | The branch the session starts on. Defaults to `klaude/<claim name>`, from the remote's default branch | No |

Why annotations and not `spec.env`: a template that allows environment injection lets a claim add any variable, such as
`LD_PRELOAD`, `GIT_SSH_COMMAND` or `HTTPS_PROXY`, to a process that holds the sign-in and the git token. So the template sets
`envVarsInjectionPolicy: Disallowed` and `volumeClaimTemplatesPolicy: Disallowed`, and annotations, which are inert data,
carry the parameters. They also keep warm pools usable, as env does not (premise P2).

The session pod then:

1. Waits until the annotations file names a repository (a warm pod waits here, signed in, with Claude Code installed).
2. Makes its checkout as `klaude-checkout` does today, runs the repository's setup, and fails the pod with the reason if
   either fails, so the claim's condition shows it.
3. Runs `claude remote-control --spawn session --name <title>` in that checkout. The session appears in the Claude apps.
4. Exits when the session ends. agent-sandbox's `Finished` condition and the claim's `ttlSecondsAfterFinished` take it from
   there.

The API sidecar runs in the session pod too, and reports the session in `GET /api/v1/status`, so a person or a tool can read
whether Claude Code connected without exec. Its route is part of this contract and goes in [api.md](../api.md) when built.

The chart renders, behind `sessions.sandbox.enabled` (off by default): one `SandboxTemplate` (the session pod, with the
release's image, secrets, `runtimeClassName`, resources and egress), and, when `sessions.sandbox.warmPool.replicas` is above
zero, one `SandboxWarmPool`. A manifest then looks like this:

```yaml
apiVersion: extensions.agents.x-k8s.io/v1beta1
kind: SandboxClaim
metadata:
  name: fix-login-bug
  namespace: klaude
spec:
  warmPoolRef:
    name: klaude-sessions
  additionalPodMetadata:
    annotations:
      klaude.mcurcio.github.io/repository: app
      klaude.mcurcio.github.io/title: "Fix the login bug"
  lifecycle:
    ttlSecondsAfterFinished: 3600
    shutdownPolicy: Delete
```

**Who may create sessions** is whoever the installer lets create `SandboxClaim`s in the release's namespace. klaude ships no
RBAC for it: that grant is the installer's policy, and it hands out the sign-in's reach.

**Left out, on purpose.** A first message ("prompt") in the manifest. Server mode takes none, and a session that starts work
with nobody watching is a task runner, a different product. It is the first open question below.

## Contract 2: usage as telemetry

### The options

| | **A. Claude Code's own OpenTelemetry, configured by the chart (recommended)** | B. klaude computes usage and serves it as Prometheus metrics | C. A Kubernetes target: usage in an object's status, or Events |
|---|---|---|---|
| What exists | Claude Code exports [metrics, events and (beta) traces over OTLP](https://code.claude.com/docs/en/monitoring-usage): `claude_code.token.usage` (by `type`: input, output, cacheRead, cacheCreation), `claude_code.cost.usage`, `claude_code.session.count`, `claude_code.active_time.total`, lines of code, commits, pull requests; events such as `claude_code.api_request` with token counts and model | klaude would parse the sessions' history files and sum tokens | klaude would write numbers to a custom object or emit Events |
| Code in klaude | Values and environment only | A parser of an undocumented file format, kept in step with every Claude Code release | A writer, and rights in the cluster for the pod |
| Trust | Reported by the process that made the calls. Sessions run as the same user and could send false numbers | Sessions can write those files | The pod would need a token every session can read, to write a record anyone trusts |
| Fit | Metrics belong in a time-series store; OTLP reaches any of them through a collector | Duplicates what Claude Code already counts | etcd is not a time-series store: status is for current state, Events expire and are rate-limited |

**Why A.** Claude Code already counts usage at the source, per request and per model, and speaks OTLP. klaude's part is to
turn it on, label it with where it ran, and keep private content out of it by default. B re-derives the same numbers from a
less trustworthy source. C puts a time series where Kubernetes says not to, and would give the pod rights it does not have.

**What is Kubernetes-native, then.** State, not usage: a session pod's lifecycle is already in the `Sandbox` and
`SandboxClaim` conditions (contract 1), and the release's health stays in klaude's Prometheus metrics. Usage goes to OTLP.

**On the GenAI semantic conventions.** OpenTelemetry's [GenAI conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/)
(`gen_ai.client.token.usage`, `gen_ai.usage.input_tokens`, `invoke_agent` spans) are still in Development. Claude Code
emits its own `claude_code.*` names. klaude passes them through unchanged: translating in klaude would pin a moving
convention into a release. An installer who wants `gen_ai.*` names renames them in its collector.

**What A costs.** The numbers are advisory: a session can forge them, so no billing or security decision rests on them, and
the claude.ai account's own usage page stays the authority. Traces need `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA`. Claude Code
attaches `user.email` and `user.account_uuid` to everything it exports; the chart turns off what it can and the docs say what
it cannot.

### The contract klaude would own

Chart values, off by default, rendered into the server container's environment (and the session pods'):

| Value | Becomes | Default |
|---|---|---|
| `telemetry.enabled` | `CLAUDE_CODE_ENABLE_TELEMETRY=1` | `false` |
| `telemetry.otlp.endpoint`, `.protocol`, `.headersSecret` | `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_PROTOCOL`, `OTEL_EXPORTER_OTLP_HEADERS` from a Secret | none; required when enabled |
| `telemetry.metrics`, `telemetry.logs` | `OTEL_METRICS_EXPORTER=otlp`, `OTEL_LOGS_EXPORTER=otlp` | `true`, `true` |
| `telemetry.traces` | `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1`, `OTEL_TRACES_EXPORTER=otlp` | `false` |
| `telemetry.content` | `OTEL_LOG_USER_PROMPTS`, `OTEL_LOG_ASSISTANT_RESPONSES`, `OTEL_LOG_TOOL_DETAILS` | all `0`, and the schema refuses `1` unless `telemetry.acceptContent: true` |
| `telemetry.resourceAttributes` | appended to `OTEL_RESOURCE_ATTRIBUTES` | `{}` |

klaude always sets these resource attributes, so a reader can join usage to Kubernetes and to klaude's own model:
`service.name=klaude`, `k8s.namespace.name`, `k8s.pod.name` (downward API), `klaude.release`, and, per server,
`klaude.repository`; in a session pod also `klaude.session.claim`. `OTEL_METRICS_INCLUDE_SESSION_ID` stays on (Claude Code's
`session.id` is what ties usage to one session); `OTEL_METRICS_INCLUDE_ACCOUNT_UUID` is off.

The chart's egress values must admit the collector; the docs say so beside the values.

## Ownership

| Contract or piece | Owner |
|---|---|
| The session pod's annotations, its single-session mode, its status route | klaude (this repository) |
| The `SandboxTemplate` and `SandboxWarmPool` the chart renders, and the `sessions.*` values | klaude |
| The `telemetry.*` values, the resource attributes, what is exported by default | klaude |
| `Sandbox`, `SandboxTemplate`, `SandboxClaim`, `SandboxWarmPool` and their controller | agent-sandbox (upstream); klaude depends on `v1beta1` |
| Installing agent-sandbox, who may create claims, the collector, its egress, dashboards and alerts | The installer, not klaude |

Producer before consumer: klaude's values and session pod land and release first; an installer turns them on after.

## Slices

Each slice is one pull request that ships green on its own. The telemetry track and the session track are independent.

| # | Slice | Ships | Depends on |
|---|---|---|---|
| T1 | **Built**, but for its last test. `telemetry.*` values and the resource attributes, schema and README rows; a test against `fake_anthropic.py` with a stub OTLP receiver that sees `claude_code.token.usage` for a scripted request (not built yet) | Usage from today's release | Nothing |
| S0 | Prove P1 and P2 (by hand for P1, on a real account; on kind for P2). Record the result here | A go or no-go for the session track | Nothing |
| S1 | Single-session mode in the server image: the annotations file, the checkout and setup, `--spawn session`, exit at the session's end; tests with the fake API | A session pod, run by hand as a plain Pod | S0 |
| S2 | The session in the API's status route, in the session pod | Whether Claude Code connected, without exec | S1 |
| S3 | The chart's `SandboxTemplate` and `SandboxWarmPool` behind `sessions.sandbox.enabled`; a kind test that installs agent-sandbox at a pinned release and claims a session | Sessions from manifests | S1, S2 |

## Open questions for the maintainer

1. **Should a manifest carry a first message?** Recommended: no. klaude stays the place where a person drives a session; a
   session that starts working unattended is a task runner. (General guidance.)
2. **Is a session per pod worth what it costs?** Each session pod downloads Claude Code (or takes it from a warm pod), clones
   its repository, and holds its own memory. The shared release stays as it is beside it. (General guidance.)

## New terms

| Term | Meaning | Why it is needed | Existing term it could be |
|---|---|---|---|
| Session pod | A pod that serves exactly one session, from a manifest | The release's pod serves many; this one serves one | None: a release has one pod |
| Single-session mode | The server image run with `--spawn session` on parameters from annotations | Names the second way the image runs | Server (a release's per-repository `claude remote-control`) |
| `SandboxClaim`, `SandboxTemplate`, `SandboxWarmPool`, `Sandbox` | agent-sandbox's objects, used as upstream defines them | Upstream's names | None |
