# klaude Helm chart

Runs Claude Code's Remote Control server on Kubernetes, with a small control API beside it that reports
whether the server is signed in (and, when you enable it, serves a sign-in page).

```sh
helm install klaude oci://ghcr.io/mcurcio/charts/klaude --version <version>
```

Every value is optional: the defaults work for a plain `helm install`. `values.schema.json` checks every key
and refuses unknown ones.

## The pod

One pod (a Deployment with one replica, recreated on change, since Claude Code's state has one writer) runs, in
order:

1. **install** (init container, server image): downloads the pinned Claude Code release for the node's
   architecture from `claudeCode.downloadBaseUrl`, checks its SHA-256 against `claudeCode.sha256` and places it
   on a pod-local volume at `/opt/klaude/claude`. No klaude image contains Claude Code: its licence grants no
   right to redistribute it, so every pod start downloads it.
2. **api** (native sidecar, API image): health, setup status and metrics. The pod is Ready when the API
   serves, signed in or not: whether the server is signed in is the API's status (`/api/v1/status`) and the
   `klaude_setup_ready` metric, never readiness. The Service publishes the pod's address even while the pod is
   not Ready (`publishNotReadyAddresses`), so the API stays reachable while the server container restarts. It
   mounts the config volume, the home (never the workspace), read-only unless the sign-in routes are on.
3. **server** (server image): prepares the home, waits until Claude Code is signed in, then runs
   `claude remote-control` in the workspace, with nothing more to answer. It has no probes: it
   exits on a connection it cannot restore and the kubelet restarts it. It mounts the Claude Code binary read-only.

All three run as UID/GID 10001 without privilege escalation and with every capability dropped; install and api
have read-only root filesystems. The pod gets no service-account token.

The released chart's image defaults name the images its release built, by digest
(`server.image.digest`, `api.image.digest`). Setting another `repository` or `tag` keeps that digest, which then
wins: set the matching `digest` too, or `""` to pull by tag.

## The volumes

The server has two volumes, each configured on its own under `persistence`:

| Volume | Holds | Mounted at | Claim the chart creates |
|---|---|---|---|
| `persistence.config` | the home: Claude Code's state in `~/.claude` (the sign-in, settings, `.claude.json`, MCP servers, the sessions' history), and the sessions' dotfiles and tool caches | `/home/claude` in the server and the API | `<full name>-config`, 10Gi |
| `persistence.workspace` | the sessions' code | `/home/claude/<server.workspaceDir>`, inside the home, in the server only | `<full name>-workspace`, 20Gi |

The server sets `CLAUDE_CONFIG_DIR=/home/claude/.claude`, so Claude Code keeps `.claude.json` there too rather
than directly in the home. Claude Code deletes session transcripts older than its `cleanupPeriodDays` setting
(30 days by default); tool caches (`~/.cache`, `~/.npm` and the like) are what else grows the config volume.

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

### Upgrading from 0.1

Chart 0.1 had one volume, `persistence.existingClaim`, `size`, `storageClass` and `accessModes`, for a single
home claim (`<full name>-home`). The chart now refuses those keys, naming the two volumes that replaced them. A
`helm upgrade` from 0.1 no longer mounts `<full name>-home` (Helm keeps it, as it keeps every claim the chart
made) and the new pod starts signed out with an empty workspace on two new claims. To keep the old data, before
the upgrade (or with the pod scaled to zero after it), copy from the old claim:

- everything but the workspace directory into the config volume, with `~/.claude.json` moved to
  `~/.claude/.claude.json` (Claude Code now reads it there);
- the workspace directory's content into the workspace volume.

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

## Values

| Key | Type | Default | Meaning |
|---|---|---|---|
| `nameOverride` | string | `""` | Replaces the chart name in resource names. |
| `fullnameOverride` | string | `""` | Replaces the whole resource name prefix. |
| `clusterDomain` | string | `cluster.local` | The cluster's DNS domain, for the Service's fully qualified name (`<service>.<namespace>.svc.<clusterDomain>`), which the API answers for. |
| `claudeCode.version` | string | `"2.1.332"` | The Claude Code release (X.Y.Z) the install step downloads; the default is the version this klaude release was tested with. |
| `claudeCode.sha256.amd64` | string | the default version's | SHA-256 of the linux-x64 binary (from `<downloadBaseUrl>/<version>/manifest.json`). |
| `claudeCode.sha256.arm64` | string | the default version's | SHA-256 of the linux-arm64 binary; only the running node's checksum is required. |
| `claudeCode.downloadBaseUrl` | string | `https://downloads.claude.ai/claude-code-releases` | The release site, no trailing slash. |
| `server.image.repository` | string | `ghcr.io/mcurcio/klaude-server` | The server image (also runs the install step). |
| `server.image.tag` | string | `""` (the chart's appVersion) | The image tag. |
| `server.image.digest` | string | the release's image | `sha256:<64 hex>`; when set the image is pulled by digest. `""` pulls by tag. |
| `server.image.pullPolicy` | string | `IfNotPresent` | `Always`, `IfNotPresent` or `Never`. |
| `server.sessionNamePrefix` | string | `""` (the release's full name) | The name Remote Control sessions carry (`<prefix>-...`). |
| `server.hostnamePrefix` | string | `""` (the pod name) | When set, the pod's hostname is `<prefix>-<version, dots as dashes>`, e.g. `claude-2-1-332`. A DNS label. |
| `server.workspaceDir` | string | `workspace` | The sessions' working directory, relative to the home (`/home/claude`): where the workspace volume is mounted; the server declares it trusted. |
| `server.extraEnv` | list of EnvVar | `[]` | Extra environment for the server, e.g. keys an MCP server's headers reference. `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` and `DISABLE_GROWTHBOOK` are refused: each disables Remote Control. |
| `server.tmpSize` | quantity | `8Gi` | The size cap of the server's `/tmp` (an emptyDir). |
| `server.resources` | ResourceRequirements | requests 250m CPU, 1Gi memory, 4Gi ephemeral storage; limits 2 CPU, 4Gi memory, 10Gi ephemeral storage | The server container's resources. |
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
| `install.resources` | ResourceRequirements | requests 50m CPU, 64Mi memory; limit 256Mi memory | The install step's resources. |
| `metrics.port` | integer | `9090` | The API's Prometheus metrics, on their own port: `klaude_setup_ready{next_step}` and `klaude_setup_check_success`. |
| `metrics.podMonitor.enabled` | boolean | `false` | Renders a Prometheus Operator PodMonitor (needs its CRD). With `networkPolicy.enabled`, also admit your Prometheus in `networkPolicy.metricsFrom`, or the scrape is dropped. |
| `metrics.podMonitor.interval` | string | `""` | The scrape interval; empty uses Prometheus' own. |
| `metrics.podMonitor.labels` | map | `{}` | Extra labels on the PodMonitor, e.g. for your Prometheus' selector. |
| `service.type` | string | `ClusterIP` | `ClusterIP`, `NodePort` or `LoadBalancer`. |
| `service.port` | integer | `80` | The Service port (to the API). |
| `persistence.config.enabled` | boolean | `true` | The home, with Claude Code's state, on a PVC; `false`: an `emptyDir`, signed out on every new pod. See [The volumes](#the-volumes). |
| `persistence.config.existingClaim` | string | `""` | Mount this existing PVC; the chart then creates none. Refused when `enabled` is `false`. |
| `persistence.config.size` | quantity | `10Gi` | Otherwise the size of the PVC the chart creates (kept on uninstall); can only grow after install. The `emptyDir`'s size cap when not enabled. |
| `persistence.config.storageClass` | string | `""` | Empty uses the cluster's default StorageClass. Fixed at install. |
| `persistence.config.accessModes` | list | `[ReadWriteOnce]` | The created PVC's access modes. Fixed at install. |
| `persistence.workspace.enabled` | boolean | `true` | The sessions' code on a PVC; `false`: an `emptyDir`, empty on every new pod. |
| `persistence.workspace.existingClaim` | string | `""` | As `persistence.config.existingClaim`. |
| `persistence.workspace.size` | quantity | `20Gi` | As `persistence.config.size`. |
| `persistence.workspace.storageClass` | string | `""` | As `persistence.config.storageClass`. |
| `persistence.workspace.accessModes` | list | `[ReadWriteOnce]` | As `persistence.config.accessModes`. |
| `networkPolicy.enabled` | boolean | `true` | A NetworkPolicy for the pod's ingress (egress is not restricted). |
| `networkPolicy.apiFrom` | list of NetworkPolicyPeer | `[]` | Peers admitted to the API port, e.g. your authenticating proxy. |
| `networkPolicy.metricsFrom` | list of NetworkPolicyPeer | `[]` | Peers admitted to the metrics port, e.g. your Prometheus. With both lists empty, nothing reaches the pod. |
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
