---
title: Worker harness
description: How a worker's harness is selected, what each turn runs under, and what a worker guarantees about tools, models and credentials.
sidebar:
  order: 12
---

A worker pod runs one harness: the agent loop that holds the model conversation and runs the persona's tools. The harness is built into the worker image (`core-agent`), and the bus adapter wraps it, so tasks, results and stops look the same on the bus whatever the harness.

## Selecting a harness

Selection is pod configuration only. It isn't on an agent's card, and no bus subject or permission depends on it.

An AgentProfile's workers take `spec.harness.type` ([AgentProfile](/operator/agentprofile-crd/)), and chat session pods take `spec.harness.sessionWorker.type` on the PlatformAgent ([PlatformAgent](/operator/platformagent-crd/)). Leave either field out to get the default, `core-agent`.

The API accepts only `core-agent` and, so that existing objects still validate, `claude-code`. The worker image no longer carries Claude Code, so:

- A profile naming `claude-code` is refused: its `IdentityReady` condition is `False` with reason `HarnessNotSupported`, and no worker is started for it.
- A session pod type the operator doesn't render isn't passed on, and session pods run `core-agent`. The PlatformAgent's `SessionHarness` condition goes `False` with reason `SessionHarnessNotSupported`, and the operator records a `Warning` event naming the type.

## Each turn

The harness starts as a fresh process for each turn and ends with it, and a shell command left running in the background is stopped when the turn ends. The worker keeps the conversation's history, so the next turn of the same conversation resumes from it for as long as the pod runs. A message sent to a running turn waits, and is delivered as the next turn once that one ends. The model's text reaches the task's progress as it arrives, without a trailing `[next: …]` step line or `[confirm: …]` line. A `[confirm: …]` line offers a change, and only the final reply carries it.

## Tools

- A worker is offered only the tools its persona grants, and the harness enforces that list itself. A tool the persona didn't grant is refused.
- Web search is available only when the persona grants it. Fetching a URL is not available.

### Shell commands

A profile worker whose persona grants `shell` can run any command, compound ones included. Only the persona's deny rules, core-agent's built-in shell denylist, and best-effort checks on write targets and searches narrow it, and an interpreter (`bash -c '…'`) passes those. Its boundary is the sandbox and the credential broker.

A session pod's shell is limited to its granted prefixes: `kubectl` and `gcloud` under the cluster view, and none without it. Each prefix runs as one simple command with a literal argv. Refused:

- chaining, pipes, redirections, command substitution, variable expansion and environment prefixes;
- any interpreter or launcher wrapper: `bash -c`, `sh -c`, `python3 -c`, `env`, `xargs`, `nohup`, `timeout`, `command` and `exec`.

## Skills and MCP servers

- Skills and MCP servers come only from the persona, plus the worker's own delegate server on a turn that may delegate. Nothing in the workspace is read as configuration.
- MCP calls go through the credential broker's relay, which applies a tool list per server.

## Models and credentials

- Model calls go only through the install's inference gateway, so a worker needs no internet access to reach a model.
- The environment a tool's child process gets carries no model credential and no bus credential.

## Usage

A task's usage is reported in tokens.
