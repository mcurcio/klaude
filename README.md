# klaude

Claude Code on Kubernetes. klaude runs [Claude Code](https://docs.claude.com/en/docs/claude-code/overview)'s
Remote Control server in a pod, so you can drive coding sessions on your cluster from the Claude apps. You list your
repositories; each gets an entry in the apps, and each session you start there works in a folder of its own. It ships:

- **the server image** (`ghcr.io/mcurcio/klaude-server`): the runtime for `claude remote-control`, common
  [development tools](#tools), and the install step that fetches Claude Code;
- **the control API image** (`ghcr.io/mcurcio/klaude-api`): a small sidecar that reports whether the server is
  signed in, as a status route and Prometheus metrics, and, when you turn it on
  (`api.signIn.enabled`), starts a sign-in and returns its link, with a page around it;
- **the Helm chart** (`oci://ghcr.io/mcurcio/charts/klaude`): the pod, its two volumes (the sign-in, and the home with
  the code), a Service and a NetworkPolicy.

One version names all three: a release `X.Y.Z` publishes both images at tag `X.Y.Z` and the chart at version
`X.Y.Z`, and the chart's image tags default to it.

[docs/architecture.md](docs/architecture.md) explains how the parts fit together, with diagrams.

> **Unofficial.** klaude is an independent project, not affiliated with or endorsed by Anthropic. Claude Code is
> Anthropic's software, used under Anthropic's own terms. No klaude image contains it: when the pod starts, it
> downloads the pinned Claude Code release from Anthropic's release site and checks its SHA-256 before running it.

## How the pod works

Everything runs in one pod:

- the **server** container runs one `claude remote-control` for each repository, and all their sessions. At a fresh install it
  waits until you have signed in;
- the **api** container reports the status and the metrics, and serves the optional sign-in page;
- the **docker** container, only with `docker.enabled`, runs [Docker](#docker) for the sessions;
- the **telemetry** container, only with `telemetry.export: prometheus`, serves Claude Code's usage to Prometheus
  ([Usage telemetry](#usage-telemetry)).

Before they start, the pod downloads the pinned Claude Code and checks it. The connection to the Claude apps goes out from
the pod: nothing needs to reach it.

The pod is **Ready when the API answers**, signed in or not. Whether it is signed in, the only setup
step, is its own signal: the API's status route and the `klaude_setup_ready` metric. A fresh install is therefore Ready while signed out, and `helm install --wait` succeeds before anyone
signs in. While the server container restarts (it exits on a connection it cannot restore) the pod is briefly not
Ready; the Service publishes the pod's address anyway (`publishNotReadyAddresses`), so the API stays reachable
then too.

[docs/architecture.md](docs/architecture.md) has the rest: the processes in the pod, a session's life from start to clean-up,
where each piece of state lives, and why it is built this way.

## Requirements

- Kubernetes 1.29 or later (the API runs as a native sidecar).
- Helm 3.8 or later (the chart is an OCI artifact).
- A default StorageClass, or existing claims for `persistence.config.existingClaim` and
  `persistence.workspace.existingClaim`.
- linux/amd64 or linux/arm64 nodes.
- Outbound HTTPS from the pod to `downloads.claude.ai` (the install step), to Anthropic's services and to your git
  hosts. The chart's README [lists the hosts](charts/klaude/README.md#outbound-traffic).
- A claude.ai plan with Remote Control. Claude Code's
  [documentation](https://code.claude.com/docs/en/remote-control) says which have it; API keys do not work.

## Quickstart

Write a `values.yaml` with your repositories:

```yaml
repositories:
  - url: https://github.com/example/app.git
    setup: npm ci                # runs in each new session's folder
  - url: https://github.com/example/docs.git
    name: handbook               # default: the last part of the URL
git:
  authorName: Alice Example      # git refuses to commit without a name and an address
  authorEmail: alice@example.com
```

Install it:

```bash
helm install klaude oci://ghcr.io/mcurcio/charts/klaude --version <version> \
  -n klaude --create-namespace -f values.yaml
```

Pick `<version>` from the [releases](https://github.com/mcurcio/klaude/releases). Then [sign in](#first-sign-in), open
[claude.ai/code](https://claude.ai/code) and start a session. Each repository should appear there as an entry of its own,
under its name.

**Private repositories, and pushing,** need a GitHub token, from a Secret. Create the Secret, add its name to your
values, and run `helm upgrade` with the install's other arguments:

```bash
kubectl create secret generic git-token -n klaude --from-file=token=/path/to/token
```

```yaml
git:
  tokenSecret:
    name: git-token
```

git and `gh` use it for github.com only. Every session can read it, so give it no more rights than the sessions need.

The chart creates two volumes on your default StorageClass:

- **config** (`persistence.config`, 10 GiB): `~/.claude`, with the sign-in, Claude Code's settings and its plugins;
- **workspace** (`persistence.workspace`, 20 GiB): the rest of the home, `/home/claude`: the code in `~/workspace`,
  the tools and caches of the sessions, their history, and `/tmp`, which is emptied at each start. Full code storage
  cannot break the sign-in.

Set a volume's `existingClaim` to use your own claim, or its `storageClass`, `size` and `accessModes`; see the
[chart's README](charts/klaude/README.md#the-volumes), which also says
[how to upgrade from an earlier version](charts/klaude/README.md#upgrading-to-this-version).

Both volumes are kept when you `helm uninstall` (the config volume holds the login). Installing a release of the
same name in the same namespace again adopts them (Helm 3.2 or later). A release under another name, or a changed
`nameOverride` or `fullnameOverride`, names new claims and starts signed out with an empty workspace: point each
`existingClaim` at the old claim (`klaude-config` and `klaude-workspace` above) to keep it, or delete the claims
to start fresh.

### First sign-in

Signing in is the only setup step. The sign-in routes are off by default (see
[Enabling the sign-in page](#enabling-the-sign-in-page) to turn them on), so sign in once from a shell in the server container:

```bash
kubectl exec -it deploy/klaude -n klaude -c server -- claude auth login
```

Open the link it prints, approve it with your claude.ai account, and paste the code back. The login is stored on
the config volume and survives restarts. The server notices it and starts Remote Control by itself: it should show up in
the Claude apps (the Code tab on mobile, or [claude.ai/code](https://claude.ai/code)). If it does not, the server
container's log says why, for example that the account's plan has no Remote Control.

**Signing in also turns on Remote Control for this server.** On your own machine Claude Code asks "Enable Remote
Control?" and whether you trust the directory; klaude's server exists only to run Remote Control in its workspace, so
it answers both for you and asks nothing after the sign-in. Whichever claude.ai account approves the link controls
the server from then on: it can run Claude Code there from the Claude apps, with everything the server can reach (its
code, its git token, its MCP servers). Approve only a link you started yourself.

### Taking control back

If the wrong account signed in, or you no longer want this server controlled from the Claude apps:

**First, if the sign-in page is enabled, close it** (`api.signIn.enabled: false`, then `helm upgrade`). Otherwise
whoever could reach it before can sign in again as soon as the server is signed out.

Then sign the server out and restart it:

```bash
kubectl exec deploy/klaude -n klaude -c server -- claude auth logout
kubectl rollout restart deploy/klaude -n klaude
```

`claude auth logout` removes the stored login and asks Anthropic to revoke it; when Anthropic does not confirm that,
it says so and names the page where you can revoke it yourself. Do not skip the restart: whether a Remote Control
server that is already running stops when its login is removed has not been verified. The new pod waits signed out,
and runs no Remote Control until someone signs in again.

To stop everything at once, scale to zero. This keeps the login on the config volume, so the server comes back under
the same account when you scale up again (or run `helm upgrade`, which sets one replica):

```bash
kubectl scale deploy/klaude -n klaude --replicas=0
```

Neither undoes what was done in the meantime. If someone else had control, also replace the secrets the server could
reach (its git token, its MCP servers' keys) and check both volumes, which its sessions can write.

## Sessions and repositories

klaude keeps one shared clone of each repository, and gives each session a folder of its own: a
[git worktree](https://git-scm.com/docs/git-worktree) of that clone, at `~/workspace/<repository>/session_<id>/<repository>`.
The session starts on a new branch, `klaude/session_<id>`, from the newest commit of the remote's default branch. When
that commit cannot be fetched, the session is refused rather than started from old code.

**Setup.** A repository's `setup`, or else the chart's, is a bash script. It runs in the session's folder before the
session's first message is answered, as the sessions' own user (uid 10001, no root), for at most 30 minutes. If it fails,
the message is refused with the script's last line, and the next message runs it again. It also runs again when a session
returns after its folder was removed.

**No session opens by itself.** An entry holds only the sessions someone started in it.

**When a session is over.** Archiving a session in the app should end it; this has not been tested with a real account. An
idle session is not over: it keeps its folder and one of the repository's places (`server.sessionsPerRepository`, 4).
klaude tidies up when the next session in the same repository starts:

| Left in the folder | What happens |
|---|---|
| Nothing, or only commits | The folder is removed. A branch with commits is kept, pushed or not, and comes back with the session |
| Uncommitted or untracked files, also in files marked `skip-worktree` or `assume-unchanged`; an unfinished rebase, merge or bisect; submodules; a lock (`git worktree lock`) | The folder is kept, and listed by `klaude-checkout kept <repository>` (below) |
| Files git ignores (`.env`, `node_modules`) | Lost with the folder, once nothing above keeps it |

So klaude deletes no uncommitted file, no stash, and no commit that a branch or the session was on. Commits you left behind
yourself, by an amend or a reset, can no longer be looked up in the session's reflog once its folder is gone. The only copy of
unpushed work is on the workspace volume: push what matters. To see the kept work from a terminal, stashes included:

```bash
kubectl exec deploy/klaude -n klaude -c server -- klaude-checkout kept app
```

**What a repository's sessions share.** The stash, git's settings, remotes and hooks belong to the shared clone, so all its
sessions have the same ones. Only one session at a time can have a given branch checked out. A session may point `origin`
elsewhere, at a fork for example, until the next start of the server sets it back: new sessions still start from the URL you
configured.

**A repository taken off the list** loses its entry, but its folders and its clone stay on the workspace volume. Delete
`~/workspace/<repository>` and `~/workspace/.repositories/<repository>.git*` when you no longer need them.

**Without repositories,** there is one entry, and its sessions share one folder, `~/workspace`. klaude clones and removes
nothing there.

## Name

`name` is the machine's name. It is `klaude` unless you set it, and may hold placeholders:

| Placeholder | Filled in with |
|---|---|
| `{version}` | Claude Code's version, not klaude's, dots as dashes |
| `{release}` | The Helm release's name |
| `{namespace}` | The release's namespace |

```yaml
name: "{release}-{version}"      # for example klaude-2-1-332
```

A node's or a pod's name is not available: the chart refuses `{node}` and `{pod}`, because the name is filled in when the
chart is rendered, and neither is known then. The
result must be a DNS label: lower-case letters, digits and dashes, at most 63 characters.

## Tools

The server image has what a coding session commonly needs:

| Tool | Version |
|---|---|
| Node, npm | 26.15.0, 11.21.3 |
| nvm | 0.41.0 |
| uv, uvx | 0.13.14 |
| gh | 2.107.0 |
| bd ([beads](https://github.com/gastownhall/beads)) | 1.4.0 |
| docker, with buildx and compose | 29.10.2, 0.39.1, 5.8.1 |
| git, git-lfs, python3, gcc, g++, make, pkg-config, patch, ripgrep, jq, curl, ssh, less, file, zip, unzip, xz, ps | Debian 13's |

It is about 350 MB to download and 1 GB on the node.

- **`.nvmrc`**: in a folder whose `.nvmrc` names a Node version that is installed, the sessions' commands use that one;
  elsewhere, the image's. To install the version a repository names, let `setup` do it: `nvm install && npm ci`.
- **What you install stays.** The image is read-only. `nvm install`, `uv python install`, `uv tool install` and
  `npm install -g` write to the home, on the workspace volume, for all sessions and across restarts.
- **No root, so no `apt`.** For a system package, build your own image `FROM ghcr.io/mcurcio/klaude-server:<version>`
  (`USER root`, install, then `USER 10001:10001`) and name it in `server.image`, with its `digest`, or `digest: ""`.

## Docker

With Docker on, the sessions can use `docker`, `docker buildx` and `docker compose`. It is off by default.

> **Warning: Docker here is a privileged container.** On a runtime that shares the node's kernel, which is what most
> clusters run, anyone who can use a session can take over the node, and so can any code a session runs. Turn it on only if
> you accept that, or with a RuntimeClass that gives each pod a virtual machine of its own, which should confine it to that
> machine. The chart cannot tell which kind yours is, so it always wants `docker.acceptPrivileged: true`. It never gives
> Docker the sign-in's volume. [SECURITY.md](SECURITY.md#docker) has the details.

```yaml
docker:
  enabled: true
  acceptPrivileged: true
```

Docker's images, containers and volumes go to one of two kinds of storage, of `docker.storage.size` (20Gi):

| `docker.storage.kind` | Where | When it is full |
|---|---|---|
| `emptyDir` (default) | The node's own disk | **The kubelet evicts the whole pod, the sessions included** |
| `ephemeral` | A volume of its own, from `docker.storage.storageClass`, made and deleted with the pod | Docker says "no space left"; the sessions go on |

With `ephemeral`, set `volumeMode: Block` if your runtime runs pods in virtual machines and shares ordinary volumes with
them through a file system that Docker's overlayfs refuses. The pod then formats the raw volume itself. This has been
tested with a raw device, not with such a runtime.

```yaml
runtimeClassName: vm-isolated    # your cluster's own name for it
docker:
  enabled: true
  acceptPrivileged: true
  storage:
    kind: ephemeral
    size: 50Gi
    storageClass: fast           # yours; one that offers raw block volumes
    volumeMode: Block
```

What to know before you use it:

- **Lost at a restart.** Images, containers and Docker's volumes are gone when the pod is replaced: an upgrade, a
  moved or evicted pod. Keep data in a session's folder or push it to a registry.
- **A full `emptyDir` evicts the pod,** as the table says. Clean up with `docker system prune`, or use `ephemeral`.
- **Published ports are on `localhost`.** A port a container publishes opens in the pod's own network: the sessions reach
  it there. The ports of `api.port` and `metrics.port` (8080 and 9090) are taken.
- **Who owns what a container writes.** Root in a container is the sessions' user outside it, so what a container writes as
  root to a session's folder belongs to the session. Any other user in a container is nobody the sessions know: `-u 10001`
  cannot write to a mount, and what a database image hands to its own user (`chown`) the session can neither change nor
  delete. Keep such data in a Docker volume. Where the kernel has no user namespaces, files belong to root or to that other
  user instead, and the `docker` container's log says so.
- **Pod Security.** A namespace that enforces a Pod Security level needs `privileged`.
- **Mounts.** `docker run -v` works for folders in the home and in `/tmp`. In a container, `~/.claude` is empty.
- **When Docker is down,** or its image cannot be pulled, sessions go on without it, and Kubernetes tries again. The pod is
  not Ready meanwhile: `helm --wait` fails, and so does anything that watches the Deployment's availability.
- **The default storage is the node's.** The pod requests `docker.storage.size` of the node's disk, which other pods use too,
  and goes only to a node that has it.

## Limits

- **All sessions are one Linux user.** Each can read the others' files, every secret you give the release, and the Claude
  login. So can a setup script, a dependency, or a Claude misled by what it read.
- **All sessions share one memory limit** (`server.resources.limits.memory`, 4Gi). Going over it can end every session in
  every repository at once. Docker has a limit of its own.
- **Releases separate volumes and secrets, not the Claude account.** Install one release for each group of repositories
  you trust together. If you sign them in with the same claude.ai account, that account controls them all.

**How much memory?** Plan:

| For | Memory |
|---|---|
| Each repository (its server), idle | about 64 MB |
| Each open session that is idle | about 96 MB |
| Each session at work | 0.5 to 1 GiB, more when it builds something large |

The idle figures are measured, the last is an estimate: a repository's figure is how much the server container's memory
grew from one idle repository to four, with no session open. The default suits one or two repositories. Twelve repositories
use about 0.8 GiB idle; with 16Gi, that leaves room for some 14 to 15 sessions at work. `server.sessionsPerRepository` limits
each repository alone: twelve of them allow 48 sessions, more than that memory holds.

Raise the requests too, not only the limits. They are what the scheduler finds a node for; a pod that uses more memory than it
requests is among the first to be evicted when its node runs short. All sessions share the CPU limit as well. For a dozen
repositories, for example:

```yaml
server:
  sessionsPerRepository: 2
  resources:
    requests:
      cpu: "2"
      memory: 8Gi       # what you expect in use; idle, twelve repositories take 2Gi
    limits:
      cpu: "8"
      memory: 16Gi
```

## After a restart

An upgrade, a lost node or a lost connection restarts the server. When the server is stopped in order (Kubernetes sends
it SIGTERM, as on an upgrade, a drain or a deleted pod), every open session ends there: as a server stops, Claude Code
archives its sessions, because no server opens a session by itself
([`--no-create-session-in-dir`](https://code.claude.com/docs/en/remote-control#resume-sessions-after-stopping-the-server)).
Stopping takes a little over a minute at most: each server waits up to 30 seconds for its sessions, then frees its
folder with Anthropic (klaude gives it 65 seconds, enough even when each of those requests takes as long as Claude Code
allows; the pod 75). When the server gets no chance to stop (a lost node, a container killed outright), nothing
archives the sessions, and they may be served again when it starts; that case has not been tested. Nor is its folder
freed: the next server for it may be refused ("This folder is already served") and end the container. A command that
was running is lost, and so are Docker's containers and images when the pod was replaced.

Their work stays on the workspace volume as [kept work](#sessions-and-repositories): a folder with uncommitted files is
kept, and a branch with commits stays in the shared clone. To pick it up, start a new session and ask it to carry on from
what `klaude-checkout kept <repository>` lists: the kept folder, or the session's branch, `klaude/session_<id>`.

After an upgrade from 0.4.1 or earlier, the old servers were not started with `--no-create-session-in-dir`, so their
sessions are probably not archived as they stop: the session each entry had opened by itself, and any session open at the
upgrade, may stay in the apps with no server behind them. Archive them in the app. This has not been tested with a real
account.

## Enabling the sign-in page

With `api.signIn.enabled: true`, the API serves a page for signing in: click **Sign in**, approve on Claude's page,
which opens in a new tab, and paste the code it shows back into klaude's page, which submits it at once. If your
browser blocks the tab, use the link on the page. The code always has to be pasted: that is how `claude auth login`
finishes here.

When a sign-in through the page ends, or the page refuses one because the server is already signed in, the API tells the
server through a small volume in memory, `/run/klaude-setup`, and the server checks its sign-in again. Under VM runtimes
such as Kata Containers each container has its own share of the config volume, so a file event there does not reach the
server's container; a volume in memory is one file system in the pod, where events cross under runc and Kata. So under such
a runtime, sign in through the page or in the `server` container, never with `claude auth login` run in the `api`
container: that writes the login with no signal, and the server goes on waiting.

The page is **off by default** for a reason: **whoever approves that link with their claude.ai account controls the
server**, and with it everything the server can reach (its git token, its MCP servers, its checkouts). Enable it only
behind your own authentication:

- put an authenticating proxy (for example oauth2-proxy, or an ingress or gateway that signs users in with your
  OIDC identity provider) in front of the klaude Service, and
- set `networkPolicy.apiFrom` so that only that proxy reaches the API port, and
- if the proxy passes its own public host name on as `Host`, list that name in `api.allowedHosts` (the API
  answers any other name with 421 `bad_host`; see [docs/api.md](docs/api.md#the-host-header)).

Or reach it only through `kubectl port-forward`, which needs no proxy: leave `networkPolicy.apiFrom` empty, so
nothing in the cluster reaches the API port, and Kubernetes' own authorization decides who may open the
port-forward (anyone who can port-forward to the pod can sign the server in):

```bash
kubectl port-forward -n klaude svc/klaude 8080:80     # then open http://localhost:8080/
```

The chart renders no Ingress or route: how the page is exposed is your installation's choice. A NetworkPolicy is
only as good as your network plugin's support for it.

To find your email address already filled in on Claude's page, set it as `api.signIn.email`, or keep it in a Secret
and name that in `api.signIn.emailSecret`:

```yaml
api:
  signIn:
    enabled: true
    email: someone@example.com
```

This only pre-fills Claude's login page. It does **not** restrict who can sign in, and neither klaude nor Claude Code
sends an email: if you sign in to Claude by email, Claude's own page sends that message. klaude puts the address in
the sign-in link and nowhere else, not in its page, logs, status or metrics; whoever can start a sign-in can
read it there.

Without the page, the link comes from two calls: `GET /api/v1/status` never carries it.

```bash
attempt=$(curl -fsS -X POST -H 'Content-Type: application/json' -H 'Origin: http://localhost:8080' \
  --data '{}' http://localhost:8080/api/v1/login | jq -r .attempt)
curl -fsS "http://localhost:8080/api/v1/login/$attempt?after=starting" | jq -r .url
```

The second call waits up to 10 seconds for the link (repeat it while the state is `starting`). Open the link,
approve it, and send the code back as [docs/api.md](docs/api.md#sign-in-routes-apisigninenabled-true-only)
describes.

## Status and metrics

| Where | What |
|---|---|
| `GET /healthz` (API port, default 8080; the Service's port 80) | `{"status":"ok"}`: the pod's readiness. Runs nothing. |
| `GET /api/v1/status` (API port) | `{"setup": {"ready": bool, "next_step": "login" \| null}}`, plus the current sign-in attempt, without its link, when the sign-in page is enabled |
| `GET /metrics` (metrics port, default 9090) | Prometheus text; the setup is checked once per scrape |

The metrics:

- `klaude_setup_ready{next_step="..."}`: 1 when signed in (`next_step=""`), 0 when not
  (`next_step="login"`). Absent when the check failed.
- `klaude_setup_check_success`: 1 when the scrape's setup check answered, 0 when it failed.
- `klaude_repository_ready{repository="..."}`: 0 after a repository's last clone, fetch or free space check failed.
- `klaude_kept_sessions{repository="..."}`: how much ended sessions left that is on no remote. Absent when git cannot tell.

Set `metrics.podMonitor.enabled: true` for a Prometheus Operator PodMonitor, and admit your Prometheus with
`networkPolicy.metricsFrom`. The chart ships no alert rules; an alert on "not set up" could read, for example:

```
max_over_time(klaude_setup_ready[15m]) == 0 or max_over_time(klaude_setup_check_success[15m]) == 0
```

The full reference, with alerts for the repositories, is [docs/api.md](docs/api.md#metrics-get-metrics-on-the-metrics-port).

### Usage telemetry

klaude's metrics say whether the pod works. What the sessions use is counted by Claude Code itself, which can send it to
an OpenTelemetry collector ([Claude Code's monitoring docs](https://code.claude.com/docs/en/monitoring-usage)). The chart
turns that on:

```yaml
telemetry:
  enabled: true
  otlp:
    endpoint: http://otel-collector.monitoring:4318
```

Every server and session then sends metrics (tokens by type and model, cost, sessions, active time, lines of code,
commits and pull requests) and events (each API request, tool result and error). Traces are off unless `telemetry.traces`
is on. Each carries `service.name=klaude`, `k8s.namespace.name`, `k8s.pod.name`, `klaude.release` and `klaude.repository`,
plus Claude Code's `session.id`, and your `telemetry.resourceAttributes`.

- **The numbers are advisory.** The sessions run as the same user as the servers, and one could send false numbers. Base
  no bill or security decision on them: the claude.ai account's usage page is the authority. For the same reason the
  sessions can read `telemetry.otlp.headersSecret`: give the collector a key that can only send.
- **The text stays out by default.** Prompts, Claude's answers and tool arguments are sent only with `telemetry.content`
  and `telemetry.acceptContent: true`.
- **Claude Code attaches the account's `user.email`** (and `organization.id`), and klaude cannot turn that off. Drop it in
  your collector if you do not want it stored. klaude does turn off `user.account_uuid`.
- **With `networkPolicy.egress` set, admit the collector**, or nothing arrives.

#### For Prometheus to scrape, without egress

A pod whose egress you fence (`networkPolicy.egress`) need not reach a collector: let Prometheus pull instead.

```yaml
telemetry:
  enabled: true
  export: prometheus
  logs: false
metrics:
  podMonitor:
    enabled: true
networkPolicy:
  metricsFrom:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: monitoring
```

Claude Code cannot serve Prometheus itself here: each repository's server and each session is a `claude` process of its
own, and each would take the same port. So the chart adds a sidecar, the upstream
[OpenTelemetry Collector](https://opentelemetry.io/docs/collector/) (contrib distribution, pinned in
`telemetry.collector.image`). Every server and session sends it its metrics over OTLP on the pod's loopback, as running
totals; the collector takes OTLP on `127.0.0.1` only and serves one Prometheus endpoint on `telemetry.prometheus.port`
(9464), which `networkPolicy.metricsFrom` admits (never `apiFrom`) and the PodMonitor scrapes beside klaude's own metrics.
It is not on the Service.

- **Metrics only.** The collector takes no events or spans, so the schema refuses `telemetry.logs` and
  `telemetry.traces` here; set `logs: false`. It keeps only Claude Code's own `claude_code.*` metrics.
- **The account's identity is deleted** before Prometheus sees anything: `user.*` (the account's email among them),
  `enduser.*` and `organization.id`, from the resource, the scope and every data point. `session.id` stays: one series
  per session.
- **The names Prometheus sees** follow the collector's Prometheus naming, with the unit and `_total`:
  `claude_code_token_usage_tokens_total`, `claude_code_cost_usage_USD_total`, `claude_code_session_count_total`,
  `claude_code_active_time_seconds_total`, `claude_code_lines_of_code_count_total`, and so on. Every resource attribute is a
  label too, dots as underscores: `klaude_repository`, `klaude_release`, `k8s_pod_name`, your `telemetry.resourceAttributes`.
  A series disappears five minutes after its process last reported it, the exporter's default.
- **The sidecar adds its memory to the pod**, 256Mi by default (`telemetry.collector.resources`). Under a VM-isolated
  runtime such as Kata Containers that is 256Mi more for the pod's VM.
- **The numbers stay advisory**, as above: the sessions can send the collector what they like.

The chart's [values table](charts/klaude/README.md#values) lists every `telemetry` value.

## Troubleshooting

```bash
kubectl logs deploy/klaude -n klaude -c server
```

Each line starts with the repository it is about (`klaude` when none is configured). The log never shows your messages, the
sessions' titles or the commands Claude runs.

| Line | Meaning |
|---|---|
| `klaude-entrypoint: waiting for setup (next step: login)` | Nobody has signed in yet: see [First sign-in](#first-sign-in) |
| `app: Connected` | The server reaches Anthropic; sessions can start. Other states, such as `Connecting`, are Claude Code's own words |
| `app: klaude: could not clone the repository: ...` | The first clone failed, with git's reason. The next session tries again |
| `app: session <id> started`, `returned` | It has its folder: a new one, or its earlier one |
| `app: session <id> refused: ...` | It gets no folder, for the reason given |
| `app: setup failed (exit 1) in session <id>` | The setup script failed; the session's next message runs it again |
| `app: session <id> kept: ...` | It ended, and its folder stays, for the reason given: `uncommitted changes`, for one |
| `app: session <id> could not be cleared up: ...` | It left nothing to keep, but its folder is still there, for git's reason. The next session tries again |
| `app: could not delete all of ~/workspace/.repositories/app.git.trash: ...` | Files that git ignored, of ended sessions, that the sessions' user may not delete: a container made them as another user. They only take space. With Docker on, root in a container may: `docker run --rm -v ~/workspace/.repositories/app.git.trash:/trash <image> sh -c 'rm -rf /trash/*'` |
| `app: server ended (exit 1); restarting the container` | One server stopped, for example after a long network outage. All of them restart |
| `klaude-entrypoint: Docker is not answering; sessions start without it` | See the log of the `docker` container |

**A session answers every message with a line that starts with `klaude:`.** It was refused. How the app shows this has not
been tested with a real account. Fix the cause, archive the session and start a new one. There are four causes:

| The message says | What to do |
|---|---|
| `could not clone <repository>` | Check the URL, the token and the network. A private repository without a token gives `could not read Username` |
| `could not fetch <repository>` | The same; it worked before, so first look for an expired token or an outage |
| `... free on the workspace volume, below the 2Gi a new session needs` | The message names the largest folders. Free space from a running session or the server's container (`klaude-checkout kept <repository>` lists the kept work), grow `persistence.workspace.size`, or lower `server.minFreeSpace`. Never delete `~/.klaude`: it holds `/tmp` and every session's history |
| `could not make the session's folder` | git's reason follows it |

**A folder listed as "not one of git's worktrees"** is something klaude found at a session's place and does not know: what a
deleted shared clone left, or what a process wrote after its session had ended. klaude never deletes it. Look into it, then
delete it yourself.

A message that says **the setup script failed** is not one of these: fix the cause and send any message to run the script
again in the same session.

**A repository's entry is missing at first.** A repository's server starts when its first clone has ended. A large one
takes a while, and at most three are cloned at once. Later starts do not clone.

**No new session starts in a repository.** All its places may be taken: an idle session holds one until you archive it. A
refused session does too. What the app shows then has not been tested.

## Upgrading Claude Code

Each klaude release defaults to the Claude Code version it was tested with. To run another one, set the version
and both checksums, which Anthropic publishes in the release's `manifest.json`:

```bash
v=<claude code version>
curl -fsSL "https://downloads.claude.ai/claude-code-releases/$v/manifest.json" \
  | jq -r '.platforms["linux-x64"].checksum, .platforms["linux-arm64"].checksum'
```

```yaml
claudeCode:
  version: "1.2.3"
  sha256:
    amd64: "0000000000000000000000000000000000000000000000000000000000000000" # linux-x64
    arm64: "0000000000000000000000000000000000000000000000000000000000000000" # linux-arm64
```

The pod restarts with the new version on the next `helm upgrade`. Claude Code's own auto-updater is turned off:
the pinned, checked binary is the only one that runs. A klaude release's default moves only when a maintainer
bumps it by hand (no bot watches Claude Code's releases), so set the version yourself to take a newer one sooner.
klaude gives each server 65 seconds to stop, for Claude Code 2.1.332's 30-second wait for its sessions
(`shutdownGraceMs`) and the requests after it: a version that waits longer may leave folders refused after a restart.

## Security model

- **Sessions are not separated from each other.** Each can read every secret of the release, the Claude login and the other
  sessions' files. [SECURITY.md](SECURITY.md#what-a-session-can-reach) says what that means.
- **The trust boundary is the API.** The sessions can write the config volume and the repositories' recorded status, so the
  API trusts neither: it runs from a read-only root filesystem, with an isolated Python interpreter, and reads them only
  as data. With the sign-in page on, it also runs Claude Code's sign-in command on the config volume. It never mounts the
  code or the sessions' history. A sign-in link is shown only when it points at Anthropic's own sign-in hosts.
- **In-pod callers reach the API unauthenticated.** Containers in a pod share one network namespace, and a
  NetworkPolicy does not apply inside the pod: the server's sessions can call the API on localhost. Today's
  routes give them little (a sign-in cannot start while signed in), but weigh it before you add routes.
- **Other sites cannot borrow your browser's reach.** The API answers only a `Host` that names it: `localhost`
  or a loopback address (`kubectl port-forward`), the pod's own IPs (the kubelet's probes, a PodMonitor's scrape),
  the Service's DNS names, and the names you list in `api.allowedHosts`; anything else gets 421 `bad_host`. That
  stops a web page whose own name was re-pointed at the API's address (DNS rebinding) from driving it through
  your port-forward, your proxy or the cluster network. It is not authentication: the proxy in front of the
  sign-in page must still do its own.
- **The sign-in page is the sensitive part.** See [Enabling the sign-in page](#enabling-the-sign-in-page).
- Every container runs as UID/GID 10001 with a read-only root filesystem, no capabilities and no privilege escalation,
  except Docker's, when you turn it on: its sidecar is privileged and runs as root, and so does, without capabilities, the
  step that formats a raw volume. The pod mounts no service-account token.
- Nothing reaches the pod unless `networkPolicy.apiFrom` or `networkPolicy.metricsFrom` admits it. What the pod reaches is
  open until you set [`networkPolicy.egress`](charts/klaude/README.md#outbound-traffic).
- Claude Code is downloaded at start and checked against `claudeCode.sha256`; on a mismatch the install step
  fails and the pod does not start.

Report a vulnerability as [SECURITY.md](SECURITY.md) says.

## Configuration

Every chart value, with its default, is in [charts/klaude/README.md](charts/klaude/README.md); the chart's
`values.schema.json` refuses unknown keys.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md), and [docs/architecture.md](docs/architecture.md) for how klaude is built and which file
holds what.

## Licence

klaude is released under the [MIT licence](LICENSE). Claude Code is not part of klaude and is covered by
Anthropic's own terms: see Claude Code's
[legal and compliance page](https://code.claude.com/docs/en/legal-and-compliance).

The images are built on Debian and add Debian packages, each under its own licence; an image's
`/usr/share/doc/<package>/copyright` files hold them, and Debian publishes every package's source. The server image's other
[tools](#tools) are under the MIT or Apache-2.0 licence (Node with the notices of what it bundles); their texts are in
`/usr/share/doc/<tool>/`.
