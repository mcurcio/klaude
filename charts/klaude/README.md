# klaude Helm chart

Runs Claude Code's Remote Control server on Kubernetes, with a small control API beside it that reports
whether the server is signed in (and, when you enable it, serves a sign-in page).

```sh
helm install klaude oci://ghcr.io/mcurcio/charts/klaude --version <version>
```

Every value is optional: the defaults work for a plain `helm install`. You will want at least `repositories`.
`values.schema.json` checks every key and refuses unknown ones. How sessions, repositories, Docker and memory work is in the
[project's README](../../README.md#sessions-and-repositories); coming from an earlier chart, read
[Upgrading to this version](#upgrading-to-this-version) first.

## The pod

One pod (a Deployment with one replica, recreated on change, since Claude Code's state has one writer) runs, in
order:

1. **telemetry** (native sidecar, the upstream OpenTelemetry Collector image), only with `telemetry.export: prometheus`:
   takes Claude Code's metrics over OTLP on the pod's loopback and serves them to Prometheus on `telemetry.prometheus.port`
   ([Usage telemetry](../../README.md#usage-telemetry)). First, so it listens before any server starts.
2. **volumes** (init container, server image): makes the folders that the other containers mount from the two volumes.
3. **install** (init container, server image): downloads the pinned Claude Code release for the node's
   architecture from `claudeCode.downloadBaseUrl`, checks its SHA-256 against `claudeCode.sha256` and places it
   on a pod-local volume at `/opt/klaude/claude`. No klaude image contains Claude Code: its licence grants no
   right to redistribute it, so every pod start downloads it.
4. **docker-disk** (init container, server image), only with `docker.storage.volumeMode: Block`: formats Docker's volume.
5. **api** (native sidecar, API image): health, setup status and metrics. The pod is Ready when the API
   serves, signed in or not: whether the server is signed in is the API's status (`/api/v1/status`) and the
   `klaude_setup_ready` metric, never readiness. The Service publishes the pod's address even while the pod is
   not Ready (`publishNotReadyAddresses`), so the API stays reachable while the server container restarts. It mounts
   `~/.claude`, read-only unless the sign-in routes are on, and never the code or the sessions' history.
6. **docker** (beside the server, the official `docker:dind` image), only with `docker.enabled`: Docker for the sessions.
   The server does not need it: when its image cannot be pulled or it keeps failing, the sessions go on without it. The pod
   is not Ready then, so `helm --wait` fails and an alert on availability fires, although klaude works.
7. **server** (server image): waits until Claude Code is signed in, then runs one `claude remote-control` for each
   repository, or one in `~/workspace` when none is configured, with nothing more to answer. It has no probes: when one
   of them exits, on a connection it cannot restore, the container ends and the kubelet restarts it. On SIGTERM it gives
   each server 40 seconds to stop, and the pod has 60 (`terminationGracePeriodSeconds`), so a pod takes up to a minute
   to stop. Claude Code needs that time to free each server's folder with Anthropic: a server killed sooner leaves its
   folder refused when the pod starts again, until Anthropic lets it go.

All but the two Docker ones run as UID/GID 10001. Every container but `docker` has a read-only root filesystem, every
capability dropped and no privilege escalation. `docker` is privileged and runs as root; `docker-disk` runs as root without
capabilities. The pod gets no service-account token.

The released chart's image defaults name the images its release built, by digest
(`server.image.digest`, `api.image.digest`). Setting another `repository` or `tag` keeps that digest, which then
wins: set the matching `digest` too, or `""` to pull by tag.

## The volumes

The server has two volumes, each configured on its own under `persistence`:

| Volume | Holds | Mounted at | Claim the chart creates |
|---|---|---|---|
| `persistence.config` | Claude Code's state: the sign-in, settings, `.claude.json`, MCP servers, plugins | `/home/claude/.claude`, in the server and the API | `<full name>-config`, 10Gi |
| `persistence.workspace` | the rest of the home: the code in `~/workspace`, dotfiles, tools and caches; the folders of `~/.claude` that grow (`projects`, with the sessions' history, `file-history`, `uploads`, `child-logs`, `telemetry`); the server's `/tmp`, emptied at each start | `/home/claude`, those folders, and `/tmp`, in the server only; the home and `/tmp` in the Docker sidecar too | `<full name>-workspace`, 20Gi |

On the workspace volume, the history and `/tmp` are in the folder `.klaude`, which the server also sees as `~/.klaude`.
**Never delete `~/.klaude`**: that deletes every session's history, and neither `/tmp` nor Claude Code works again until the
pod is replaced. To free space, delete what is in `/tmp`, or single files in `~/.claude/projects`.

So code, caches and history that fill their volume cannot break the sign-in. Claude Code deletes session transcripts older
than its `cleanupPeriodDays` setting (30 days by default). Size the workspace volume for the clones, each open session's
checkout with what its setup installs, and what is kept of ended ones. New sessions are refused while less than
`server.minFreeSpace` is free.

That check sees the free space of the file system that the volume is on. An `emptyDir`, a local-path volume and some network
volumes show the whole disk's: the check then protects nothing, and your `size` may not be enforced either. With
`persistence.workspace.enabled: false` it is worse: the kubelet evicts the pod when the volume grows over its `size`, and the
code on it is lost.

The pod also uses `emptyDir` volumes. Those in memory are small: the server's `/run/klaude` (64Mi), `/run/klaude-setup`
(1Mi), where the API tells the server that a sign-in ended, and with Docker its socket (1Mi). Those on the node's disk are
Claude Code's binary (at most 1Gi), the API's `/tmp` (64Mi), and Docker's data when `docker.storage.kind` is `emptyDir`
(`docker.storage.size`). If you set `ephemeral-storage` limits, or your cluster sets them for you, they must count these:
the kubelet evicts a pod that uses more than its containers' limits together. Docker's `emptyDir` is the large one, and
other pods of the node live off the same disk. So the `docker` container requests `docker.storage.size` as
`ephemeral-storage`, and the pod only goes to a node that has it. Your own `ephemeral-storage` in `docker.resources`
replaces that.

Both volumes attach to the one pod, so on ReadWriteOnce storage they must be attachable on the same node: the
chart's own claims bind together on a `WaitForFirstConsumer` StorageClass, but two `existingClaim`s already bound
in different zones or on different nodes (local-path, zonal block storage) leave the pod Pending.

Each volume is a PVC, kept when the release is uninstalled: the chart's own (`<full name>-config` or
`<full name>-workspace`), or yours, named by `existingClaim`. Installing a release of the same name in the same
namespace again adopts the chart's claims (Helm 3.2 or later). Another release name, or a changed `nameOverride` or
`fullnameOverride`, names new, empty claims: set each `existingClaim` to the old one to keep it. With
`enabled: false` a volume is an `emptyDir` of `size` instead, gone with the pod: without the config volume every
new pod starts signed out. The chart refuses an `existingClaim` on a volume with `enabled: false`.

A volume's `storageClass` and `accessModes` are fixed once the chart has created its PVC (Kubernetes cannot change
them), and its `size` can only grow, on a StorageClass that allows expansion; a `helm upgrade` that changes them
otherwise fails. To move a volume, copy it to a new claim and set its `existingClaim`.

### Upgrading to this version

This is for a chart that still had `server.workspaceDir`. The upgrade keeps the two claims and the sign-in.

1. **Push your work**, or at least commit it. Running sessions end.
2. **Replace the removed values.** The chart refuses them:

   | Removed | Use |
   |---|---|
   | `server.sessionNamePrefix` | `name`. The default is now `klaude`, no longer the release's full name |
   | `server.hostnamePrefix` | `name`, for example `claude-{version}` |
   | `server.workspaceDir` | Nothing: the code is always in `~/workspace` |
   | `server.tmpSize` | Nothing: `/tmp` is on the workspace volume. Raise `persistence.workspace.size` if you need to |

   `server.extraEnv` now also refuses names that start with `KLAUDE_`.
3. **List your `repositories`.** Without any, sessions share `~/workspace`, as before.
4. **Upgrade with your values file:**

   ```sh
   helm upgrade klaude oci://ghcr.io/mcurcio/charts/klaude --version <version> -n klaude -f values.yaml
   ```

   `--reuse-values` does not work across this version: it carries the old chart's defaults along, the removed keys among
   them, and the chart refuses them. Without a values file, use `--reset-then-reuse-values` (Helm 3.14 or later).
5. **Look at the old files:**
   - The workspace volume is now mounted as the whole home. What was in the workspace directory appears as `~/<folder>`,
     where no session works, and takes up space. Delete it once you have what you need, or move it to `~/workspace`. To
     start empty instead, set `persistence.workspace.existingClaim` to a new claim.
   - Of the config volume, only `.claude` is mounted. Dotfiles beside it (`~/.gitconfig`, tool caches) and the old session
     transcripts stay on the volume, but the pod no longer sees them.

### Upgrading from 0.1

Chart 0.1 had one volume, `persistence.existingClaim`, `size`, `storageClass` and `accessModes`, for a single
home claim (`<full name>-home`). The chart now refuses those keys, naming the two volumes that replaced them. A
`helm upgrade` from 0.1 no longer mounts `<full name>-home` (Helm keeps it, as it keeps every claim the chart
made) and the new pod starts signed out with an empty workspace on two new claims. To keep the old data, before
the upgrade (or with the pod scaled to zero after it), copy from the old claim, keeping uid 10001 as the owner:

- `.claude` to the config volume, as `.claude`, with the old `.claude.json` from beside it moved into it
  (Claude Code now reads it there);
- the workspace directory and the dotfiles you need to the workspace volume, the former as `workspace`.

Then delete `<full name>-home`: nothing mounts it, and it keeps its storage until you do.

## Signing in

Signing in is the only setup step. The sign-in routes are off by default, so sign in once from a terminal:

```sh
kubectl exec -it deploy/<release name> -n <namespace> -c server -- claude auth login
```

The server then starts Remote Control by itself and should show up in the Claude apps; if it does not, the server
container's log says why.

**Signing in also turns on Remote Control for this server.** klaude answers Claude Code's own "Enable Remote
Control?" and workspace-trust questions for you, so there is no second confirmation: the claude.ai account that
approves the link can, from the Claude apps, run Claude Code on this server with everything it can reach (its code,
its git token, its MCP servers' keys).

**Warning.** With `api.signIn.enabled: true` the API serves a sign-in page, starts a sign-in on request and returns its link.
Whoever approves that link, with their own claude.ai account, then controls this server. Enable
the routes only behind your own authentication: an authenticating proxy in front of the Service, with `networkPolicy.apiFrom` admitting only
that proxy (and its public host name in `api.allowedHosts` when it passes that on as `Host`; so too a ClusterIP, LoadBalancer IP, Ingress or Gateway name that clients use). A NetworkPolicy is only enforced when the cluster's network plugin supports NetworkPolicy.

On that page, "Sign in" opens Claude's page in a new tab; approve there and paste the code it shows back. Set
`api.signIn.email` (or `api.signIn.emailSecret`) to find your address already filled in on Claude's page. It is a
convenience, not a restriction: any claude.ai account can still approve. Claude's own page sends any sign-in
email, never klaude or Claude Code, and the code always has to be pasted.

## Outbound traffic

The pod may reach everything until you set `networkPolicy.egress`. It takes the rules of a Kubernetes NetworkPolicy, which
match addresses, never host names. This example allows the cluster's DNS, and HTTPS to the internet but not to private
networks:

```yaml
networkPolicy:
  egress:
    - to:
        - namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: kube-system } }
          podSelector: { matchLabels: { k8s-app: kube-dns } }
      ports:
        - { protocol: UDP, port: 53 }
        - { protocol: TCP, port: 53 }
    - to:
        - ipBlock:
            cidr: 0.0.0.0/0
            except: [10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, 100.64.0.0/10]
      ports:
        - { protocol: TCP, port: 443 }
```

Adapt both rules to your cluster:

- The first names the DNS pods by the labels most clusters give them. A DNS cache on the node (NodeLocal DNSCache) has an
  address instead, and needs an `ipBlock` for it. Do not leave the `to` out: a session could then send what it can read to
  any host that listens on port 53.
- `except` must cover your cluster's own pod, service and node ranges. If one of them is not in the list, add it: what
  listens there on port 443 is reachable otherwise.

An MCP server, a git host or a proxy on a private address then needs a rule of its own; so does git over SSH (port 22),
and the collector of `telemetry.otlp.endpoint` (in `telemetry.export: prometheus` the pod sends its metrics nowhere:
Prometheus scrapes them). Containers that Docker runs are in the pod's network, under the same rules.
Your network plugin must support egress rules: without that, they do nothing. klaude's tests check the rendered policy, not a plugin.

To allow single hosts, filter by name in your network plugin or a proxy. These are the hosts, taken from each project's
documentation or seen in a test. **It is not a complete list**:

| Need | Hosts |
|---|---|
| Always | `api.anthropic.com`, `platform.claude.com`, `claude.ai`, `downloads.claude.ai` (or your `claudeCode.downloadBaseUrl`) |
| claude.ai connectors | `mcp-proxy.anthropic.com` |
| Artifacts | `*.frame.claudeusercontent.com` |
| Claude Code's look-ups in its own documentation | `code.claude.com`, `claude.com` |
| Plugins | `github.com`, `raw.githubusercontent.com`, `registry.npmjs.org`, `storage.googleapis.com` |
| GitHub, `gh`, git-lfs | `github.com`, `api.github.com`, `uploads.github.com`, `codeload.github.com`, `raw.githubusercontent.com`, `objects.githubusercontent.com`, `release-assets.githubusercontent.com`, `github-cloud.githubusercontent.com` |
| `nvm install`; npm packages that compile | `nodejs.org` |
| `uv python install` | `releases.astral.sh` (seen with uv 0.13.14), `github.com`, `release-assets.githubusercontent.com` |
| npm packages | `registry.npmjs.org` |
| Python packages | `pypi.org`, `files.pythonhosted.org` |
| Go modules | `proxy.golang.org`, `sum.golang.org` |
| Rust crates | `index.crates.io`, `static.crates.io` |
| Docker Hub | `registry-1.docker.io`, `auth.docker.io`, `production.cloudfront.docker.com` (on Docker's allowlist, and seen in a test); `production.cloudflare.docker.com`, its other download host, may still be used |
| GitHub's container registry | `ghcr.io`, `pkg-containers.githubusercontent.com` |
| Safe to block: Claude Code's telemetry | `http-intake.logs.us5.datadoghq.com`, `browser-intake-us5-datadoghq.com` |

The pages of the sign-in open in your browser, not in the pod. Block the telemetry hosts rather than set
`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, which also turns Remote Control off and which the chart refuses.

## Values

| Key | Type | Default | Meaning |
|---|---|---|---|
| `nameOverride` | string | `""` | Replaces the chart name in resource names. |
| `fullnameOverride` | string | `""` | Replaces the whole resource name prefix. |
| `name` | string | `klaude` | The server's name: the pod's hostname, which is the machine name Remote Control shows. A template: `{version}` (Claude Code's), `{release}` and `{namespace}` are filled in, dots as dashes; other placeholders are refused. The result must be a DNS label. |
| `runtimeClassName` | string | `""` | The pod's RuntimeClass, for example a VM-isolated runtime's. Empty uses the cluster's default. |
| `repositories` | list | `[]` | The repositories the sessions work on: `[{url, name, setup}]`. `url` is https, without credentials. `name` defaults to the URL's last part without `.git`, and must be a unique folder name. `setup` replaces the default `setup`; `""` means none. |
| `setup` | string | `""` | A bash script for the repositories without a `setup` of their own. It runs in each new session folder before the first message, for at most 30 minutes. |
| `clusterDomain` | string | `cluster.local` | The cluster's DNS domain, for the Service's fully qualified name (`<service>.<namespace>.svc.<clusterDomain>`), which the API answers for. |
| `claudeCode.version` | string | `"2.1.332"` | The Claude Code release (X.Y.Z) the install step downloads; the default is the version this klaude release was tested with. |
| `claudeCode.sha256.amd64` | string | the default version's | SHA-256 of the linux-x64 binary (from `<downloadBaseUrl>/<version>/manifest.json`). |
| `claudeCode.sha256.arm64` | string | the default version's | SHA-256 of the linux-arm64 binary; only the running node's checksum is required. |
| `claudeCode.downloadBaseUrl` | string | `https://downloads.claude.ai/claude-code-releases` | The release site, no trailing slash. |
| `server.image.repository` | string | `ghcr.io/mcurcio/klaude-server` | The server image (also runs the install step). |
| `server.image.tag` | string | `""` (the chart's appVersion) | The image tag. |
| `server.image.digest` | string | the release's image | `sha256:<64 hex>`; when set the image is pulled by digest. `""` pulls by tag. |
| `server.image.pullPolicy` | string | `IfNotPresent` | `Always`, `IfNotPresent` or `Never`. |
| `server.sessionsPerRepository` | integer | `4` | The sessions open at once in each repository; 1 to 32. An idle one counts until it is archived. Not used without `repositories`. |
| `server.minFreeSpace` | quantity | `2Gi` | With less than this free on the workspace volume, new sessions in the repositories are refused. A whole number and `Mi`, `Gi` or `Ti`, less than `persistence.workspace.size`. Not every volume shows its own free space: see [The volumes](#the-volumes). |
| `server.extraEnv` | list of EnvVar | `[]` | Extra environment for the server, e.g. keys an MCP server's headers reference. `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` and `DISABLE_GROWTHBOOK` are refused: each disables Remote Control. So are names that start with `KLAUDE_`, and names the chart sets itself. |
| `server.resources` | ResourceRequirements | requests 250m CPU, 1Gi memory; limits 2 CPU, 4Gi memory | For all servers and sessions together: see [how much memory](../../README.md#limits). |
| `docker.enabled` | boolean | `false` | Docker for the sessions, in a **privileged** sidecar. Read the [warning](../../README.md#docker) first. |
| `docker.acceptPrivileged` | boolean | `false` | Must be `true` with `docker.enabled`, whatever the RuntimeClass: you accept that, on a runtime that shares the node's kernel, anyone who can use a session can take over the node. |
| `docker.image.repository` | string | `docker` | The official Docker image. |
| `docker.image.tag` | string | `29.10.2-dind` | Keep the version that of the `docker` command in the server image. |
| `docker.image.digest` | string | that tag's | As `server.image.digest`. |
| `docker.image.pullPolicy` | string | `IfNotPresent` | `Always`, `IfNotPresent` or `Never`. |
| `docker.storage.kind` | string | `emptyDir` | Where Docker keeps images, containers and its volumes. `emptyDir`: the node's disk, of which the pod requests `size`; the kubelet evicts the pod when it grows over that. `ephemeral`: a volume of its own, made and deleted with the pod. |
| `docker.storage.size` | quantity | `20Gi` | The size of either. |
| `docker.storage.storageClass` | string | `""` | `ephemeral` only. Empty uses the cluster's default. |
| `docker.storage.volumeMode` | string | `Filesystem` | `ephemeral` only. `Filesystem`, or `Block`: the pod formats the raw volume itself, for runtimes whose shared file system Docker's overlayfs refuses. |
| `docker.resources` | ResourceRequirements | requests 250m CPU, 512Mi memory; limit 4Gi memory | For Docker and everything that runs in it, together. With `docker.storage.kind: emptyDir`, the chart adds a request for `ephemeral-storage` of `docker.storage.size`, unless you set one or a limit. |
| `git.authorName` | string | `""` | Commit name (`GIT_AUTHOR_NAME`, `GIT_COMMITTER_NAME`); unset when empty. |
| `git.authorEmail` | string | `""` | Commit email (`GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_EMAIL`); unset when empty. |
| `git.tokenSecret.name` | string | `""` | A Secret holding a GitHub token, given to the server as `GH_TOKEN` and `GITHUB_TOKEN`, with a git credential helper for `https://github.com`. Unset when empty. |
| `git.tokenSecret.key` | string | `token` | The key in that Secret. |
| `mcpServers` | map | `{}` | HTTP MCP servers registered at user scope on every start: `<name>: {url, headers}`. Names use `A-Z a-z 0-9 _ -`. Header values may hold `${VAR}` references, expanded by Claude Code from the server's environment when it connects. An entry Claude Code refuses stops the server container, its log naming the entry. |
| `api.image.repository` | string | `ghcr.io/mcurcio/klaude-api` | The control API image. |
| `api.image.tag` | string | `""` (the chart's appVersion) | The image tag. |
| `api.image.digest` | string | the release's image | `sha256:<64 hex>`; when set the image is pulled by digest. `""` pulls by tag. |
| `api.image.pullPolicy` | string | `IfNotPresent` | `Always`, `IfNotPresent` or `Never`. |
| `api.port` | integer | `8080` | Health, status and (when enabled) the sign-in routes; the Service sends `service.port` here. |
| `api.allowedHosts` | list of string | `[]` | Every other `Host` the API answers: DNS names (lower case) or IP addresses, no port (any port is accepted). List every name or address a client uses in its URL to reach the API: the Service's ClusterIP, a LoadBalancer Service's IP or host name, and the host name of an Ingress, a Gateway (HTTPRoute) or your authenticating proxy that passes it on as `Host`. The API always answers `localhost`, loopback addresses, the pod's own IPs and the Service's names `<service>`, `<service>.<namespace>.svc` and `<service>.<namespace>.svc.<clusterDomain>` (never `<service>.<namespace>`, which with a namespace such as `ai` or `dev` is a registrable internet name); any other `Host` gets 421 `bad_host`, a DNS-rebinding defence ([docs/api.md](../../docs/api.md#the-host-header)). |
| `api.signIn.enabled` | boolean | `false` | The sign-in page and the routes that start a sign-in. See the warning above. |
| `api.signIn.email` | string | `""` | The address Claude's login page is pre-filled with (`claude auth login --email`). It does not restrict who can sign in, and Claude Code cannot send the email itself. One address, not starting with `-`. Used only while `api.signIn.enabled`. |
| `api.signIn.emailSecret.name` | string | `""` | A Secret holding that address, instead of `api.signIn.email` (setting both is refused). Its value must be the address alone, without a line break. Unset when empty. |
| `api.signIn.emailSecret.key` | string | `email` | The key in that Secret. |
| `api.resources` | ResourceRequirements | requests 50m CPU, 128Mi memory; limit 1Gi memory | The API container's resources (a sign-in runs Claude Code inside it). |
| `install.resources` | ResourceRequirements | requests 50m CPU, 64Mi memory; limit 256Mi memory | The resources of the init containers: the install step, and those that prepare the volumes. |
| `metrics.port` | integer | `9090` | The API's Prometheus metrics, on their own port ([docs/api.md](../../docs/api.md#metrics-get-metrics-on-the-metrics-port) lists them). |
| `metrics.podMonitor.enabled` | boolean | `false` | Renders a Prometheus Operator PodMonitor (needs its CRD); with `telemetry.export: prometheus` it scrapes the collector's port too. With `networkPolicy.enabled`, also admit your Prometheus in `networkPolicy.metricsFrom`, or the scrape is dropped. |
| `metrics.podMonitor.interval` | string | `""` | The scrape interval; empty uses Prometheus' own. |
| `metrics.podMonitor.labels` | map | `{}` | Extra labels on the PodMonitor, e.g. for your Prometheus' selector. |
| `telemetry.enabled` | boolean | `false` | Claude Code's own usage telemetry over OpenTelemetry (`CLAUDE_CODE_ENABLE_TELEMETRY=1`), from every server and session. See [Usage telemetry](../../README.md#usage-telemetry). In `otlp` mode with `networkPolicy.egress` set, admit the collector there. |
| `telemetry.export` | string | `otlp` | Where it goes. `otlp`: out of the pod to `telemetry.otlp.endpoint`. `prometheus`: metrics alone, to the collector sidecar in the pod, which keeps only `claude_code.*` metrics, deletes `user.*`, `enduser.*` and `organization.id`, and serves them on `telemetry.prometheus.port` for Prometheus to scrape; no egress needed. With `prometheus`, set `telemetry.logs: false`: `logs`, `traces`, `metrics: false`, `telemetry.otlp.endpoint` and `telemetry.otlp.headersSecret.name` are refused. |
| `telemetry.otlp.endpoint` | string | `""` | The collector's OTLP endpoint, `http://` or `https://` (`OTEL_EXPORTER_OTLP_ENDPOINT`). Required in `otlp` mode, refused in `prometheus` mode. |
| `telemetry.otlp.protocol` | string | `http/protobuf` | `grpc`, `http/protobuf` or `http/json` (`OTEL_EXPORTER_OTLP_PROTOCOL`). Not used in `prometheus` mode. |
| `telemetry.otlp.headersSecret.name` | string | `""` | A Secret holding the exporter's headers, e.g. `Authorization=Bearer <token>` (`OTEL_EXPORTER_OTLP_HEADERS`). Unset when empty; refused in `prometheus` mode. |
| `telemetry.otlp.headersSecret.key` | string | `headers` | The key in that Secret. |
| `telemetry.metrics` | boolean | `true` | Metrics such as `claude_code.token.usage` and `claude_code.cost.usage` (`OTEL_METRICS_EXPORTER`: `otlp`, else `none`). Must stay `true` in `prometheus` mode. |
| `telemetry.logs` | boolean | `true` | Events such as `claude_code.api_request` (`OTEL_LOGS_EXPORTER`: `otlp`, else `none`). Must be `false` in `prometheus` mode. |
| `telemetry.traces` | boolean | `false` | Spans, through Claude Code's beta enhanced telemetry (`CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1`, `OTEL_TRACES_EXPORTER=otlp`). Refused in `prometheus` mode. |
| `telemetry.acceptContent` | boolean | `false` | Must be `true` for any of `telemetry.content`: you accept that whoever reads the collector reads that content. |
| `telemetry.content.prompts` | boolean | `false` | The prompts' text in the events (`OTEL_LOG_USER_PROMPTS`; `0` when off). |
| `telemetry.content.responses` | boolean | `false` | Claude's answers in the events (`OTEL_LOG_ASSISTANT_RESPONSES`; `0` when off). |
| `telemetry.content.toolDetails` | boolean | `false` | Tool arguments in the events, Bash commands included (`OTEL_LOG_TOOL_DETAILS`; `0` when off). |
| `telemetry.resourceAttributes` | map | `{}` | Extra resource attributes on everything exported, after klaude's own: `service.name=klaude`, `k8s.namespace.name`, `k8s.pod.name`, `klaude.release` and, per repository, `klaude.repository` (those keys are refused). Keys and values use letters, digits and `. _ ~ : / @ + -`. In `prometheus` mode each is a label of every series (dots as underscores). |
| `telemetry.prometheus.port` | integer | `9464` | `prometheus` mode: the collector's Prometheus endpoint (`/metrics`), on every interface of the pod, admitted from `networkPolicy.metricsFrom`. 1024 or above; not `api.port`, `metrics.port` or 4318 (the collector's OTLP receiver, on loopback). Not on the Service. |
| `telemetry.collector.image.repository` | string | `otel/opentelemetry-collector-contrib` | `prometheus` mode: the upstream OpenTelemetry Collector, contrib distribution. |
| `telemetry.collector.image.tag` | string | `"0.167.0"` | The collector's release. |
| `telemetry.collector.image.digest` | string | that tag's | As `server.image.digest`; the multi-architecture index. |
| `telemetry.collector.image.pullPolicy` | string | `IfNotPresent` | `Always`, `IfNotPresent` or `Never`. |
| `telemetry.collector.resources` | ResourceRequirements | requests 50m CPU, 256Mi memory; limit 256Mi memory | The collector's resources. Its memory is mostly its own program's pages. Under a VM-isolated runtime it adds to the pod's VM; it starts first, so where the runtime resizes the VM in start order keep its limit at most `install.resources`'. |
| `service.type` | string | `ClusterIP` | `ClusterIP`, `NodePort` or `LoadBalancer`. |
| `service.port` | integer | `80` | The Service port (to the API). |
| `persistence.config.enabled` | boolean | `true` | Claude Code's state, with the sign-in, on a PVC; `false`: an `emptyDir`, signed out on every new pod. See [The volumes](#the-volumes). |
| `persistence.config.existingClaim` | string | `""` | Mount this existing PVC; the chart then creates none. Refused when `enabled` is `false`. |
| `persistence.config.size` | quantity | `10Gi` | Otherwise the size of the PVC the chart creates (kept on uninstall); can only grow after install. The `emptyDir`'s size cap when not enabled. |
| `persistence.config.storageClass` | string | `""` | Empty uses the cluster's default StorageClass. Fixed at install. |
| `persistence.config.accessModes` | list | `[ReadWriteOnce]` | The created PVC's access modes. Fixed at install. |
| `persistence.workspace.enabled` | boolean | `true` | The rest of the home, with the code, on a PVC; `false`: an `emptyDir`, empty on every new pod, unpushed work included. |
| `persistence.workspace.existingClaim` | string | `""` | As `persistence.config.existingClaim`. |
| `persistence.workspace.size` | quantity | `20Gi` | As `persistence.config.size`. |
| `persistence.workspace.storageClass` | string | `""` | As `persistence.config.storageClass`. |
| `persistence.workspace.accessModes` | list | `[ReadWriteOnce]` | As `persistence.config.accessModes`. |
| `networkPolicy.enabled` | boolean | `true` | A NetworkPolicy for the pod. |
| `networkPolicy.apiFrom` | list of NetworkPolicyPeer | `[]` | Peers admitted to the API port, e.g. your authenticating proxy. |
| `networkPolicy.metricsFrom` | list of NetworkPolicyPeer | `[]` | Peers admitted to the metrics port, and in `telemetry.export: prometheus` to `telemetry.prometheus.port`, e.g. your Prometheus. With both lists empty, nothing reaches the pod. |
| `networkPolicy.egress` | list of NetworkPolicyEgressRule | `[]` | What the pod may reach: only what these rules name, or everything when empty. Refused while `networkPolicy.enabled` is `false`. See [Outbound traffic](#outbound-traffic). |
| `deploymentAnnotations` | map | `{}` | Annotations on the Deployment, e.g. a reloader's, so a rotated Secret rolls the pod. |
| `podAnnotations` | map | `{}` | Annotations on the pod. |
| `podLabels` | map | `{}` | Extra labels on the pod. The selector labels (`app.kubernetes.io/name`, `app.kubernetes.io/instance`) are refused. |
| `nodeSelector` | map | `{}` | The pod's node selector. |
| `tolerations` | list | `[]` | The pod's tolerations. |
| `affinity` | Affinity | `{}` | The pod's affinity, e.g. to keep it in the zone of a zonal volume. |
| `priorityClassName` | string | `""` | The pod's PriorityClass. |
| `imagePullSecrets` | list | `[]` | `[{name: ...}]` Secrets for pulling the images. |

The chart renders no Ingress, HTTPRoute or Gateway and no alert rules: how the API is reached, and which
alerts page, are the installer's choices.
