# Contributing

Thanks for helping. klaude is pre-release (`0.x`). The [README](README.md) says what it is and how the pod works;
[docs/api.md](docs/api.md) is the control API's reference.

## Set up

- Python 3.13 under [uv](https://docs.astral.sh/uv/) (`.python-version`). Run `uv sync` to install the
  development tools. The control API itself uses the standard library only.
- Docker, for the image tests (`docker build --target server|api .`: one Dockerfile, two images).
- [Helm](https://helm.sh) 3, for the chart tests. [kind](https://kind.sigs.k8s.io) for the install test.
- Node 24 (`.nvmrc`) only for the release tooling; you do not need it to develop.

## Checks

CI runs all of these on every pull request and is the full gate. Run the ones for what you changed before you
push.

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -n auto tests/api                   # the control API, on the host: no Docker, no network
shellcheck images/server/*.sh tests/server/*.sh tests/api/*.sh tests/chart/kind/*.sh
actionlint                                        # the workflows (https://github.com/rhysd/actionlint)
```

Tests that need more than the host carry a pytest marker (`pyproject.toml`):

| Marker | Needs | Deselect with |
|---|---|---|
| `docker` | a Docker daemon: the test builds or runs klaude's images | `-m "not docker"` |
| `network` | the internet: the test downloads Claude Code from Anthropic's release site | `-m "not network"` |

The images and their tests:

```bash
docker build --target server -t klaude-server:dev .
docker build --target api -t klaude-api:dev .
sh tests/server/smoke.sh klaude-server:dev
KLAUDE_SERVER_IMAGE=klaude-server:dev uv run pytest tests/server      # docker, and network for the install step
sh tests/api/smoke.sh klaude-api:dev
# The API against the real Claude Code, signed out, no credentials: fetch it through the install step first.
bin=$(sh tests/server/fetch_claude.sh klaude-server:dev /path/to/scratch | tail -n 1)
sh tests/api/tracer.sh klaude-api:dev "$bin"
```

Claude Code is Anthropic's software and is not ours to redistribute: never commit it, add it to an image, or
upload it from CI. Tests download it into a scratch directory and use it there.

The chart:

```bash
uv run pytest tests/chart                         # helm template assertions (needs helm)
for values in charts/klaude/ci/*.yaml; do helm lint --strict charts/klaude -f "$values"; done
ct lint --config ct.yaml                          # chart-testing (https://github.com/helm/chart-testing)
```

CI also renders every `charts/klaude/ci/` values file through kubeconform, and, when the chart, the images or the
install script change, installs the chart on kind with both images built from the pull request
(`sh tests/chart/kind/install.sh <server-image> <api-image>`, against your current kind cluster).
`Chart.yaml`'s `version` and `appVersion` stay `0.0.0`: the release packages the chart with its own version.

The release rules have their own test (Node 24):

```bash
npm ci --ignore-scripts --no-audit --no-fund
node --test 'tests/release/*.test.mjs'
```

## Commits and pull requests

Commits and pull request titles follow [Conventional Commits](https://www.conventionalcommits.org). Pull requests
are **squash-merged with the pull request's title as the commit message**, so the title decides the release:

| Title type | Release |
|---|---|
| `feat:` | Minor |
| `fix:`, `perf:`, `build(deps):` | Patch |
| `feat!:`, `fix!:` or a `BREAKING CHANGE:` footer | Minor |
| `docs:`, `test:`, `refactor:`, `ci:`, `chore:`, `style:`, `build(deps-dev):`, `ci(deps):` | None |

A breaking change raises the minor version only while the project is on `0.x`: that rule
(`{"breaking": true, "release": "minor"}` in `.releaserc.json`) is deleted when the project goes 1.0.
`tests/release/release_rules.test.mjs` runs these rules through the pinned commit analyzer in CI.

`build(deps)` is for what the images run: a base image bump (Dependabot uses that prefix), and a bump of the
chart's default Claude Code version (`claudeCode.version` with both checksums from the release's
`manifest.json`), titled for example `build(deps): Claude Code 2.1.400`. Both release a patch. Development
dependencies, the release tooling and GitHub Actions use `build(deps-dev)` and `ci(deps)`, which release nothing
(`.github/dependabot.yml`).

## Releases

Releases are automatic: on every merge to `main` that passes CI, [semantic-release](https://semantic-release.gitbook.io)
works out the version from the commits, adds its notes to `CHANGELOG.md`, commits that file alone to `main` as
`chore(release): <version> [skip ci]`, tags that commit and publishes the GitHub Release with the same notes. The
same workflow run then builds both images for amd64 and arm64 from the tagged commit, pushes them to GHCR tagged
with the version, packages and pushes the chart with that version, and lists all three, by digest, on the GitHub
Release. Every push to `main` also publishes the images tagged `sha-<short commit>`.

No file carries the version: the tag, the release and `CHANGELOG.md` are the only places it lives. Never tag or
edit a version by hand. The `0.x` line starts from a seed tag, `v0.0.0`: with no version tag semantic-release
would cut 1.0.0, so when none exists the release job tags the root commit `v0.0.0` before semantic-release runs,
and the first `feat` releases 0.1.0.
