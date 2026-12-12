# Architecture

How klaude's parts fit together, where each piece of state lives, and why it is built this way. Read it when you run klaude
and want to know what happens inside, or before you change it. The [README](../README.md) says how to install and use it, the
[chart's README](../charts/klaude/README.md) lists every value, and [api.md](api.md) is the control API's reference.

## The model

Remote Control is the part of Claude Code that lets you drive sessions on another machine from the Claude apps:
[claude.ai/code](https://claude.ai/code) in a browser, or the Code tab of the mobile app. klaude runs it in a pod, after one
sign-in with a claude.ai account. On this page `~` is `/home/claude`, the home in the `server` container.

| Concept | What it is |
|---|---|
| Release | One installation of the Helm chart: one pod, its volumes and its secrets, with one sign-in for all of it |
| Pod | Where everything of a release runs. The chart runs exactly one, as Claude Code's state has one writer |
| Repository | An item of `repositories`: a URL, a name and perhaps a setup script |
| Server | A `claude remote-control` process. Each repository has one, and all of them run in the pod's `server` container |
| Entry | What a server looks like in the Claude apps: the place where you start a session in its repository |
| Shared clone | The one clone of a repository, bare (without files to edit), that all its sessions' folders are made from |
| Session | One conversation, with a `claude` process of its own, started by you in an entry. No server opens one by itself |
| Session folder and branch | A [git worktree](https://git-scm.com/docs/git-worktree), a folder with files checked out of the shared clone, on the branch `klaude/session_<id>`: where the session works |
| Setup | The repository's script, or else the chart's default one, if you set either. It must succeed once in each session folder before Claude sees a message there |
| Claim | A small record that says which process holds a session. While that process runs, the session is running. (Not a Kubernetes volume claim) |
| Kept work | What sessions that are not running left and that is on no remote: folders, branches, commits and stashes |

```mermaid
flowchart TD
    release[Release] -->|runs one| pod[Pod]
    release -->|lists| repository[Repository]
    pod -->|runs the servers| server[Server]
    repository -->|has one| server
    repository -->|is cloned once| clone[Shared clone]
    server -->|appears in the apps as| entry[Entry]
    server -->|runs several| session[Session]
    session -->|works in| folder[Session folder and branch]
    clone -->|holds the history of| folder
    claim[Claim] -->|names the process of| session
    setup[Setup] -->|runs first in| folder
    folder -->|may leave| kept[Kept work]
```

Without `repositories` there is one server in `~/workspace`, and nothing on this page about clones, folders, setup, claims
and kept work applies.

## The pod

Two scripts of klaude's do the work in the `server` container. `klaude-entrypoint` starts and stops the servers.
`klaude-checkout` makes and clears up the clones and the sessions' folders; Claude Code calls it through hooks, which are
commands that Claude Code runs at set events, such as the start of a session.

```mermaid
flowchart TB
    apps[Claude apps] <--> anthropic[Anthropic's services]
    anthropic <-->|opened from the pod| remote
    subgraph pod[Pod]
        init[volumes, then install] -->|then| api[api]
        init -->|then| entrypoint
        init -->|then, if enabled| docker[docker]
        subgraph server[server container]
            entrypoint[klaude-entrypoint] -->|starts one per repository| remote[claude remote-control]
            entrypoint -->|has the clones made| checkout
            remote -->|starts one per session| claude[claude]
            remote & claude -->|call as hooks| checkout[klaude-checkout]
        end
        claude -.->|may use| docker
    end
    api -->|reads the sign-in, writes it if its page is on| config[(config volume)]
    claude -->|sign-in, settings| config
    checkout -->|clones and folders| workspace[(workspace volume)]
    docker -->|bind mounts| workspace
```

The kubelet starts the containers, in the order of this table; inside `server`, each process starts the next.

| Container | What it does | What it owns |
|---|---|---|
| `telemetry`, only with `telemetry.export: prometheus`, for the pod's whole life | Takes Claude Code's metrics over OTLP on the pod's loopback, keeps `claude_code.*` alone, deletes the account's identity, and serves them to Prometheus. It starts first, so it listens before any server | Nothing that lasts: the running totals are in memory |
| `volumes`, then `install` | Make the folders the others mount; download Claude Code and check it. Both end before the rest starts (as does `docker-disk`, which formats a raw Docker volume) | The folder layout of the two volumes; the `claude` program |
| `api`, for the pod's whole life | Reports whether klaude is signed in, and the state of the repositories; signs in, when its page is turned on | The pod's one readiness check, the metrics and the current sign-in attempt. It starts nothing in `server` |
| `docker`, only with `docker.enabled` | Runs Docker for the sessions. `klaude-entrypoint` waits a minute for it at most, then goes on without | Docker's images, containers and volumes |
| `server` | `klaude-entrypoint` waits for the sign-in, registers the [MCP servers](https://modelcontextprotocol.io) you configured (tools for Claude, not servers in this page's sense), prepares the clones and starts the servers | Everything about repositories and sessions |

When one server ends, `klaude-entrypoint` stops the others and the kubelet restarts the container, with all its servers.

There are two lasting volumes, so that code and caches that fill theirs cannot break the sign-in:

| Volume | Paths in the `server` container |
|---|---|
| **config** | `~/.claude`: the sign-in, Claude Code's settings, its MCP servers and plugins. The API mounts it too, read-only unless its sign-in page is on |
| **workspace** | The rest of the home: `~/workspace` (session folders), `~/workspace/.repositories` (shared clones), installed tools and caches. Also `/tmp`, and the folders of `~/.claude` that grow, such as `projects` with the sessions' history; both are kept in `~/.klaude` |

`/run/klaude` is a small volume in memory, for what only matters while the pod lives. The API reads the repositories' status
there, which the diagram leaves out. `/run/klaude-setup` is another, which the API writes and `server` only watches: when a
sign-in by the API ends, or the API refuses one because the login is there (and once when the API starts), it renames a file
there, and `klaude-entrypoint`, waiting for the sign-in, checks it again. The reason: under VM runtimes such as Kata
Containers each container's mount of a shared persistent volume is a share of its own, and a file event from another
container's write does not reach it. A memory `emptyDir` is one tmpfs in the pod's sandbox, where events do cross under runc
and Kata (the tests show it under runc; other sandboxes, gVisor for one, are not covered). The check that follows the signal
still reads the login through the server's own share: under Kata that relies on virtio-fs cache expiry, which the default
`auto` mode gives and `always` may not. The chart's README has
[the two lasting volumes in detail](../charts/klaude/README.md#the-volumes): what is on them, their sizes and their claims.

## A session's life

```mermaid
stateDiagram-v2
    state "Folder being made" as making
    state "Folder ready" as ready
    state "Setup, unless it has succeeded here" as setup
    state "Claude at work" as working
    state "Not running" as stopped
    state "Folder kept" as kept
    state "Folder removed" as removed
    [*] --> making: started in the app
    making --> Refused: no space, code or folder
    making --> ready: worktree on its branch
    ready --> setup: a message
    setup --> ready: failed, message blocked
    setup --> working: succeeded
    working --> ready: answered
    working --> stopped: its process ended
    ready --> stopped: its process ended
    stopped --> ready: returns
    stopped --> kept: something uncommitted
    stopped --> removed: nothing uncommitted
    kept --> ready: returns
    removed --> making: returns
```

While the servers run, klaude acts on a session only in three hooks, through which Claude Code calls `klaude-checkout`:

1. **Start** (`WorktreeCreate`). klaude claims the session for the server's process and clears up after sessions that are not
   running. It checks the free space, fetches the default branch's newest commit, and makes the folder next to the shared
   clone, then moves it to its place whole. A folder for a subagent, or any other that Claude makes from inside a session, is
   made the same way, beside the session's own. It belongs to that session, has a branch of its own and gets no setup.
2. **Refusal.** Claude Code would keep a failed hook's reason in its own log. So klaude gives a refused session a stand-in
   folder that holds only the reason, and blocks every message in it with that reason.
3. **Each message** (`UserPromptSubmit`). The claim passes to the session's own process. The first message runs the setup,
   which leaves a mark when it succeeds (a file in the data git keeps for that folder); until then the next message runs it
   again.
4. **Restart.** On an orderly stop (SIGTERM), Claude Code archives the server's sessions, as it does for a server that
   opened none by itself (`--no-create-session-in-dir`), frees the server's folder with Anthropic (up to 30 seconds after
   SIGTERM, plus the requests; `klaude-entrypoint` allows 40, the pod 60), and has folders removed; klaude refuses that
   while the container is stopping. So the sessions end and their folders stay, as kept work when anything in them is
   uncommitted. A session can still return when its process ended while its server ran, or after a stop that gave Claude
   Code no chance to archive (a lost node, SIGKILL); the second has not been tested. A session that returns gets the
   folder it had, and no second setup. If the folder is gone, it is made again on the branch the session was last on, or
   from the newest code if it left no commits; setup then runs again.
5. **Clean-up,** when Claude Code ends a session (`WorktreeRemove`) and whenever the next one in the same repository starts.
   One check decides for both: a folder with [anything uncommitted](../README.md#sessions-and-repositories) stays, any other
   goes, with the files git ignores. A branch without commits of its own goes too. One with commits stays in the shared clone,
   and a small ref (a name that git keeps for a branch or commit) remembers which branch or commit the session was on, where
   that is not its own.

## Where state lives

| State | Its one source | If the release loses what it has of it |
|---|---|---|
| Configuration: repositories, setup, MCP servers, limits | Your Helm values. `klaude-entrypoint` applies them again at each start | Nothing is lost, while you have the values |
| The sign-in; Claude Code's settings and plugins | `~/.claude`. `klaude-ready` alone judges whether you are signed in, for `klaude-entrypoint` and the API | Sign in again, and set yours again |
| Pushed commits | The remote. The shared clone holds a copy | Nothing is lost: klaude clones the remote again. The remote itself is yours to back up |
| **Commits not pushed, and stashes** | The shared clone | **Gone for good** |
| **Uncommitted files** | The session's folder | **Gone for good** |
| **The sessions' history** | `~/.claude/projects`, on the workspace volume | **Gone for good** |
| Which branch a session is on | git: the worktree, or the ref `refs/klaude/<session>/<folder>` once the folder is gone | The session returns on `klaude/session_<id>` |
| Whether setup succeeded | A mark in the git data of the session's folder | Setup runs again |
| Which sessions run | The claims in `/run/klaude`, each checked against the running process | The session counts as not running until its next message makes a new one |
| Kept work | Nowhere: worked out from git each time | Nothing is lost: it is worked out again |
| What the API reports about repositories | `/run/klaude/status`, a copy that `klaude-checkout` writes | Written again when the `server` container next starts, or when a session starts or ends |
| Claude Code's program | Anthropic's release site, and the checksum in your values | Downloaded again with each new pod |
| Docker's images, containers and volumes | Docker's storage, made and deleted with the pod | Pull or build them again; data in Docker's volumes is gone |

So the workspace volume is the one to back up, or to push from. The config volume costs you a sign-in, and any settings you
made by hand.

## Trust boundaries

| Between | Separated? |
|---|---|
| Two sessions of a release, in any of its repositories | **No.** One Linux user, one container: files, secrets and the sign-in are open to all, and to whatever they run |
| The sessions and the API | Partly. The API has a container of its own, mounts no code, and of the sessions' secrets sees only what is in `~/.claude`, the sign-in above all. It reads what the sessions can write as data only; with its sign-in page on, it also runs Claude Code's sign-in command on that same `~/.claude`. The sessions can call it on `localhost` |
| The pod and the network | Inbound is closed until you admit someone. Outbound is open until you limit it |
| Docker and the node | **No,** on a runtime that shares the node's kernel |
| Two releases | Volumes and secrets, yes. Not the claude.ai account, when both are signed in with the same one |

[SECURITY.md](../SECURITY.md) says what follows from this, and the README's [Security model](../README.md#security-model) how
the API protects itself.

## The main decisions

| Decision | Why | What it costs |
|---|---|---|
| **One container for all sessions** | Remote Control starts each session as a process of its own, on one sign-in. So klaude needs no scheduler, and the pod no rights in your cluster | No separation between sessions, one memory limit for all, and one server that ends restarts all |
| **Worktrees from a shared clone** | A repository is downloaded and stored once, a new session needs only a fetch, and commits outlive the session's folder | A repository's sessions share stashes, git settings, remotes and hooks. Only one can have a given branch checked out |
| **Remote Control as the interface** | You use the Claude apps, so klaude builds no interface for sessions. The connection goes out: nothing needs to reach the pod | It needs a claude.ai plan that has it. klaude relies on some behaviour that is not documented, so a new Claude Code release can break it |
| **Hooks instead of a process that watches** | Claude Code knows when a session starts, gets a message or ends. Its hooks say so, so klaude needs no polling | klaude acts on sessions only when a hook runs: a session that ended unnoticed is cleared up when the next one starts |
| **Docker as an optional sidecar** | Only that container is privileged, and only if you ask for it. Claude Code goes on when Docker fails | With it on, a session can take over a node whose kernel it shares. Docker's data goes with the pod |
| **Claude Code downloaded at start** | Its licence does not let klaude redistribute it. The checksum in the values pins exactly what runs | A new pod needs the release site, or your copy of it, to start |
| **Usage from Claude Code's own OpenTelemetry** | Claude Code already counts tokens, cost, sessions, commits and pull requests per request and model, and exports them over OTLP to any collector. klaude only turns it on (`telemetry.*`) and labels it with the namespace, pod, release and repository. Usage is a time series, so it goes to a time-series store, not into a Kubernetes object's status or Events. Claude Code's `claude_code.*` names pass through unchanged: OpenTelemetry's GenAI conventions are still in development, and a collector can rename them. Two ways out (`telemetry.export`): `otlp` pushes everything to the installer's collector; `prometheus` runs the upstream OpenTelemetry Collector as a sidecar that Prometheus scrapes, for a pod whose egress is fenced. Claude Code's own Prometheus exporter cannot do that: every server and session is a process of its own, and each would bind the same port | The numbers are advisory: sessions run as the same user and could send false ones, so the claude.ai account's usage page stays the authority. Claude Code attaches the account's email and organisation, which klaude cannot turn off; only the `prometheus` mode's collector deletes them. That mode carries metrics alone, and its sidecar adds a container, an image to keep current and its memory to the pod |

## Where to find it in the code

| Concept | File | Tests |
|---|---|---|
| The pod, its containers and mounts; the checks on values | [`deployment.yaml`](../charts/klaude/templates/deployment.yaml), [`_helpers.tpl`](../charts/klaude/templates/_helpers.tpl), [`values.schema.json`](../charts/klaude/values.schema.json) | [`tests/chart/`](../tests/chart) |
| Usage telemetry: the server's OpenTelemetry environment, and the collector sidecar's configuration in `prometheus` mode | `klaude.telemetryEnv` and `klaude.collectorConfig` in [`_helpers.tpl`](../charts/klaude/templates/_helpers.tpl), [`telemetry-configmap.yaml`](../charts/klaude/templates/telemetry-configmap.yaml) | [`test_render.py`](../tests/chart/test_render.py) |
| The steps before the rest: the volumes' folders, Claude Code's download | [`prepare-volumes.sh`](../images/server/prepare-volumes.sh), [`install-claude.sh`](../images/server/install-claude.sh) | [`test_prepare_volumes.py`](../tests/server/test_prepare_volumes.py), [`test_install.py`](../tests/server/test_install.py) |
| "Signed in" | [`ready.sh`](../images/server/ready.sh), in both images | [`test_ready.py`](../tests/server/test_ready.py) |
| Starting, stopping and restarting the servers | [`entrypoint.sh`](../images/server/entrypoint.sh) | [`test_entrypoint.py`](../tests/server/test_entrypoint.py) |
| Clones, session folders, setup, claims, refusals, kept work | [`checkout.sh`](../images/server/checkout.sh); its header lists every file it keeps | [`test_checkout.py`](../tests/server/test_checkout.py) |
| Which hook calls what, and for how long | [`claude-settings.json`](../images/server/claude-settings.json) | [`test_tracer.py`](../tests/server/test_tracer.py), with the real Claude Code |
| The servers' lines in the log | [`log-filter.awk`](../images/server/log-filter.awk) | [`test_log_filter.py`](../tests/server/test_log_filter.py) |
| Docker | [`dockerd.sh`](../charts/klaude/files/dockerd.sh) | [`test_docker.py`](../tests/server/test_docker.py) |
| The API: its routes, the sign-in, its signal to the server and the metrics | [`routes.py`](../src/klaude_api/routes.py), [`login.py`](../src/klaude_api/login.py), [`setup_signal.py`](../src/klaude_api/setup_signal.py), [`metrics.py`](../src/klaude_api/metrics.py) | [`tests/api/`](../tests/api) |
| Both images, the sessions' tools and their shell (nvm, `.nvmrc`) | [`Dockerfile`](../Dockerfile), [`bash-env.sh`](../images/server/bash-env.sh) | [`smoke.sh`](../tests/server/smoke.sh) and [`test_tools.py`](../tests/server/test_tools.py) |
