# How the Work of a Profile Reaches the Usage Counters

> **STATUS: draft for a decision.** This document changes no code. It is the usage design for the
> epic [#6526](https://github.com/gke-labs/kube-agents/issues/6526), for its issue
> [#9810](https://github.com/gke-labs/kube-agents/issues/9810). Row 7 of "The decision for each
> group of fields" adds one network rule: the security approver decided it on 2026-12-18 ("The row
> for the security approver"). Rows 6 and 8 are product decisions, and each row has its decision
> of 2026-12-17. Rows 9 and 13 name the issue that owns them.

The operator keeps the usage counters of an install in `status.usage` of the PlatformAgent.
[`usage-counters-producer.md`](usage-counters-producer.md) owns how: a poller on the operator's
leader reads metrics listeners every 5 minutes and folds them into the status. Two of those
listeners are on the pod that runs Hermes, which the operator's code calls the gateway pod (below:
the Hermes pod). The work of that pod moves to profiles
([`platform-as-profile-inventory.md`](platform-as-profile-inventory.md)), and the two listeners
then leave the pod: the `chat_metrics` listener goes with Hermes, and the event watcher moves out
of the pod ([#6572](https://github.com/gke-labs/kube-agents/issues/6572)). The counts
from those two listeners stop. What stays in the pod is the decision of
[#9808](https://github.com/gke-labs/kube-agents/issues/9808), not of this document.

This document says, for each field, which source gives the count when a profile does the work.
Where no source does, it proposes one or names the owner.

## What was checked

Checked in the code on `main` at `b1e41b935`, by the author or by a second read in a clean context:
each statement about today's code in this document. Not checked: a running install; whether
stockout work on a profile keeps the branch prefix that the four `stockoutProposals*` readings
select by; the PodMonitoring templates of the chart; the site page of the PlatformAgent fields.

## The sources today

`status.usage` has 44 fields. The poller reads six groups of pods:

- **The event watcher's listener**, port 9095, on the `agent-api-auth` sidecar of the Hermes pod:
  accepted events, triage sessions, and one series for each cluster.
- **The `chat_metrics` listener**, port 9097, in the `platform-agent` container of the same pod:
  chat messages, chat sessions and failed turns of the Hermes chat ingress, the gave-up cards of the
  Hermes board, thumbs-down reactions on Slack, and the proposals by origin.
- **The A2A gateway**, port 9096: chat messages, sessions, task ends, ratings and people.
- **The credential broker** and **the exec tier**, port 8766: tool calls, version-control requests,
  broker failures, and the proposal readings that the broker takes from the forge.
- **LiteLLM**, port 8080: tokens and spend.

The operator derives `activeInterfaces` and the two times itself. Only the first two groups are on
the Hermes pod. When a source stops, a counter keeps its last total. The two cluster gauges and the
nine origin readings clear to absent after two polls with no reading.

## The decision for each group of fields

Each row says one of: the fields stay; they get another home; the source goes away with Hermes; no
count is needed. A row marked NEW is a piece that the issue does not name.

| Row    | Fields                                                                                                                                                                                                                   | Source today                                                                                                              | When a profile does the work                                                                                                                                                                                                                                                                                                                                          | Decision and proposal                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | Decider                                                                                      |
| ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| 1      | `toolExecutionsTotal`, `toolExecutionsBlockedTotal`, `brokerFailuresTotal`, `remediationsProposedTotal`, `topTools`                                                                                                      | The broker and the exec tier                                                                                              | The same source. A worker's `gcloud` runs at the exec route of the broker, and its proposal goes through the version-control route. The counts have no label for the caller. A worker's `kubectl` is in row 12                                                                                                                                                        | Stays                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | None                                                                                         |
| 2      | The forge readings: `remediationsMergedTotal`, `remediationsOpen`, `proposalsAuthored`, `remediationsClosedUnmergedTotal`, `proposalHumanTouches`, `proposalsMergedUntouched`, the four `stockoutProposals*`             | The broker's sweep of the forge                                                                                           | The same source. The broker makes each forge call with the forge login of the broker, and the sweep lists the proposals that this login authored. The four `stockoutProposals*` readings also select by a branch prefix; that stockout work on a profile keeps the prefix is not checked                                                                              | Stays                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | None                                                                                         |
| 3      | `inputTokensTotal`, `outputTokensTotal`, `spendMicrosUSDTotal`                                                                                                                                                           | LiteLLM                                                                                                                   | The same source. The profile namespace has egress to LiteLLM                                                                                                                                                                                                                                                                                                          | Stays                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | None                                                                                         |
| 4      | `positiveFeedbackTotal`, `autonomousNegativeFeedbackTotal`, `autonomousPositiveFeedbackTotal`, `peopleSeen7d`, `peopleSeen30d`                                                                                           | The A2A gateway only                                                                                                      | The same source. The A2A gateway posts the report of a profile's scheduled run to the home channel with the rating controls, so the two autonomous fields move for profile work too                                                                                                                                                                                   | Stays                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | None                                                                                         |
| 5      | `chatMessagesInboundTotal`, `chatSessionsTotal`, the chat half of `sessionsTotal`, `chatTurnsErroredTotal`, the rating half of `negativeFeedbackTotal`                                                                   | Two halves: the `chat_metrics` listener for the Hermes chat ingress, and the A2A gateway                                  | The A2A gateway half has the count. It counts a message before it routes the message to an executor                                                                                                                                                                                                                                                                   | The `chat_metrics` half goes away with Hermes, and the A2A gateway is the one source. The poller's read of the `is-leader` label, which picks the pod of that listener above one replica, goes with it. Its limits stay, and the docs name them. The message and session counts leave out the doors (inject and the A2A doors) and the runs that a trigger starts. `chatTurnsErroredTotal` counts each failed or rejected task of the A2A gateway, door tasks and trigger runs included, and a delegation chain one time, under its root                                                                                                                                                      | None                                                                                         |
| 6      | The Slack thumbs-down reaction, a part of `negativeFeedbackTotal`                                                                                                                                                        | The `chat_feedback_reactions` hook, through the `chat_metrics` listener                                                   | No count. The Slack adapter of the A2A gateway subscribes to no reactions                                                                                                                                                                                                                                                                                             | Goes away with Hermes, with no replacement. The rating controls of the A2A gateway are what count. The other way is that the Slack adapter of the A2A gateway subscribes to `reaction_added` and counts a thumbs-down on an answer. That way needs an event subscription of the Slack app that the gateway does not have today, and a rule for which messages count; this design does not work it out. Decided on 2026-12-17 by the assignee of #9810: the first way                                                                                                                                                                                                                          | The maintainers (a product decision: a thumbs-down emoji on Slack no longer counts). Decided |
| 7      | `eventsIngestedTotal`, the triage half of `sessionsTotal`, `clustersRegistered`, `clustersMonitored`                                                                                                                     | The event watcher's listener                                                                                              | No source with no watcher                                                                                                                                                                                                                                                                                                                                             | Another home, with the watcher. #6572 moves the event watcher out of the `agent-api-auth` sidecar, to run under a ServiceAccount of its own. The poller reads the same series at the pod that then runs the watcher, and the NetworkPolicy of that pod gets one operator peer rule for the watcher's metrics port. If #6572 retires the watcher, the two gauges are absent, the two counters keep their last total, and the docs say so. Decided on 2026-12-18 by the security approver: yes, as a new ingress rule of the same shape as today's, with a term on the old rule of the state pod ("The row for the security approver")                                                          | The security approver (a route): decided. The owner of #6572 (the pod)                       |
| 8      | `backgroundTasksGaveUpTotal`                                                                                                                                                                                             | The `chat_metrics` listener, which reads the Hermes board                                                                 | No count: a profile has no board. Other counts have the failures of profile work. `chatTurnsErroredTotal` has each root task that the A2A gateway saw fail, a failure that the dispatcher decided included. The dispatcher counts each end of a profile task, for the chart's rule `KubeAgentsProfileTasksFailing`. The operator counts each scheduled run by outcome | Goes away with Hermes, with no new reading: the field keeps its last total, and the chart's rule `KubeAgentsBackgroundTasksGivingUp` goes with it. The other way is that the poller adds the `failed_` ends of the dispatcher's counter to the field. That way needs one operator peer rule on port 9098 of the dispatcher, which is a decision of the security approver, and a start-time gauge on that listener, which the poller uses to see a restart. It counts the failure of a root task in two fields, and it changes the sentence of `profile-pod-telemetry.md` that no usage reading takes the dispatcher's counter. Decided on 2026-12-17 by the assignee of #9810: no new reading | The maintainers (a product decision: the field no longer moves). Decided                     |
| 9      | The nine `proposalsFrom<Origin>`                                                                                                                                                                                         | The `chat_metrics` listener, from the proposals ledger in Session KV, which the `pr_opened` plugin of Hermes writes       | No count. A profile has no route to that ledger                                                                                                                                                                                                                                                                                                                       | Another home, with the ledger. [#6669](https://github.com/gke-labs/kube-agents/issues/6669) owns the home of the ledger, with the route or the store that the home needs. The reading follows the ledger                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | The owner of #6669                                                                           |
| 10     | `lastActiveTime`, `lastHumanActiveTime`                                                                                                                                                                                  | The operator derives them from the counters                                                                               | The same                                                                                                                                                                                                                                                                                                                                                              | Stay. They follow rows 1, 5 and 7. `lastHumanActiveTime` then moves from the chat messages of the A2A gateway only                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | None                                                                                         |
| 11     | `activeInterfaces`                                                                                                                                                                                                       | The operator takes it from the spec                                                                                       | The same                                                                                                                                                                                                                                                                                                                                                              | Stays. The value `dashboard` comes from the Hermes dashboard switch and goes with that switch (#9808)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | None                                                                                         |
| 12 NEW | A `kubectl` call, in the tool fields of row 1                                                                                                                                                                            | None for the sandbox shell of the platform agent: its `kubectl` goes through `kube-proxy`, which the poller does not read | The same. By default a worker's `kubectl` goes through `kube-proxy` today: the operator points the worker pods at it when `kube-proxy` admits profile workers. Only a worker that is not routed sends its `kubectl` to the broker. `kube-proxy` counts its requests in `kubeagents_kube_proxy_requests_total`, with no label for the caller                           | No count is needed: the move to profiles changes nothing here. The docs say that the tool fields count the commands of the broker. A reading of the `kube-proxy` counter needs no new network rule, because the operator peer rule on that port exists; this design does not propose it                                                                                                                                                                                                                                                                                                                                                                                                       | None                                                                                         |
| 13 NEW | Outside `status.usage`: the storage status and the conditions `DataVolumeNearlyFull` and `ScopeUndeclared` (from the watcher's listener), and the condition `KanbanDispatcherFailing` (from the `chat_metrics` listener) | The same two listeners                                                                                                    | No source when the two listeners leave                                                                                                                                                                                                                                                                                                                                | Not decided here. The design of #9808 has a row for these four                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | The owner of #9808                                                                           |

## Who reads the fields

- **The cron idle policy** reads `lastHumanActiveTime`. It runs with Hermes and goes with it;
  the inventory row "Cron idle policy" has its own decision.
- **Sizing `auto`** reads the two cluster gauges. With both absent, the cluster count is unknown
  and the floor is the small tier. So the build of row 7 lands before the watcher moves. The
  sizing scan of the installer reads the same two gauges from the live status (row 7).
- **The health rules of the chart** read the fields through the operator's gauge.
  `KubeAgentsBackgroundTasksGivingUp` cannot fire after Hermes leaves (row 8). Without row
  7, `KubeAgentsClustersUnwatched` has no series. `KubeAgentsChatTurnsErroring` divides
  `chatTurnsErroredTotal` by `chatMessagesInboundTotal`, and the two do not cover the same work
  (row 5). `KubeAgentsNegativeFeedback` reads `negativeFeedbackTotal`, which no longer has a
  thumbs-down emoji on Slack (row 6). `KubeAgentsStalledOnboarding` reads `lastHumanActiveTime`
  and `chatMessagesInboundTotal`, which then move from the chat messages of the A2A gateway only
  (rows 5 and 10).
- **The feedback summary and the web console** show the fields. A counter whose source stopped
  shows a flat number there.

## The row for the security approver

Row 7 can add one ingress rule of the form that the operator has today for the Hermes pod, the
broker, the exec tier, the A2A gateway and `kube-proxy`: `operatorMetricsIngressRule` admits the
pods of the operator, in the namespace of the operator, on one metrics port. The read is a GET of
`/metrics` with no credential
([Security and privacy](usage-counters-producer.md#security-and-privacy)). The body is the
watcher's body of today, at the pod that #6572 moves the watcher to.

The security approver decided row 7 on 2026-12-18
([the answer](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7848149689)):
"yes. It's a new ingress rule, the same shape as today's." And on the rule of today: "Drop the old
rule on the state pod unless" question 3 "still uses it." The answer names that question by a short
name. Question 3 is in
[the list](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7821332675) that asked
both questions: the NetworkPolicy of the state pod, rows 17 and 33 of the design of #9808. The
state pod is the pod that runs Hermes today.

The answer gives the build of row 7 two terms:

- The rule at the watcher's new pod is a new ingress rule, of the same shape as today's.
- The old rule on the state pod goes, unless question 3 still uses it.

The answer does not say if question 3 still uses the old rule. This page reads "the old rule" as
the rule of today that row 7 replaces: on the NetworkPolicy of the pod that runs Hermes, the
operator's pods on the watcher's metrics port. In the code of today, the storage reading uses that
rule. The watcher's listener serves the figures of the data volume beside its counters, and the
poller reads both through that rule. A second rule of today admits the metrics scraper on the same
port. Rows 17 and 33 of the design of #9808 keep one rule on the state pod: the operator's pods
and the metrics scraper on one metrics port, for the storage reading. They name no port. This page
does not decide if question 3 still uses the old rule when the watcher leaves: the build of those
rows names the port that the listener container then serves. With the watcher's port of today,
question 3 still uses the old rule. With another port, it does not.

Row 8 adds no rule. Its other way would add one: today the fence of the dispatcher admits only the
namespace of the collector, and its text says "No operator rule: the operator reads none of these
counters." The whole body of that listener would cross: the ends by profile and tier, the duration
histogram, and the worker-state split.

## The build list

Each item is one pull request, with the "Done when" line that it closes.

1. The watcher's listener at its new home: the poller target and the fence rule, with the build of
   #6572 (row 7; D1). The old rule of the state pod goes or stays by the term of the security
   approver.
2. At the removal of Hermes: the poller drops its `chat_metrics` target and its read of the
   `is-leader` label, the docs name the source and the limits of each field (rows 5, 6, 8 and 12),
   and the chart's rule `KubeAgentsBackgroundTasksGivingUp` goes (D2). The design of #9808 says
   what the storage status and the three conditions of row 13 show.
3. The origin readings follow the ledger of #6669 (row 9; D3).

## Done when

1. D1: with the watcher at its new home, `clustersRegistered`, `clustersMonitored`,
   `eventsIngestedTotal` and the triage half of `sessionsTotal` have a reading from there, or the
   docs say what each one shows.
2. D2: the poller has no target for a listener that does not exist and reads no `is-leader` label,
   the docs name the source of each field, and no rule of the chart reads a field that cannot move.
3. D3: the nine origin fields have a reading, or the docs say that they are absent, by the decision
   of #6669.

## What stays out

- The metrics, the logs and the traces of a profile pod
  ([`profile-pod-telemetry.md`](profile-pod-telemetry.md)). A worker pod gets no metrics port here.
- A new field of `status.usage`, and a split of a field by profile.
- An idle policy for AgentSchedule.
- Any change of code. This document changes none.

## Where the facts are

Paths are from the root of the repository; `op/` is `k8s-operator/internal/controller/`.

- The six groups of the poller: `op/usage_counters_poller.go` 1024-1042; the interval, line 88; the
  `is-leader` label, 78-82 and 1000-1001.
- The 44 fields: `k8s-operator/api/v1alpha1/common_types.go` 3757-4303; absent after two polls,
  4091-4099 and 4216-4239.
- Which listener feeds which counter: `op/usage_counters_fold.go` 100-107 and 124-139. The same
  two listeners outside `status.usage`: `op/usage_counters_scrape.go` 258-285. The watcher's body
  has the figures of the data volume: the same file, 271-276 and 1020-1024.
- The operator peer rule: `op/platformagent_manifests.go` 7766, used at 7791, 7893 and 7909, in
  `op/credential_proxy_exec_tier.go` 585, `op/platformagent_a2a_manifests.go` 7675 and
  `op/kube_proxy_manifests.go` 591. The scraper's rule on the watcher's port:
  `op/platformagent_manifests.go` 7881-7890.
- The doors are not in the message count: `a2a/gateway/metrics.go` 178-182. The task counter has
  each task: `common_types.go` 3914-3919. A run that a trigger starts:
  `a2a/gateway/trigger_ingress.go` 576-680. A chain counts one time: the row "Metrics" of "What
  profile work ships today" in `profile-pod-telemetry.md`.
- The report of a scheduled run in the home channel: `a2a/gateway/scheduled_reports.go` 1124-1132.
- The route of a worker's `kubectl`: `op/kube_proxy_profiles.go` 62-80 and 191-200. The commands
  of each role at the exec route: `agents/platform/scripts/credential_proxy.py` 3284-3293 and
  14984-14993. The request counter of `kube-proxy`: `k8s-api-proxy/pkg/k8sapiproxy/metrics.go`
  23-27.
- The forge login of the broker: on github.com the forge runs the `gh` CLI
  (`agents/platform/scripts/providers/github/forge.py` 288-289) with a brokered credential (line
  373), and the broker gives `gh` one login store (`agents/platform/scripts/credential_proxy.py`
  15720). The sweep lists by that login: `agents/platform/scripts/vcs_readings.py` 1-11 and
  1222-1278; the stockout branch prefix, 328-330.
- The dispatcher's counter and its ends: `a2a/dispatch/metrics.go` 14-33, 51-69 and 84-122. Its
  failure reaches the A2A gateway: `a2a/dispatch/notice.go` 148-152 and `a2a/gateway/relay.go`
  518-528. Its fence: `op/platformagent_a2a_dispatcher.go` 215-246. The start-time series that the
  poller reads: `op/usage_counters_scrape.go` 78.
- The count of scheduled runs: `op/agentschedule_controller.go` 279-290.
- Slack reactions and the gave-up cards: the rows `negativeFeedbackTotal` and
  `backgroundTasksGaveUpTotal` of "Counter sources" in `usage-counters-producer.md`.
- The origin ledger: `agents/chat/defaults/plugins/chat_metrics/metrics.py` 100-111.
- The move of the watchers: the item "Migrating `k8s-event-watcher` and `drift-detector`" of
  `scheduling-on-profiles.md`, phase 2.
- The readers: `agents/chat/scripts/cron_idle_policy.py` 1-20; `op/sizing_profile.go` 2186-2193;
  `scripts/installer/installer_common.sh` 4678;
  `charts/kube-agents/templates/platform-agent-health-rules.yaml` 159-237.
