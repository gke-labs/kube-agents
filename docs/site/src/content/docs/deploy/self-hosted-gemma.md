---
title: Self-hosted Gemma
description: Run kube-agents on a Gemma model you serve yourself with vLLM, and what to expect from it while it is a Preview.
sidebar:
  badge:
    text: Preview
    variant: caution
---

:::caution[Preview]
This feature is off unless you turn it on, and it can change or be removed in any release. See
[Preview features](/kube-agents/reference/preview-features/).
:::

An install can send its model requests to a Gemma model that you serve on your own GPUs. The install
still reaches Google APIs and some public destinations;
[Security and IAM](/kube-agents/reference/security-and-iam/#egress-when-model-data-must-stay-off-hosted-providers)
lists them.

The gateway side of this, the `openai_compatible` model provider, is a supported feature:
[OpenAI-compatible endpoints](/kube-agents/concepts/inference-gateway/#openai-compatible-endpoints-self-hosted-or-private)
covers the provider. What this page adds is a Preview: running
the [workers](/kube-agents/operator/harnesses/), the AgentProfile workers and chat session pods that
run `core-agent`, on a self-served Gemma model. It covers the server recipe, the sizes known to work,
and its known limitations, most of them on the workers' path.

## The server

[`examples/vllm-gemma/`](https://github.com/gke-labs/kube-agents/tree/main/examples/vllm-gemma)
serves Gemma 4 26B-A4B, in FP8, with vLLM on one GKE node with two NVIDIA L4 GPUs. You apply it
yourself; the installer does not deploy a model server. Its README has the GPU node-pool command, the
deploy steps, and a request that checks the server answers with a tool call.

The server needs a 128k-token context. The agent sends its whole context on every request, a
scheduled audit's request can pass 80,000 tokens, and the prompt and the output budget must fit the
window together, so a 32k window refuses most agent requests. The example's README explains the measurement under
[Why a 128k context](https://github.com/gke-labs/kube-agents/tree/main/examples/vllm-gemma#why-a-128k-context).

The 26B-A4B checkpoint is the default because it is the size that holds a 128k window on two L4
GPUs. The README's [Choose a size](https://github.com/gke-labs/kube-agents/tree/main/examples/vllm-gemma#choose-a-size)
table compares the other Gemma 4 sizes and GPU shapes it was measured on, and says which ones cannot
reach the window an audit needs.

## Connect kube-agents

Install or upgrade with `MODEL_PROVIDER=openai_compatible` (`litellm.modelProvider` in the chart)
and the server's details. For the example, its README lists the five `install.env` values for its own
Service. For an OpenAI-compatible endpoint you already run, such as vLLM, TGI or an internal AI
gateway, give the model name it serves, its base URL with its `/v1` path, and, for a server in the
cluster, its pod port. For a private address outside the cluster, also list its ranges in
`OPENAI_COMPATIBLE_EGRESS_CIDRS`, and put a key, if it needs one, in `OPENAI_COMPATIBLE_API_KEY`.

In both cases set an output budget (`MODEL_MAX_TOKENS`) that fits the window for the requests that carry
it. [OpenAI-compatible endpoints](/kube-agents/concepts/inference-gateway/#openai-compatible-endpoints-self-hosted-or-private)
has each setting under its chart, installer and Terraform names, with the egress rule the chart
renders, OAuth2, and a server behind a private CA.

## Test runs

Two runs on a test install used a fine-tuned Gemma 4 26B-A4B model, served outside the example,
through the `openai_compatible` provider:

- Asked "How many nodes does this cluster have, and are any NotReady?", it answered correctly. The
  Planning Agent acknowledged the question in about 13 seconds, and the Cluster Agent's answer came
  about 30 seconds after it was asked. The run also filed a duplicate card, and a follow-up card
  nobody asked for.
- Asked why a pod with a 64Mi memory limit kept crashing, the Cluster Agent diagnosed it correctly:
  the container was killed for running out of memory (exit code 137, `OOMKilled`). The agent's
  read-only access did not cover that namespace's pod logs, so the diagnosis came from the pod's
  spec and status. The Planning Agent's quick reply, sent before the Cluster Agent's report, stated
  wrong values: trust the specialist's report over the first acknowledgement.

A pod that keeps running out of memory also made the [event watcher](/kube-agents/concepts/cluster-agents/)
file repeated triage cards, and each card is a model turn. On a single model server that is
sustained load; size the server for it.

The requests of both runs came from the Planning and Cluster Agents in the agent pod, not from
AgentProfile workers or chat session pods, so the workers' path, where most of the limitations
below sit, was not exercised.

## Known limitations

These hold for any server behind `openai_compatible`; where one names the example, check your
server's equivalent setting.

- The workers reach the server through the gateway's translation of their requests to chat
  completions. That translation drops a streamed tool call whose arguments are not valid JSON, with
  no error.
  vLLM also serves tool calls only with its tool-call flags set; the example server sets them.
  [What it does not cover](/kube-agents/concepts/inference-gateway/#what-it-does-not-cover) has
  both.
- `MODEL_MAX_TOKENS` does not reach the workers' requests, which ask for no output limit; the
  server's window still bounds each one.
  [Setting the output-token budget](/kube-agents/concepts/inference-gateway/#setting-the-output-token-budget)
  says which requests it does reach.
- If the server has thinking on, the workers receive none of the reasoning, so a long thinking
  stretch streams nothing and can hit the workers' 120-second limit on a silent stream. The example
  passes no chat-template arguments, so Gemma 4 runs there with the pinned template's default,
  thinking off.
- The workers can't reach a server behind a private CA yet;
  [A server behind a private CA](/kube-agents/concepts/inference-gateway/#a-server-behind-a-private-ca)
  says why. Serve the model in the cluster over plain HTTP, as the example does, or with a public
  certificate.

## Turning it off

Set `MODEL_PROVIDER` and `MODEL_DEFAULT_NAME` back to what you used before, and `MODEL_MAX_TOKENS`
back to its earlier value (`0` if you had none), then upgrade: the installer keeps a model name you
set when the provider changes. Then delete the example's resources and the GPU node pool. The node
pool is billed while it exists, whether or not the server is serving.
