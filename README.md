# klaude

Claude Code on Kubernetes. klaude runs [Claude Code](https://docs.claude.com/en/docs/claude-code/overview)'s
Remote Control server in a pod, so you can drive coding sessions on your cluster from the Claude apps. It ships:

- **the server image** (`ghcr.io/mcurcio/klaude-server`): the runtime for `claude remote-control` (git, tini, the
  start and ready scripts, and the install step that fetches Claude Code);
- **the control API image** (`ghcr.io/mcurcio/klaude-api`): a small sidecar that reports whether the server is
  signed in, as a status route and Prometheus metrics, and, when you turn it on
  (`api.signIn.enabled`), starts a sign-in and returns its link, with a page around it;
- **the Helm chart** (`oci://ghcr.io/mcurcio/charts/klaude`): the pod, its two volumes (Claude Code's state, and
  the code it works on), a Service and a NetworkPolicy.

One version names all three: a release `X.Y.Z` publishes both images at tag `X.Y.Z` and the chart at version
`X.Y.Z`, and the chart's image tags default to it.

> **Unofficial.** klaude is an independent project, not affiliated with or endorsed by Anthropic. Claude Code is
> Anthropic's software, used under Anthropic's own terms. No klaude image contains it: when the pod starts, it
> downloads the pinned Claude Code release from Anthropic's release site and checks its SHA-256 before running it.

## How the pod works

```
 install (init container)      api (native sidecar)               server
 ------------------------      --------------------               ------
 download Claude Code    --->  serve /healthz, status,      --->  wait until you have signed in,
 check its SHA-256             metrics (and the sign-in           then `claude remote-control`
 place it on a read-only       page, when enabled)                in the workspace
 shared volume
```

1. **install** downloads `claudeCode.version` for the node's architecture, checks it against
   `claudeCode.sha256`, and places it on a volume that both other containers mount read-only.
2. **api** starts as a native sidecar (Kubernetes 1.29 or later), so it runs for the pod's whole life.
3. **server** prepares the home (the workspace directory, git's credential helper), waits until you have signed in,
   registers the configured MCP servers, declares Remote Control enabled and the workspace trusted, and runs
   `claude remote-control`.

The pod is **Ready when the API answers**, signed in or not. Whether it is signed in, the only setup
step, is its own signal: the API's status route and the `klaude_setup_ready` metric. A fresh install is therefore Ready while signed out, and `helm install --wait` succeeds before anyone
signs in. While the server container restarts (it exits on a connection it cannot restore) the pod is briefly not
Ready; the Service publishes the pod's address anyway (`publishNotReadyAddresses`), so the API stays reachable
then too.

## Requirements

- Kubernetes 1.29 or later (the API runs as a native sidecar).
- Helm 3.8 or later (the chart is an OCI artifact).
- A default StorageClass, or existing claims for `persistence.config.existingClaim` and
  `persistence.workspace.existingClaim`.
- linux/amd64 or linux/arm64 nodes.
- Outbound HTTPS from the pod to `downloads.claude.ai` (the install step) and to Anthropic's services.

## Quickstart

```bash
helm install klaude oci://ghcr.io/mcurcio/charts/klaude --version <version> -n klaude --create-namespace
```

Pick `<version>` from the [releases](https://github.com/mcurcio/klaude/releases). The chart creates two volumes
on your default StorageClass, each configured on its own:

- **config** (`persistence.config`, 10 GiB): the home, `/home/claude`, with Claude Code's state in `~/.claude`
  (`CLAUDE_CONFIG_DIR`): the login, settings, `.claude.json`, MCP servers and the sessions' history; the sessions'
  dotfiles and tool caches live there too;
- **workspace** (`persistence.workspace`, 20 GiB): the code, at `~/workspace` (`server.workspaceDir`), inside the
  home.

Set a volume's `existingClaim` to use your own claim, or its `storageClass`, `size` and `accessModes`; see the
[chart's README](charts/klaude/README.md#the-volumes), which also says how to upgrade from chart 0.1's single
home volume.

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
the config volume and survives restarts. The server notices it and starts Remote Control by itself: it shows up in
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

## Enabling the sign-in page

With `api.signIn.enabled: true`, the API serves a page for signing in: click **Sign in**, approve on Claude's page,
which opens in a new tab, and paste the code it shows back into klaude's page, which submits it at once. If your
browser blocks the tab, use the link on the page. The code always has to be pasted: that is how `claude auth login`
finishes here.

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

Set `metrics.podMonitor.enabled: true` for a Prometheus Operator PodMonitor, and admit your Prometheus with
`networkPolicy.metricsFrom`. The chart ships no alert rules; an alert on "not set up" could read, for example:

```
max_over_time(klaude_setup_ready[15m]) == 0 or max_over_time(klaude_setup_check_success[15m]) == 0
```

The full HTTP reference is [docs/api.md](docs/api.md).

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
  version: "<claude code version>"
  sha256:
    amd64: <the linux-x64 checksum>
    arm64: <the linux-arm64 checksum>
```

The pod restarts with the new version on the next `helm upgrade`. Claude Code's own auto-updater is turned off:
the pinned, checked binary is the only one that runs. A klaude release's default moves only when a maintainer
bumps it by hand (no bot watches Claude Code's releases), so set the version yourself to take a newer one sooner.

## Security model

- **The trust boundary is the API.** The sessions can write the config volume, so the API trusts nothing on it:
  it runs from a read-only root filesystem, with an isolated Python interpreter, and reads that volume only as
  data. It never mounts the workspace. A sign-in link is shown only when it points at Anthropic's own sign-in
  hosts.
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
- Both containers run as UID/GID 10001 with no capabilities and no privilege escalation; the pod mounts no
  service-account token.
- Claude Code is downloaded at start and checked against `claudeCode.sha256`; on a mismatch the install step
  fails and the pod does not start.

Report a vulnerability as [SECURITY.md](SECURITY.md) says.

## Configuration

Every chart value, with its default, is in [charts/klaude/README.md](charts/klaude/README.md); the chart's
`values.schema.json` refuses unknown keys.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Licence

klaude is released under the [MIT licence](LICENSE). Claude Code is not part of klaude and is covered by
Anthropic's own terms: see Claude Code's
[legal and compliance page](https://code.claude.com/docs/en/legal-and-compliance).

The images are built on Debian-based Python images and add Debian packages (git, tini, inotify-tools, jq, curl),
each under its own licence; an image's `/usr/share/doc/<package>/copyright` files hold them, and Debian publishes
every package's source.
