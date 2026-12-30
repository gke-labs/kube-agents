# Upgrade retrospective: what the last upgrade did, and the fix set up before the next one

**Status:** the collector (work item 1, §5) and the weekly job (work item 2) are on `main`:
`agents/platform/skills/fleet-audit/scripts/upgrade_retrospective.py`; the `upgrade-retrospective`
roster entry and its SOP; the first-run stage's start of it, with or without a repository; the
on-demand route; and the stream's `AUDITS` and `COLLECTOR_AUDITS` entries. Not built: the
`upgrade-retrospective-after-upgrade` roster entry and `upgrade_retrospective_watch.py` (§3.1, and
the SOP's after-upgrade route with them), the readiness watch's `guards.json` reader (§3.5), and
the proof (work item 3). The
[upgrade failure catalogue](upgrade-failure-catalogue.md) is the list of failures it classifies
against, and the [readiness checks](upgrade-readiness-checks.md) are the before-the-upgrade half it
feeds.

## High level summary

The upgrade retrospective is a scheduled review of what each GKE cluster upgrade did to the
workloads on the cluster. A collector script reads each cluster after an upgrade and compares it
with the record from the previous run. The review runs once at install time, at the end of each
weekend, and soon after each upgrade. The report lists Errors, Warnings and Info, with the matching
entry of the upgrade failure catalogue for each incident. For each failure the review writes a
guard, a record the readiness report shows before the next upgrade. Each reviewed cluster also
carries a gate, `clear`, `risk` or `pending`, from the diff and from the log bytes each container
wrote in the week after the upgrade against the week before; the rollout orchestration SOP reads
it before the rest of a cluster family follows. A user can also ask about the last upgrades in
chat and get the same report.

## Requirements

A GKE cluster has a control plane and one or more node pools. GKE upgrades the control plane and
then recreates the nodes of each pool, one node at a time, on the cluster's maintenance schedule.
Most upgrades complete without damage to the workloads. Some upgrades leave a workload down, stuck
or restarting. GKE reports the upgrade as complete in both cases, so the damage is found later,
often by a user. Today the Platform Agent reports what would stop an upgrade before it starts, when
a user asks. No component reviews a cluster after an upgrade and records what the upgrade damaged.
The next cluster meets the same failure.

This design adds a scheduled review, the **upgrade retrospective**. The requirements are:

1. **Run without a request, and answer a request.** The review runs once when the agent is
   installed, over every cluster it finds. It runs again at the end of each weekend. It also runs
   for the cluster an upgrade changed, fifteen to thirty minutes after the upgrade ends, plus the
   job's start time. This holds for a cluster in a project the install has resolved; §3.1 names the
   projects a wake does not reach, which the weekend run reviews. A user can also ask
   for it in their own words, for example "how did the last upgrades go" or "is there anything to
   fix before the next one". The question does not have to name the feature, a cluster or a
   version. If no cluster was upgraded since the last report, the agent answers from that report.
   If a cluster was upgraded, the agent runs the review first.
2. **Review only what changed.** The review examines a cluster when the cluster is new to the agent,
   or when GKE upgraded it since the last review. For a cluster with no change, the report has one
   line that says so. Exception: a cluster that still has a finding from an earlier review is
   checked again for that finding each time. This includes a finding that matches none of the
   twenty failures. A fix made between two upgrades then clears the finding before the next
   upgrade. A finding whose only evidence was events is checked again the same way. The next
   weekend review reads the events and the pods of the object again. It clears the finding when it
   finds no live symptom on the object. A read that fails keeps the finding, and the report names
   the failed read.
3. **Write the `upgrade-retro-report`** with three sections, **Errors**, **Warnings** and **Info**.
   A section can be empty. An entry under Errors or Warnings is one incident on one cluster. An
   incident is one object: a workload, a node or a node pool. It has four parts:
   - **(A) What happened.** The upgrades that ran on the cluster: the component (control plane or
     node pool), the source and target versions, the start and end times, the duration, and the
     result GKE reported (complete or failed).
   - **(B) What failed.** The state of the object after the upgrade (down, stuck or restarting),
     the catalogue failure it matches out of the twenty known failures, the confidence of the
     match, and the evidence.
   - **(C) The warning sign and the fix.** The sign that was visible before the upgrade, whether a
     check the agent already runs reads that sign, and the fix: the change to make before the next
     upgrade, and the change that repairs the cluster now. The text is specific to this object.
   - **(D) The fix, set up.** Two actions happen without a request. The daily readiness check
     learns the failure, so the next pre-upgrade report says that the last upgrade damaged this
     object, for as long as the damage is present. If the install has a GitHub repository, the
     review's one tracked issue carries the checklist of fixes, one entry per cluster and object.
     The next fleet-wide review rewrites the checklist. A failure that is still present keeps its entry. The
     entry says when the review first saw the failure and how many reviews have seen it. The
     review removes the entry when the failure is gone. The review closes the issue when it finds
     nothing.

   A failed upgrade operation is an incident of its own kind: one operation on one cluster. GKE
   reports it as done with an error. Its entry has parts (A) and (C): the operation with GKE's
   error text, and the fix. The entry stays on the checklist until GKE completes a later operation
   of the same kind on the same target. §3.4 defines this incident.

   An incident is an **Error** when the match is certain and the object belongs to the user, when
   GKE reported the upgrade as failed, or when a node did not become ready after its recreation. An
   incident is a **Warning** when the match is tentative, when the object belongs to the cluster's
   system components, when the symptom matches none of the twenty failures, or when a failure from
   an earlier review is still present with no new evidence. An earlier review here is an earlier
   review of the whole fleet, at install or at a weekend. The after-upgrade review reports a failure
   at once, at its grade, and does not write the checklist. The next weekend review grades the
   failure again from its own reads and writes it to the checklist at that grade. The first
   checklist entry for a failure carries its own grade, whatever review found the failure first.
   **Info** lists each cluster that was upgraded or found with no failure, each cluster with no
   change, and each item the review could not read.

   A cluster with no failure is not an empty entry. For such a cluster, part (C) is a pre-flight for
   its next upgrade: the version its release channel moves it to and when, and the known failure
   shapes present on the cluster today, each with its fix. Examples of shapes: a PodDisruptionBudget
   that permits no disruption, a node selector on a label the next version removes, an image from a
   retired registry, a volume attached through a removed in-tree plugin, a DaemonSet that depends on
   the node's network or container runtime, data on local node storage, a single replica behind a
   PodDisruptionBudget, a GPU workload pinned to a driver version, a fail-closed webhook with no
   backend. Part (D) records the baseline for the next review and marks each shape as a risk for
   the readiness check to name before the next upgrade. The line for an unchanged cluster gives the
   date of its last upgrade and its next target version. The line for a cluster the review could
   not read gives the reason. The report lists a cluster in the middle of an upgrade as upgrading
   now. The review reads it after the upgrade ends. Until then, the tracked issue stays open and
   names the cluster as not read. The checklist does not show that cluster's entries while it is
   not read. The review keeps each entry's first-seen date and review count in its own record. The
   entries return with those values when a review reads the cluster and finds the failures. A
   failure that is gone by then leaves no entry. "None" appears only when the count is zero.

4. **Store the report where the agent can read it,** on the storage its tools use, with the latest
   report at a fixed path. Post the headline and the most important findings in chat, each with its cluster and object, from the record `finish` writes; the report carries one block per reviewed cluster with its counts. A weekend with no change posts nothing. A GitHub repository is not required;
   it adds only the tracked issue.
5. **Be testable on the failures the test fleet already contains.** The test fleet has planted
   examples of the catalogue's failures. The first report over that fleet must classify those
   examples correctly, and each example becomes a nightly test.

The review does not upgrade, roll back or change a cluster. A pull request that fixes a manifest
stays a user's "apply", through the route the agent uses for every other proposed change.

## 1. Why

The [readiness checks](upgrade-readiness-checks.md) end with "a diff after the upgrade", and the
[catalogue](upgrade-failure-catalogue.md) says post-upgrade detection is one mechanism for every
entry: watch the operation, then compare pod health against the same measurements taken before.
The diff after the upgrade now runs as the `upgrade-retrospective` job; the guards reader is not
built. The reproductions behind the catalogue measured why it matters: on a surge
upgrade GKE refused the eviction a budget protected for an hour, force-killed the pod, and reported
the operation `DONE` two minutes later while the replacement was still Pending. The symptoms of the
twenty failures sit in pod status, node conditions and `Warning` events that nothing scheduled
read until the retrospective, and what one cluster's upgrade broke never reaches the next cluster's
readiness report.

One thing on the roster and one design shape this one. The fleet audits pair a deterministic
collector (`collect.py`, `patch_readiness.py`) with a governance SOP the Platform Agent follows,
which is the split used here. The daily readiness watch, `upgrade-readiness-watch`, is specified
beside the [readiness checks](upgrade-readiness-checks.md) and is on `main`
(`agents/platform/scripts/upgrade_readiness_watch.py`, the `upgrade-readiness-watch` roster entry):
it produces the before-the-upgrade report and keeps its own state on the gateway's profile volume,
and it does not yet read `guards.json`; this design's (D) lands its guards on the shell's volume
(§3.6), and the guards reader this design adds to the watch reads them as §3.5 states, once the
collector merges.

## 2. Target model

```
upgrade-retrospective (Platform Agent roster: Sunday 18:00 UTC; once, from the Chat Agent's
                       first-run stage after the inventory scan settles)
upgrade-retrospective-after-upgrade (daily 05:00 UTC as a sweep, and woken early by
                       upgrade_retrospective_watch.py after an upgrade, at the latency requirement 1 states;
                       a scoped run over the clusters whose operations are not yet reviewed)
  └─ collector  upgrade_retrospective.py                          deterministic, no model
       ├─ ledger: versions per cluster, last run                   /opt/data/upgrade-retrospective/ledger.json (the shell's volume)
       ├─ select: new (not in ledger) or upgraded (version differs, or an
       │          UPGRADE_MASTER / UPGRADE_NODES operation since the last run)
       ├─ (A) operations in the window, versions before and after
       ├─ (B) symptoms read from the cluster, classified against the catalogue
       ├─ (C) detect-and-mitigate rows from the catalogue table, per finding
       ├─ (D) guards.json merged: new, seen again, gone
       ├─ report.json + the Markdown report (A, B, C, D per cluster)
       └─ the fleet-audit collector manifest: the contract `finish` reads
  └─ Platform Agent, following governance/upgrade_retrospective_sop.md
       ├─ reads the collector's output, tailors (C) to the cluster's objects
       ├─ (D) the stream's one ledger issue, an entry per cluster and object, where a repository is linked
       └─ posts one line per cluster to chat; names the report's path
  └─ upgrade-readiness-watch (daily; reads guards.json once the collector merges)
       └─ reads guards.json (sandbox_exec.read_bytes as agent, §3.5) and prints each live guard in its next report
  └─ on demand: a question about what an upgrade did, or whether upgrades have problems,
       routed by the chat roster and the platform persona to this report; the SOP answers from
       the saved report when it is newer than the last upgrade operation, else runs the collector
```

## 3. Decisions

### 3.1 Trigger: first run, the end of each weekend, and soon after each upgrade

A retrospective is only useful soon after the upgrades it reviews. GKE's automatic upgrades land
inside maintenance windows that most fleets set at night or at weekends, so the run sits at the end
of the weekend, Sunday 18:00 UTC: late enough to see Saturday night's and Sunday's windows in most
time zones, still inside the weekend the requirement names, and before Monday's audits. Events
are a weak witness at that distance: the API server keeps them for one hour by default
(`kube-apiserver --event-ttl`, [Kubernetes reference](https://kubernetes.io/docs/reference/command-line-tools-reference/kube-apiserver/)),
so (B) leans on pod and node state and uses events as corroboration, not as the only source. The
first run comes from the Chat Agent's first-run stage, the same place the four fleet audits start
once the onboarding scan settles, so a fresh install's first report is a baseline of every cluster
it manages rather than a blank. With no GitOps repository the first-run stage still starts the
audits, and the fleet-audit skill's `start` runs without a forge (`"mode": "none"`). This stream needs
no repository either: without one `start` runs with no forge (`"mode": "none"`), and `finish` stores the document in the report store (`status: "NO_FORGE"`) instead of a ledger issue; the report on the volume is the record either way. On a full run,
the SOP calls the `fleet_scope` tool (§3.2), probes the collector's lock (§3.6; a probe that
names a pending reset makes the run the baseline of §3.6, the collector alone with no `start` or
`finish`), calls `start`, runs the collector, then `draft` and `finish` with the collector's manifest (`finish`
refuses a manifest older than the run), with or without a repository, and the first-run stage marks this job due without one. An install that onboarded before the job existed gets its baseline from
the first Sunday tick; the after-upgrade sweep, which on most such installs arrives first, finds no
full run in the ledger and prints only that (§3.2).

A third trigger reviews a cluster soon after its upgrade rather than at the weekend. It is a
second roster entry, `upgrade-retrospective-after-upgrade`, whose prompt is the SOP's
after-upgrade route: the collector run with `--after-upgrade`, which selects the clusters with an
`UPGRADE_MASTER` or `UPGRADE_NODES` operation inside the cluster's selection window (§3.2 defines
it once: from the cluster's last full review, or fourteen days back when it has none, to the run)
that reached `DONE` at least fifteen minutes before the run (the settle floor every route applies,
§3.2, so a cluster whose operation is fresher waits for the next wake rather than being reviewed
before its pods settle) and is not in the reviewed operations, as a scoped run (§3.2) that posts its
lines and files no ledger issue. Both bounds matter: the floor keeps a run off pods that have not
settled, and the window's start, which Sunday's full run advances, keeps Monday's sweep from
re-selecting the operations Sunday reviewed once they leave the reviewed list. The entry has a daily schedule as a sweep, 05:00 UTC, and is woken early by a
`no_agent` script, `upgrade_retrospective_watch.py`, which runs every fifteen minutes on the gateway
pod, reads, through the sandbox hop the readiness watch uses (`sandbox_exec.run` as its default
`hermes` principal, read only), the operations of the projects it resolves on the gateway pod
itself, a `no_agent` script having no `fleet_scope` tool: on a declared install
`fleet_scope_targets.declared_scope_targets()`, which reads the reconcile's `fleet_scope.json`
under the agent home (`PLATFORM_AGENT_HOME`, the root the readiness watch already reaches), gives
it the resolved projects, the same set the tool hands the SOP as `--scope-projects`; an answer
that carries the `declared-scope=unresolved` row (the render's answer, a carried tick, a failed
folder, organisation or selector lookup, §3.2), or whose `projects` is empty (a render answer with
the management project known by number), is read as handed: the watch reads the projects it has,
logs the row as the reason the wake is partial, and the members the row stands for are reviewed
by the 05:00 sweep or the Sunday run once the reconcile resolves them; a `ScopeRenderUnreadable`
from the call is the tick's failure line, as the readiness watch fails closed; on an undeclared
install (`None` from that call) it declines to enumerate, as the readiness watch does, and reads
the management project plus the projects the Cluster Agent profiles' `cluster_identity` name, so
an undeclared install's other projects are reviewed by the 05:00 sweep and the Sunday run rather
than by the wake, and requirement 1's latency holds for a declared install whose scope the
reconcile has resolved and for the profiles' projects; the job it wakes resolves the fleet through
the `fleet_scope` tool as every route does (§3.2). When an operation reached `DONE` at least
fifteen minutes earlier that it has not seen, marks the after-upgrade job due with the same
`trigger_job` call the first-run stage uses, which carries a job id and nothing else, behind the
same guard the stage puts in front of it: `trigger_job` also sets a job's `enabled` back to true,
so the watch reads the Platform Agent's roster first, as the stage's `audit_holds` does, and when
the entry is absent, paused or disabled it marks nothing and logs the hold with its reason. An
operator's pause therefore stands until the operator lifts it, and the operations that complete
meanwhile wait for the next full run, or for the sweep once the job is enabled again. The job finds
its own scope from GKE and the collector's ledger, so nothing has to cross from the watch to the
agent. The job runs as the agent, in the agent's shell, the only principal that may write the
store (§3.6); the hop writes nothing, so a `hermes` caller never touches `/opt/data`, and a model
turn is spent only when an upgrade completed (or once a day for the sweep). A second wake for the
same operation finds it reviewed and prints nothing. The review lands between fifteen and thirty
minutes after `DONE`, plus the job's start, the one figure requirement 1 states (the watch's
quarter-hour tick behind its fifteen-minute floor): the replacement pods have had time to settle, and the events of
the operation's last half hour are still inside the API server's hour; events emitted earlier in a
long drain are already gone, which is why (B) reads pod and node state first and treats events as
corroboration. The Sunday run stays the fleet-wide baseline and the only scheduled run that files
the ledger issue (the fleet-wide on-demand route is a full run too, and files it); it reports an operation the after-upgrade job already reviewed as such. The watch and the
second entry are the last part of the second work item (§5), after the scheduled run and the
on-demand route.

### 3.1a On demand: the same report, from a generic question

The routing that sends "is the fleet ready to upgrade" to the readiness report sends "how did the
upgrade go", "did anything break", "any upgrade concerns" here: one line in the chat roster
(`CAPABILITIES.md`) and one in the platform persona's delegation list name what an upgrade _did_
as this report and what it _would do_ as the readiness report. The SOP decides freshness: when the
latest saved report is newer than the last upgrade operation on the clusters the question covers,
answer from it and say when it was produced; otherwise run the collector for those clusters first.
A question that names a cluster the last run did not review forces that cluster (`--cluster`). A
question asked inside the floor, within fifteen minutes of an operation's `DONE`, gets that
cluster's settling line (§3.2): the answer says the review runs once the pods have settled, on the
after-upgrade route's next wake. A fleet-wide question that finds the collector's lock held past
the probe's wait is answered from the latest saved report, with the line that a run is in progress
(§3.6); a collector exit without a manifest after `start`, the lost lock among them, releases
the in-flight note by §3.6's recovery rule, so `start` refuses the question only in the one case
§3.6 names.

### 3.2 Scope: new or upgraded since the last run

The ledger holds, per cluster, the control-plane version, every node pool's version, the time of
the last full review (`last_run`), the symptom set seen at the last full run (owner, category,
reason and onset, no tenant text), and the operations reviewed (id, type, target, end time and the
route that reviewed each, kept while the end time is inside the cluster's selection window). The
selection window is defined once, here, for every route: per cluster, from its last full review to
the run, or the first-run window of fourteen days back when the ledger has no `last_run` for it;
`--since` widens a scoped run's window by hand and never moves `last_run`. Only an operation that
reached `DONE` inside the window is considered on any route, for selection and (A) (an operation
guard's re-check lists back to its operation's start, §3.5), and the window's near end is the same
on every route: fifteen minutes before the run, the settle floor, so an operation younger than
that makes its cluster settling rather than reviewed (below); the reviewed list is pruned at the
earlier of `last_run` and the fourteen-day floor, so an operation leaves the list only once it can
no longer be selected: Sunday's full run moves `last_run`, and Monday's sweep sees only what ended
after it.
The after-upgrade route also needs a baseline to diff against: when the ledger records no full run
it prints one line, "no baseline yet; the first full run establishes it", and writes nothing, so an
install that predates the job gets its first report from the first-run stage or the first Sunday
tick (§3.1), never from a scoped sweep over a fortnight of operations. A scoped run writes, for every cluster it reviewed, its report and the operations it
reviewed, route bookkeeping a cluster outside the scope the run was handed gets too, so a sweep
never reviews one operation twice; for a cluster inside the scope it writes the guards (so the
readiness check
learns a failure the same day, requirement 3), and for one outside it writes no guard and marks it
"outside the fleet; not recorded beyond the operations reviewed";
versions, last-run time and the symptom set stay the full run's, so the next Sunday still selects
the cluster on the operation's end time, reviews it in full against the stored set the last full
run wrote, and grades each incident from its own reads: an Error the after-upgrade run reported
and still present on Sunday is an Error on Sunday too and files at `major`, since Sunday is the
first run that files it, and one that is gone clears its guard and is filed nowhere. What Sunday
marks as already reviewed is the operation, in (A), with the route and time that reviewed it; the
guard the scoped run wrote keeps its first-seen date and gains a review, and the incident's
candidate is the object's only one that run, carrying both (§3.3). A second wake for an
operation already in the list prints nothing. This is the one statement of what a scoped run
writes; §3.5 and §3.6 defer to it. The before side of the catalogue's diff is established two ways, and the stronger one
decides. Every full run reads pods and nodes on every fleet cluster, upgraded or not (one list call
each; events too on a cluster holding an event-only guard, §3.5), so the stored set is at most a
week old rather than as old as the previous upgrade; what the stream's checks say about an
unchanged cluster rests on the operations listing that found no upgrade, and §3.3 states the
manifest entry that makes such a Sunday a complete run. And each
symptom carries its own onset. The default is the pod's own evidence: a Pending pod's start, a
crash-looping or not-ready pod's `Ready=False` transition (falling back to its start when the pod
has restarted; a container's last termination is the latest crash, not the first, and is never the
onset), a node condition's transition, an event's first observation. A node-pool upgrade drains
every node and recreates every pod on it, so a pod created inside a pool operation's window is
ambiguous for the failures a recreation carries over (a crash loop, an OOM kill, an image that will
not pull), and for those the owner is consulted as proof of age only: a Deployment whose
`Available=False` or `Progressing=False` transition predates the window makes the symptom "predates
the upgrade", a Warning. Nothing else at the owner is proof: a transition inside the window proves
nothing (on a probe-less crash loop `Available` trails the latest crash), conditions that never
flipped prove nothing, and the ReplicaSet's age proves nothing either, since a pod can run for months
on an old ReplicaSet and fail only on the rebuilt node (a ReplicaSet created inside the window merely
says a rollout happened during it). With no proof of age, a first run
(no stored set) grades the symptom `medium`, a Warning with the reason "the pod was recreated by the
upgrade; the failure may predate it", never an Error; a later full run settles it by the stored set.
A Pending pod created inside the window is not ambiguous: it is the replica the drain displaced,
and it is new. Symptoms bound to an operation, a budget that held a drain (entry 1), a displaced
replica (entry 2), a node that did not come back (entry 17), are incidents of that operation: the
stored set keys them by the operation, so the same budget holding the next upgrade's drain is a new
Error, not "already recorded". A symptom whose onset is
earlier than the first operation of the cluster's upgrade window, or that the previous full run
already recorded, is graded a Warning with the reason "predates the upgrade", never an Error; a
symptom with no readable onset falls back to the stored set alone. The first run has no stored set
and grades by onset only, which it says. A cluster is _new_ when absent, _upgraded_ when a version differs or when
`gcloud container operations list` shows an `UPGRADE_MASTER` or `UPGRADE_NODES` operation targeting
it that reached `DONE`, with or without an `error` (a failed or cancelled operation finishes as
`DONE` with `error` set; `ABORTING` is still in progress), with an end time after the last run, and _re-checked_ when it is unchanged but holds a live guard:
only the reads that guard needs run, and a guard whose symptom or shape is gone is cleared; a guard
whose only source was events adds the events read, and a guard whose read failed is held, not
cleared, and emits no candidate (§3.5). A
cluster a successful listing no longer names leaves the ledger and loses its guards, and the report
says so, but only on a _full_ run. The fleet is the install's declared scope, read the way every
fleet-audit stream reads it: the SOP calls the platform_control `fleet_scope` tool first on every
route and passes its `collector_args` to the collector verbatim, `--scope-projects` with the
resolved project set and `--scope-unread` with the declared projects the install could not read,
each with its outcome. The collector imports the shared `fleet_scope_args` module as `collect.py`,
`patch_readiness.py` and `fleet_drift.py` do, so the resolution is theirs: `--project` names one
project and is a hand run's override, free on an install that declares no scope and otherwise
admitted only beside the scope flags and for a project inside the readable set, and `--cluster`
names its project under the same rule; else the declared
scope is swept exactly as handed, nothing listed, and a declared scope with no readable project is
an error rather than a listing; else, on an install that declares no scope (the tool answers
`declared: false`), the active `gcloud` project plus every project `gcloud projects list` returns.
A collector run on the shell sandbox without the tool's flags, on an install that declares a scope
(`KUBEAGENTS_SCOPE_DECLARED`), reports that and lists nothing. The collector cannot tell a
fleet-wide run from a narrowed one by its flags alone, so the SOP says which it is: a full run is
one invoked with `--full`, which the SOP passes with the tool's `collector_args` on the scheduled
route and on the fleet-wide on-demand route, and which refuses `--cluster` and `--project`; the
scope the run was handed is the fleet it records, so a full run prunes the ledger entries and
guards of a project the scope no longer names (the snapshot's `retiring` rows are not in the
sweep) with their clusters, and adds the clusters of a project that joined, with their versions.
The tool hands one row that is not a project: `declared-scope=unresolved` under `--scope-unread`,
the render's answer when no snapshot answers, and the row a carried tick or a failed folder,
organisation or selector lookup appends, under which the members are exactly what is unknown
(`DeclaredScope.sweep_is_declared` in `fleet_scope_args.py` is the tree's predicate, false while
the row is present). A full run handed that row, or any `--scope-unread` entry that is not a
project id, or one on an undeclared install whose `gcloud projects list` failed, did not name
the active project, or had no active project to check it against (an incomplete listing, as
`collect.py` reads it; an empty one with no active project is the failed case), is handed a set
that is not
the fleet: it prunes no project, holds every ledger entry and guard of a project outside the
handed set the way it holds an unread project's below, lists those clusters under "Reads that
failed" with the row's note, or the listing's, as `unreachable` manifest entries,
and records the fleet as the ledger's set plus the projects it read, so a first run with the row
still records the project it read; a cluster a successful listing no longer names still leaves.
The manifest carries the row's note as it carries an unread project's (below), so the run is
partial and `finish` resolves nothing, and the next full run handed the resolved set prunes and
joins against it.
Between two full runs a project newly in scope is reviewed by the after-upgrade sweep only for a
settled operation it has not reviewed, once: the sweep selects by unreviewed operations alone and
records the ones it reviewed, so the project's clusters without an operation are never selected,
and the next full run reviews them in full. A declared project the install could not read
(`--scope-unread`), and a project in scope whose `clusters list` failed inside the run (a deleted
project, a removed binding), do not demote the run: their ledger
entries and guards are held unchanged, their clusters are listed under "Reads that failed", the
manifest carries the unread note as its `limitations` and, as the sibling collectors record a
scope they could not enumerate in full, as a `gate-failed` `project/UNENUMERATED_PROJECTS` target
the document lists under `scope.skipped`, so `coverage_gaps` makes the run partial whether or not
the ledger knows a cluster of those projects (the harness reads no top-level `limitations` on a
manifest), and the run stays full and moves the latest link, the way
`fleet_drift.py` and `patch_readiness.py` keep a failed project as that project's gap rather than
the sweep's. In the collector manifest (§3.3) those clusters are entries with
`outcome: unreachable` and the listing error, which the harness's cross-check turns into the
`scope.skipped` requirement on the findings document: no finding on those clusters is announced
resolved, the ledger issue stays open with the gap named, and the guards keep each finding's id,
first-seen date and review count until a run reads the project again; §3.3 says what the issue
body shows meanwhile. A project whose Kubernetes Engine API is off is not a failed read:
`clusters list` and `operations list` refuse it with the API-disabled error, and the collector
counts it an empty project, as `fleet_drift.py`, `collect.py` and `patch_readiness.py` do and as
the `fleet_scope` tool sweeps its `api-disabled` rows, so it carries no note and makes no gap, and
on a full run its ledger clusters, if any from before the API was turned off, leave like any
cluster a successful listing no longer names. Held as a failed read, one project without the API
in the scope, the GCE and networking streams' ordinary target, would keep every Sunday run
partial. Every run without `--full` is _scoped_: a run narrowed by `--cluster`, by
`--project`, by the question that invoked it, or any hand run. A scoped run reviews only its
targets, never prunes a ledger entry or a guard outside them, never changes the recorded fleet
(what it writes for a cluster outside the scope is stated above, once; a declared scope's override
cannot name one, so the case is an undeclared install's), writes its report under a `-scoped`
name, does not move the latest link, and never calls the fleet-audit `start` or `finish`, so a
question about one clean cluster cannot close the fleet's ledger issue.
`--since` is a hand-run flag that widens the window a scoped run reviews; it never replaces the
ledger's last-run time, and `--after-upgrade` refuses it as `--full` does, since that route selects
by the reviewed-operations record inside each cluster's own window, which a wider window would
outrun. A cluster with an operation still `PENDING`, `RUNNING` or `ABORTING`, or
with an operation that reached `DONE` inside the floor, less than fifteen minutes before the run,
is not reviewed on any route: a drain in progress shows a budget with no allowance, a Pending
replacement and a `NotReady` node, which are the signatures of entries 1, 2 and 17 on a cluster
that is simply not finished, and a drain that ended a minute ago still shows the replacement
Pending, which §1's reproduction records. The first is listed under Info as upgrading now, the
second as settling, each with its operation; the cluster's older operations wait with it; it is
reviewed on the next run (the after-upgrade route's wake, fifteen minutes after `DONE`, or the next
full run); §3.3 says what the manifest and the SOP write for it; and the on-demand route says the
same when asked mid-upgrade or inside the floor. The collector runs where the fleet-audit collectors run, in the agent's terminal.
The scope is the tool's, carried to the collector by the SOP; a run by hand without the flags, on
an install that declares no scope, reads what the credential can list, and with or without them is
a scoped run unless it passes `--full`.

### 3.3 A collector for the facts, an SOP for the judgement

(A) and (B) are reads and pattern matches; they belong in a script, so that two runs over the same
cluster say the same thing and a unit test can hold each classifier signature. (C) is mostly a
lookup, so the collector renders it too, from a table of the catalogue's twenty entries (title,
before-signal, the reader that covers it today, mitigate before, mitigate after) held in the script;
the SOP's job is to tailor those sentences to the cluster's own objects and to do (D)'s ledger
issue, which needs the forge. A run with no model available still produces a complete report with
generic (C) text, which is the out-of-the-box experience.

The boundary between the collector and the fleet-audit harness is the one every sibling collector
already uses, the collector manifest
([`fleet-audit-collector-manifest.md`](fleet-audit-collector-manifest.md)), not a contract of this
design's own; the harness's rules are used as they stand on `main`, and this paragraph is the one
statement of what the manifest carries. The stream's roster, its `AUDITS` entry, is seven check ids.
Each has one read that decides it and a set of reads that feed it:

- `upgrade-operation-failed`: decided by the operations listing; nothing else feeds it.
- `node-broken-after-upgrade`: decided by the nodes list; fed by the operations listing (the
  pool's operation; without it the match is `medium`).
- `upgrade-broke-workload`, `upgrade-symptom-tentative`, `upgrade-symptom-unclassified` and
  `symptom-predates-upgrade`: decided by the pods list; fed by events (rows 7 and 19, the
  unclassified rows, corroboration), budgets (entry 1), owners (proof of age, an event's owner),
  workloads (entry 3), nodes (the pod's pool), the cluster describe
  (versions and the maintenance policy for entry 5) and the operations listing (the window and the
  gate).
- `upgrade-log-volume-rose`: decided by the Monitoring read of Cloud Logging ingestion bytes
  per container (`logging.googleapis.com/byte_count` on `k8s_container`, summed per namespace
  and container over the seven days after the window's last operation and the seven days before
  its first, through the credential proxy's Monitoring route); fed by the operations listing
  (the window's anchors). A failure there is the check unevaluated with the read in
  `limitations`, and the cluster's gate `pending`.
- Info alone, no limitation: the server config (the next upgrade) and the storage, webhook and
  endpoint-slice lists (the risks table); a failure there is a "Reads that failed" line. The
  webhook list also counts as failed when it returned a configuration and the readiness module
  that entry 7 grades it with does not import.

The rules for a failed read follow from the map. A deciding read that ran and failed, in a review
or in a re-check, puts its checks in `checks_unevaluated[]` with the read, names the read in
`limitations`, and keeps the checks out of `commands[]` and `checks_run`. A feeding read that
failed is named in `limitations` and nothing else: the checks stay in `checks_run` on their
deciding read, the incidents the reads that answered show are filed, no incident that needed the
failed read is filed, and every guard that read could have shown is held unchanged with no
candidate (a guard is dropped only when every read that could show it answered). Either way
`coverage_gaps` reads the `limitations` as a gap, so the run is partial: `finish` announces nothing
resolved, and the cluster's previous findings wait for a run that reads it (below). `coverage_gaps`
also measures every `scope.clusters` entry against all seven checks and files a gap for any it finds
in neither `checks_run` nor `checks_not_applicable`, so each `collected` entry carries all seven or
names its gap. On a full run the collector writes the manifest at the harness's manifest path
for the stream (`audit_report.manifest_path_for`: `manifest_upgrade-retrospective.json` under the
scratch directory, `/opt/data/scratch` by default), which the SOP passes as `--manifest-file`, as
the sibling SOPs tell their collectors: `finish`'s `--no-collector-manifest` waiver and `start`'s
scrub of a previous run's manifest read that path and no other (§3.6). The manifest has one
`clusters[]` entry per cluster it enumerated. A reviewed cluster is
`collected`, with a `commands[]` record per check naming its deciding read. An unchanged cluster
is `collected` too: the operations listing, with the cluster's versions, decided that nothing
upgraded it, which answers every check that asks what the upgrade did, so `commands[]` carries all
seven checks backed by that listing; a check whose deciding read the run made there, the pods and
nodes refresh reads or a guard's re-check reads, is backed by that read instead, or is unevaluated
when it failed; "only the reads that guard needs" (§3.2) is a read rule, and the listing is what
the checks rest on. A failed operations listing leaves `upgrade-operation-failed` unevaluated on
every cluster of that project, caps every match there at `medium`, and leaves an unchanged
cluster of that project with only the checks a re-check read backs, so `coverage_gaps` names the
rest. A cluster whose project listing failed or whose every read failed is `unreachable` or
`gate-failed` with the error, a cluster upgrading now or settling (§3.2) is `gate-failed` with
the operation as its `error`, and a cluster the run's read deadline left unread (§3.6) is
`gate-failed` with the budget as its `error`: the run read nothing on it. `candidates[]` carries one candidate per
object per run, keyed `(check, cluster, namespace, object)`; the object is the workload's
`Kind/name` under its namespace or, with an empty namespace, `Node/<name>`, `NodePool/<pool>` or
`Operation/<name>` (§3.4). An incident the report files this run is the object's candidate, an
Error at `major` and a Warning at `minor`, under the check this run's grading gives it, with the
excerpt and the mitigation text and, where the object carried a guard, that guard's first-seen
date and review count in its detail. A `failure` guard whose object has no incident this run, one
the re-check observed again or a keep rule kept (§3.5), emits its own candidate under the check
its guard records, that of its latest filing (§3.5), graded the Warning requirement 3 makes it and
carrying the same
persistence. An incident therefore supersedes the guard's candidate for the run: a Tuesday Error
that Sunday reviews again, or a budget that holds the next upgrade's drain, yields one candidate,
the incident's, never two under one id, which `validate_findings` would refuse. The guard follows
the incident: it keeps its first-seen date, gains a review, and takes the incident's check when
the grading moved (§3.5), and every guard of the object takes that check with it, one a keep rule
kept or a failed read held included, so an object's guards carry one check and the held path can
never file a second identity beside the moved one; when the check changed the old id is resolved
by the absence of a candidate under it and the new id is filed, one finding per object. A `risk`
guard is Info, filed nowhere, and is no candidate. The carried keys the manifest reserves for
collector-resolved fleet facts hold the versions, operations and incident kinds the SOP copies.
The SOP's `draft` builds `scope.clusters` from the `collected` entries, with `checks_run` equal to
their `commands[]` and the collector's `limitations` copied, and `scope.skipped` from the rest
with their errors, so on a Sunday where every cluster was read and nothing was upgraded
`coverage_gaps` is empty, the run is complete, and a clean document closes the ledger issue and
runs silent (requirements 3(D) and 4). When `draft` leaves `scope.clusters` empty, every cluster
upgrading, settling or unreachable at the tick (a one-cluster install whose maintenance window
overlaps it), the SOP moves the skipped entries into `scope.clusters` as rows with
`checks_run: []` and the collector's reason as `limitations`: the validator admits an entry with
no checks when its `limitations` says why, `cross_check_manifest` admits a target the collector
could not read in `scope.clusters` with `limitations`, and `coverage_gaps` reads each as a gap, so
`finish` takes the partial clean branch, posts the gap and releases the note. The sibling SOPs'
rule for zero clusters, no `finish`, would leave the note standing after `start`.

The hold follows the rule the harness implements and no other. A previous finding is announced
resolved only on a complete run, and only when no candidate carries its `(check, cluster,
namespace, object)` id (`still_flagged_ids` is that set of candidate ids). A guard the re-check
observes again therefore emits its candidate, the unclassified Warning's guard among them (§3.5),
under the check its guard records, that of its latest filing (§3.5), and a guard the re-check
clears emits nothing, so the harness resolves
the finding. A persisting finding has no check id of its own: a held candidate under a new id
would file a new finding and let the harness announce the old one fixed, the resolved-plus-new
pair the fixed row order (§3.4) exists to prevent on unchanged evidence; only an incident this run
grades anew moves a finding to another check, as above. A cluster the run did not read, upgrading now,
unreachable, or with a re-check read that failed, emits no candidate: a candidate with no read
behind it would make the manifest vouch for an observation nobody made, and
`checks_not_applicable` is for a check that cannot apply to a cluster (Autopilot, no such resource
kind), not for one deferred. What `finish` does with such a run is fixed: the run is partial, so
`finish` announces no finding resolved, closes nothing, keeps the ledger issue open and posts a
comment naming the cluster. The issue body does not keep the unread cluster's entries meanwhile.
The body is rewritten on every run from the document and the candidates; the validator refuses a
finding on a cluster in `scope.skipped`; a held row exists only for a candidate
(`collector_held_entries` is the previous body's ids that candidates still carry); and the harness
holds nothing on a cluster the run did not read, so those entries leave the body for the gap. The
stream's memory across the gap is `guards.json`: each guard keeps the finding's id, its first-seen
date and its review count unchanged, since no run observed it, and the next run that reads the
cluster decides from its own reads. A failure still present emits the candidate under the same id
with that persistence in its detail, so the entry returns to the body reading "first seen <date>,
N reviews"; the delta marks it new to the body, because the previous body lacked it, and the
entry's own text says it is not. A failure that is gone clears the guard and emits nothing; no
resolution is announced, since no body carried it, and the report's Info line records the cleared
guard. The after-upgrade route reads an upgrading cluster within the half hour, but a scoped run
files nothing, so the gap in the body lasts until the next full run. The stream is in
`COLLECTOR_AUDITS`, the SOP passes the manifest to `finish`, and `cross_check_manifest` enforces
what this design would otherwise state as prose: an unreachable cluster must be in
`scope.skipped`, a check the collector did not run cannot be claimed, every candidate is published
or disclosed, and the held set is the manifest's. `report.json` and the Markdown remain the human
report; they are not what `finish` reads.

**The gate.** Every reviewed cluster with an upgrade operation in the window carries a gate,
in its Info block (`**Gate.**`), in `reviews[].gate` and in the ledger entry (`gate`): `risk`
when the upgrade brought an Error or a Warning (a symptom group that does not predate it and is
not a recreated pod alone, by the one rule `triage` applies, or a failed operation) or a
container's Cloud Logging ingestion in the seven days after the last operation is at least
2.0 times its seven days before the first and at least 1 GiB (`LOG_VOLUME_RISK_RATIO`,
`LOG_VOLUME_RISK_MIN_BYTES`; such a container is the seventh check's Warning); `pending` while
the after-week is not complete, the review was partial or the Monitoring read failed; `clear`
otherwise. A pending gate is kept in the ledger with its anchors and read again on the next full
run (Info's `Gates re-read:`), so a Sunday run a few days after an upgrade reads `clear` or
`risk` a week later without reviewing the cluster again. The `upgrade-family` cluster label
groups the clusters into families; `families[]` (and Info's `Families:`) reads each family from
its first-upgraded member's gate: `hold` on `risk`, `pending` on `pending`, `go` once every read
gate is `clear`. The rollout orchestration SOP
(`agents/platform/governance/upgrade_rollout_orchestration_sop.md`) is the reader: it runs the
scoped diff on a family's first cluster (`--cluster <project>/<location>/<name> --since <the first operation's start>`, beside the `fleet_scope` tool's `collector_args`) and lets the rest follow on `clear`.

### 3.4 Classification by signature, with the evidence attached

Each symptom carries the catalogue entry it matches, a confidence, and the evidence string. The
signatures:

| Symptom read from the cluster                                                                          | Entry |
| ------------------------------------------------------------------------------------------------------ | ----- |
| `failed calling webhook` in a `FailedCreate` event or a pod's message                                  | 7     |
| `didn't match … node selector` / node affinity on a pod                                                | 12    |
| `OOMKilled` on a cgroup v2 pool with a runtime image older than the catalogue's floor                  | 14    |
| `OOMKilled` where the container runs several processes                                                 | 15    |
| `ImagePullBackOff` / `ErrImagePull` on rebuilt nodes while the same image runs elsewhere               | 20    |
| `PersistentVolume's node affinity`, `FailedAttachVolume`, `FailedMount`                                | 19    |
| `nvidia.com/gpu` in a scheduling message; `nvidia`, `CUDA`, `Error 803` in a container                 | 18    |
| nodes `NotReady` / `NetworkUnavailable` after a node-pool operation                                    | 17    |
| `Insufficient cpu` / `memory` on a Pending pod after a node-pool operation                             | 2     |
| a budget with no allowance left on a drained node; a node operation past an hour per node              | 1     |
| `no matches for kind`; a Job or CronJob pod in `Error` whose spec names a removed API                  | 6     |
| every replica of a multi-replica workload unavailable inside one `UPGRADE_NODES` span, all on its pool | 3     |
| a pool more than one minor behind its control plane, standing seven days or longer since first         | 5     |
| recorded; never on a cluster with no maintenance policy                                                |       |

Rows overlap, and a symptom carries exactly one entry, so the rows are tried in a fixed order and
the first that holds wins; the order is the most specific discriminator first, so a finding id (the
manifest derives it from the check id, cluster, namespace and object) never flips between runs on
the same evidence: 7 (a webhook named), 6 (a removed API named), 19 (a PersistentVolume's node
affinity, an attach or mount failure), 18 (a scheduling message that names `nvidia.com/gpu`, or a
driver error text in a container whose image or command names a GPU driver component), 14 (the
pool's cgroup mode and the runtime floor are facts of the pool and the image) before 15 (several
processes), then 20, 17, 3 (an `Available=False` transition inside one `UPGRADE_NODES` span, every
pod on the drained pool or in its zone, on a workload with more than one replica), 2 (`Insufficient
cpu` or `memory` in the clause for the pool the pod targets, after a node-pool operation), 1, 5 (a pool more than one minor behind its control plane for seven days or longer; it is
cluster-scoped and collides with nothing), and 12 last. The order is tried per symptom, and a
symptom's source already narrows the rows it can reach: a workload's `Available` condition reaches
row 3 alone, a budget reaches row 1 alone, a Pending pod's scheduling message reaches 18, 2 and 12.
An object's incident then carries every symptom on it, each with its one entry, and the finding id
is per object and check, not per entry, so the Deployment whose replacement is Pending (entry 2)
and whose `Available` condition fell inside the span (entry 3) is one finding with two entries, not
two findings, and a budget hold (entry 1) is a finding on the budget. Row 3 keeps the catalogue's
floor, a workload with more than one replica: a single replica displaced by a drain is entry 2 (its
Pending replacement) or entry 1 (the budget that held its drain), never 3, so
`seeded-upgrade/pinned-batch-runner` files entry 1 on its budget (§4) and, while its replacement is
still Pending, a second incident on the Deployment graded by the replacement's scheduling message
(row 2: a node of its pool satisfies its selector, and that pool's clause reads
`Insufficient cpu`). Row 12 is the generic one, and its discriminator is the nodes read, not the
message. The scheduler writes a `didn't match Pod's node affinity/selector` clause for every node
group a pinned pod does not target, beside the clause that says why its own pool refused it
(`Insufficient cpu`, `Too many pods`, `were unschedulable`, an untolerated taint), so on a cluster
with more than one pool every pinned Pending pod carries a miss clause and the clause proves
nothing. The collector reads the pod's pins, its `nodeSelector` and its required node-affinity
terms, against the nodes read, with the API's own predicate: a node satisfies the pins when it
carries every `nodeSelector` label with its value and satisfies any one
`requiredDuringSchedulingIgnoredDuringExecution` term, every expression of the term by its
operator: `In` by a listed value, `Exists` by the key's presence, `NotIn` and `DoesNotExist` by
absence (no such key, or a value not listed), `Gt` and `Lt` by an integer compare, and a
`matchFields` expression on the node's name. When a node satisfies the pins, the pod's own pool
evaluated it and refused it for the reason in that pool's clause: row 2 when the clause reads
`Insufficient cpu` or `memory`, row 18 for `nvidia.com/gpu`, else unclassified, never 12; so a pod
kept off spot nodes by `cloud.google.com/gke-spot DoesNotExist` or `gke-preemptible NotIn [true]`
and refused by its standard pool for `Insufficient cpu` is row 2, the standard node satisfying the
term by absence. Row 12 holds only when no node satisfies the pins. That still does not say the
pool lost the label:
a label the pool never carried, a deleted pool or an autoscaled pool at zero nodes read the same,
and the collector holds no before-state of node labels, so row 12 is `medium`. The repository's
entry-12 reproduction, `bench/upgrade-scenarios/evidence/12/label.txt`, is this case once the pool
is rebuilt: the pool's node carried `team=legacy` before the operation and its replacement does
not, so no node carries the pinned label from then on. Its drain-time message, `1 node(s) were
unschedulable, 2 node(s) didn't match Pod's node affinity/selector`, is one no run grades, since a
cluster with an operation in flight is not reviewed (§3.2); a node cordoned by hand on a settled
cluster that still carries the label makes the pod unclassified, which is right, since the cordon
refused it. The clause set is the text after `nodes are available:` up to the scheduler's trailing
sentence, which begins `. no new claims to deallocate, preemption:` or `. preemption:` (a period, a
space and that sentence: the collector's `SCHEDULING_TAIL_RE`), split on `, `; a period inside a
reason is part of it, so `Insufficient nvidia.com/gpu` and a taint key such as
`{node.kubernetes.io/not-ready: }` survive whole, and rows 2 and 18 read their clauses from this
set. It is quoted as evidence and names the pool's
own reason; it decides no row. A row-12 match is `high` only when the selector names a label in
the collector's `DROPPED_NODE_LABELS` table, label to the minor at which GKE's node image or
kubelet stopped setting it, each entry with its source the way `removed_apis.json` beside
`api_deprecation_scan.py` cites one. The table is empty today. The catalogue's entry 12 records
that no GKE label removal is verified, and the one public case, kubeadm's
`node-role.kubernetes.io/master` lost at 1.24, is a label no GKE node ever carried (the
reproduction's nodes show `ROLES <none>` before and after the rebuild) and is entry 17's evidence,
so it is not an entry. An entry joins the table only with a GKE release note or GKE document that
names the label and the minor, never from a kubeadm or upstream change and never from memory; the
deprecated `beta.kubernetes.io/` and `failure-domain.beta.kubernetes.io/` labels, still set, stay a
before-signal shape and never a drop. Until an entry is sourced every row-12 match is `medium`, and
the `high` branch is reached only by the unit test that injects an entry. An
`OOMKilled` container on a migrated pool with an old runtime that also runs several processes is
entry 14, with entry 15 named in the evidence as a second cause.

A match is _sure_ (`high`) when the signature names the entry's own mechanism and the pool the
object sits on had an operation in the window: a webhook named in the rejection, a selector that
names a label the dropped-label table lists (none today), a runtime image below the catalogue's
floor on a pool migrated to cgroup v2, an image that pulls on untouched nodes and fails on rebuilt
ones, a volume attach error naming a PersistentVolume, a driver error text, a budget with no
allowance on a drained node. On a first run a match whose only onset is a recreated pod's is capped
at `medium` (§3.2). Anything less,
a generic `OOMKilled`, an image pull failure with no untouched node to compare, a Pending pod with
no pool operation, is _tentative_ (`medium`). Text a namespace user can write is never enough for
`high` on its own: an Event's `reason` and `message` and a container's termination message are
tenant-authored, so a signature matched only there (row 7's `failed calling webhook`, row 19's
`FailedMount`, row 18's driver text) is `medium` and marked "from event text" unless a field the
API server sets agrees with it, a pod phase or container state, a node condition, a scheduling
status; and wherever the excerpt travels, the guard, the manifest candidate, the ledger issue, it is
quoted as the object's own text, not stated as the review's finding. A symptom that matches nothing is reported as a
Warning, unclassified, rather than dropped: the report is a record of the upgrade, not only of the
catalogue's part of it. The entries not in the table (4, 8, 9, 10, 11, 13, 16) have no symptom a
single read identifies with confidence; they are the ones the readiness checks have to catch before
the upgrade, and the report says so under (C) when a cluster's symptoms are unclassified. The
catalogue's gap table names each entry's signature in one line, entries 3 and 5 included; this
section keeps what a cell cannot carry, their discriminators: entry 3 holds on a Deployment's
`Available=False` transition, or a StatefulSet with no ready replica, on a workload with more than
one replica, inside one `UPGRADE_NODES` span with every pod on that pool (high; medium when the
pods were in the zone it drained), keyed by the operation like a budget hold; entry 5 is read
from the cluster describe at review time: a pool more than one minor behind its control plane,
standing seven days or longer (`SKEW_STANDING_DAYS`) since the run that first recorded it in the
ledger's stored set, medium, with no window arithmetic (the describe carries no date for the gap,
and the control plane's last upgrade is no measure of it, since a weekly auto-upgrade would reset
it); inside the seven days, and while a maintenance window is open or an exclusion active, it is
an Info line that states the age. The catalogue's mixed-versions shape, one pool on two kubelet
versions under a paused surge upgrade, is not a row: an open operation holds the cluster, not
reviewed (§3.2), and a finished one leaves the pool on one version. On a cluster with no maintenance policy the row does not
hold: there is no window to be too short, and the skew is the pool-skew reading the readiness
watch's shipped rule makes under entry 10; the report lists it as an Info line naming that rule,
the stored set carries it, and nothing is filed or re-filed for it.

Three incidents have no workload object, and each has an object of its own in the manifest's
`(check, cluster, namespace, object)` identity, with an empty namespace. A node that did not come
back is `Node/<name>` under `node-broken-after-upgrade` (entry 17, an Error when `high`). A
version skew is `NodePool/<pool>` under `upgrade-symptom-tentative` (entry 5, a Warning). An
upgrade operation GKE reported as failed, `DONE` with `error`, is `Operation/<name>` under
`upgrade-operation-failed`, an Error at `major`, keyed by the operation's own name, so two failed
operations on one pool are two findings and a retry is a new operation under a new name. The
operation incident has parts (A) and (C): the operation with GKE's error text as what happened,
and the fix that text names (the catalogue's entries 2 and 5, capacity and the window, are the
usual causes); it has no (B), since no object state is read for it; and its (D) is a guard like
any incident's (§3.5), re-checked through the operations listing, so its entry stands on the
checklist until a later operation of the same type on the same target reaches `DONE` without
`error`. Requirement 3's four parts describe the workload, node and node-pool incidents; this
paragraph is the operation incident's statement.

### 3.5 Mitigation set up, not only described

(D) is what separates a retrospective from a post-mortem nobody reads. Two mechanisms, both
automatic and both reversible:

- **Guards.** `guards.json` beside the ledger holds one entry per filed incident, classified or
  not, and one per risk shape found on a clean cluster, each marked `failure` or `risk`: cluster,
  entry (`unclassified` for a symptom no row holds for, `operation` for a failed operation), object
  (`namespace/kind/name`, or `Node/<name>`, `NodePool/<pool>` or `Operation/<name>` with no
  namespace), evidence, source (pod or node state, events alone, or the operations listing), the
  check id its incident was last filed under (a re-grade moves it, and every guard of the object
  with it, §3.3), first and last seen, and
  the number of reviews that have seen it; the last three are what its re-emitted candidate
  carries (§3.3). An operation's guard is re-checked through the operations listing every run
  already makes for its project, so it costs no read. The listing's earliest bound reaches the
  start of every operation a guard records, so the selection window (§3.2) never hides a guarded
  operation from its re-check. The guard stands while the listing returns the operation `DONE`
  with `error` and no later operation of the same type on the same target that reached `DONE`
  without `error`. Three things clear it: that later operation, the retry that succeeded; the
  operation itself listed without an error; and, for a node-pool operation, a cluster describe
  that no longer lists the target pool. A listing that answers without the operation does not:
  GKE retains operation records for a limited time the design does not assume, so an operation
  the API no longer lists holds its guard, with an Info line saying so, until a later clean
  operation clears it or an operator runs `--reset-ledger` (§3.6); a listing that failed holds it
  too (§3.3). An unclassified
  Warning carries
  a `failure` guard like a classified one, because the guard is what makes the next run re-check
  the cluster for it (§3.2) and re-emit its candidate while a run observes it (§3.3); without one the
  finding is filed once and announced fixed by the first run that does not re-read the cluster. The
  re-check reads what the symptom came from: a symptom read from pod or node state is looked for
  again with those reads and, when absent, cleared, which emits no candidate and lets the harness
  resolve the finding. One whose only source was events, such as §4's probe failures, is looked for
  again through events. The upgrade window's events are gone after the API server's hour, but the
  symptom is not: a probe that still fails writes `Unhealthy` with a fresh `lastTimestamp`, which is
  how §4 counts 31, and a fixed one writes none. So the re-check of a cluster holding such a guard
  adds the events read (one list call), refreshes the guard when an event in the API server's hour
  still names the object or its pods, or the pods read shows the object failing, and clears it when
  both reads answer and neither does. The Sunday run re-checks every cluster that holds a guard, so
  a fix made in the week clears the guard by the next Sunday, before the next upgrade, as
  requirement 2 says; the event hour is the limit, and a symptom that recurs less often than hourly
  can be absent at the read, clear, and be filed again when a review sees it (§8). A re-check read
  that fails holds the guard as it stands: no candidate, no review counted, the check in the
  cluster's `checks_unevaluated[]` and the failed read in its `limitations`, so the partial run
  announces nothing resolved; the finding's entry leaves the ledger body for that run and returns,
  with its first-seen date and review count, when a run reads the cluster and finds it, as §3.3
  states for every gap. The collector merges the file on
  every run (new, seen again, gone when the cluster is reviewed or re-checked and the symptom or
  shape is absent, and dropped with a cluster that left the fleet). The daily readiness watch, once
  the collector merges, reads the file with `sandbox_exec.read_bytes` on the store's path
  (`/opt/data/upgrade-retrospective/guards.json`), as the `agent` principal that helper defaults
  to, the route `bootstrap_delivery.py` takes for a report the sandbox wrote, under a byte cap of
  its own; the hop's `hermes` login never carries the file. The file is one the model's shell
  account can write, collector or no collector, so the watch prints each live guard as quoted
  content from the file, never as a finding of its own, and a file that is absent, unreadable
  (`SandboxReadFailed`), over the cap or malformed is one line in the watch's report saying so,
  never a report with no guards and no reason; a guard therefore never turns a cluster's verdict
  (§8). It adds a line per live guard to its next
  report for that cluster, so the operator planning the next upgrade sees "the last upgrade held
  the drain on `seeded-upgrade/pinned-batch-runner`'s budget; it still allows no disruption".
- **The stream's ledger issue.** Where the install has a repository, the retrospective is a
  fleet-audit stream and keeps what every stream keeps: exactly one open issue, rewritten in full
  on every run, with each finding identified by check id, cluster, namespace and object, held
  across runs by §3.3's rule, and closed by a run that finds nothing. That one issue is the (C)
  checklist for the whole fleet; a per-cluster issue would need a
  ledger mode the skill does not have and the skill forbids opening issues any other way.

Opening a pull request for a manifest change is not (D). The retrospective is a fleet-audit stream,
and that skill, not `submit-suggestion`, owns pull requests for audit findings. Its `finish` step
opens a remediation pull request on its own for every `critical` finding and for a `major` one
whose check id is on its `MAJOR_SWEEP_CHECKS` allowlist. So the stream grades its findings
deliberately: an Error files at `major`, a Warning at `minor`, nothing ever at `critical`, and its
check ids stay off `MAJOR_SWEEP_CHECKS` (a reused `no-pdb` slug would put the budget finding on
it). The grade is the collector's, written on each manifest candidate (§3.3), so the SOP copies it
rather than judging it; the report names the file and the change a user's "apply" would make.

### 3.6 Where the report lives

The collector runs in the agent's shell, so its store is on whichever pod that shell runs in: with
the shell sandbox on, the sandbox pod's own data volume, which is not the gateway's profile volume
(the [fleet-audit report store](fleet-audit-report-store.md) worked this out for the audit
streams). The root is fixed at `/opt/data/upgrade-retrospective/`, overridable by an environment
variable, rather than under `$HERMES_HOME`, because a cron worker and a chat session resolve that
variable to different directories and a store rooted there is written at one path and read from
another. Under the root: `reports/<timestamp>.md`, `reports/upgrade-retro-report.md` beside them pointing
at the latest full run, the same report as `.json`, `ledger.json` and `guards.json`. The volume survives a
pod restart, every session's tools can read it, and the on-demand route finds the Sunday report
there. Three triggers write the same files, so one run holds an exclusive lock on `.lock` under the
root for its duration, and the SOP runs the collector in the foreground with the terminal tool's
`timeout: 600`, the foreground maximum the fleet-audit SOPs name, never in the background. The
budget is this design's own figure, not a sibling's precedent: the obtainability SOP runs its
collector the same way at the same ceiling, and that collector, which reads a comparable set per
cluster, takes 60–80 seconds on a twelve-cluster fleet. The collector holds its own deadline
under that ceiling, `RUN_DEADLINE_S`, 480 seconds from the process's start with the lock wait
included, as `fleet_waste.py`'s `PROJECT_READ_DEADLINE_S` bounds its project reads, and tighter
than that precedent, which bounds only when a project's reads start: every subprocess this run
starts gets the smaller of its own timeout and the time left under the deadline, and one
attempted past it fails at once with the budget as its error, so the reads end by the 480th
second (worst case, a read started at 479 s runs one second) and the 120-second margin to the
terminal's 600 covers the merge and the writes, not a read; a cluster whose endpoint drops
packets costs the run at most the time left, never a timeout per read. Past the deadline the run
starts no further cluster and writes what it read as a partial run: the ledger entries, guards
and report of the clusters it completed; the clusters it did not reach held unchanged, listed
under "Reads that failed" with the budget as the reason and `gate-failed` in the manifest with
the same reason, so the run is partial and `finish` holds their findings; a cluster the deadline
cut mid-review kept as a partial review under §3.3's failed-read rule (the reads that answered
filed, the checks the refused reads decide unevaluated, the budget named in `limitations`, its
guards held, `partial_read` recorded so it is re-selected and, its last review unchanged, read
early next run), and one whose credentials the deadline refused the credentials-failed shape,
`collected` on the operation check alone; an unchanged cluster whose re-check the deadline
deferred keeps its guards held with their checks unevaluated, as after a failed re-check read.
Clusters are read in a fixed order, the cluster
reviewed longest ago first (one never reviewed before any other), then the re-checks in the same
order, so the tail the deadline cuts is a different one each run and a fleet whose reads do not
fit one run is read across runs: the first run on such a fleet produces a baseline for the
clusters it reached and the next run reaches the next, rather than the same clusters being read
and killed every week. A run the terminal still kills, which the bounded reads leave to a stall
in the merge or the writes, writes nothing and prints no exit line; the recovery `finish` below then names the saved
report's clusters or, on a first run, the clusters the SOP lists itself from the tool's
`collector_args`, and the first run of an undeclared install is then the case the rule cannot
cover. Per-cluster persistence, the three files rewritten after each cluster, was rejected: the
prune, the guards merge and the manifest are one computation over the fleet set, and a partial
state file with a resume protocol would replace a 600-second ceiling with a format to keep. A
background run was rejected for the
sibling's reason and one of its own: it outlives the turn, so the SOP would have to poll for its
end before `finish`, and a wake that starts a second run beside it is two writers past the lock.
The lock wait is sized to fit under the budget with the run: a second run, scheduled,
after-upgrade or on demand, waits up to two minutes, long enough for a scoped run of a few clusters
to finish, which is the collision that matters, the Sunday run or a question landing while an
after-upgrade run holds the lock. Past the wait the collector prints the lock-held line, naming
the holder and the time, exits 0 and writes nothing, on every route. The routes that file the
ledger call `start` before the collector (§3.1), and the in-flight note `start` leaves is what a
lost lock costs if nothing releases it: `start` refuses every run of the stream while the note
stands, two hours, the fleet-wide question included. The harness releases the note only through
`finish`, and `finish` admits a run that read nothing when the document says so: a cluster entry
with no `checks_run` is valid when its `limitations` says why, and a collector stream may publish
without a manifest through `--no-collector-manifest "<why>"`, refused only when the collector
wrote a manifest this run at the stream's manifest path (§3.3), which a collector that lost the
lock did not. So the Sunday route and
the fleet-wide on-demand route probe the lock before `start`: the collector's `--probe-lock`
tries the lock without blocking, holds it for no time and writes nothing, and the SOP spends the
two-minute wait on the probe, before any note exists, then calls `start` and runs the collector. A
collector exit without a manifest after `start`, the lock lost between the probe and the run or a
crash record beside no ledger (below), releases the note at once with a limitations-only `finish`.
The recovery scope is defined once: the collector ends each such exit line with the projects it
resolved for the route (`this run's projects: …`: the handed `--scope-projects`, or on an
undeclared install the active project plus `gcloud projects list`, with the listing's note when it
was incomplete), so the SOP reads the set from the line rather than resolving it again. The
document is `findings: []`; under `scope.clusters`, each with `checks_run: []` and a `limitations`
naming the exit's line (the lock, its holder and the time; the crash record's path), the latest
saved report's clusters or, when no report exists yet, on the first-run stage's run or the first
Sunday of an install that predates the job, the clusters the line's projects list by the sibling
SOPs' step-1 `clusters list` per project, which the SOP runs itself; and `--no-collector-manifest`
with the same reason. The validator refuses an empty `scope.clusters` and keeps the note on a
refusal, so the listing is what makes a first run's recovery possible; the one case it cannot
cover is a first run whose line names no project, or whose every named project fails to list: the
SOP reports the exit's line and the note stands to its TTL, a window in which no saved report
could have answered a question either. A declared scope with no readable project never reaches
`start`:
the tool's `collector_args` carry `--scope-unread` alone, which the collector refuses (§3.2), and
the SOP reports that as its line before the probe. `finish` takes the clean branch over a gap: it
posts a partial all-clear comment naming the gap on the open ledger issue, or opens the coverage
issue when none is open, rewrites no body, announces nothing resolved, closes nothing, returns
`partial: true`, and removes the note, so a fleet-wide question is admitted at once and the next
tick, or that question, takes the baseline. Leaving the note to its two-hour TTL was rejected: it
would refuse every fleet-wide question for two hours to save one comment on the ledger. The reverse costs
nothing: an after-upgrade wake locked out by the Sunday run exits the same way, the Sunday run
reviews the same operation, and the route's next wake or sweep finds it in the reviewed list and
prints nothing; an on-demand run locked out answers from the latest saved report and says a run
is in progress. A
dry run reads without the lock; `--reset-ledger` takes the lock as a run does, waits as a run
does, and prints the lock-held line when another run holds it, so its archive and marker never
interleave with a run's writes. Reports are named by their finish time in UTC, full
runs as `reports/<timestamp>.md` and scoped runs as `reports/<timestamp>-scoped.md`, so two runs on
one day never replace each other; each ring is pruned to the newest fourteen, the retention the
fleet-audit report store uses, and only a full run moves the latest link. Each file is written to a
temporary name and renamed, at 0644 whatever the writer's umask (`STORE_FILE_MODE`, set through the open
descriptor, since `mkstemp` makes 0600 under any umask; the temporary name is random and made with
`O_EXCL`, the owner is set through the same descriptor, the lock is opened with `O_NOFOLLOW`, and
a store directory is set through a descriptor opened without following, so a symlink planted in
the store by the agent's own account is never followed by a root run) in 0755 directories
(`STORE_DIR_MODE`), and a run as
root hands each directory and file it creates to the owner of the nearest directory that already
existed: the fleet-audit report store's rule (`audit_report.py`'s `REPORT_DIR_MODE`,
`REPORT_FILE_MODE` and `_adopt_owner`), which the collector carries as the sibling collectors carry
their copies rather than importing the harness module into the sandbox run, so the uid-1000 tick
writes after a root hand run and no login but the store's owner can replace its files, where a
world-writable directory would have let any login on the pod do so. A directory that already exists
is left as it is found, mode and owner alike, as the report store leaves it: a root run that
tightened a root-owned directory an operator had opened for the tick would lock the tick out of a
store it could write before. A store path the running uid cannot write ends the run with one line
that names the path and, when it is another uid's, its owner's uid and this run's uid, as the report
store's `_ownership_note` does, followed by the run's projects for the recovery `finish`; nothing
more is written and no traceback is printed. On a repository-linked install
`finish` also keeps the stream's validated document under the report store; this design's own ring
stands for what `finish` never sees, an install without a repository and the scoped runs;
in the order report, guards, ledger, so a run that dies leaves at most a report with no ledger
advance, and a run that dies between the guards and the ledger leaves the guards' review counts
one ahead, which the next run's review of the same clusters raises again (the ids and first-seen
dates are unchanged); a ledger or a `guards.json` that cannot be parsed is set aside under a dated
name (`<file>.unreadable-<stamp>`) and the run stops with that as its line, naming the file; a
`guards.json` absent beside a live ledger, which the collector's write order never produces (every
run writes the guards and then the ledger, a first run included), is the same crash record,
refused with a line naming the file. One rule serves both files, because the guards file is the
stream's memory across the gap (§3.3): a run that started from an empty one would emit no held
candidate, so a complete `finish` would announce every held finding resolved and a failed upgrade
with no retry fixed. While a dated crash record of either file sits beside no live copy of it, or
the guards file is absent beside the ledger, every run refuses to start from empty and repeats
that line, so the record is read rather than overwritten, a route that called `start` releasing
its note with the recovery `finish` above. The remedies, in order: the first is the restore,
repairing the JSON or moving `<file>.unreadable-<stamp>` back under the file's name (a removed
`guards.json` is restored from the newest `reports/<stamp>.json`, whose `guards` list is the file
as that run wrote it). That holds in the shell, which keeps the report JSON beside each report. Profile work has no
remedy in the tool yet: an unreadable state record stops every later run with nothing written, and
neither restoring a file nor `--reset-ledger` reaches the store (#8173). The second is `--reset-ledger`, run by an operator on purpose: it archives
the records and the live ledger and guards files under `archive/<stamp>/` and marks the store, so
the next full run is a baseline that reviews every cluster as new under the first-run rules of
§3.2, writes its manifest with `after_reset: true`, and the SOP calls no `finish` for it. The SOP learns
of the pending reset before `start`: the collector's `--probe-lock`, which every route that calls
`start` runs first, names the marker on its line, and the SOP then runs the baseline as the one route
with no `start`, the collector alone, so no in-flight note is left standing (the no-repository route
runs `start` and `finish` as a linked install does)
(the case §3.1a's one refusal would otherwise gain). The ledger issue keeps its findings until the following full run files them again from its own reads
or resolves them, and every guard's first-seen date and review count restart. Every run between
the reset and that baseline carries the same marker. A run starts
from an empty ledger on its own only when neither a ledger nor a crash record exists, and only on a
route that may: the after-upgrade route with no full run recorded prints its no-baseline line
instead (§3.2). The readiness watch runs on the gateway pod and reads the file as §3.5 states,
`sandbox_exec.read_bytes` as the `agent` principal, not the `hermes` login its `gcloud` hop uses.
Chat receives what `finish` renders, the headline with the fleet's finding and cluster counts and
the most severe findings by object, so a reader who never opens the file gets the verdict; the
per-cluster lines are in the report.

On profile work, where a run is a task in a Job pod with no store volume, the state and the report
are records in the [audit-report store](fleet-audit-report-store.md) instead (#5619). The shell
sandbox has the same store switch on and no task credential, so its runs keep the files above. A
full scheduled run writes `state-<task>` (`ledger` and `guards`) and `report-<task>` (the Markdown
and an index of the report JSON's fields its readers use) under its trigger's stream. A canary's
stream is its own, so it builds its own baseline. A run without this audit's schedule trigger reads
the state and writes none, and so does a scoped run. The next run reads the newest published run's
record, so a run that died before `finish`, or whose save failed, never moves the baseline. The
schedule's concurrency policy keeps two scheduled runs apart, so no lock is taken. A record the
store refuses, or one over its 1 MiB cap, is a skipped target in the manifest. So `finish`
publishes the run as partial, never as clean. `--latest-report` reads the newest full report in either place: the records on profile work, the
files in the shell. `--export-state`, run once from the shell before its
volume retires, seeds the live stream's `state-seed` and `report-seed` from the files above, under
the lock. It's the only stream the shell may seed (#10820). A seed the store holds already is compared
before anything is written: if either record isn't the bytes these files make, the export exits non-zero,
naming each differing record's stored and local sha256, and writes nothing, not even the half the store
lacks. No store route removes a seed, so a half-written seed whose files have moved on since stays as it is:
the export can't finish it, and only the operator's step below clears it. Once one of the stream's scheduled runs has completed, the store takes no seed at all. On a
mismatch, the operator decides which file store the stream should start from (#11097). If the stored seed
is the one they meant, nothing needs doing. If it's this export's, and none of the stream's scheduled runs
has completed yet: stop the gateway's store listener, move `seed.json` out of the stream's two directories
under the listener's reports root (`/opt/data/fleet-audit/reports` by default:
`_state/upgrade-retrospective/<owner>/<name>/` and the same under `_report/`, with the owner and name as
the store keeps them, lowercased) to a copy off the volume, and nothing else, start the listener, and run
`--export-state` again. Keep the copy: it may be the only record of the file store it came from. Once a run has completed, the store takes
no seed, the export says so, and the stream runs on its own records. The seed is never pruned. A stream whose runs published without saving a record, and
that has no seed, stops with nothing written rather than starting from an empty state.
Once one of the stream's scheduled runs has completed, publishing its ring entry and saving its
record, the store refuses the seed (#10820). A stream with no scheduled run's record reachable from
`latest` or the ring then stops the same way, with nothing written and a line naming the stream,
rather than starting from the seed. A run that published and failed its save, or saved its record
and died before publishing, didn't complete, so the run after it starts from the seed as before.
Recovery is an operator's, never automatic: with the gateway's store listener stopped, remove the
stream's `had-builtin-run` file from its store directory, and nothing else. The seed and the
records stay where they are. That lets one run read the seed (or start as a first run, if there is
no seed), and that run's completion leaves the file again.

The store takes the seed only with an operator grant for its exact bytes (#11097; the grant, its trigger and the operator's pod are in [`fleet-audit-report-store.md`](fleet-audit-report-store.md#seed-grant)). The steps:

1. Ask for a grant: set `kubeagents.x-k8s.io/report-seed-request: upgrade-retrospective@<nonce>` on the PlatformAgent, with a new nonce.
2. The operator digests the shell's files from a read-only pod, on a short-lived clone of the shell's data claim, which it deletes afterwards. Its `ReportSeedGranted` condition then carries both digests and the size@mtime of the ledger, guards and newest full report.
3. Before exporting, check the files are the ones you mean to seed from. Run `upgrade_retrospective.py --export-digests` in the shell and compare its line with the condition's. Then compare the ledger's last run time with what you expect.
4. Run `--export-state` before the time the condition's message names, an hour after the hash pod finished.

A seed no grant names is refused with 409 `seed-ungranted`; the export says so, writes nothing the grant doesn't cover, and names `--export-digests`. A run that moves the files on between the digest and the export changes the bytes, so the store refuses the seed; ask again. The clone is a point-in-time copy, so the same holds for a file mid-write when it was taken: the digest refuses or no longer matches, and nothing is stored. The files the digests cover are the ones this audit's scheduled shell run writes today, under Hermes cron. So the grant ties the seed to the files the person checked, not to how they came to be. A seed stored before this change stays, since a seed is written once.

On the fleet-audit profile's canary (`upgrade-retrospective-canary`, #5620) the run is split, because
the parent holds the state and reaches no cluster, and a child reaches its one cluster and holds no
state. The parent prints each cluster's slice of the state (`--slices`). On a worker
whose delegate tool takes a task's text from a file (the adapter names its delegate task
directory to a delegating turn), the collector writes each child's whole task text, its command
and the slice, to a private file there and prints the file's path instead; the
parent's delegate call names the file (`text_file`), and the worker's delegate tool reads it and
sends its text as the task's, so the parent never copies a slice into its call (#9058). Each `cluster` child
reviews its cluster over its slice and prints one sealed record (`--cluster-review`). The parent
then runs over the whole state with every read answered from the records (`--merge-reviews`),
reading no cluster. A record line is at most 60 KiB; its reads, compressed in the record, decode to
at most 1 MiB and nest at most 64 levels; its digest covers the decoded record; and its
`checks_revision` must be this collector's. It also carries the second its child selected on
(`clock`), and the merge selects that cluster on the same second: an operation whose end the
settle floor or `--since`'s start passes between the child's second and the parent's sits on the
same side of that edge for both. A record whose clock is more than five minutes ahead of the parent's,
or more than two hours older, is refused. A record that is missing, refused or from another
revision holds its cluster: its state is kept and the cluster is named as not reviewed. A held
cluster also leaves its project's listing and operations read incomplete, so nothing in that
project is pruned and its operation guards are held that week. A record reaches the merge only
as the file the worker saves for each child's result (#8359), never as the model's copy of it,
which a long record doesn't survive. A report with no saved file, as on a worker from before
#8359, leaves its cluster held. On the child's side the record skips the model too: the
collector's `--cluster-review` command is on the worker's verbatim-record allowlist (#8653), so
the child's worker returns the record line as the command printed it. The canary is not yet compared with the Hermes `upgrade-retrospective`
job.

### 3.7 What the run may not do

Read only. The collector runs `gcloud … list|describe` and `kubectl get`; the SOP's only writes are
the ledger issue and the chat message. No upgrade, rollback, cordon, delete or patch, and no change
to a cluster's maintenance policy.

## 4. The report

```
# Upgrade retrospective 2026-10-11

## Errors

### Entry 1 on seeded-b: seeded-upgrade/PodDisruptionBudget/pinned-batch-runner
What happened: UPGRADE_MASTER control plane 1.34.11-gke.1209000 -> 1.34.12-gke.1011000,
  2026-10-07 18:27 to 18:34 (6m54s), DONE; UPGRADE_NODES no-surge-pool, 18:34 to 19:37 (62m), DONE.
What failed: drain held, disruptionsAllowed 0 on one replica, catalogue entry 1 (a
  PodDisruptionBudget forbids the eviction), high; evidence: maxUnavailable 0, 1 of 1 pods on the
  drained no-surge-pool, operation past an hour on one node.
Detect and mitigate next time: visible before the upgrade as the budget itself; read today by the
  daily obtainability audit (blocking-pdb) and by fleet-upgrade-verification --readiness when asked.
  Before the next upgrade: allow
  one disruption or add a replica. Now: the pod is back; nothing to repair.
Mitigation set up: guard seeded-b / entry 1 / seeded-upgrade/PodDisruptionBudget/pinned-batch-runner
  (first seen 2026-10-11), reported by the readiness watch until the budget has room; entry in the
  stream's ledger issue <url> where a repository is linked.

## Warnings

### Entry 14 on <cluster>: <namespace>/Deployment/<name>
What happened: UPGRADE_NODES default-pool 1.35.7 -> 1.35.8, <date> (9m), DONE.
What failed: 1 of 1 pods CrashLoopBackOff, container OOMKilled on a cgroup v2 pool, catalogue
  entry 14 (cgroup v2 under a runtime that cannot read it), medium; evidence: image
  eclipse-temurin:8u302-b08-jre, one container.
Detect and mitigate next time: ...
Mitigation set up: guard ...

### Unclassified on <cluster>: <namespace>/Deployment/<name>
What failed: Unhealthy probe events, 31 in the window, matching none of the twenty.
Mitigation set up: guard <cluster> / unclassified / <namespace>/Deployment/<name> (first seen
  <date>), event-only: re-checked through events, cleared by the next Sunday run that finds no live
  symptom on the object; entry in the stream's ledger issue where a repository is linked.

## Info

### seeded-c
What happened: UPGRADE_MASTER 2026-10-06 03:27 (8m), UPGRADE_NODES default-pool 2026-10-07 03:26
  (5m); no failure found.
Next upgrade: at the channel default, 1.35.8-gke.1225000 (cluster is ahead; nothing pending);
  window daily 03:00Z for 4h, next opens 2026-10-12 03:00Z; no exclusion.
Gate: pending: the after-week completes 2026-10-14 03:31Z. Before: 2026-09-29 03:27Z to
  2026-10-06 03:27Z; after: 2026-10-07 03:31Z to 2026-10-14 03:31Z (after-week completes
  2026-10-14 03:31Z).
Log volume by container: total 425.3 MiB -> 433.9 MiB per week; none past the thresholds (2.0x
  and 1.0 GiB per week); the largest: kube-system/konnectivity-agent: 301.2 MiB -> 316.1 MiB per
  week (1.05x); gmp-system/prometheus: 15.0 MiB -> 16.4 MiB per week (1.09x).
Risks present: none of the catalogue shapes checked (budgets, selectors, image hosts, in-tree
  volumes, node agents, local state, GPU pins, webhooks).
Baseline recorded: control plane and 1 pool at 1.35.8-gke.1380001, 14 pods, 2 budgets, 0 shapes;
  no guard written.

### <cluster>
What happened: new (first seen), 1.35.8-gke.1380001.
Next upgrade: at the channel default; window daily 03:00Z for 4h; no exclusion.
Risks present:
| object                                   | shape                                     | entry | confidence |
| <namespace>/Deployment/<name>            | image host k8s.gcr.io                     | 20    | high       |
| <namespace>/PersistentVolume/<name>      | gcePersistentDisk in-tree, CSI add-on off | 19    | high       |
Baseline recorded: 3 pools, 41 pods, 4 budgets, 2 shapes; 2 risk guards written.

Families:
- seeded-regular: first upgraded seeded-c (gate pending: the after-week completes 2026-10-14
  03:31Z); rollout pending; waiting: <cluster>, seeded-d
- seeded-held: no member upgraded in this run's window; members: seeded-b

- Unchanged: seeded-d, last upgraded <date> (UPGRADE_NODES second-zone-pool), next target
  1.35.8-gke.1225000.
- Upgrading now: <cluster> (UPGRADE_NODES <pool> since <time>); reviewed on the next run.
- Settling: <cluster> (UPGRADE_NODES <pool> ended <time>, under 15 min ago); reviewed on the next
  after-upgrade wake.
- Reads that failed: none.
```

The example is illustrative: the one object the seeded fleet has is named
(`seeded-upgrade/pinned-batch-runner` on seeded-b), everything else is a placeholder, and the dates
and verdicts are invented. A real run's content
comes from the collector's JSON, which keeps the per-cluster data and the same three-way grouping.

## 5. Work breakdown

1. **The collector.** `agents/platform/skills/fleet-audit/scripts/upgrade_retrospective.py`: the
   ledger, selection, (A), (B), the signature table, the catalogue table for (C), the guards merge,
   JSON and Markdown output, the collector manifest (`--manifest-file`, §3.3) with the stream's
   check ids and its `COLLECTOR_AUDITS` entry, `--dry-run`, `--full`, `--cluster`, `--since` and
   `--reset-ledger`, `--probe-lock` and the shared `fleet_scope_args` flags (`--scope-projects`, `--scope-unread`) as §3.2 and §3.6 define them; unit tests on fixtures captured from the test
   fleet, including the manifest against `cross_check_manifest`.
2. **The job and the on-demand route.** `agents/platform/governance/upgrade_retrospective_sop.md`
   (including the freshness rule for a question); the routing lines in `CAPABILITIES.md` and the
   platform `AGENTS.md`; the roster entry
   (`0 18 * * 0`, `skills: ["fleet-audit"]`, the `AUDITS` entry with the seven check ids §3.3 lists, so findings file, with check
   ids off `MAJOR_SWEEP_CHECKS`); the SOP's paths (the `fleet_scope` call, the lock probe, `start`, the collector, `draft` and `finish` with its
   manifest, with or without a repository (`"mode": "none"` and `NO_FORGE` without one), with the recovery `finish` for a collector exit without a manifest after `start`, §3.6; the
   collector alone when the probe names a pending reset, §3.6) and the first-run stage
   marking this job due without a repository; the `upgrade-retrospective-after-upgrade` roster
   entry (daily 05:00 UTC, the SOP's after-upgrade route, the collector's `--after-upgrade`
   selection) and `agents/platform/scripts/upgrade_retrospective_watch.py` with its `no_agent`
   entry (`*/15 * * * *`), which wakes it (§3.1); the readiness
   watch reading `guards.json` as §3.5 states once the collector merges; the cron README section and
   the generated cron reference.
3. **The proof.** The first report over the test fleet; one nightly case per catalogue entry the
   report must classify, starting with the entries that have no passing record yet; the catalogue's
   status table gains the retrospective as the after-the-fact reader.

## 6. Files touched

- `agents/platform/skills/fleet-audit/scripts/upgrade_retrospective.py`, its test and `testdata/`.
- `agents/platform/governance/upgrade_retrospective_sop.md`, `agents/platform/CAPABILITIES.md`,
  `agents/platform/AGENTS.md` (the on-demand route).
- `agents/platform/cron/jobs.json`, `agents/platform/cron/README.md`,
  `agents/platform/skills/fleet-audit/scripts/audit_report.py` (`AUDITS`, `COLLECTOR_AUDITS`).
- `agents/platform/scripts/upgrade_retrospective_watch.py` and its test (the after-upgrade wake),
  and the collector's `--after-upgrade` selection.
- The Chat Agent's first-run stage (`agents/chat/scripts/oobe.py`: the list of audits it starts
  after the inventory scan).
- `agents/platform/scripts/upgrade_readiness_watch.py` and its test: the guards reader (reads
  `guards.json` with `sandbox_exec.read_bytes` as §3.5 states and prints a line per live guard).
- `docs/site/src/content/docs/reference/cron-jobs.md` (generated), the autonomous-watchdogs and
  security reference pages where they enumerate the roster.

## 7. Testing

- **Unit.** Each classifier signature against one captured fixture, row 3's against a workload of
  one replica (entry 2 or 1, never 3) and of two, row 12's against the entry-12 reproduction after
  the rebuild (no node carries the pinned label: `medium`), against a pinned pod whose pool's nodes
  carry the label and refuse it for a taint or `Too many pods` (unclassified, never 12), and the
  `high` branch with a table entry the test injects, the shipped table being empty; rows 2 and 18
  on a clause set whose reason carries a dotted key (`Insufficient nvidia.com/gpu`, a
  `{node.kubernetes.io/not-ready: }` taint), read whole up to the scheduler's trailing sentence;
  selection (new, upgraded by version, upgraded by operation, unchanged, forced, and settling on
  every route when an operation reached `DONE` inside the floor, listed with the upgrading
  clusters and not reviewed; `--after-upgrade` against the window's two bounds, the reviewed list
  pruned at the window, and the no-baseline line when no full run is recorded); the ledger and
  guards round trips, an unclassified symptom's guard among them, an event-only guard refreshed by
  a re-check whose events read still names the object and cleared by one that does not, and an
  operation guard held while the listing shows no clean retry, held too when a listing that
  reaches its operation's start no longer returns it, and cleared by a clean retry or by a target
  pool the describe no longer lists; a scoped sweep reviewing a project newly in scope for its
  settled operation once, recording the operation, and selecting nothing the next day; a hand
  run's cluster outside the scope on an undeclared install recorded with its operations and no
  guard; the scope flags: `--scope-projects` swept exactly, `--scope-unread` as the manifest's
  unread note, the unresolved row on a full run pruning no project, holding every ledger entry
  and guard outside the handed set as `unreachable` with the row's note, and recording the fleet
  as the ledger's set plus the projects read, an API-disabled project counted empty with its
  ledger clusters leaving on a full run, `--project` refused outside a declared scope and a
  `--cluster` outside it refused the same way, the listing on an undeclared install, and a
  listing that failed, did not name the active project, or had no active project to check it
  against (an empty one the failed case) holding every ledger project outside it;
  `--after-upgrade` refusing `--since`; a two-minor skew on a cluster with no maintenance policy
  an Info line and never row 5, on a first run and on the next; row 5 on a pool more than one minor
  behind its control plane once the skew has stood seven days since the run that first recorded it,
  under a daily window as under a weekly one, an Info line with its age before that, under an open
  window or an active exclusion, and on a cluster with no policy, and one pool on two kubelet
  versions no row; the read deadline: a run whose clock passes
  `RUN_DEADLINE_S` after the first review reviews no further cluster, writes the clusters it read,
  holds the rest as `gate-failed` with the budget reason and no stale Warning, defers the
  re-checks the same way with their guards held and their checks unevaluated, and orders reviews
  by the ledger's last review so the next run reads the held clusters first; a read that stalls
  past the deadline cut at the time left, the reads after it refused at once with the budget as
  their error, the cluster kept as a partial review, and the run ending under the terminal's
  limit with the manifest written; a locked-out full
  run exiting 0 with the lock-held line and
  writing nothing; a root run leaving an existing store directory as found, mode and owner alike,
  while handing a directory it makes to that directory's owner; a store path the run cannot write
  ending it with one line, the owner named when it is another uid's and the projects at the end,
  no traceback; a
  persisting guard's candidate under the check its guard records, moved on a re-grade, with first
  seen and the review count, a cleared
  guard emitting nothing, and a guard whose re-check read failed emitting nothing with its check
  in `checks_unevaluated[]` (the manifest against `still_flagged_ids` and `cross_check_manifest`);
  a failed budgets, events, owners or workloads read on a review naming the read in `limitations`,
  holding the guards it could show with no candidate, filing what the pods read shows, and making
  the run partial, and a failed storage, webhooks or endpoint-slices read making no limitation;
  the manifest entry of an unchanged cluster carrying all seven checks backed by the operations
  listing, so `coverage_gaps` is empty; the operation incident's candidate under
  `upgrade-operation-failed` with the object `Operation/<name>`; a guard's id, first-seen date and
  review count unchanged across a run that did not read its cluster, and the candidate the next
  reading run emits carrying them; an Error the after-upgrade route reported, filed at `major` by
  the next full run; an unreachable cluster and an upgrading cluster recorded without failing the
  run and without a candidate; the watch marking nothing for a paused, disabled or absent job; the after-upgrade watch's project
  set, the declared scope's resolved projects from `fleet_scope.json`, an answer carrying the
  unresolved row read as handed and logged as partial, an unreadable render the tick's failure
  line, the management project plus the profiles' projects on an undeclared install, and no
  listing in any case; the guards
  reader printing a guard as quoted content and one line for an absent, unreadable, over-cap or
  malformed file;
  two guards on one object re-graded together, a kept guard taking the object's new check, the
  next run's re-check emitting one held candidate and one still-flagged entry and never the
  resolved identity; one candidate per object on a reviewed cluster whose incident covers a guard
  (the incident's,
  under this run's check, with the guard's first-seen date and review count), the guard's check
  moved on a re-grade and the old id absent from `collector_flagged_ids`; row 12's node predicate
  per operator: a pod kept off spot nodes by `cloud.google.com/gke-spot DoesNotExist` or
  `gke-preemptible NotIn [true]` and refused for `Insufficient cpu` is row 2, and `Exists` on a key
  no node carries is row 12; `--probe-lock` exiting 0 when the lock is free and 1 with the holder
  line when it is held, holding it for no time and writing nothing; the lock-held and
  crash-record lines ending with the projects the run resolved, the handed scope or the
  undeclared listing with its note; an unparseable `guards.json` set aside under a dated name and
  refused on the next run as the ledger's record is, the line naming the file; a `guards.json`
  absent beside a live ledger refused the same way; `--reset-ledger` archiving the records and the
  live files and marking the store, the next full run a baseline whose manifest carries
  `after_reset: true`, the runs before it too, and the run after it not, the probe naming the pending
  reset so the SOP runs the baseline without `start`, and the reset taking the lock and printing
  the lock-held line while a run holds it; a root run writing the
  report, the JSON, the lock and a store directory with a symlink planted at each name, the
  targets untouched; the recovery `finish` of a run that lost the lock on a first
  run, with no saved report: `scope.clusters` from the listing of the projects the exit line
  names, admitted by the validator, and the note released; a document whose every cluster the
  collector could not read, carried as `scope.clusters` rows with `checks_run: []` and the
  collector's reason as `limitations`, admitted by the validator and `cross_check_manifest`, so
  the note is released; a held guard on a cluster the run did not read naming the read's error
  rather than the five reads; the report rendering,
  including an empty section and the severity of each fixture incident.
- **Eval.** One case per entry the first report classifies on the test fleet, graded on declared
  lines (`<cluster>/<object>: entry <n>`), red on `main` where the report does not exist, green
  three times on the branch; one case for the on-demand route, a generic question ("did anything
  break in the last upgrades") that must be answered from the report; registered in the nightly
  roster. The gate and the families add two cases on a recorded-weeks report the stack `bench/tf/prebuilt/upgrade-retro-recorded-weeks` seeds in the store (the collector's own rendering of a synthetic run, pinned to the renderer by a unit test): the per-cluster gate line (`upgrades-retrospective-log-volume-gate`) and the rollout orchestration SOP's family line (`upgrades-rollout-family-held-by-canary-gate`); a third case grades the precheck's line against a standing RolloutSequence (`upgrades-readiness-rollout-sequence-precheck`, parked until the pool projects carry the fixture); the six after-upgrade cases (entries 7, 10, 14, 15, 16, 18) grade the report's lines for the seeded shapes, and a case whose entry the collector has no shape for is marked `expected_fail` until it has one. The out-of-the-box path (collector alone, no model) is a test, not an
  eval.
- **Live.** The first run on a dev install: the first-run stage producing the baseline report; a
  weekend tick after an upgrade producing an incident with all four parts; a guard appearing in the
  next readiness report once the collector merges; the ledger issue where a repository is linked.

## 8. Accepted risks and open questions

- Events expire; a Sunday-evening run sees the week's pod and node state but may miss transient
  events.
  The ledger's version diff still finds the upgrade; (B) says when its evidence is state rather than
  an event. An event-only guard is re-checked through the same hour (§3.5): a symptom that recurs
  less often than hourly can clear, and is filed again when a review sees it.
- Classification is by signature and can be wrong; every finding carries its evidence and a
  confidence, the SOP copies the grade (§3.5) and tailors the text, and a wrong signature is
  corrected in the collector's table, not by the SOP. A wrong guard costs one extra line in a
  readiness report until the next run re-checks the cluster and drops it, the next Sunday run for a guard
  whose only source was events.
- A cluster a Sunday run cannot read, upgrading at the tick or with a failed read, keeps the ledger
  issue open and takes its entries out of the issue body for that week; `guards.json` keeps their
  ids, first-seen dates and review counts, and the next full run restores or clears them from its
  own reads (§3.3). Not running `finish` on such a Sunday would keep the body whole but freeze the
  whole fleet's ledger for the week, and was rejected for that.
- Fourteen days for the first run, and a fixed Sunday evening for the fleet-wide run (the
  after-upgrade watch covers the slot after each window) rather than a slot after each
  install's maintenance window, are starting values.
- The 600-second foreground budget and the two-minute lock wait (§3.6) are sized on a fleet of the
  size the sibling collectors are measured on. A fleet whose full run does not fit under the budget
  is read across runs: the collector's own deadline ends the reads at 480 seconds and writes what
  it read, the clusters it did not reach are held and read first next run, so such a fleet's
  baseline completes over several runs rather than never. How many runs a given fleet needs is
  the figure still to be measured, not whether it gets a report.
- Audit-log reads (eviction 429s, admission rejections) would sharpen (B); `gcloud logging read` is
  on the allowlist, cost and scope to decide.
- A live guard never turns the readiness verdict to `blocked`: `guards.json` is a file the model's
  shell account can write, so the watch prints each guard as quoted content from it (§3.5) and the
  verdict stays with the watch's own rules.
