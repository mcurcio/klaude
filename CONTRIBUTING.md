# Contributing

Thanks for helping. klaude is pre-release (`0.x`). The [README](README.md) says what it is and how to use it.
[docs/architecture.md](docs/architecture.md) says how it is built, why, and
[which file holds what](docs/architecture.md#where-to-find-it-in-the-code). [docs/api.md](docs/api.md) is the control API's
reference.

## Set up

- Python 3.13 under [uv](https://docs.astral.sh/uv/) (`.python-version`). Run `uv sync` to install the
  development tools. The control API itself uses the standard library only.
- Docker, for the image tests (`docker build --target server|api .`: one Dockerfile, two images).
- [Helm](https://helm.sh) 3, for the chart tests. [kind](https://kind.sigs.k8s.io) for the install test.
- Node 26 (`.nvmrc`) only for the release tooling; you do not need it to develop.

## Checks

CI runs all of these on every pull request and is the full gate. Run the ones for what you changed before you
push.

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -n auto tests/api                   # the control API, on the host: no Docker, no network
shellcheck images/server/*.sh charts/klaude/files/*.sh tests/server/*.sh tests/api/*.sh tests/chart/kind/*.sh .github/scripts/*.sh
actionlint                                        # the workflows (https://github.com/rhysd/actionlint)
```

Tests that need more than the host carry a pytest marker (`pyproject.toml`):

| Marker | Needs | Deselect with |
|---|---|---|
| `docker` | a Docker daemon: the test builds or runs klaude's images | `-m "not docker"` |
| `network` | the internet: the test downloads Claude Code from Anthropic's release site, or a tool's own versions | `-m "not network"` |

The images and their tests:

```bash
docker build --target server -t klaude-server:dev .
docker build --target api -t klaude-api:dev .
sh tests/server/smoke.sh klaude-server:dev
# docker, and network to download Claude Code; the real one runs against a fake API, without a sign-in:
KLAUDE_SERVER_IMAGE=klaude-server:dev KLAUDE_API_IMAGE=klaude-api:dev uv run pytest tests/server
sh tests/api/smoke.sh klaude-api:dev
# The API against the real Claude Code, signed out, no credentials: fetch it through the install step first.
bin=$(sh tests/server/fetch_claude.sh klaude-server:dev /path/to/scratch | tail -n 1)
sh tests/api/tracer.sh klaude-api:dev "$bin"
```

Claude Code is Anthropic's software and is not ours to redistribute: never commit it, add it to an image, or
upload it from CI. Tests download it into a scratch directory and use it there.

### The tests with the real Claude Code

`tests/server/test_tracer.py` runs the pinned Claude Code in the server image, as the pod does, against
`tests/server/fake_anthropic.py`: a stand-in for the part of Anthropic's API that Remote Control uses. Its model is
scripted: the test's message says which command Claude runs. The containers have no network and the login is made up.

- **Never use a real login in a test**, nor a real token, nor a copy of your own `~/.claude.json`.
- The protocol is undocumented and copied from what the pinned release sends. **A bump of Claude Code can break these tests**
  although nothing in klaude changed. Find out which it is: the fake may need the new request, or klaude may
  rely on something that changed.
- They cannot show what the Claude apps display.

### The tests with Docker

`tests/server/test_docker.py` runs the chart's `files/dockerd.sh` in the chart's pinned `docker:dind` image, as a privileged
container on your Docker daemon, with the volumes and the network shared as in the pod. Run it only where you accept a
privileged container. A VM-isolated runtime, and a kernel without user namespaces, are not covered.

The chart:

```bash
uv run pytest tests/chart                         # the rendered chart and the READMEs' examples (needs helm)
for values in charts/klaude/ci/*.yaml; do helm lint --strict charts/klaude -f "$values"; done
ct lint --config ct.yaml                          # chart-testing (https://github.com/helm/chart-testing)
```

CI also renders every `charts/klaude/ci/` values file through kubeconform, and, when the chart, the images or the
install script change, installs the chart on kind with both images built from the pull request
(`sh tests/chart/kind/install.sh <server-image> <api-image>`, against your current kind cluster) and upgrades a published
one to it (`upgrade.sh` beside it, with the same arguments).
A new chart value needs a row in the chart README's table, and every block marked `yaml` in the two READMEs must render: a test
holds both.

`Chart.yaml`'s `version` and `appVersion` stay `0.0.0`: the release packages the chart with its own version.

The release rules have their own tests (Node 26):

```bash
npm ci --ignore-scripts --no-audit --no-fund
node --test 'tests/release/*.test.mjs'
```

### The tools in the server image

Dependabot proposes new digests for the images the `Dockerfile` copies uv, Node and the Docker client from. Two things are
done by hand:

- **gh, bd and nvm.** Dependabot does not see them. For gh and bd, change the version in the URLs and take the checksums
  from the release's own checksum file. For nvm, change the commit and the version beside it:

  ```bash
  v=<gh version>; curl -fsSL "https://github.com/cli/cli/releases/download/v$v/gh_${v}_checksums.txt" | grep 'linux_a.*64.tar.gz'
  v=<bd version>; curl -fsSL "https://github.com/gastownhall/beads/releases/download/v$v/checksums.txt" | grep linux_a
  git ls-remote https://github.com/nvm-sh/nvm.git 'v<nvm version>^{}'
  ```
- **Docker.** The client (`docker:<version>-cli` in the `Dockerfile`) and the daemon (`docker.image` in the chart's
  `values.yaml`) move together: a chart test fails while they differ. Take the NOTICE files in the `tools` stage from the
  same versions (`docker compose version` names Compose's).

After any of these, also a bump by Dependabot, correct the versions in the README's [Tools](README.md#tools) table.

### The OpenTelemetry Collector

The chart's `telemetry.collector.image` (the sidecar of `telemetry.export: prometheus`) is pinned by tag and by the digest of
its multi-architecture index, and bumped by hand, as `docker.image` is. Take a stable release of
`otel/opentelemetry-collector-contrib` (not a `-nightly` tag) and its index digest, from the registry itself:

```bash
v=<collector version>
docker buildx imagetools inspect "otel/opentelemetry-collector-contrib:$v" --format '{{json .Manifest.Digest}}'
```

Set both in `values.yaml` and the chart README's row, and check that the collector still takes the chart's configuration (its
components change between releases):

```bash
helm template t charts/klaude -f charts/klaude/ci/telemetry-prometheus-values.yaml --show-only templates/telemetry-configmap.yaml \
  | uv run python -c 'import sys, yaml; print(yaml.safe_load(sys.stdin)["data"]["config.yaml"])' > /tmp/collector.yaml
docker run --rm -v /tmp/collector.yaml:/c.yaml "otel/opentelemetry-collector-contrib:$v" validate --config=/c.yaml
```

## Commits and pull requests

Commits follow [Conventional Commits](https://www.conventionalcommits.org). Pull requests are merged with a
**merge commit, which keeps every commit of the branch**, so the commits decide the release: the highest one below
wins, and the release notes list each. The pull request's title decides nothing. Tidy the branch's commits before the
merge, with one message per change worth a line in the notes.

| Commit type | Release |
|---|---|
| `feat:` | Minor |
| `fix:`, `perf:`, `build(deps):` | Patch |
| `feat!:`, `fix!:` or a `BREAKING CHANGE:` footer | Minor |
| `docs:`, `test:`, `refactor:`, `ci:`, `chore:`, `style:`, `build(deps-dev):`, `ci(deps):` | None |

A breaking change raises the minor version only while the project is on `0.x`: that rule
(`{"breaking": true, "release": "minor"}` in `.releaserc.json`) is deleted when the project goes 1.0.
`tests/release/release_rules.test.mjs` runs these rules through the plugins a release loads, in CI.

`build(deps)` is for what the images run: a base image bump (Dependabot uses that prefix), and a bump of the
chart's default Claude Code version (`claudeCode.version` with both checksums from the release's
`manifest.json`), titled for example `build(deps): Claude Code 2.1.400`. Both release a patch. Development
dependencies, the release tooling and GitHub Actions use `build(deps-dev)` and `ci(deps)`, which release nothing
(`.github/dependabot.yml`).

On a bump of Claude Code, recheck its `shutdownGraceMs` (30000 in 2.1.332) and keep `stop_limit` in
`images/server/entrypoint.sh` above it plus the requests that follow it (three of 10 seconds each and a 1.5-second
pointer wait in 2.1.332). `tests/server/test_install.py` reads the number from the release and fails when `stop_limit`
is below that worst case, or when it can no longer find the number. Recheck those requests too.

## Releases

Releases are automatic: on every merge to `main` that passes CI, [semantic-release](https://semantic-release.gitbook.io)
works out the version from the commits, tags the merged commit and publishes the GitHub Release with the release
notes. It commits nothing to `main`: there is no `CHANGELOG.md`, and the notes live only on the GitHub Release. The
same workflow run then builds both images for amd64 and arm64 from the tagged commit, pushes them to GHCR tagged
with the version, packages and pushes the chart with that version (its image defaults set to the two images it
just pushed, by digest), and lists all three, by digest, on the GitHub Release. Every push to `main` also publishes
the images tagged `sha-<short commit>`. The run ends by pulling all three without credentials, so a release nobody
else can install fails it.

No file carries the version: the tag and the release are the only places it lives. Never tag or
edit a version by hand. The `0.x` line starts from a seed tag, `v0.0.0`: with no version tag semantic-release
would cut 1.0.0, so when none exists the release job tags the root commit `v0.0.0` before semantic-release runs,
and the first `feat` releases 0.1.0.

### When a release run fails part-way

The publishing jobs take the version from the release tag on the commit, not from semantic-release's run, and
never push a version that already exists: they keep it and reuse its digest. So **re-run the failed run** (all
jobs, or only the failed ones). semantic-release finds the tag already there and releases nothing new; the
publishing jobs publish what is missing, create the GitHub Release if semantic-release failed before it, and
replace the release notes' artifact list. Re-run that run, not a later one: a later push to `main` does not
publish an earlier tag.

### Package visibility

GHCR makes a new package private. After the first release, the repository's owner makes the three packages
(`klaude-server`, `klaude-api` and `charts/klaude`) public, once, outside this repository, and re-runs the failed
run: until then its last step fails, as no one else could install the release.

### Publishing from a fork

The workflow publishes under the fork owner's GHCR namespace (`ghcr.io/<owner>/...`), and the chart it releases
defaults to those images. A chart taken from this repository's source rather than from a release still names
`ghcr.io/mcurcio/...`: set `server.image.repository` and `api.image.repository` to your own.

## Adding an API route

The routes are one table, `src/klaude_api/routes.py`; `Route` and the router are in `src/klaude_api/web.py`. A new
route:

- is a row in that table, under `/api/v1/` (a change that breaks a v1 caller is a new version prefix), mapping one
  HTTP shape onto one service or probe call; its rules live in the service, not the route;
- is documented in [docs/api.md](docs/api.md), with every status it answers;
- has tests through the real router (`tests/api/test_routes.py`) and, for a new service, its own;
- states, in its pull request and its docs, who may call it and why that is safe. The API has no authentication
  of its own: anything in the pod, and anything the NetworkPolicy and the installer's proxy admit, can call every
  route, and the cross-site guard only protects browsers. The sign-in routes are the example: off by default
  (`api.signIn.enabled`), documented as needing an authenticating proxy or a port-forward in front.
