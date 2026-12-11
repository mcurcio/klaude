# Security policy

## Reporting a vulnerability

Do not put the details of a vulnerability in a public issue or pull request. Open an issue titled
"Security report" that says only which part is affected (server image, control API or chart), and a maintainer will
reply with a private way to send the details.

Include what you found, how to reproduce it, and the klaude version (or commit) and the Claude Code version you
tested.

## Supported versions

The project is pre-release. Only the latest `0.x` release receives security fixes.

| Version | Supported |
|---|---|
| Latest `0.x` release | Yes |
| Any earlier release | No |

## What a session can reach

klaude does not separate the sessions of one release from each other, or from the release's secrets. They all run as one
Linux user in one container. Every session can read, and use:

- the Claude login, and with it the claude.ai account's access to Claude;
- the git token (`git.tokenSecret`) and every secret in `server.extraEnv`, the MCP servers' keys included;
- the other sessions' files, in every repository of the release, and their history.

The same holds for whatever a session runs: a repository's setup script, a dependency's install script, a test, or a
command that Claude was talked into by a page or a file it read. klaude declares the workspace trusted, so Claude Code does
not ask first whether to trust a repository: list only repositories you trust.

To keep two groups of repositories apart, install a release for each, with its own secrets. That separates volumes and
secrets, not the claude.ai account, if you sign both in with the same one.

Whoever approves a sign-in link controls the server. Read
[Enabling the sign-in page](README.md#enabling-the-sign-in-page) before you turn that page on.

## Docker

`docker.enabled` (off by default) adds a **privileged** container to the pod, and every session can use it.

- **What `docker.acceptPrivileged: true` accepts.** On a runtime that shares the node's kernel, a privileged container can
  become root on the node. So can anyone who can use a session, and any code a session runs. With a runtime that gives the
  pod a virtual machine of its own, that root should be confined to the virtual machine. The chart asks for the value in
  both cases, because a RuntimeClass's name does not say which kind it is.
- **`docker run -v`** mounts paths of the Docker container, not of the node or of the server. Those are the workspace volume
  and `/tmp`, which the sessions have already. The container acts on them as the sessions' user.
- **`--userns=host`, and `--privileged` with it,** are not blocked. They make a container root in the Docker container, so
  everything under the first point holds.
- **The sign-in's volume is not mounted there.** On a shared kernel that protects nothing: root on the node can read it.
- **The user-namespace mapping is no security boundary.** Root in an ordinary container is the sessions' user outside it. That
  is for the ownership of files and against accidents, and one flag turns it off.

## Network

- **Inbound: closed by default.** The chart's NetworkPolicy admits only the peers in `networkPolicy.apiFrom` and
  `networkPolicy.metricsFrom`. The API has no authentication of its own.
- **Outbound: open by default.** A session can send what it can read anywhere, and can reach your cluster's services and your
  private network as far as other policies allow. `networkPolicy.egress` limits that: see the chart's
  [Outbound traffic](charts/klaude/README.md#outbound-traffic).

Both need a network plugin that enforces NetworkPolicies, and neither applies between the pod's own containers. With Docker on
a shared kernel, a session that takes over the node is past both.

## Scope

klaude is an independent project, not affiliated with or endorsed by Anthropic. It covers the server image, the
control API image and the Helm chart in this repository.

A vulnerability in Claude Code itself (the `claude` program the pod downloads and runs) is Anthropic's to fix:
report it to Anthropic, as its own security policy describes, not here. If you are unsure which side a problem is
on, open a "Security report" issue here as above and we will help route it.
