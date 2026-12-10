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

## Scope

klaude is an independent project, not affiliated with or endorsed by Anthropic. It covers the server image, the
control API image and the Helm chart in this repository.

A vulnerability in Claude Code itself (the `claude` program the pod downloads and runs) is Anthropic's to fix:
report it to Anthropic, as its own security policy describes, not here. If you are unsure which side a problem is
on, open a "Security report" issue here as above and we will help route it.
