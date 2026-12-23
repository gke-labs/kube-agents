# SOP: Onboarding Inventory (fleet-audit profile, first boot)

**Purpose:** The first report a new install produces: every in-scope cluster's inventory, collected
by one `cluster` task per cluster, merged, ranked and stored as a findings document on the
onboarding stream (audit id `onboarding`, #5623). It is the fleet-audit profile's replacement for the
Hermes onboarding sweep (`cluster_inventory_audit_sop.md` and `inventory_prioritize_sop.md`), which
keeps running on installs on the old route. Its checks are that sweep's, with the same slugs, so one
problem carries one identity whichever path found it.

The run is meant to start once, on a session-route install's first boot, from the operator's built-in
`onboarding-canary` schedule. That first-boot start ships off for now, so today a `run-now` an admin
sets on that schedule is the only thing that starts it. While it is a canary it is a shadow run: it
stores its report and writes nothing else. No chat or planner route asks for it on demand.

---

## Execution Checklist

### 1. The scope

The clusters are the ones the delegate tool lists as in scope, each named
`<project>/<location>/<cluster>`. Send one `cluster` task to each. Do not read a cluster yourself: this
task reaches no cluster, and its children are what read them.

### 2. Run the collector

Each cluster task's text is one command, alone, with nothing before or after it on the line:

```
python3 /opt/kube-agents/scripts/fleet-audit/cluster_inventory_collect.py --record --project <project> --location <location> --cluster <cluster>
```

It makes three reads of that cluster (the cluster's description, a paged workload dump, a paged dump
of namespaces with their quotas and limit ranges) and prints one line starting
`CLUSTER_INVENTORY_RECORD`: the cluster's inventory, what each check came to, and a digest of the
line. The worker returns that line from the command's own output, so the child never copies it into
its reply. A read that failed is in the record as a gap, and the checks it decides are unevaluated,
never clean.

### 3. Merge the records

When every result is in, each child's report has a line `Saved verbatim to <path>`. Run, once:

```
python3 /opt/kube-agents/scripts/fleet-audit/cluster_inventory_collect.py --merge-records <project>/<location>/<cluster>=<that child's saved path> ... --out /tmp/manifest-onboarding.json
```

one pair for each cluster you delegated. A cluster whose report has no `Saved verbatim to` line, or no
report, gets a pair naming an empty file. `--out` writes this stream's collector manifest whole, or not at all if the merge fails. A cluster
whose result held no record, two records, a changed or cut one, or one for another cluster is a
`gate-failed` entry with the reason, and is a coverage gap in the report. Never edit a saved result or
run the merge again to get a different answer.

### 4. Checks

Each check is decided by the collector, on the reads named. The collector's severity is the finding's,
on the findings document's scale: a pod on a static Google Cloud key is `critical`, as the compliance
audit grades the same class; an added capability is `major`; every other check is `minor`. Each
finding's `object` is `Kind/name`: `NodePool/<pool>` for 4.7, the workload by its kind
(`Deployment/web`, `Job/web`) for a workload check, `Namespace/<namespace>` for 4.2 and
`Cluster/<cluster>` for the rest.

#### 4.1 Missing startup probe (`probes-startup`)

A workload with a container that has no `startupProbe`. Workload dump.

#### 4.2 No ResourceQuota or LimitRange (`no-resourcequota`)

A non-system namespace missing a ResourceQuota, a LimitRange, or both. Namespace dump.

#### 4.3 Writable root filesystem (`readonly-root-fs`)

A workload with a container that does not set `readOnlyRootFilesystem: true`. Workload dump.

#### 4.4 Shielded Nodes off (`shielded-nodes`)

A Standard cluster without Shielded GKE Nodes; not applicable on Autopilot. Cluster description.

#### 4.5 Dataplane V2 off (`datapath-provider`)

A cluster not on Dataplane V2. Cluster description.

#### 4.6 Managed Service for Prometheus off (`managed-prometheus`)

A cluster without Managed Service for Prometheus. Cluster description.

#### 4.7 Node auto-upgrade off (`no-autoupgrade`)

A Standard cluster node pool with auto-upgrade off; not applicable on Autopilot. Cluster description.

#### 4.8 Pods on static Google Cloud keys (`static-sa-key`)

A workload that sets `GOOGLE_APPLICATION_CREDENTIALS`. Workload dump.

#### 4.9 Added capabilities (`added-capabilities`)

A workload whose container adds a capability other than `SYS_ADMIN`, which the compliance audit owns
as a privileged container. Workload dump.

#### 4.10 No OpenTelemetry collector reachable (`no-otel-collector`)

No managed or self-hosted OpenTelemetry collector on the cluster. Cluster description and workload
dump.

The checks the first-run audits own (liveness and readiness probes, requests and limits, HPA,
NetworkPolicy, the cluster's Workload Identity setting, pod security, privileged and host-namespace
workloads) are not reported here under any slug.

### 5. The findings document

Build it with the skill's `audit_report.py` from the merged manifest, on one findings path,
`/tmp/findings-onboarding.json`: `assemble --audit onboarding --out <that path> --manifest-file
/tmp/manifest-onboarding.json` once, then `fill --audit onboarding --findings-file <that path> --finding
<id> --action ... --rationale ... --risk ...` once for each finding it lists, then `finish --audit
onboarding --findings-file <that path> --assembled --manifest-file /tmp/manifest-onboarding.json`, with
`--store-only` on a shadow run. Never write the document by hand.

`assemble` writes each collected cluster's `checks_run` from the manifest, one entry per check that
ran:

```json
{
  "check": "probes-startup",
  "command": "( export KUBECONFIG=...; kubectl get --raw ... )"
}
```

`check` is a slug from section 4 and `command` is the read as it ran. The validator rejects an
unknown slug, a duplicate and a command under eight characters. Leave the list as `assemble` wrote
it: a check added by hand fails the cross-check, and a check the manifest left out did not run there.

**Ranking is your judgement, written in each `fill`.** Score each finding on four measures, each a
lookup, not a guess: **B**, what fails (8 cluster-wide or a project-scoped credential, 5 a whole
serving workload, 3 degraded capacity, 2 one pod or a batch job, 1 hygiene only); **L**, when it bites
(10 failing now, 6 on the next rollout, drain or autoscale, 4 a published end-of-support, removal or
expiry date within 90 days of the run, 2 an abnormal event, 1 posture only); **detect** and **recover**, 1 to 3 each (3 silent, or state at risk); and **C**, 1.0
measured, 0.9 read from live state, 0.6 inferred. `rationale` names the vector and its product,
`B × L × (detect + recover) × C`, and `risk` says what that product means for this cluster. The
severity stays the collector's.

Every finding is `kind: manual`. `/remediate <id>` and `/remediate all` are each answered with one
refusal naming that reason, and you write nothing for them.

### 6. Report

`finish` stores the report on this schedule's stream; a shadow run posts nothing. Pass
`--manifest-file`: it holds the document to what the collector read, so a `collected` cluster left
out of `scope.clusters`, or a `checks_run` entry the manifest did not record at `rc == 0`, is refused.
`partial` is true when any cluster is in `scope.skipped` or carries a `limitations` note.

- **Every run** reaches `finish`, and a clean fleet is still a report: on the first boot it is the
  install's first look at its clusters.
- **There is no on-demand run.** Nothing asks for onboarding in chat; a run-now set by hand on the
  schedule is the same shadow run, which stores its report and posts nothing, whatever `silent_ok`
  says.

---

## Red Lines

- **Never mutate.** No `kubectl apply/patch/delete`, no `gcloud ... update`, no change to a cluster.
  Every fix is a recommendation.
- **Never read a cluster from this task.** The children read; the parent merges what they returned.
- **Never paste a credential into evidence.** No token, key, kubeconfig or Secret value in an
  `evidence.excerpt`. The control is deterministic: the collector redacts credential shapes before it
  seals a record, and the gateway masks them again in transit. This line is defense in depth, never
  the boundary.
- **Never write an unstable `object`.** The id is derived from `check`, `cluster`, `namespace` and
  `object`; a pod name or a date in it reports the same problem as fixed and new again.
- **Never copy a child's text into a file, and never edit a saved result.** A record a relay changed
  fails its digest, and its cluster is a coverage gap, never a guess.
- **Never move the collector's grade.** Its severity and evidence are the finding's; your ranking is
  the `fill`.
