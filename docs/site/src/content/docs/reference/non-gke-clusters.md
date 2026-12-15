---
title: Agent access to clusters that are not GKE
description: What needs GKE or Google Cloud when the agents reach and read a cluster, two code paths that do not, and what a custom AgentPlugin adds and does not add for a cluster that is not GKE.
sidebar:
  order: 14
---

The agents of kube-agents reach and read GKE clusters. This page lists what on that path needs GKE or Google Cloud today. It is for an operator who also runs clusters that are not GKE, for example on Amazon EKS.

The page is about the clusters that the agents work on. The place where kube-agents sends its own metrics, traces and logs on another distribution is a different topic: see [Telemetry](/kube-agents/deploy/telemetry/#non-gke-clusters).

## What needs GKE or Google Cloud today

| Area                           | What it needs                                                                                                                                                                                                                                                                                                               |
| ------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Install                        | The installer and the Terraform composition that it drives target GKE. The [cluster requirements](/kube-agents/install/prerequisites/#cluster-requirements) name GKE features, such as the Workload Identity pool.                                                                                                          |
| The install's own cluster      | The `PlatformAgent` names its cluster by GCP project, location and cluster name. All three are required ([`spec.harness`](/kube-agents/operator/platformagent-crd/#specharness)).                                                                                                                                           |
| Cluster name for `kubectl`     | An agent names a cluster by its GKE context name, `gke_<project>_<location>_<cluster>`. The credential broker accepts only a name of that form ([Credential isolation](/kube-agents/reference/credential-isolation/)).                                                                                                      |
| Credential for `kubectl`       | The broker builds the kubeconfig with `gcloud container clusters get-credentials`. The `<name>-kube-proxy`, which `kubectl` routes through, reaches its own cluster with its Pod's ServiceAccount. Each other cluster that it reaches is a GKE cluster: it gets the address from the GKE API and sends a Google credential. |
| Cluster discovery              | The hourly reconcile lists the GKE clusters of the GCP projects in scope ([`spec.scope`](/kube-agents/operator/platformagent-crd/#specscope)).                                                                                                                                                                              |
| Cluster Agents                 | A [Cluster Agent](/kube-agents/concepts/cluster-agents/) is scoped to one GKE cluster. Its kubeconfig comes from `gcloud container clusters get-credentials`.                                                                                                                                                               |
| MCP tools for Kubernetes reads | The `gke` MCP server is the remote GKE MCP server. The broker's relay has two servers, `gke` and `developer_knowledge`. Both are Google API hosts, and each gets the broker's Google token.                                                                                                                                 |
| Metric, trace and log reads    | The broker relays reads to Google APIs: Cloud Monitoring, Managed Prometheus, Cloud Trace and Cloud Logging.                                                                                                                                                                                                                |
| Kubernetes events              | The event watcher watches the install's own cluster and each cluster that has a Cluster Agent. For a cluster with a Cluster Agent, it gets the address from the GKE API.                                                                                                                                                    |
| Drift detection                | The drift detector reads GKE audit records from a Pub/Sub subscription.                                                                                                                                                                                                                                                     |
| Alerts                         | The `pubsub-platform` plugin turns Cloud Logging alerts into agent work. The `gke-stockout-investigator` plugin diagnoses GKE scale-up failures.                                                                                                                                                                            |

## Two code paths with no cloud dependency

The statements of this section come from a read of the source. For this page, no part was run on a cluster that is not GKE.

A kind cluster is a development path for contributors to the repository, and a deployment needs a GKE cluster ([Helm and Kind](/kube-agents/install/helm-and-kind/)). On that path the `PlatformAgent` sets `spec.harness.location` to `kind`. The operator reads that value as "no GKE cluster", and the credential broker uses the cluster that it runs in.

The event watcher reads Kubernetes Events with a watch on the Kubernetes API. It watches the install's own cluster directly. For each other cluster it needs the GKE API, as the table says.

## A custom AgentPlugin and its limits

An installed kube-agents has no built-in way to add a cluster that is not GKE as a target of the agents. The `PlatformAgent` and the Helm chart values have no field that names a cluster of another kind.

An `AgentPlugin` is one way to give an agent the tools of a remote MCP server that kube-agents does not ship. An MCP server that reads a cluster that is not GKE, such as an EKS cluster, is a server of that kind. kube-agents ships no such server and no plugin for one: you provide both. [Custom MCP server with an AgentPlugin](/kube-agents/operator/agentplugin-custom-mcp/) is the guide.

The guide states what to expect. kube-agents ships no plugin that registers a tool, and its tests do not cover that path. So the guide says to treat it as a starting point and to try it on a test install first.

The guide also states the limit of this way. The remote MCP servers that kube-agents ships are reached through the credential broker's relay. The relay holds the credential and a fixed table of servers and tools. About a server of your own, the guide says:

> Your server is not in that table. The plugin connects to it from the gateway Pod with a key that you supply, so none of the relay's controls apply to it.

Read [Security and isolation limits](/kube-agents/operator/agentplugin-custom-mcp/#security-and-isolation-limits) in the guide before you start.

The plugin gives tools to one profile. It does not add the cluster to the `kubectl` path, to the cluster discovery, to the Cluster Agents or to the event watcher.
