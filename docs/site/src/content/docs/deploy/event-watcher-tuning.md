---
title: Event watcher tuning and cost
description: Which settings decide how many cluster events become alerts and triage runs, what each one does to noise and to token spend, and a low-cost starter configuration for a multi-cluster install.
sidebar:
  order: 12
---

The event watcher reads the events of every cluster in scope and calls no model. Tokens are spent
when an event becomes an incident. The agent posts one alert, the Planning Agent takes one short
turn to file one card, and the Cluster Agent of that cluster runs the diagnosis
([Event triage](/kube-agents/concepts/cluster-agents/#event-triage)). The watcher's token spend is
the number of incidents a day multiplied by the cost of one triage.

This page maps each setting to those two factors. It gives the direction of each effect and no token
figure: the cost of one triage is not measured here, because it depends on the model, the fault and
the cluster. [Measure your own install](#measure-before-and-after) before and after a change.

## What an event passes through

An event starts a triage only when it passes every step below. Steps 1 to 4 run in the watcher, and
the others run in the agent pod.

1. Its cluster is in scope and has a Cluster Agent.
2. Its reason is on the watcher's list. The list holds 17 failure reasons, such as crash loops,
   failed image pulls, out-of-memory kills, failed scheduling and Config Connector reconcile
   failures. No setting changes the list.
3. No `alertExclude` rule matches it.
4. It has repeated often enough and lasted long enough for its reason, and the watcher has not
   reported the same object and reason inside the dedup window.
5. Kubernetes gave it the type `Warning`. An event of another type is counted for the daily recap
   and starts nothing.
6. Its workload has no open incident inside the fold window.
7. The daily alert ceiling for its severity is not spent.

## Settings that decide how many events reach the agent

| Setting                                                            | Default                               | Effect on noise                                                                                                                                                                                                                                                                          | Effect on token cost                                              |
| ------------------------------------------------------------------ | ------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------- |
| [`spec.scope`](/kube-agents/operator/platformagent-crd/#specscope) | The clusters of the install's project | Each cluster in scope adds its events. `exclude.clusters` takes a cluster out: it gets no Cluster Agent, and the agent can no longer read it.                                                                                                                                            | No triage for a cluster that is out of scope.                     |
| `platformAgent.harness.eventWatcher.alertExclude`                  | No rules                              | An event that a rule matches opens no incident, and its cluster stays readable. A rule names a cluster, a namespace, a reason, a kind, a name, or several of them. It is the only setting that leaves one namespace out. A change is in force in about two minutes, with no pod restart. | No triage and no share of the daily ceiling for a matching event. |
| `spec.harness.eventWatcher.enabled`                                | On                                    | `false` stops every event alert on every cluster. It is an emergency stop, and the watcher stays off until you set it back.                                                                                                                                                                         | No event triage while it is off.                                  |

[The `spec.harness.eventWatcher` reference](/kube-agents/operator/platformagent-crd/#specharnesseventwatcher)
has the rule syntax, an example, and what the emergency stop leaves running.
[Multiple GCP projects](/kube-agents/deploy/multi-project/) says how a cluster in another project
comes into scope.

## Settings that decide how long a failure must last

Each key below is a chart value under `platformAgent.deployment.eventWatcher`. A change restarts the
agent pod and the credential-proxy pod.

| Key                          | Default | What it holds back                                                                                                                                              |
| ---------------------------- | ------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `backoffMinCount`            | `3`     | A crash loop, until its back-off event has repeated this many times.                                                                                            |
| `settle`                     | `2m`    | A crash loop, and a Config Connector resource that waits for a dependency, until the failure has lasted this long. `"0"` turns it off.                          |
| `imagePullTransientMinCount` | `3`     | A failed image pull that looks temporary, such as a registry rate limit or a timeout, until it has repeated this many times. A wrong image tag alerts at once.  |
| `failedSchedulingMinCount`   | `5`     | A pod that cannot be scheduled and has no cluster autoscaler verdict, until this many attempts have failed.                                                     |
| `failedSchedulingMinSpan`    | `2m`    | The same pod, until its failed attempts span this long. `"0"` turns it off.                                                                                     |
| `scaleUpHold`                | `15m`   | A pod that cannot be scheduled while the cluster autoscaler adds a node for it, for at most this long.                                                          |
| `autopilotScaleToZeroHold`   | `true`  | The system pods of an Autopilot cluster that has scaled to zero nodes.                                                                                          |
| `dedupWindow`                | `24h`   | A repeat alert for the same object and reason. Each sighting restarts the window, so only a quiet gap longer than the window opens a new incident.              |
| `quietAfter`                 | `15m`   | Nothing. After this long with no sighting, the watcher adds one line to the alert's thread. The line starts no model turn, so the key does not change the cost. |

A higher count or a longer time drops more failures that clear by themselves. That means fewer
alerts and fewer triages, and a later alert for a failure that is real. A lower value does the
opposite. A shorter `dedupWindow` makes a failure that repeats slowly open a new incident each time,
and each new incident is a new triage.

The watcher counts each event that a step holds back in
`k8s_event_watcher_events_filtered_total`, with the step in the `gate` label. Read that counter
before you raise a value: it shows which step already drops the events and which one lets them
pass. The
[chart README](https://github.com/gke-labs/kube-agents/blob/main/charts/kube-agents/README.md#agent-runtime-knobs)
has the value formats, and the
[watcher README](https://github.com/gke-labs/kube-agents/blob/main/k8s-operator/cmd/k8s-event-watcher/README.md#2-filtering-mechanism)
describes each step in full.

## Settings that decide how many incidents get a triage

| Setting                                                                                                                         | Default                      | Effect on noise                                                                                                                     | Effect on token cost                                                                 |
| ------------------------------------------------------------------------------------------------------------------------------- | ---------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ |
| [`platformAgent.deployment.incidentWorkloadDedupSeconds`](/kube-agents/concepts/chatops/#one-incident-per-workload)             | `3600`                       | The pods and the reasons of one broken workload make one alert inside the window. `0` gives each pod and each reason its own alert. | One triage for the workload inside the window.                                       |
| [`platformAgent.deployment.alertDailyLimits`](/kube-agents/concepts/chatops/#daily-alert-ceiling)                               | `critical: 10`, `warning: 5` | An upper limit on the event alerts of each UTC day, for all the clusters together. An alert over the limit does not reach chat.     | The same upper limit on event triages. It does not grow with the number of clusters. |
| [`INCIDENT_TRIAGE_OPEN_PULL_REQUEST`](/kube-agents/concepts/chatops/#opening-the-pull-request-without-a-reply)                  | Off                          | No change to the alerts. On, the agent opens the recommended fix as a pull request without a reply from a person.                   | On, each triage adds one Platform Agent run, which opens the fix.                    |
| [`platformAgent.deployment.incidentMaxOpenPullRequests`](/kube-agents/concepts/chatops/#limiting-the-open-triage-pull-requests) | `0`, no limit                | Limits how many of those pull requests are open at once.                                                                            | A triage over the limit still runs. Only its pull request run is held back.          |

The ceiling is silent: no message says that a bucket is spent. Read `/v1/alert-quota` each day
while you tune, as
[Reading what the ceiling held back](/kube-agents/concepts/chatops/#reading-what-the-ceiling-held-back)
describes.

## Settings that decide what one triage costs

One model serves chat, event triage and the scheduled checks. No setting selects a model for triage
alone, so each setting in this table changes every answer of the install.

| Setting                                                                                                                      | Default                                    | Effect on token cost                                                                                                                                                                              |
| ---------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [`litellm.modelProvider` and `litellm.modelDefaultName`](/kube-agents/concepts/inference-gateway/#setting-the-default-model) | `gemini` and that provider's default model | The price of each token. A lower-cost model lowers the cost of each triage and of each chat answer together.                                                                                      |
| [`litellm.reasoningEffort`](/kube-agents/concepts/inference-gateway/#setting-the-reasoning-effort)                           | Empty: the model's own level               | A lower level asks the model for less reasoning on each call. The saving for one triage is not measured.                                                                                          |
| [`spec.harness.tuning.cluster.maxTurns`](/kube-agents/operator/platformagent-crd/#specharnesstuning)                         | Not set                                    | An upper limit on the model calls of one Cluster Agent run. A run that reaches the limit stops and keeps a summary of what it found.                                                              |
| [`litellm.budget`](/kube-agents/concepts/inference-gateway/#setting-a-spend-ceiling)                                         | `usd: 0`, off                              | An upper limit on what the inference gateway spends in each period. When the limit is spent, the gateway refuses every model call until the period ends, chat included. It bounds a runaway only. |

## A low-cost starter configuration

The values below keep a new multi-cluster install inside a small, known number of triages a day.
They leave out the clusters and namespaces whose failures nobody acts on, and they lower the daily
ceiling to five Critical and three Warning alerts for the fleet. Replace the cluster and namespace
names with your own.

```yaml
platformAgent:
  harness:
    eventWatcher:
      alertExclude:
        # A cluster whose failures need no alert. The agent can still read it.
        - cluster: { clusterName: dev-cluster }
        # A namespace whose failures need no alert, on every cluster.
        - namespace: load-test
  deployment:
    # The most event alerts, and thus triages, in one UTC day for all clusters.
    alertDailyLimits:
      critical: 5
      warning: 3
```

Apply it as a values file with `helm upgrade`. An install made with `install.sh` has no values
file. Set the two ceilings there with `ALERT_DAILY_LIMIT_CRITICAL=5` and
`ALERT_DAILY_LIMIT_WARNING=3` in `install.env`, put the rules on its `TF_VAR_extra_helm_values`
line, and run `upgrade.sh --upgrade-mode=full`. `install.env` holds one such line, so add the keys
to a line that exists
([Operator settings](/kube-agents/install/quickstart-gke/#operator-settings)):

```bash
TF_VAR_extra_helm_values='{platformAgent={harness={eventWatcher={alertExclude=[{cluster={clusterName="dev-cluster"}},{namespace="load-test"}]}}}}'
```

The first apply that sets a ceiling replaces the entries that you added by hand to the
`PlatformAgent`'s `spec.deployment.env`.
[Daily alert ceiling](/kube-agents/concepts/chatops/#daily-alert-ceiling) says how to keep them.

The starter leaves four things at their defaults, because the defaults already limit cost:

- The provider's default model.
- The one-hour fold of a workload's events into one incident.
- The counts and times that hold back a failure that clears by itself.
- The pull request switch, which stays off.

A lower ceiling has a price. An alert over the ceiling is lost from chat for that day, and a
workload that still fails alerts on the next day. After a week, size each bucket from your own
counts, as [Sizing a bucket](/kube-agents/concepts/chatops/#sizing-a-bucket) describes, and remove
an exclude rule when its cluster or namespace is ready for alerts.

## Measure before and after

Three places show what a change did:

- The watcher's counters for each cluster: `k8s_event_watcher_events_filtered_total` for the events
  that a step held back, and `k8s_event_watcher_triage_sessions_total` for the triages that started
  ([Observability](/kube-agents/concepts/observability/#event-watcher-series)).
- The `PlatformAgent`'s `status.usage`, which the operator refreshes every five minutes:
  `eventsIngestedTotal` and `sessionsTotal` beside `inputTokensTotal`, `outputTokensTotal` and
  `spendMicrosUSDTotal`. The token and spend totals cover every model call of the install, chat
  included.
- The inference gateway's `litellm_spend_metric_total`
  ([Where token spend lives](/kube-agents/deploy/telemetry/#where-token-spend-lives)).

Compare the triages and the spend of a week before the change with a week after it.
