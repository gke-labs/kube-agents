---
title: AgentSchedule fields
description: Every spec and status field of the AgentSchedule custom resource, generated from the operator's Go API types.
sidebar:
  order: 10
---

<!-- BEGIN GENERATED: crd-fields-agentschedule -->
<!-- Regenerate with: make docs-generate -- do not edit by hand. -->
<!-- prettier-ignore-start -->

Every field of the `AgentSchedule` resource's `spec` and `status`, generated from the operator's Go API types. The standard Kubernetes `apiVersion`, `kind` and `metadata` are not listed. A field whose type comes from the Kubernetes API (`corev1`, `metav1`, `networkingv1`, `resource.Quantity`) names that type and is not expanded; the Kubernetes API reference describes it. The CRD leaves the inside of those types undescribed too, to stay small, so `kubectl explain` prints no text below such a field; run it on the built-in resource that uses the type instead (`kubectl explain pod.spec.volumes` for `corev1.Volume`). Paths read `parent.child`, with `[]` for each item of a list and `{}` for each value of a map. Each description is the opening paragraph of the field's documentation, plus its deprecation notice when it has one, and names other fields in their Go spelling (`MaxSessions` for `maxSessions`); `kubectl explain agentschedule.spec.<field>` (`agentschedule.status.<field>` for a row of the Status table) prints the whole text. The Constraints column lists the schema bounds on a field: allowed values, ranges, lengths and patterns. The API server also enforces CEL rules on these fields and on whole sections, which the column does not show; `kubectl get crd agentschedules.kubeagents.x-k8s.io -o yaml` lists them under `x-kubernetes-validations`, each with the message the API server returns when a value breaks it. For what the fields do together, read the [AgentSchedule CRD](/operator/agentschedule-crd/) guide.

## Spec

| Field | Type | Required | Default | Constraints | Description |
| ----- | ---- | -------- | ------- | ----------- | ----------- |
| `schedule` | `string` | yes |  | max length `128` | Schedule is a 5-field cron expression, read in spec.timeZone (UTC when unset). |
| `timeZone` | `string` | no |  | min length `1`; max length `64`; pattern `^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*$` | TimeZone is the IANA time zone spec.schedule is read in, such as Europe/Paris, as CronJob's spec.timeZone takes; unset or UTC reads it in UTC, and Local is refused. Every local time the schedule matches fires once: a time a daylight-saving change repeats fires at its first occurrence, and a time a change skips fires as far past the gap as it was into it (02:30 on a day 02:00 becomes 03:00 fires at 03:30), as Hermes' scheduler did. A name the operator's time zone database doesn't hold reads Accepted=False UnknownTimeZone and never fires. A built-in schedule is read in UTC: one that names another zone, Local included, reads Accepted=False InvalidSchedule (UTC or an alias of it is accepted, and an unknown zone reads UnknownTimeZone). |
| `suspend` | `boolean` | no |  |  | Suspend skips every run while true. A slot that passes while suspended is counted, not run later. |
| `profileRef` | `object` | yes |  |  | ProfileRef is the AgentProfile the runs go to. A built-in schedule's must allow the unattended tier. A user schedule's must exist and not set scriptsOnly: its runs go at its creator's tier and ask a prompt. |
| `profileRef.name` | `string` | yes |  | min length `1`; max length `63` | Name is the AgentProfile's name, in the schedule's namespace. |
| `prompt` | `string` | no |  | min length `1`; max length `16384` | Prompt is what each run asks. Exactly one of prompt and script is set. |
| `script` | `string` | no |  | min length `1`; max length `63`; pattern `^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$` | Script names a helper script each run executes in place of a model turn: one of the profile's spec.scripts, by name, never a path. It is a DNS-1123 label (no dots), as the run's trigger carries it. Exactly one of prompt and script is set. Only a built-in schedule, one the PlatformAgent renders, may name a script: any other schedule that does is not accepted, and never runs. |
| `parameters` | `map[string]string` | no |  | max properties `16` | Parameters are passed to each run as task parameters, at most 16, the bound every task submission has. A built-in schedule's report stream is its own name, carried on its trigger, not a parameter. |
| `skills` | `[]string` | no |  | max items `16` | Skills the run asks the profile to use. A script run takes none: set it only with prompt. |
| `writes` | `[]string` | no |  | max items `4`; items one of `proposal` | Writes are the write families the PlatformAgent's spec.schedules.unattendedWrites opts this schedule into, cut to the families its built-in takes. The operator copies them here so that the schedule shows them; nothing reads them to give a permit. Only a built-in schedule, one the PlatformAgent renders, may carry them: any other schedule that does is not accepted, and never runs. |
| `settings` | `object` | no |  |  | Settings are the install's settings for the built-in's helper script, which the operator copies from the PlatformAgent (stallWatch from spec.harness.stallWatch, always set, empty when the PlatformAgent sets nothing). The gateway hands them to the run's script and every script child of the run as one file. Only a built-in schedule, one the PlatformAgent renders, may carry them: any other schedule that does is not accepted, and never runs. |
| `settings.stallWatch` | `object` | no |  |  | StallWatch is spec.harness.stallWatch, for the stall watch's script. |
| `settings.stallWatch.excludeNamespaces` | `[]string` | no |  | max items `100`; items max length `63`; items pattern `^[a-z0-9]([-a-z0-9]*[a-z0-9])?$` | ExcludeNamespaces names namespaces the watch never reads, on every cluster, in addition to the system namespaces it always skips. Matched exactly. An open alert in a namespace added here is closed with a note that the namespace was excluded. |
| `settings.stallWatch.minStallAgeMinutes` | `integer` | no |  | min `0`; max `1440` | MinStallAgeMinutes holds a new alert until one of the namespace's stalls has lasted at least this long. The age is the longer of what stall_report.py measures on the object and how long the watch has seen it. A stall that is younger stays in the watch's ledger and is checked again on each run; an object that joins a namespace with an open alert is not held. Absent or 0 alerts on the first run that sees the stall. |
| `settings.stallWatch.kinds` | `[]string` | no |  | max items `20`; items max length `253`; items pattern `^([a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*\|\*(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)+)$` | Kinds replaces the watch's default list of resources to scan (Deployments, StatefulSets, DaemonSets, Jobs, Gateway API Gateways and HTTPRoutes, cert-manager Certificates, and `*.cnrm.cloud.google.com`, every Config Connector kind the cluster serves). Each item is a kubectl resource name such as `deployments` or `gateways.gateway.networking.k8s.io`, or a group wildcard `*.<suffix>` for every namespaced kind whose API group ends in the suffix; the watch reads a wildcard's kinds only in the namespaces where it found their objects. The single item `all` scans every namespaced kind the cluster serves, one read per kind per namespace, which is slow on a large fleet. Absent or empty keeps the default list. Secrets, ConfigMaps, Events, Endpoints, EndpointSlices, ControllerRevisions and Leases are refused: the scan reports nothing from them, and a Secret listing would carry every body. |
| `delivery` | `object` | no | `{}` |  | Delivery is where each run's report goes. Omitted, it is the home channel (chat). |
| `delivery.mode` | `string` | no | `chat` | one of `chat`, `local` | Mode is chat (the home channel, or for a built-in schedule its destination in the PlatformAgent's spec.schedules.destinations) or local (kept, not posted). |
| `delivery.silentWhenClean` | `boolean` | no |  |  | SilentWhenClean posts nothing for a run that found nothing. |
| `delivery.jobKey` | `string` | no |  | max length `63`; pattern `^[a-z0-9]([-a-z0-9]*[a-z0-9])?$` | JobKey groups a schedule's posts into one thread per UTC day. It keys stored reports, so it is a DNS-1123 label. It defaults to the schedule's name, which a schedule that runs already has to be. |
| `concurrencyPolicy` | `string` | no | `Forbid` | one of `Forbid` | ConcurrencyPolicy is Forbid, the one policy: a slot that comes due while a run is still going is skipped and counted. |
| `startingDeadlineSeconds` | `integer` | no | `900` | min `60`; max `86400` | StartingDeadlineSeconds is how late a slot may still start. A slot missed by more (an operator outage, a gateway that stayed down) is counted and skipped. Defaults to 900. |
| `activeDeadlineSeconds` | `integer` | no |  | min `60`; max `86400` | ActiveDeadlineSeconds is a deadline for each run that isn't applied yet: the gateway validates it and doesn't pass it to the run, so a run is bounded by the profile's lifecycle.activeDeadlineSeconds (capped by the install's maxTaskDeadlineSeconds), counted from when the run starts. A run that reported no terminal past the profile's queue timeout, its Job's start, that deadline and a grace is recorded Lost. A value other than the deadline runs get is noted on the Accepted condition. Set a helper script's own bound with the profile's spec.scripts[].timeoutSeconds. |
| `maxTurns` | `integer` | no |  | min `1`; max `1000` | MaxTurns caps how many model calls each turn of the run may make, as its profile's turn budget (spec.harness.maxTurns, else the worker's default of 20) does; a turn that resumes the run (a later message, the answer after a delegation) counts again from zero. The run's turns get the lower of the two: a schedule can lower the profile's cap, not raise it, and a value above it leaves the profile's cap, which the Accepted condition notes and the worker logs. A task the run delegates to keeps its own profile's cap. A script run takes none: set it only with prompt. |

## Status

| Field | Type | Required | Default | Constraints | Description |
| ----- | ---- | -------- | ------- | ----------- | ----------- |
| `observedGeneration` | `integer` | no |  |  | ObservedGeneration is the .metadata.generation last reconciled. |
| `lastScheduleTime` | `metav1.Time` | no |  |  | LastScheduleTime is the last slot that was run. |
| `nextScheduleTime` | `metav1.Time` | no |  |  | NextScheduleTime is the next slot due. |
| `schedule` | `string` | no |  |  | Schedule is the cron expression NextScheduleTime was computed from. A spec.schedule that differs moves the next slot to the new schedule's. |
| `timeZone` | `string` | no |  |  | TimeZone is the spec.timeZone NextScheduleTime was computed in, empty for UTC and its aliases. A spec.timeZone that differs moves the next slot to the new zone's. |
| `pendingSlot` | `object` | no |  |  | PendingSlot is a claimed run not yet accepted by the gateway. |
| `pendingSlot.slotTime` | `metav1.Time` | yes |  |  | SlotTime is the slot being run (now, for a run-now). |
| `pendingSlot.idempotencyKey` | `string` | yes |  |  | IdempotencyKey identifies this run to the gateway. |
| `pendingSlot.runNow` | `string` | no |  |  | RunNow is the run-now token this slot answers, when it is one. |
| `pendingSlot.claimedAt` | `metav1.Time` | yes |  |  | ClaimedAt is when the slot was claimed; the starting deadline is counted from it for a run-now. |
| `activeTaskID` | `string` | no |  |  | ActiveTaskID is the run in flight, if any. |
| `activeTaskStartedAt` | `metav1.Time` | no |  |  | ActiveTaskStartedAt is when the run in flight was accepted. |
| `activeTaskDeadlineSeconds` | `integer` | no |  | min `1` | ActiveTaskDeadlineSeconds is the deadline of the run in flight, in seconds after ActiveTaskStartedAt, as given when it was accepted. |
| `lastTaskID` | `string` | no |  |  | LastTaskID is the most recent run's task. |
| `lastCompletionTime` | `metav1.Time` | no |  |  | LastCompletionTime is when the most recent run ended. |
| `lastOutcome` | `string` | no |  | one of `Succeeded`, `Failed`, `Cancelled`, `Lost` | LastOutcome is how the most recent run ended. |
| `lastReason` | `string` | no |  | pattern `^[A-Za-z0-9._-]{1,64}$` | LastReason is the last run's Reason. |
| `lastHandledRunNow` | `string` | no |  |  | LastHandledRunNow is the last run-now token acted on. |
| `lastHandledStop` | `string` | no |  |  | LastHandledStop is the last stop token acted on. |
| `stoppedTaskID` | `string` | no |  |  | StoppedTaskID is the run in flight a stop was sent for, until it settles: a run-now asked for meanwhile waits for it to end rather than adopting it. |
| `skipCounts` | `object` | no |  |  | SkipCounts counts slots that did not run. |
| `skipCounts.alreadyRunning` | `integer` | yes |  |  | AlreadyRunning: the last run was still going (Forbid). |
| `skipCounts.missedWindow` | `integer` | yes |  |  | MissedWindow: the slot was more than the starting deadline late. |
| `skipCounts.suspended` | `integer` | yes |  |  | Suspended: the schedule was suspended. |
| `skipCounts.idleHeld` | `integer` | no |  |  | IdleHeld: nobody had written to the install for long enough that the idle hold kept a built-in, migrated or chat-made schedule's slot from running (the CRON_IDLE_THROTTLE_DAYS and CRON_IDLE_HIBERNATE_DAYS stages). |
| `skipCounts.gatewayUnavailable` | `integer` | yes |  |  | GatewayUnavailable: the gateway did not accept the run within the starting deadline. |
| `skipCounts.rateLimited` | `integer` | yes |  |  | RateLimited: the gateway refused the run under the trigger's cap. |
| `skipCounts.creatorUnauthorized` | `integer` | no |  |  | CreatorUnauthorized: the gateway refused a user schedule's run because its creator isn't accepted: the install no longer has an identity for them, or the target profile's allowlist excludes them. |
| `skipCounts.runClaimsOff` | `integer` | no |  |  | RunClaimsOff: the gateway refused a user schedule's run because it mints no run claims; user schedules need run claims on. |
| `postFailed` | `integer` | no |  |  | PostFailed counts runs whose report the gateway couldn't post to chat, after its redeliveries or with no time left to try (Delivery post_failed). |
| `postUnknown` | `integer` | no |  |  | PostUnknown counts runs whose report post started or timed out with no outcome (Delivery post_unknown): it may be in the channel, and the gateway never posts it again. |
| `deliveryFailing` | `boolean` | no |  |  | DeliveryFailing is true from the run whose post failed for the second time with no post between (post_failed twice in a row, silent, local and post_unknown runs being no evidence either way) until a run's report is posted again. It outlives the runs RecentRuns keeps, so a streak that silent runs push out of the list still counts: the PlatformAgent's ChatDeliveryHealthy condition reads it. |
| `deliveryFailingReason` | `string` | no |  | pattern `^[a-z][a-z0-9_]{0,63}$` | DeliveryFailingReason is the gateway's reason token on the newest failed post while DeliveryFailing holds. |
| `recentRuns` | `[]object` | no |  | max items `10` | RecentRuns are the last ten runs, newest first. |
| `recentRuns[].taskID` | `string` | yes |  |  | TaskID is the run's task. |
| `recentRuns[].slotTime` | `metav1.Time` | yes |  |  | SlotTime is the slot it ran for. |
| `recentRuns[].completionTime` | `metav1.Time` | no |  |  | CompletionTime is when it ended. |
| `recentRuns[].outcome` | `string` | yes |  |  | Outcome is how it ended. |
| `recentRuns[].delivery` | `string` | no |  | one of `no_delivery`, `local`, `silent`, `stored_no_home`, `posted`, `post_failed`, `post_unknown` | Delivery is how its report was delivered, once that is final: posted, stored for want of a home channel, kept local, silent when clean, not delivered, post_failed when the gateway gave up posting it, or post_unknown when a post started or timed out with no outcome, so it may be in the channel and is never retried. Empty until the gateway reports a final value, and on a run it never does. |
| `recentRuns[].deliveryReason` | `string` | no |  | pattern `^[a-z][a-z0-9_]{0,63}$` | DeliveryReason is why the report was not posted, beside a Delivery of post_failed or post_unknown: one of the gateway's fixed tokens, and never the chat platform's error text, which stays in the gateway's log and its record of the report. channel_refused: the channel was refused, by the platform (the bot is not a member, or the channel is archived or not found) or by the gateway's own check before posting (a channel shared outside the workspace, a direct message, a malformed id). credential_refused: the platform refused the gateway's credential; check the bot token or app credential (invalid, revoked, expired or lacking the scope to post). rate_limited: the platform rate-limited the post. platform_unavailable: the platform could not be reached, timed out or answered with a server error. route_unavailable: the gateway's notify route did not take the post. no_answer: the post was started and no answer came back in time. outcome_lost: a post started and its outcome was never recorded. no_time: the gateway had no time left to post and could not try again later. record_unavailable: the gateway could not read or write the report's record. other: none of these. Empty on any other Delivery, and when the gateway sends none. |
| `recentRuns[].reason` | `string` | no |  | pattern `^[A-Za-z0-9._-]{1,64}$` | Reason is why the run's task ended, as the gateway names it: the bare token of the executor's terminal reason, for example deadline-exceeded, script-timeout or canceled-by-request, and never its detail; or no-stored-report, a completed run whose schedule stores its report that stored none; or no-cluster-in-scope, such a run on an install whose scope holds no cluster; or scope-listing-unavailable, such a run whose cluster listing was unavailable. Empty when the run succeeded, when the task gave no token the gateway knows, and on a Lost run. |
| `migratedRefused` | `object` | no |  |  | MigratedRefused counts a migrated schedule's consecutive runs the gateway refused. At two it stops firing (Accepted=False, MigratedRunRefused), so its Hermes cron copy runs again, until something its basis records changes. Only on migrated schedules. |
| `migratedRefused.count` | `integer` | yes |  | min `0` | Count is the refusals in a row, reset by a run the gateway takes. |
| `migratedRefused.reason` | `string` | no |  | max length `1024` | Reason is the gateway's last refusal. |
| `migratedRefused.since` | `metav1.Time` | no |  |  | Since is when the first refusal in the row came. |
| `migratedRefused.profileUID` | `string` | no |  | max length `128` | ProfileUID and ProfileGeneration are the profile's when refused. |
| `migratedRefused.profileGeneration` | `integer` | no |  |  |  |
| `migratedRefused.agentGeneration` | `integer` | no |  |  | AgentGeneration is the PlatformAgent's generation when refused. |
| `migratedRefused.release` | `string` | no |  | max length `128` | Release is the operator's release when refused. |
| `conditions` | `[]metav1.Condition` | no |  |  | Conditions are the latest observations of the schedule. |

<!-- prettier-ignore-end -->
<!-- END GENERATED: crd-fields-agentschedule -->
