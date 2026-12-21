---
title: Preview features
description: What a Preview feature is, how the docs mark one, and the features that are Preview today.
sidebar:
  order: 15
---

A Preview feature is one you can try before it is finished. It is off unless your install turns it
on, and leaving its settings out changes nothing. Its page says when setting one at all, even to its
off value, already changes the install.

While it is a Preview, its settings and behaviour can change in any release, and it can be removed.
A release that changes one says so in a row of the [upgrade table](/install/upgrade/)
whose title ends "(preview)". Re-read those rows before you upgrade an install that turns one on. A Preview stops
being one when its page drops the label and its row leaves the list below, in a release that says so
in the same table.

## How the docs mark one

A page about a Preview feature carries a **Preview** badge beside its name in the sidebar. A section
about one has "(preview)" at the end of its heading and opens with this note:

:::caution[Preview]
This feature is off unless you turn it on, and it can change or be removed in any release. See
[Preview features](/reference/preview-features/).
:::

A passing mention on another page that calls a feature preview links that word to this page.

## Preview today

| Feature                                            | Turned on by                                                                                                                                           | Page                                                                                        |
| -------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------- |
| Per-tier identity                                  | `platformAgent.security.tierIdentity: Enabled`                                                                                                         | [Per-tier identity](/operator/platformagent-crd/#per-tier-identity-preview)                 |
| Microsoft Teams without a public address           | `platformAgent.integration.teams.inbound.delivery: socket`, with `inbound.enabled: true`                                                               | [Without a public address](/install/teams-app/#without-a-public-address-preview)            |
| Self-hosted Gemma                                  | pointing `openai_compatible` at a Gemma server, such as [`examples/vllm-gemma`](https://github.com/gke-labs/kube-agents/tree/main/examples/vllm-gemma) | [Self-hosted Gemma](/deploy/self-hosted-gemma/)                                             |
| Earned Autonomy (the Autonomy dial and auto-merge) | `KUBEAGENTS_AUTOMERGE` set to `practice` or `on`, or `KUBEAGENTS_DIAL=on`                                                                              | [Autonomy pilot runbook](/deploy/autonomy-pilot/)                                           |
| Findings read allowlist                            | a pair in the chart value `operator.findingsReadPairs`                                                                                                 | [Findings read allowlist](/reference/credential-isolation/#findings-read-allowlist-preview) |

## Preview and experimental

Preview names a feature. The settings under
[`spec.harness.experimental`](/operator/platformagent-crd/#specharnessexperimental)
(`platformAgent.harness.experimental` in the chart) are a separate bucket: switches whose question is
still open. They carry no compatibility promise either, and they are not listed here.
