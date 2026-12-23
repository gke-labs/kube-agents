---
title: AgentSchedule CRD
description: Custom resource that runs a prompt, or a built-in schedule's helper script, on an AgentProfile on a cron schedule, each run an Unattended task. On by default.
sidebar:
  order: 9
---

An `AgentSchedule` runs a prompt, or a built-in schedule's helper script, on an `AgentProfile` on a cron schedule. When a slot comes due, the operator submits the run through the A2A gateway as an `Unattended` task, and the profile dispatcher runs it. It is the replacement for the Hermes cron rosters ([scheduling on profiles](https://github.com/gke-labs/kube-agents/blob/main/docs/designs/scheduling-on-profiles.md)).

**On by default.** The operator reads schedules and submits their runs unless its `A2A_AGENT_SCHEDULES` flag is `false`, which the chart's `operator.agentSchedules.enabled: false` sets. With it off, the API server stores schedules and nothing fires. The chart ships no schedules; the operator renders its built-ins.

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: AgentSchedule
metadata:
  name: compliance-audit
  namespace: kubeagents-system
  labels:
    kubeagents.x-k8s.io/origin: builtin # builtin | user
spec:
  schedule: "20 6 * * *" # 5 fields, UTC
  profileRef:
    name: fleet-audit # must allow a tier of the unattended mode
  prompt: Run the daily compliance audit.
  delivery:
    mode: chat # or local
    silentWhenClean: true
```

- The `kubeagents.x-k8s.io/origin` label says who owns a schedule. A schedule runs as `builtin` only when it reads `builtin`, the install's `PlatformAgent` is its controller, and its name is one of the built-in schedules that `PlatformAgent` renders. Only the operator may set, change or remove the `builtin` label or a controller reference, or change a built-in schedule's spec (except `spec.suspend`): an admission policy (`kube-agents-agentschedule-builtin`) refuses anyone else. Annotations such as `run-now`, and suspending a built-in schedule (`spec.suspend`), still pass. A schedule labelled `builtin` that isn't one the operator renders reads `Accepted=False` (`BuiltinNotFromOperator`). Any other schedule is a user schedule.
- A user schedule needs a creator: the `kubeagents.x-k8s.io/created-by-backend` and `created-by-subject` annotations, which the schedule tool will stamp (it isn't shipped yet). The backend is the creator's chat backend, such as `slack`, and the subject is the gateway's pseudonym for them (`hmac:` and 32 lowercase hex digits). Without them, or with either in another form, it reads `Accepted=False` (`NeedsAdoption`). An install admits its 32 oldest user schedules that would otherwise run, by creation time, and none may fire more often than every 5 minutes; past either limit one reads `UserLimitExceeded`. Its profile must exist, but its tiers aren't checked here, since a schedule with a creator runs at the creator's tier, resolved when it fires. A migrated schedule's are (below).
- A creator also needs its provenance: `kubeagents.x-k8s.io/created-under-policy`, stamped with it, naming the creator admission policy in force (its `metadata.uid`). A creator without it, or naming a policy since recreated, reads `NeedsAdoption`.
- Only the operator may set or change the creator annotations or the provenance, and anyone else's change to a schedule's spec (except `spec.suspend`) must remove them: an admission policy (`kube-agents-agentschedule-creator`) refuses anyone else. On a schedule that names a creator, the same policy lets only the operator or an admin add or change `run-now`. The A2A gateway the namespace's [ScheduleRunners](/operator/schedulerunners-crd/) names may also do some of this; that page says what. Where that policy isn't in place (Kubernetes 1.29, `admissionPolicy.enabled=false`, a manual install whose operator lacks `A2A_AGENTSCHEDULE_CREATOR_POLICY=true`, or a policy or binding deleted or changed from how it ships), every user schedule reads `Accepted=False` (`CreatorPolicyMissing`).
- A migrated schedule, one the Hermes cron import made (the label `kubeagents.x-k8s.io/migrated-from: hermes-cron` and the annotation `kubeagents.x-k8s.io/migrated-job-id`, and no creator), needs no creator: it runs at the built-in `unattended` tier, which its profile must allow, or it reads `ProfileTierDisallowed`. Admitted migrated schedules count toward the 32. Each run must also name a cluster, through a profile pinned to one or the schedule's cluster parameters, since a migrated run gets no report credential. On an unpinned profile with no cluster parameters the schedule reads `Accepted`, but the gateway refuses each run (`tier_not_allowed`).
- Only the operator may create a schedule with those marks, nobody may change them, and on a marked schedule anyone else may change only `spec.suspend`: an admission policy (`kube-agents-agentschedule-provenance`) refuses anyone else. While that policy or its binding is missing or changed from how it ships, every migrated schedule reads `Accepted=False` (`ProvenancePolicyMissing`), and the PlatformAgent's `ProvenancePolicy` condition says why.
- On a marked schedule, the same policy lets only the operator add, remove or change the creator annotations (`created-by-backend`, `created-by-subject`, `created-under-policy`). The creator policy owns them; on a marked schedule they decide whether it runs as migrated, at the unattended tier.
- A migrated schedule created before the policy and its binding were in place, or within a minute after, reads `NeedsAdoption`, since anyone could have set its marks then.
- So does one made from a job that was paused in Hermes, or whose Hermes time zone isn't UTC (`kubeagents.x-k8s.io/migrated-paused` or `migrated-timezone`), whether or not it's suspended.
- One made from a job whose delivery a schedule can't post to yet (`migrated-deliver`) doesn't wait: it posts to the home channel if that was one of its targets, or else runs store-only (`spec.delivery.mode: local`, `migrated-store-only`), keeping each run's report. Its original Hermes record is kept in a Secret the PlatformAgent owns, named by `migrated-original`, with its sha256 in `migrated-original-sha256`.
- The same policy lets only the operator set all of those annotations, when it creates a schedule, and refuses any update that adds, removes or changes them.
- A job held for its time zone is released from that hold once `spec.timeZone` names the zone in `migrated-timezone`, so it fires at the local hours it fired at in Hermes. A paused hold on the same job still applies. Only the operator can set `spec.timeZone` on a migrated schedule.
- User schedules don't fire yet: an admitted one reads `Accepted=False` (`UserSchedulesDeferred`) until a later change lets the operator submit them.
- The name is a dot-free DNS-1123 label of at most 63 characters, because each run's trigger is `schedule/<name>`. A schedule with any other name reads `Accepted=False` (`InvalidName`).
- Each run either asks `prompt`, or runs `script` with no model turn; a schedule sets exactly one of them. `script` names one of the profile's [`spec.scripts`](/operator/agentprofile-crd/), by name, never a path. Only a built-in schedule may name a script: any other schedule that does reads `Accepted=False` (`InvalidSchedule`) and never fires. A script the profile's `spec.scripts` doesn't list reads `Accepted=False` (`ProfileScriptUnknown`), and the schedule is accepted once the profile lists it, with no edit to the schedule. A script schedule takes no `skills` or `maxTurns`; the API server refuses one that sets either.

  A prompt schedule on a profile that sets [`scriptsOnly`](/operator/agentprofile-crd/) reads `Accepted=False` (`ProfileScriptsOnly`) and never fires. A user schedule always asks a prompt, so it can't run on such a profile.

- `schedule` is a standard 5-field cron expression, as a Kubernetes `CronJob` reads it, read in `timeZone` or, with none, in UTC. It takes no time zone prefix.
- `timeZone` is an IANA time zone name, such as `Europe/Paris`, as `CronJob`'s `spec.timeZone` takes. `UTC` is the same as none, and `Local` reads `Accepted=False` (`InvalidSchedule`). A name the operator's time zone database doesn't hold reads `Accepted=False` (`UnknownTimeZone`) and never fires. Every local time `schedule` matches fires once, as Hermes' scheduler fired it. A time a daylight-saving change repeats fires at its first occurrence. A time a change skips fires as far past the gap as it was into it: in America/New_York, `30 2 * * *` fires at 03:30 on the day 02:00 becomes 03:00. So an hourly schedule doesn't fire in the repeated hour. A built-in schedule is read in UTC: a `timeZone` naming another zone reads `InvalidSchedule`.
- `profileRef` names an `AgentProfile` in the same namespace. A built-in schedule's profile must list a tier of the unattended mode in `allowedTiers`: `unattended`, or a [`Tier`](/operator/tier-crd/) whose mode is unattended; a user schedule's profile must exist and not set `scriptsOnly`, and a migrated schedule's must also list `unattended`. A schedule whose profile is missing, a built-in schedule whose profile lists no unattended-mode tier, a migrated one whose profile doesn't list `unattended`, or a user schedule on a scriptsOnly profile reads `Accepted=False` and never fires.
- A schedule on the `fleet-audit` or `helpers` profile runs only while the admission policy that pins that profile is in force, where the install expects it. That is where the chart's pin document says the policy renders, is malformed or has no entry for the profile. Otherwise it reads `Accepted=False` (`ProfilePinNotInForce`): no slot fires, a slot claimed before the refusal and not yet taken is dropped, and a `run-now` asked for meanwhile is marked handled; neither runs later. A run in flight is still tracked, and a stop token still ends it. It is accepted again once the policy is in force; the operator looks every 2 minutes. The PlatformAgent's `BuiltinSchedules` condition says why.
- A schedule on `helpers` is held to its policy the same way where the operator has no pin document, or where the broker's helper routes are on. With no pin document, as on an install made without the chart, a schedule on `fleet-audit` runs as it would without the policy, and the PlatformAgent's `FleetAuditNotGated` condition says so.
- If a slot dropped there was submitted and got no answer, the gateway may have started its run. The operator then leaves a `ClaimDroppedOutcomeUnknown` Warning event naming the slot (its time, or the `run-now` token) and the submission's idempotency key. A slot never submitted, or one the gateway refused, gets none.
- `concurrencyPolicy` is `Forbid`, the only value: a slot that comes due while the last run is still going is skipped and counted in `status.skipCounts.alreadyRunning`.
- The operator renders the built-in schedules while schedules are on. These ship, each a shadow run that posts nothing:
  - `compliance-audit-canary`, `fleet-consistency-drift-canary`, `ai-security-audit-canary`, `upgrade-retrospective-canary`, `obtainability-audit-canary` and `security-patch-orchestrator-canary` run the compliance, fleet drift, AI workload security, upgrade retrospective, obtainability and upgrade and patch readiness audits. They keep their reports in the report store, and render only while the chart's `profiles.fleetAudit` is enabled (off by default).
  - `feedback-prompt-canary` runs the feedback prompt's script on the helpers profile and keeps its decision in the report store. It renders only while `profiles.helpers` is enabled (off by default).
  - `memory-dream-canary` runs the decision-memory dream pass's script on the helpers profile, hourly. It records which managed repositories a live run would dream for (up to six a run) in the report store, and runs no curator command. It renders only while `profiles.helpers` is enabled (off by default).
  - `sa-role-watch-canary` runs the service-account role watch's script on the helpers profile hourly, on the PlatformAgent's management project and namespace. It renders only while a helpers profile in the release namespace passes the pins of the chart's `kube-agents-helpers-script-paths` admission policy and the PlatformAgent sets `spec.harness.projectId`. Otherwise it is removed. Where that profile is installed, the PlatformAgent's `BuiltinSchedules` condition then reads `BuiltinWithheld` and says why. Where the policy doesn't ship (`admissionPolicy.enabled` off, or Kubernetes before 1.30), the row isn't rendered, no condition is written, and the operator logs that once.
  - `onboarding-canary` is onboarding's shadow inventory of the fleet, on the fleet-audit profile. It runs only by run-now, and doesn't run yet: the operator's first-boot run-now, set once on a session-route install less than a day old, ships off until its eval case has had three green nights. It renders only while `profiles.fleetAudit` is enabled.
- A built-in's name is reserved: a schedule you create under one is deleted and replaced by the built-in. Pause a built-in through the PlatformAgent's `spec.schedules.overrides`, keyed on the schedule's name, or pause every built-in but a run-now-only one with `spec.schedules.suspendAll`. While `suspendAll` is set, the operator puts back a `spec.suspend` you clear on the schedule itself; use an override with `suspend: false` to run one.
- A built-in that posts to chat can post to a channel other than the home channel, through the PlatformAgent's [`spec.schedules.destinations`](/operator/platformagent-crd/#a-schedules-reports-in-another-channel). A canary and a schedule you create take none.
- `writes` lists the write families the PlatformAgent's [`spec.schedules.unattendedWrites`](/operator/platformagent-crd/#unattended-writes-of-a-schedule) opts a built-in into. The operator copies them to the schedule, and nothing reads them to give a permit. No built-in that ships takes a family, so the field stays empty. A schedule you create that sets `writes` is not accepted.
- `parameters` (at most 16) go to each run as task parameters. A built-in schedule's report stream is its own name, carried on its trigger, never a parameter.
- `delivery.jobKey` groups a schedule's posts into one thread per UTC day. It's a DNS-1123 label, defaulting to the schedule's name.
- `startingDeadlineSeconds` (default 900) is how late a slot may still start. After an outage, one late slot runs if it is still inside the deadline, and the rest are counted once in `status.skipCounts.missedWindow`.
- A run is bounded by its profile's `lifecycle.activeDeadlineSeconds`, capped by the install's `maxTaskDeadlineSeconds` and counted from when the run starts. A run that reports no end within the profile's queue timeout, five minutes for its Job to start, that deadline and five minutes more is recorded `Lost`, and the schedule moves on. The schedule's own `activeDeadlineSeconds` isn't applied to the run yet; a value that differs from what the run gets is noted on the `Accepted` condition. Bound a helper script with the profile's `spec.scripts[].timeoutSeconds`.
- The run keeps the queue timeout and deadline it had when it was accepted, in `status.activeTaskDeadlineSeconds`. A profile edit during the run doesn't change them, except that a deadline raised while the run may still be queued is taken up.
- `maxTurns` caps how many model calls each turn of the run may make, below the profile's turn budget (`spec.harness.maxTurns`, else the worker's default of 20). Each turn gets the lower of the two, so a schedule can lower the profile's cap but not raise it. A value above it is noted on the `Accepted` condition. A turn that resumes the run, such as the answer after a delegation, counts again from zero, as it does under the profile's budget. A task the run delegates to keeps its own profile's cap.
- `suspend: true` skips every slot. A slot that passes while suspended is counted, not run later. A `run-now` still runs: it is an explicit request.
- Editing the spec (a new `schedule`, say) moves the next slot to the new schedule's next one from now.

**Run it now.** Setting the annotation `kubeagents.x-k8s.io/run-now` to a new value starts one run, or adopts the run already in flight, without moving the cadence:

```sh
kubectl annotate agentschedule compliance-audit kubeagents.x-k8s.io/run-now="$(date -u +%s)" --overwrite
```

On a schedule that names a creator, only the operator, an admin (a member of `system:masters`; on GKE, IAM-authenticated users usually aren't), or the gateway the namespace's ScheduleRunners names may set or change `run-now`. A run-now runs the schedule at its creator's tier. Anyone may remove it. A user schedule that isn't admitted runs no `run-now`: the operator records the token as handled and leaves a `RunNowIgnored` Warning event saying why.

**Stop the run in flight.** Setting the annotation `kubeagents.x-k8s.io/stop` to a new value ends the schedule's current run through the A2A gateway. A running task is canceled, and one still starting has its Job removed. The run is recorded as `Cancelled`, and the next slot runs as usual:

```sh
kubectl annotate agentschedule compliance-audit kubeagents.x-k8s.io/stop="$(date -u +%s)" --overwrite
```

The value is recorded in `status.lastHandledStop` once acted on, so the same value never stops a later run. With no run in flight, the value is recorded and nothing else happens. A slot still being submitted isn't dropped, because the gateway may already have taken it: the stop waits until it becomes a run, then stops it. A `run-now` set after a stop starts a new run once the stopped one has ended.

A stop that is still being retried, because the gateway hasn't answered yet, stays in effect if the annotation is removed or set back. A `run-now` set meanwhile still waits for that run to end, then starts a new one. The gateway stops only a run it started for this schedule.

**Status is the run ledger.** No run state lives in a pod: `status` holds the next and last slots, the run in flight, the last outcome, the skip counts and the last ten runs. `status.lastReason` says why the last run ended, as the bare reason token the gateway names, such as `deadline-exceeded`.

A built-in run whose schedule stores its report (annotated `kubeagents.x-k8s.io/stored-report: required`) and that completes without storing it is recorded `Failed`, with reason `no-stored-report`, `no-cluster-in-scope` when the install's scope holds no cluster, or `scope-listing-unavailable` when the run's cluster listing was unavailable. The operator also leaves a Warning event naming the run: `RunStoredNoReport`, `RunHadNoClusterInScope` or `RunScopeListingUnavailable`, so alerting on events can tell them apart. Each recent run keeps its own `reason`, and the `Reason` column of `kubectl get agentschedules` shows the last one.

A slot is claimed in `status.pendingSlot` before its submission, with an idempotency key the gateway answers with the same task, so an operator restart neither runs a slot twice nor drops it. The operator also exports `kubeagents_schedule_runs_total{schedule,outcome}` and `kubeagents_schedule_skips_total{schedule,reason}`. The `Submitted` condition shows how the gateway answered the last submission. It reads `False` (`GatewayRefused`, with the gateway's reason) when the gateway refused a run, which drops that slot without retrying it. A user schedule's run refused because its creator is no longer accepted is counted in `status.skipCounts.creatorUnauthorized`, and one refused because the gateway mints no run claims in `status.skipCounts.runClaimsOff`; the next slot asks again.

Only the operator writes a schedule's status, and no agent ServiceAccount can write `AgentSchedule` resources.

See [AgentSchedule fields](/operator/agentschedule-fields/) for every field.
