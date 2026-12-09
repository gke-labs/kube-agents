---
title: User interfaces
description: The browser surfaces an install can offer beside chat — the web console, the Hermes dashboard and the local admin console — with the port, the switch and the way in for each.
sidebar:
  order: 9
---

Chat is the primary way to talk to kube-agents ([ChatOps](/kube-agents/concepts/chatops/)). Beside it, an install can offer the browser pages below. Each is opt-in or runs on your own machine. By default none is published outside the cluster: every in-cluster page is reached through `kubectl`, and the local one binds loopback. The web console's `webConsole.gateway` setting is the one other way in.

## The surfaces

| Surface                               | Where it runs                                                        | Port   | Default                                                        | How you reach it                                                                                              |
| ------------------------------------- | -------------------------------------------------------------------- | ------ | -------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| [Web console](#web-console)           | The chart's `<release>-web-console` pod                              | `8080` | Off; `install.sh --enable-web-console` or `webConsole.enabled` | `kubectl -n kubeagents-system port-forward svc/<release>-web-console 8080:8080`, then `http://localhost:8080` |
| [Hermes dashboard](#hermes-dashboard) | The `platform-agent-dashboard` container of the `<name>-gateway` pod | `9119` | Off in `install.sh`; `--enable-hermes-dashboard` turns it on   | `./scripts/hermes-dashboard-tunnel.py`, then `http://127.0.0.1:9119`                                          |
| [Admin console](#admin-console)       | Your workstation, from a repository checkout                         | `8501` | Not deployed; started by hand                                  | `./scripts/admin_portal.sh`, then `http://127.0.0.1:8501`                                                     |

`<name>` is the `PlatformAgent`'s name, `platform-agent` on a stock install, and `<release>` the Helm release name, `kube-agents` on a stock install. Earlier releases also served the A2A console, a bus status page with a chat pane; it is removed, and the web console is the supported web interface.

## Web console

The web console is a browser chat page for installs with no chat platform: an evaluation cluster, a workshop seat or a demo. It shows event triage and scheduled checks as channels you can reply in, holds your own chat threads, and shows the model and token usage. The chart renders it when `webConsole.enabled` is true, which `install.sh --enable-web-console` sets; it is off by default. It talks to the agent's own API rather than the bus. By default the port-forward is the only way in; `webConsole.gateway` opens the console to the install's own ingress gateway as well. [Web console](/kube-agents/deploy/web-console/) is canonical: the port-forward, the ingress gateway setting, the layout, the threads, and what the page holds and does not.

## Hermes dashboard

The Hermes dashboard is the runtime's own debugging view of the gateway pod: the `default` profile's sessions and the shared kanban board. It runs as the `platform-agent-dashboard` container in the `<name>-gateway` pod when `spec.harness.hermes.dashboardEnabled` is true. The CRD's default is on, but `install.sh` records it off unless you pass `--enable-hermes-dashboard`.

The dashboard binds loopback inside the pod. On a default install, the gateway pod runs on the standard runtime and `kubectl port-forward svc/<name> 9119:9119` works directly. If you opt the gateway pod into GKE Sandbox (gVisor) via `availability.runtimeClassName`, `kubectl port-forward` cannot see loopback listeners, so use the `kubectl exec` relay in the table instead. [`PlatformAgent` CRD → `spec.harness`](/kube-agents/operator/platformagent-crd/#specharness) is canonical for the field, the access path and why the listener stays on loopback.

## Admin console

The admin console is a Streamlit prototype for one operator's machine. `./scripts/admin_portal.sh` starts it from a repository checkout; nothing in the cluster serves it. It reads the install's resources through your own gcloud login and kubeconfig: a Chat page that reaches the Planning Agent, the kanban board and cron roster read-only, Cloud Logging and Cloud Trace activity, and the Google Chat setup checklist. [Admin console](/kube-agents/reference/admin-console/) is canonical for starting it, its pages, its boundary and the files it keeps.

## Other ways in

Two doors are not browser pages. The Hermes CLI runs inside the gateway pod over `kubectl exec` ([When no chat platform is enabled](/kube-agents/concepts/chatops/#when-no-chat-platform-is-enabled)). The [MCP server](/kube-agents/reference/a2a-mcp/) runs by default (`operator.mcpServer.enabled: false` switches it off) and lets an external coding agent or IDE talk to the install over the install's message bus.
