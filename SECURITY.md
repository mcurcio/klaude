# Security policy

## Reporting a vulnerability

Please report a vulnerability privately, through GitHub's private vulnerability reporting: open the repository's
**Security** tab and choose **Report a vulnerability**. Do not open a public issue or pull request for it.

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
on, report it here privately and we will help route it.
