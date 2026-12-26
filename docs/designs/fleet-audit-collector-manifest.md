# Fleet Audit — The Collector Manifest

> **STATUS — design of record; the `finish` side is implemented, and these collectors ship.**
> `audit_report.py finish` accepts a manifest through `--manifest-file` and applies every rule in
> §3. `agents/platform/skills/fleet-audit/scripts/fleet_drift.py` emits one for the
> `fleet-consistency-drift` stream, `patch_readiness.py` one for `security-patch-orchestrator`,
> `collect.py` one each for `obtainability-audit`, `compliance-audit` and `ai-security-audit`,
> `fleet_waste.py` one for `fleet-wide-cost-analysis`, `fleet_stockout.py` one for
> `stockout-prevention`, `gce-compute-fleet-audit/scripts/compute_fleet_audit.py` one for
> `gce-compute-fleet-audit`, `gcp-networking-fabric-audit/scripts/networking_audit.py` one for
> `gcp-networking-fabric-audit`, `upgrade_retrospective.py` one for `upgrade-retrospective`, and
> `cluster_inventory_collect.py --merge-records` one for `onboarding`, from the records its
> per-cluster `--record` runs print;
> each of those streams' SOPs runs its collector and passes the flag, and every other stream
> publishes on the document's own attestation, exactly as it did before the flag existed.
> `fleet_health.py` emits the same shape for `fleet-health`, a chat-only sweep that no stream and
> no `finish` reads, except that its per-project metric reads are recorded once under a top-level
> `project_reads` rather than in every cluster's `commands`.

**Scope:** the machine boundary between a per-stream collector script and the fleet-audit harness.
The ledger itself, the delta, coverage gaps, and remediation pull requests are
[`fleet-audit-issue-ledger.md`](fleet-audit-issue-ledger.md); this document adds one input to that
design's `finish` step and says what it changes.

---

## 1. Why a manifest

The findings document's `checks_run` is attestation: the harness cannot observe the agent's tool
calls, so "I ran these eleven checks against these three clusters" is a sentence the model writes and
the harness takes on trust. A collector that executes the commands itself produces a record the
harness can hold the document to — which commands ran where, how each ended, and what the collector
would flag. The manifest is that record.

The claim is not impossibility. The manifest is a file in the agent's filesystem, so a model
determined to fabricate can forge one. The claim is that the failure the ledger design's §7.2
recounts — a ten-word attestation line becoming a published all-clear — now requires forging a
multi-field document whose per-command record is mechanically checkable against a re-collection.

One manifest is not written by a collector that ran the commands: `assemble --record-file ...
--manifest-out <path>` (#10252) builds one from the children's sealed records it accepted
(`"collector": "assemble --record-file"`, no `version` key), with a gate-failed entry for each
delegated cluster no record covered. No route passes it yet. Only a record stamped by the
collecting seal (`record --collect`, which collects and seals in one process) makes its cluster
`collected`; any other record's cluster gets the outcome `record-not-collected`, with no commands
and no candidates, so it vouches for nothing.

## 2. Shape

One JSON object per run. `finish` reads only the keys marked **read**; the rest are carried for the
status surface and the collectors' own bookkeeping, and `finish` ignores them today. The one exception
is `started_at`: `finish` reads it only to give the `collect_s` timer, and no decision uses it.

```json
{
  "version": 1,
  "checks_revision": "sha256 of the collector's check logic",
  "audit": "compliance-audit",
  "started_at": "2026-09-18T06:00:00Z",
  "finished_at": "2026-09-18T06:03:30Z",
  "clusters": [
    {
      "name": "prod-usc1",
      "project": "acme-prod",
      "location": "us-central1",
      "autopilot": true,
      "outcome": "collected",
      "commands": [
        {
          "check": "cluster-admin-binding",
          "command": "KUBECONFIG=… kubectl get clusterrolebindings -o json",
          "rc": 0,
          "duration_s": 8.2,
          "output_sha256": "…"
        }
      ],
      "checks_not_applicable": [
        {
          "check": "hostpath-mount",
          "reason": "Autopilot rejects hostPath volumes at admission"
        }
      ],
      "candidates": [
        {
          "check": "cluster-admin-binding",
          "cluster": "prod-usc1",
          "namespace": "",
          "object": "ClusterRoleBinding/legacy-admin",
          "severity": "critical",
          "excerpt": "subjects: Group/all-engineers",
          "command": "kubectl get clusterrolebinding legacy-admin -o json",
          "impact": "…",
          "impact_authoritative": false,
          "needs_triage": null
        }
      ]
    },
    {
      "name": "dr-west",
      "autopilot": true,
      "outcome": "unreachable",
      "error": "get-credentials rc=1: …"
    }
  ]
}
```

| Key                                        | Read by `finish` | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| ------------------------------------------ | ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `clusters[]`                               | **read**         | One entry per target the collector enumerated. The `name` is what `scope.clusters[].name` will say — a cluster name, `project/<id>`, or `<project>/<region>/<subnet>`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `clusters[].outcome`                       | **read**         | `collected` means the collector read the target and vouches for `commands`. `unreachable` and `gate-failed` mean it did not, and `error` says why; the document accounts for such a target or is refused. `out-of-scope` means the target is not this audit's: it is not cross-checked, the document need not list it, and it contributes no gap (logged once at INFO).                                                                                                                                                                                                                                                                                                                                                  |
| `clusters[].commands[]`                    | **read**         | One record per check per target: the check slug, the literal command, its exit code. `rc == 0` is what makes a check "run" for the rules below. `duration_s` and `output_sha256` are carried, not read.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `clusters[].checks_not_applicable[]`       | **read**         | Checks the collector itself dispositioned as having nothing to run against on this target. The collector is the authority on applicability; §3.1 holds the document to it in both directions.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `clusters[].checks_unevaluated[]`          | **read**         | `{check, reason}` for a check whose own read failed or whose inputs could not decide it on this target, so it neither ran nor was found inapplicable. The document may list it in neither `checks_run` nor `checks_not_applicable`, and must carry `limitations` on that target, which makes the run partial.                                                                                                                                                                                                                                                                                                                                                                                                            |
| `clusters[].notes`                         | **read**         | What a check read on this target but could not see, or set aside for a lasting reason, not a coverage gap: the GCE collector's rotated or unread console logs; the networking collector's unmeasured host ranges and per-Service rules left undecided for a lasting reason; the compliance collector's §2.14 set aside by a group grant to every ServiceAccount (or every one in a namespace). `finish` copies it onto the document's same-named target, puts it under `notes` on its JSON line on every status (and as a report line under `report_notes` on the forge statuses), and shows it in the ledger's scope table, the body's full-notes list and the clean and held comments; `coverage_gaps` never reads it. |
| `clusters[].set_aside[]`                   | **read**         | The keys of the checks the target's `notes` sets aside: `unbound-sa-automount` for the whole cluster, `unbound-sa-automount:<namespace>` for one namespace. Present only beside a note. `finish` adds each to the set a scheduled run compares with the last scheduled run's, so one scheduled run speaks when a set-aside appears or clears; it holds no finding open and is not a noted object.                                                                                                                                                                                                                                                                                                                        |
| `clusters[].noted_objects[]`               | **read**         | `{check, object}` (and `namespace` where the check has one, and optionally `command`, the read that says so, which a held row shows) for each object whose result the collector could not see: a noted instance, a node pool the conntrack check could not see or reach, or an undecided per-Service rule, with no limit. `finish` refuses a `resolved_because` entry for one of them, because the run did not see that finding go away; the worker carries the finding forward instead.                                                                                                                                                                                                                                 |
| `clusters[].clusters_listed`               | **read**         | `0` on a `project/<id>` entry whose `clusters list` completed and came back empty, or was refused by that project's own disabled Kubernetes Engine API. Copied verbatim onto that `scope.clusters` entry, it lifts the gap for enumerating no cluster (§5); absent on a failed, zone-incomplete or unreached list.                                                                                                                                                                                                                                                                                                                                                                                                       |
| `clusters[].candidates[]`                  | **read**         | What the collector would flag: `(check, namespace, object)` plus `excerpt` and `impact`. `cluster` is optional and defaults to the enclosing entry's `name`. `command`, `impact_authoritative` and `needs_triage` are optional and read in §3. `severity` is read only by the `major` sweep (§3.4); the stream's SOP says if the model copies it or re-judges it from fleet context.                                                                                                                                                                                                                                                                                                                                     |
| `clusters[].kcc_unready`, `.kcc_unread`    | **read**         | Config Connector on that cluster: `kcc_unready` lists the objects it does not apply, `kcc_unread` says why the read gave no answer (unknown, never healthy), and `kcc_kinds_read` names the kinds a partial read listed. `cluster_status` (read) skips a cluster that is not running; `config_connector_addon` (carried) orders the reads. The paragraph below the table has the rules.                                                                                                                                                                                                                                                                                                                                  |
| `clusters[].candidates[]` route fields     | **read**         | `declaration`, `release_declaration`, `namespace_directory` and `reconciler`, each optional. `finish` reads them for the route notes on a `manual` remediation (the issue-ledger design, §6). An absent field is no claim. `corroboration` (optional) carries matching Cloud Recommender recommendations (`fleet_waste.py`) or `DiagnosisInsight` entries (`patch_readiness.py`); `finish` adopts it onto `finding.evidence.corroboration`.                                                                                                                                                                                                                                                                              |
| `uncovered_recommendations` (top level)    | **read**         | Optional list of active Cloud Recommender cost recommendations (`fleet_waste.py`) that matched no audit candidate. `finish` copies it onto the findings document and renders it once under `## Open GKE recommendations not covered by this audit`; never promoted to findings or `/remediate`.                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `audit`                                    | **read**         | The stream the manifest was written for. When present it must equal `--audit`, the way `load_findings` holds the document to it; a mismatch is a validation error naming both. Absent, the manifest is accepted.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `finished_at`                              | **read**         | When the collector stopped. Compared against the run's `started_at`, which the harness records at `start`: a manifest that finished before this run opened is a previous run's collection, and is refused rather than cross-checked, because the fixed path the SOPs name is not scrubbed between runs. Absent or unparseable on either side is "cannot tell" and the manifest is accepted.                                                                                                                                                                                                                                                                                                                              |
| `version`, `checks_revision`, `started_at` | carried          | Shape version, digest of the check logic, and the collector's own start. `finish` subtracts `started_at` from `finished_at` to give `collect_s`, a report timer that no decision uses. `version` is reserved; `checks_revision` is in the precheck's digest (§3.7), so a new collector build is a changed fleet, and `finish` itself does not read either.                                                                                                                                                                                                                                                                                                                                                               |
| `clusters[].autopilot`, `.project`, …      | carried          | Fleet facts the collector resolved during enumeration, for the SOP to copy rather than re-derive. `clusters[].limitations` is here too: the collector's own sentence saying what it read but did not compare on that target, which the SOP copies into the document where it becomes a coverage gap. `single_compute_class` on `candidates[]` is carried here too: fleet fact resolved during enumeration, for SOP §3.24 to copy rather than re-derive into targeted manifest remediation.                                                                                                                                                                                                                               |
| `dr_region_parity` (top level)             | carried          | Advisory DR regional machine-family availability and quota parity pre-check attached by `fleet_stockout.py` only when `--dr-region` or `--knowledge-dir` is passed explicitly (omitted on unattended daily sweeps, even with any `dr-*` labels). Carries `check`, `note`, `pairs_evaluated`, `findings`, `unevaluated`, `limitations`, `notes`, and `commands`. Not filed as a ledger finding in `findings.json`; normalized by `manifest_delta.py` so volatile live node and quota numbers do not defeat `precheck` while `unevaluated` forces a full run.                                                                                                                                                              |
| `error` (top level)                        | carried          | Set only on a run that produced no cluster entry at all — enumeration itself failed, or every target in scope failed its read. The collector exits non-zero with it, and the SOPs answer it by not calling `finish`, so in practice `finish` never sees a manifest carrying it.                                                                                                                                                                                                                                                                                                                                                                                                                                          |

`kcc_unready` and `kcc_unread` come from `kcc_health.py`. `kcc_unready` lists the Config Connector
objects on that cluster whose `Ready` condition is `False`; `kcc_unread` says why the read of that
cluster gave no answer, which is unknown and never healthy. Each `kcc_unready` entry is `{kind,
namespace, name, why}`, with `resource` (the object's `spec.resourceID`), `cluster` (a
`ContainerNodePool`'s `clusterRef`), `location` (the object's `spec.location`) and `project` where
they are known. `project` is the object's `cnrm.cloud.google.com/project-id` annotation. Without it,
a kind with `spec.projectRef` takes the project from that reference, or records it as unknown with
`project_ref`; any other kind takes the same annotation on its namespace, else the namespace's name
(the issue-ledger design, §6, has the rule). The namespace counts only when the namespaces read
succeeded and returned that namespace. An empty
list means the cluster runs Config Connector and nothing there is unready. An object with no `Ready`
condition yet is left out, and so is one whose reason is `Updating` or `Deleting`: Config Connector
sets those while it still applies the object.

The read is `kcc_health.read_objects`. Discovery (`kubectl api-resources -o wide`, which needs no
RBAC grant) finds the Config Connector kinds: a group that ends in `.cnrm.cloud.google.com`, in the
`gcp` category, with the `list` verb. Then each kind is listed with
`kubectl get --raw /apis/<group>/<version>/<plural>?limit=500` (`kcc_health.KIND_PAGE_LIMIT`), one
request per page, following `metadata.continue`, so no reply holds a whole large kind. The
sandbox's kubectl (1.34 or later, pinned by `tests/test_sandbox_kubectl_pin.py`) keeps the
kube-proxy's `/clusters/<id>` server path on these reads. Every
`kubectl` call of the read takes one of `kcc_health.proxy_slots()` slots
first: the broker's sweep width (`broker_admission.sweep_width`), so no more requests than the
credential broker admits are in flight in the process across clusters. The compliance collector lists every kind, because
`kcc-object-wedged` needs them all; on a large hub that read can end `kcc_unread`, as `kubectl get
gcp -A` can. The drift, patch readiness and stockout collectors list only
`kcc_health.CONTAINER_KINDS` (`ContainerCluster` and `ContainerNodePool`): their findings are on
`Cluster/` and `NodePool/` objects, a note names only the finding's own object, and from the agent a
list request through the proxy takes seconds, so the kinds of a whole install do not fit the time budget. Their
entries name the kinds read (`kcc_kinds_read`), and when a `DependencyNotReady` message names an
object of another kind, the note names it and says its state was not read. For these collectors a
cluster that serves neither container kind gets neither key and is not a host: it holds no object
their notes can name. A discovery that serves no wanted kind means no Config Connector there for
that collector. A failed discovery, or a kind that does not list, makes the entry `kcc_unread`,
unless the kind's CustomResourceDefinition went away after the discovery.

The compliance collector writes `kcc_unready` on each cluster it reads that serves a Config
Connector kind, and `kcc_unread` on each cluster whose read fails, also when the discovery fails,
from the read its `kcc-object-wedged` (§2.12) and `kcc-kubelet-cfs-quota-drift` (§2.22) checks share
([`compliance_audit_sop.md`](../../agents/platform/governance/compliance_audit_sop.md)), and
takes the namespace annotations from its NetworkPolicy read. Its `kcc-object-wedged` record names
`kubectl get gcp -A -o json`, a command a reader can run that returns the same objects, and carries
no `output_sha256`, because no single command produced the parallel read's output; its
`kcc-kubelet-cfs-quota-drift` record names the paged `kubectl get --raw` path for
`ContainerNodePool` joined with the GKE node-pool read. The drift, patch
readiness and stockout collectors, whose fixes can edit a `ContainerCluster` or `ContainerNodePool`
declaration, read each collected cluster once after their sweep, in a new worker pool of the sweep's
size, but only with `--config-connector` or while an audit run of their stream is in flight (the
in-flight note that `audit_report.py start` writes exists and is inside its TTL;
`kcc_health.read_reason`). The SOP command passes the flag, so the flag forces the read, and the
note makes the read independent of the model copying the flag. A chat fleet question with no run in
flight does not read. The top-level `config_connector_read` field records why the read ran: `flag`,
`in-flight`, or `false`. All three mark a cluster whose `clusters list` record shows the Config Connector
add-on enabled with `config_connector_addon`, and those clusters are read first. Drift reuses any
kubeconfig §4.17 fetched and fetches credentials for the remaining clusters; patch
readiness fetches credentials for the read; stockout uses the kubeconfig its sweep fetched. When an
unready object has no project annotation, one `kubectl get namespaces` on that cluster gives the
namespace annotations; when it fails, the project stays unknown. These reads end
`kcc_health.RUN_DEADLINE_S` (540 s) after the collector starts, so the manifest prints inside the
600 s terminal call; an entry whose read cannot start in time gets `kcc_unread`.

Some entries are not read and get neither key: an entry with no project or no location, a
`project/<id>` entry at location `global`, and an entry whose `cluster_status` is not `RUNNING` or
`RECONCILING`. The drift and patch readiness collectors record `cluster_status` on every collected
entry, because drift marks every listed cluster `collected` and patch readiness removes its own
status field; the stockout and compliance collectors record it on the entries of clusters that are
not running. An entry with no kubeconfig file gets `kcc_unread`. On a `collected` cluster entry
that is read, neither key means that the cluster's discovery serves none of the kinds this
collector reads: for compliance, no Config Connector kind in the `gcp` category; for drift, patch
readiness and stockout, neither container kind.

`finish` adds a paragraph to any fix whose finding's own object is not ready, and states the stall
on a merged fix that still reproduces. The possible Config Connector hosts are the entries with
either key and, when any entry has one, each cluster entry the collector never read or a project
whose cluster list failed, but not a cluster that is not running. The rules for the hosts and for a
certain match are in the issue-ledger design
([`fleet-audit-issue-ledger.md`](fleet-audit-issue-ledger.md) §6).

Rules for a collector: every enumerated target appears with an `outcome`; a gate failure (zero-byte
or truncated read) is `outcome: "gate-failed"`, never a shorter candidate list; a candidate is
identified by the same four fields as a finding, so
`derive_finding_id({check, cluster, namespace, object})` on a candidate equals the id of the finding it
would become, and wherever `finish` prints or compares it against the ledger it is clipped the way a
finding id is; `excerpt` is cut from the collector's own output under the same credential-projection
rules the SOPs mandate, with the harness redactor as the backstop; a run that enumerated
nothing says so in the top-level `error` rather than emitting an empty `clusters` array, which
would otherwise be indistinguishable from a fleet holding no clusters; and a run that enumerated
_part_ of the fleet carries the rest as a `gate-failed` target, because a scope that silently
narrowed reads as a complete one and lets `finish` resolve every finding outside it. A target name is unique
within the manifest and stable between runs, so a collector sweeping clusters names each one
`<project>/<location>/<name>` — a GKE name is unique only inside one project and location, and a
name qualified only where it collides today moves when the rest of the fleet changes, which is a
finding announced resolved and refiled as new. Every shipped collector does this, and its SOP carries
the qualified form into `scope.clusters[].name`, which is the key §3.1 matches on. The qualification stops at the
target name: a candidate's `object` names the bare resource, because the identity tuple
already carries the qualified cluster and `_shorten_id` spends a duplicate on the segment it
then truncates. The exception is a project-scoped resource whose name is unique only per zone,
region or location — a disk, address, forwarding rule, target pool, backend service or Artifact
Registry repository, and stockout's reservation and quota — which reads `<Kind>/<location>:<name>`.

## 3. What `finish` does with it

`finish --manifest-file <path>` loads the manifest (a missing file, malformed JSON, a non-object, a
`clusters` that is not a list, another stream's `audit`, or a `finished_at` earlier than this run's
`started_at` is a validation error, exit 2) and applies the following before
anything is rendered or published. Every rule is scoped to what the manifest covers: a target the
manifest never enumerated is governed by the ledger design's ordinary roster rules and nothing here.

The `kcc_unready` and `kcc_unread` keys give the Config Connector paragraph, which the issue-ledger
design §6 ([`fleet-audit-issue-ledger.md`](fleet-audit-issue-ledger.md)) describes.

### 3.1 Cross-check — `cross_check_manifest`

An entry with a name and no usable `outcome` is skipped with a warning naming it — that target is
not cross-checked — rather than failing the run; an entry marked `out-of-scope` is skipped with an
INFO line, owed nothing by the document and held to nothing. Rejections, each a validation error
before any `gh` call:

- A target the manifest marks `collected` is absent from `scope.clusters`. The collector proved it
  readable, so its absence is a defect in the document, not a coverage gap — a gap would still let
  the run publish a full-fleet all-clear off part of the fleet.
- A target the manifest enumerated with any other outcome is absent from both `scope.clusters` and
  `scope.skipped`. A collector failure is the likeliest place for a finding to be hiding, so it is
  the worst target to lose silently; either surface reports the gap.
- A `collected` target's `checks_run` names a check with no `rc == 0` command for it in the manifest.
- A target with any other outcome claims `checks_run` and carries no `limitations`. Hand-collection
  after a collector failure is allowed; reporting it as an ordinary full read is not. The limitation
  becomes a coverage gap, so the run says it is partial.
- A `collected` target's `checks_run` names a check the manifest's `checks_not_applicable` declares
  inapplicable there, or the document's `checks_not_applicable` names a check the manifest ran to
  `rc == 0` without itself declaring inapplicable. Applicability is corroborated, never prohibited:
  a check the collector never reached still takes the model's judgement.
- A target carries `clusters_listed` and its manifest entry does not carry the same value. The
  marker takes the cluster kind out of the coverage count (§5), so a hand-written one would turn a
  run that lost its clusters clean. `validate_findings` accepts it only on a `project/<id>` entry and
  only as the literal `0` (a bool is rejected), and `finish` rejects it without `--manifest-file`.
- A target's `checks_run` or `checks_not_applicable` names a check the manifest lists in that
  target's `checks_unevaluated`, or the manifest lists any there and the target carries no
  `limitations`. The check's own read failed, so it neither ran nor was found inapplicable; naming it
  in `limitations` makes the run partial and keeps what it filed open, where either list would let a
  clean document resolve findings over a read that never happened.

### 3.2 Evidence — `adopt_collector_evidence`, `adopt_uncovered_recommendations`, `adopt_arm_impact`

For each finding whose derived id matches a candidate, the candidate's `excerpt` and command replace
the model's `evidence`, both fields together or neither (a candidate with an empty excerpt, or no
successful command behind it, changes nothing). The command is the candidate's own `command` when
it carries one, otherwise the `commands[]` record for that check. When the matching candidate carries
`corroboration`, `adopt_collector_evidence` copies it onto `evidence.corroboration`; when the
matching candidate omits it, `adopt_collector_evidence` clears any stale `evidence.corroboration`
from the finding so corroborated entries stay tied to the fresh manifest. A finding with no matching
candidate keeps the model's evidence: that is the manual fallback, and it stays legal.

Beside per-finding evidence, `adopt_uncovered_recommendations` adopts top-level
`uncovered_recommendations` from the fresh manifest onto the document (and clears any stale list
when the manifest carries none), so both `draft` and `finish` (including precheck closes) publish
only the active uncovered Cloud Recommender cost recommendations seen in that run.

`remediate` renders the document as filed. It accepts `--manifest-file` to refuse a held id as held
rather than as unknown (§3.3), and to write the budget of a declared `no-pdb` finding left `manual`
([the ledger design's `remediate` section](fleet-audit-issue-ledger.md)). It adopts no evidence
from it, so a pull request it opens
carries the model's evidence where one `finish` promoted carries the collector's; a `/remediate`
answered on a later `finish` run is promoted from the adopted document.

A candidate with `impact_authoritative: true` also replaces the finding's `impact`. Multi-arm
checks are the only ones a collector should mark: there the sentence reports which arm fired, which
the model infers from an excerpt and gets wrong. Every other check's `impact` stays the model's,
whose rewrite is usually the better sentence.

Between the two adoptions, `carry_unchanged_findings` compares each finding with the same id in the
previous run's stored report (`ledger_document` when the previous run held the open ledger, or
`document` otherwise; [`fleet-audit-report-store.md`](fleet-audit-report-store.md) §4). When the
`evidence` object (ignoring volatile `corroboration.monthly_saving` drift, while keeping stable
corroboration identity fields) and the `severity` are the same, the finding keeps the previous
run's `title` and `impact`. It also keeps the previous `recommendation` and `remediation` together, but not when
either side is `manifest` or names a path, not when the previous one is `manual` and this run's is
not, and not when `finish` wrote part of either note, other than the route notes, which are stripped
and written again. The previous pair is also not kept when it would not pass validation (an unknown
`kind`, a `note` that is not a string), or when one of its commands fails a rule in `CARRY_RULES`
whatever this run's commands are: a `gcloud container clusters update` for another cluster than
the finding's, a literal range for a flag whose value the SOP leaves to the cluster's owner
(`OWNER_SUPPLIED_FLAGS`; for `public-control-plane`, a range its excerpt holds, other than a
default route, is the cluster's own), or a delete or update of a firewall rule that GKE wrote for a
Service. The owner-value rule reads no shell or `gcloud` grammar: a text that names an owner flag
and holds a literal address anywhere fails it, whatever surrounds the address (an operator, a
`^DELIM^` list, quotes, a comment, a variable set on another line). The other two rules give no
verdict on a command they cannot read. After the carry, `withhold_rule_failing_remediations` holds
the same rules to this run's text, and rewrites no command. A failing line goes whole, prose
included, with the `#` comment lines right above it and a fenced block it leaves empty; when a text
fails the owner-value rule, every line naming an owner flag or holding an invented address goes.
The rule's note in words (`RULE_FAILED_NOTES`) goes first: as a `#` comment in a `gcloud` note that
still holds a gcloud command, and, in one left with none, as a `manual` note followed by what is
left as prose. A `manual` or file-backed note keeps its kind and path. An `action` field that lost
a command gets the rule's note in front; a `risk` field gets a fixed sentence with the rule's reason
after what is left. The guard drops `uncut_note` from a note it changes. The next run does not carry
a pair that holds the guard's text. On a scheduled close that replays the stored document (§3.7),
this run's pair is the stored pair, so a stored remediation that no rule judges wrong stays until
the next full run. A carried note loses the route notes of the previous run, which `finish` writes
again from this run's manifest (the issue-ledger design, §6). When the previous run cut the worker's
note to give the route notes room, the stored `uncut_note` comes back as the note. So the check for
text that `finish` wrote reads `uncut_note` as well as the note.
The evidence adoption comes first because it
makes the evidence of an unchanged finding the same on each run. The arm-specific `impact` comes
after, because it is an observation, and it must replace carried words. The carry runs before the
dry-run split, so a dry run shows the words the real run publishes. Changed evidence or a changed
severity gives the model's new words.

A `no-pdb` candidate also carries `namespace_pdbs`, the names of the budgets already in its
namespace, and `pod_selector`, the workload's `spec.selector`, but only where that selector reaches
no other controller's pods in the dump. Where the model left a declared finding of that check
`manual` and the `major` sweep would open it, `finish` writes the
PodDisruptionBudget the obtainability SOP prescribes from it, `maxUnavailable: 1` in a new file
beside the declaration, rather than refusing. A `--decline-fix` for that finding stands only when
its reason carries the URL of the pull request already carrying the budget; any other reason is
logged as ignored and the budget is written. It writes nothing for an empty or unusable selector,
a name the namespace or repository already uses, a path that holds a file, a declaration inside a
Kustomize root, or a finding another pull request already carries; its own open pull request, on
the branch the generated file names, gets the file written again for the sweep to find.

### 3.3 Resolution — `still_flagged_ids`, `collector_held_entries`

A previous finding absent from this run's document is not announced as resolved while the collector
still emits a candidate with the same id. The set is built once per run, spelled the way the ledger
spells ids (`published_id`: derived, then clipped at `MAX_FINDING_ID`), because everything it is
compared against was read off a ledger body, and less every entry the document carries under
`declared` — the model's own, and the ones `finish` itself moves there from the repository
declarations the harness filed at `start`, which is why the join runs before the hold is computed:
the collector reads the fleet and not the repository, so it emits a declared posture for
as long as the declaration stands, and holding one would keep its ledger open and its pull request
unretired forever. A `resolved_because` entry releases nothing here — it claims the object is gone,
and the collector says it is not. On a findings run `finish` logs a warning naming the ids it held
back; `resolved` on the JSON line and the delta comment read the filtered set, and the stale-close
pass — on this branch and on the clean one — is handed the whole still-flagged set as present, so no
remediation pull request is retired over one, including a pull request on a finding the last body
never rendered. On a zero-finding run a still-flagged previous finding is unaccounted for the
purposes of the clean-close hold: the result is `HELD`, the ledger stays open, its pull requests
stay open, `resolved` is 0, and the held comment marks each such finding _still flagged by the
collector_ and says what releases it — the collector no longer emitting it, or a `declared` entry.
This is a hold, not a rejection: the model is allowed to reject a candidate as a false positive, so
a dropped candidate cannot be refused the way a dropped cluster is.

A noted object (`clusters[].noted_objects`, a check the collector ran but whose result it could not
see) is held the same way, but only where the previous ledger carries a finding on it: the run
cannot see that finding go away. A noted object that no previous finding names holds nothing, and a
dry run, which reads no ledger, previews none. The held rows, the held comment, the `/remediate`
deferral and the no-forge summary say that the collector could not see the result, not that it
still flags the object; the held comment marks such a finding _not visible to the collector_.

The ledger body is the persistence: `previous_ids` is parsed out of the hidden marker of the body
the previous run published — the copy the report store kept
([report store design](fleet-audit-report-store.md)), not the issue fetched back from GitHub, except
once where the store has never held the ledger — and
the body is rewritten from the document on every findings run. A
hold that only kept an id out of `resolved` therefore lasted one run — the next previous body no
longer named the finding, and a clean run closed the ledger over it with its pull request open. So
the held set for a run is defined on the marker: the previous body's marker ids ∩ `still_flagged_ids`,
less the ids the document carries. The identity of each held entry — check, cluster, namespace,
object, and the command that produced it — comes from the manifest candidate that still emits it,
which is what the collector vouches for, or for a noted object from its `noted_objects` entry, with
the entry's `command` as the command, or the check's joined record where the entry has none; the title is the previous body's where its heading
survived and is otherwise built from the check and the object. That set drives the `HELD` merge on
a clean run, the exclusion from `resolved`, and the carried rows on a findings run.

On a findings run every held entry is carried forward into the rendered body under a _Held by the
collector_ heading — anchor, `####` heading with the marker, `Where:` line, composed by the same
helper a finding's heading is — and its id is appended to the hidden marker after the rendered
ones. The marker is what the next run keys on, under every tier; the heading is what gives it a
title. Only the detail lines (the check and the collector's command) are capped, at
`MAX_HELD_DETAIL_ROWS`. The section is measured _after_ the document's findings and before the
evidence appendix, so it can never displace a finding or the dropped check-evidence notice: full rows if they fit, identity lines alone
if not, and failing that a one-line note — never an oversized body. A held entry is not `new` (its
id was already in `previous_ids`), the sweep never sees it (it is not in the document), and it stays
until the collector stops emitting it or a `declared` entry releases it.

A `/remediate` naming a still-flagged id the document does not carry is deferred on the deferred
marker, like one naming a withheld posture, rather than refused as a typo; the test is the
still-flagged set itself, on both branches, independent of coverage gaps and of which tier the last
body rendered. The wording depends on whether the ledger carries the id — "see _Held by the
collector_" — or only the JSON line's `unpublished_candidates` names it. `remediate --finding`
given the same `--manifest-file` refuses it as held rather than as unknown.

Three bounds on the held set, all applied where it is computed, once per run, before the branches
split. "The document carries it" means the document's own ids plus the postures `finish` withheld
this run: a withheld posture is the model's finding taken out for want of a search, and withheld ids
enter no delta block, so it is never held. When the report store holds no usable record of the open
ledger — `latest.json` missing, unreadable, written for another issue, or out of step with the
ledger's hidden block, or a never-held store with no block to seed from; the full list is
[report-store design §4](fleet-audit-report-store.md#4-finishs-own-memory) — the run has no held set to intersect with, and it does not derive one from
the manifest, because that would turn every candidate the model has been rejecting into a permanent
hold. It holds nothing and rewrites the body anyway: freezing the body until a run could read its
memory would freeze it for good, because only a run that writes the body restores the store. The
cost is that ids held on the lost body are no longer carried; with a manifest their pull requests
stay protected, because the stale-close pass reads the still-flagged set whole, and without one
nothing the lost body held is protected. The delta comment is skipped. A run with neither a memory
nor a manifest answers no `/remediate` at all (no refusal, deferral or acknowledgement; the next run
with a memory answers them, and the deferred marker is what `reply_to_deferrals` guards on, so
nothing is lost by waiting). A clean run over a lost memory never closes the ledger (and retires no pull request but the compliance shield's): it files a lost-memory
coverage gap, stays open and reports partial — the collector's gap while it still flags something
the document does not carry, and otherwise the gap saying nothing shows whether the ledger's
findings were fixed, since a collector covers only its own checks ([report store design
§4](fleet-audit-report-store.md)). Every published body also spells a `<!--` arriving in model- or
fleet-authored free text as `&lt;!--` (§3.3), so a run over a document whose text contains a comment
opener renders that text differently from main; none of the five recorded transcripts carries an
opener in free text. A marker minted under another identity scheme is deliberately not this case:
the stamp is refreshed only by the rewrite, so a scheme bump rewrites the body as it always has; the
holds survive it by re-derivation from their rows (below), and only ids with no row, or whose object the bump re-spelled, are lost. And
the set is capped at `MAX_HELD_IDS` in sorted id order — the ids are a monotone term in the marker
that no SOP-side edit can shrink. An id past the cap leaves the marker for good: the ledger stops
tracking it, it stays on each run's JSON line as an unpublished candidate while the collector flags
it, its pull request stays open, and the dropped ids are logged once with a warning and stated at
the end of the section under every tier; the ids kept are charged to the budget ahead of the
findings, so the body cannot raise over them. The fourth tier, when not even the note fits, is no
section at all and the ids in the marker alone.

`--dry-run` previews the hold from the manifest's candidates alone. A clean preview says the run
would be `HELD` if the ledger's marker carries any of the still-flagged candidates and `CLEAN`
otherwise, and prints the comment a `HELD` run would post; a findings preview renders the held
section under a heading that says these are candidates the real run holds only if the marker
carries them, with the candidate's identity and no title.

A run that passes no manifest — no flag, or the waiver — cannot re-evaluate the holds a previous
manifest run left, so it carries exactly what the renderer recorded as held and nothing more.
Inside the held span every tier writes a renderer-owned id list, `<!-- audit-held-ids: [...] -->`
— full rows, identity rows, the note, and a fourth tier that is the two span comments and the
list with nothing visible, charged to the budget ahead of the findings so it always fits — and the
manifest-less held set is that list less the document's ids, the withheld postures and the
`declared` entries. Nothing is inferred from the marker or from which headings the body renders: a
model-written title may hold a newline that moves the finding marker to a line the heading regex
never matches, so "marker ids minus rendered headings" manufactured holds on streams that never
had a manifest. Each id renders with the identity its held row had where the previous body had one
(`parse_held_rows`, the same readers a finding's heading and `Where:` line have) and as an id-only
row otherwise — a heading with the marker and a line saying the location was not recorded, never a
`Where:` line built from the id's segments; the held list carries every one of them, so a hold
survives every tier. The run keeps them out of `resolved`, in the stale-close protection set, in
the marker and in the list, defers a `/remediate` on one, and holds the close on a clean run; the
held comment says the rows are held from a previous run's manifest that this run cannot release. A
hold is released only by a manifest run that no longer emits the id, a `declared` entry, or the
document carrying it. The manifest path keeps marker ∩ still-flagged: the collector is there to
vouch. A body main wrote has no held span, so a flagless run over it carries nothing, and the
byte-for-byte claim needs no premise about what its headings render. The run keeps them out of `resolved`, in the stale-close
protection set and in the marker, defers a `/remediate` on one, and holds the close on a clean
run; the held comment says the rows are held from a previous run's manifest that this run cannot
release. A hold is released only by a manifest run that no longer emits the id, a `declared`
entry, or the document carrying it. This does not touch the byte-for-byte claim for the
manifest-less run: a body main wrote lists in its marker exactly what its findings section
rendered, so the difference is empty and the run is what it was.

The held span can also hold rows under _Not re-checked this run_: previous findings on a target
that a findings run over a gap did not check ([ledger design §7.4](fleet-audit-issue-ledger.md)).
Their ids are in the marker and not in the held-id list, so a manifest-less run does not carry
them; the next run decides again from its own scope.

The rows a manifest-less run carries render under the same heading with their own wording: held
from a previous run's manifest, this run passed none and cannot release them, and a
_Last recorded_ line naming the collector's last recorded command where the previous row had one
(omitted where none was recorded). The collector wording — "the collector ran … there this run and
still flags this object" — is used only for rows this run's manifest vouches for. The note tier
carries the same three spellings in one paragraph, so a body squeezed out of its rows claims no
more than a roomy one did: a manifest-less carry does not say a collector emits anything this run,
and the dry run's note says it is previewing rather than holding. The readers
locate the held section by two comment markers the renderer owns (`<!-- audit-held:begin -->` /
`<!-- audit-held:end -->`), never by Markdown headings, so a model-written line beginning `## `, an
unbalanced fence, or the held heading's own text inside an excerpt changes nothing. A body main
wrote carries neither comment.

Unlike the `<!-- finding:id -->` markers, the brackets are not extended to the document on trust.
An injected `<!--` was survivable while a body was only ever parsed for the run that read it: at
worst it cost one run's read of one title. A forged held span is durable — the id list it carries
becomes a hold every later run carries forward, and a run without a manifest has no evidence to
release it with — so three rules stand between free text and the span. A bracket counts only on a
line that is exactly that bracket once stripped, the discipline the delta block and the id-scheme
stamp already keep. A body with two begins, two ends, or an end ahead of its begin carries
nothing at all, rather than the reader picking a span out of a shape this renderer never emits.
And `publishable_text`, the gate every piece of model- or fleet-authored text passes on its way
into a published body — titles and impacts, table cells, identity rows, evidence excerpts and
commands, and the coverage-gap sentences, which also leave by the run-summary JSON — replaces
`<!--` with `&lt;!--` after redacting. The first two rules alone would not close it: a multi-line
title can spell a whole begin/list/end trio on lines of its own. The escape is what holds; the
other two are the fallback for a body written before it or edited by hand since. Inside a span
that is read, every entry of the id list must itself be spelled like a finding id — the same
`FINDING_ID_RE` every published id already satisfies, clipped ids included, since `_shorten_id`
ends on a hex digest — because a carried id becomes a `/remediate` deferral, a stale-close
protection and a line in the next marker, and nothing downstream re-checks it. Entries that are
not ids are dropped and their count and spellings logged, the way the other residual warnings
report what a run stopped tracking. The cost is that
a `<!--` inside a fenced evidence block is shown to the reader as `&lt;!--`, because a fence does
not decode entities — free text quoted as raw output, where it is least likely to be prose
someone is reading closely.

An identity-scheme bump re-spells every id, so the previous marker's ids would match nothing. On a
previous body stamped with another scheme, every id the marker names that has a rendered row —
a finding's or a held row's — is re-derived from that row's `Where:` line and the check in its id,
and that re-derived set stands in for the raw marker on the manifest path and for the held list
on the manifest-less one. A bump that qualified a stream's cluster names leaves `Where:` lines
naming the bare cluster, so on the manifest path a row is also spelled with each name that could
qualify it — from the previous body's Scope table, or, for a cluster past its `MAX_SCOPE_ROWS`
rows, from this run's manifest clusters — and the spelling the collector flags is used when it does
not flag the bare one. A name two clusters share takes the one the collector flags, and the first by
id when it flags both: either keeps the ledger open over a finding the collector reports. Held ids with no row — the note and fourth tiers write none — are
the counted residual: they leave the ledger unheld with the bump run's rewrite, and the run logs a warning
naming their count. A bump that re-spells an object rather than a cluster name loses those rows the
same way, because the re-derived id keeps the old object and matches nothing the collector emits:
scheme 6 re-spells the stockout stream's quota (`Quota/<region>:<metric>`), autoscaler
(`ScaleUpError/<message-id>`) and reservation (`Reservation/<zone>:<name>`) objects, and the cost
stream's project-scoped disks, addresses, forwarding rules, target pools, backend services and
repositories (`Disk/<zone>:<name>` and the like, since each name is unique only per location), which
leave the ledger unheld on the bump run and are not in the warning's count. That residual is the cost of a
bump, which is rare and operator-initiated.

### 3.4 The automatic sweep — `uncorroborated_findings`, `triage_markers`

Sets that withhold auto-promotion and nothing else. An explicit `/remediate <id>` ignores both.

- **Uncorroborated:** a finding filed under a check the collector ran to `rc == 0` on a cluster it
  marks `collected`, for an object the collector did not flag. Only a `collected` target vouches —
  the line §3.1 draws — so a hand-collected finding on a `gate-failed` target is never called
  uncorroborated. The collector is exhaustive over a check it ran, so this is a verdict attributed
  to a collector that returned the opposite one. The finding is published,
  named in the ledger's _Awaiting `/remediate`_ section under a paragraph that says to read it
  first, and reported on the JSON line.
- **Needs triage:** a finding whose candidate carries a `needs_triage` value in `NO_SWEEP_TRIAGE`
  (`service-fronted`, `new-computeclass`, `class-status`, `reserved-pool`, `reserved-class`, `autopilot-bumped`, `scale-to-zero`, `guaranteed-qos`,
  `default-deny`, `namespace-token`, `service-selector`, `hard-spread`, `serviceentry-owner`, `manual-pool-fallback`,
  `image-pull`, `boot-disk-sizing`). The collector stands behind the finding; the _fix_ has a consequence
  it could not measure. Named in its own paragraph, worded differently from the one above because
  the two say opposite things about the collector, each row followed by the marker and the
  consequence it stands for (`TRIAGE_REASONS`).
- **Noted:** a finding on an object in a target's `noted_objects` is not auto-promoted, and it is
  not uncorroborated only when the previous ledger carried its id: the collector read the object
  but could not see the result, so a carried finding stands. A new finding the model wrote about
  such an object is a verdict nothing observed, and it reads as uncorroborated like any other.
  Neither is in a sweep block; an explicit `/remediate` still opens a carried one.

The severity floor reads the manifest too. A finding is held to `AUTO_PROMOTION_FLOOR` (`major`)
only when its check is in `MAJOR_SWEEP_CHECKS` and a candidate graded at least `major` stands behind
it (`collector_vouched_findings`); every other finding is held to `UNVOUCHED_PROMOTION_FLOOR`
(`critical`). This is the one place `finish` reads a candidate's `severity`.

Both sets are computed after every other test the sweep already applies except the severity floor,
which comes last. The ledger names all three; the JSON line carries only `uncorroborated_findings`. A finding below the
floor that is also uncorroborated or triage-marked is therefore named here rather than as below the
floor: the reason a human has to read before asking for it is the one worth printing.

### 3.5 Disclosure — `unpublished_candidates`, `wholly_unpublished_checks`

Every candidate whose id no finding carries is listed on the JSON line, and every `(cluster, check)`
whose candidates were _all_ dropped is listed separately and logged as a warning. "Carries" counts
the postures `finish` itself withheld for want of a declared-intent search — the model published
those — and every entry under `declared`, which the collector emits for as long as the declaration
stands; neither is a dropped candidate, so a standing declaration does not make the run speak. The warning says the check is reported as having run only where that cluster's `checks_run`
says so. Neither forces anything: rejecting a candidate is the model's to do, and this makes the
rejection visible where it used to be indistinguishable from a check that ran and found nothing.
Either list being non-empty makes `silent_ok` false on both branches: the disclosure is a warning a
scheduled run is told to discard under `[SILENT]`, so the verdict has to carry it.

### 3.6 The JSON line

When `--manifest-file` was given, these keys join the exit contract the ledger design's §6 lists:

```json
"unpublished_candidates": [{"id": "…", "check": "…", "cluster": "…", "object": "…"}],
"wholly_unpublished_checks": [{"cluster": "…", "check": "…", "objects": ["…"]}],
"uncorroborated_findings": ["<finding id>", "…"]
```

`uncorroborated_findings` is the sweep's list from §3.4 — empty on a zero-finding run, since there is
no sweep. Every id on the line, `unpublished_candidates[].id` included, is the ledger spelling
(`published_id`: derived, then clipped at `MAX_FINDING_ID`).

They are absent, not empty, on a run without the flag, so the line a stream without a collector
prints is unchanged. A run whose targets carry `notes` (adopted from the manifest, §2) also has
`notes`, a list of `{target, note}`, and `report_notes`, the same entries as ready-made lines the
worker ends its report with verbatim, on every status. A run that `precheck` closed (§3.7) carries one more, `precheck: "unchanged"`;
a `finish` a worker ran never does.

### 3.7 The precheck — `manifest_delta`, `precheck`

A scheduled run of a stream in `COLLECTOR_AUDITS` ran its collector and then had the model read the
whole SOP, copy the manifest into a findings document and call `finish`, before anything told it the
fleet had not changed since the previous scheduled run: a 250-turn session per stream per day whose
answer was `[SILENT]`. `audit_report.py precheck --audit <id> --manifest-file <manifest>
[--scheduled]` is the gate the governance SOPs run after the collector command and before the
drafting by hand: every collector stream but `upgrade-retrospective`, whose recorded weeks move
every run (`PRECHECK_STREAMS` in the fleet-audit test suite pins the set).

`manifest_delta.manifest_digest` is a SHA-256 over the manifest with its volatile keys removed:
`started_at`, `finished_at` and `uncovered_recommendations` at the top, each command's `command`, `duration_s` and
`output_sha256` (the `check` and `rc` pairs stay, because §3.1 reads them), and each candidate's
`excerpt`, `impact` and `corroboration`, which the collectors fill with ages (`AGE=12d`), log-window stamps,
daily-recomputed Cloud Recommender savings and counts that move on a static fleet, and which §3.2
takes (or clears when absent) from the fresh manifest on a close. An
`impact` the candidate marks `impact_authoritative` stays: on a check with more than one arm it
says which arm fired (§3.2), and on `single-zone-nodepool`, `public-control-plane`,
`upgrade-blocked` and `upgrade-system-crd-webhook-block` nothing else in the candidate does, so an object that moved arm would otherwise
be closed with the previous arm's title and remediation under this arm's sentence.
A candidate's own `command` stays, since on `spot-scarcity-risk` and `single-zone-nodepool` it
records reads nothing else in the candidate does, but each `KUBECONFIG=` value in it is replaced
with a stand-in first: that path follows the run's Hermes home, so the same fleet read under a
profile's home and under the image's would otherwise digest differently.
Everything else is in it — every cluster's `outcome`, candidates by identity, severity and their
route and triage fields,
`checks_not_applicable`, `checks_unevaluated`, `limitations`, `notes`, `noted_objects`, `clusters_listed`, the Config
Connector keys, the structural fields of top-level `dr_region_parity` (whose volatile `commands`,
`note`, per-finding prose/live counts, and quota shortfall quantities are stripped while finding
identity, cause, severity, breached quota metrics, alternatives, `limitations`, and `unevaluated`
stay), and the top-level `checks_revision`, so a new collector build is a changed fleet — as a
drop-list rather than a keep-list, so a key a collector adds later counts as a change until this
module names it volatile. Cluster and command order do not count. `manifest_delta.should_run_llm_synthesis(audit_id,
manifest, now, max_silent_age_seconds=7*86400)` reads
`/opt/data/scratch/last_scheduled_digest_<audit-id>.json` and answers `(True, "first-run")` with no
record, `(True, "findings-changed")` when the digest differs or the manifest can never close a run
(a top-level `error`, a target whose outcome is neither `collected` nor `out-of-scope`, a non-empty
`checks_unevaluated`, or a non-empty `dr_region_parity.unevaluated`), `(True, "periodic-refresh")` when `now - last_full_run_at` reaches the age,
and `(False, "unchanged")` otherwise.

`finish --scheduled` with a manifest writes that record after it published (`version`, `audit`,
`digest`, `checks_revision`, `recorded_at`, `last_full_run_at`, and `envelope_finished_at`, the
`finished_at` of the envelope it stored; a record whose `audit` is another stream's reads as no
record). It writes none, and removes any, when this run stored no published scheduled envelope.
`finish` hands the recorder the envelope the store kept, or None when the write failed; the
recorder reads nothing back from the store, because after a failed write the store's newest
envelope is an earlier run's, and a record naming it would pair this run's digest with that run's
document, which the next close would republish over the ledger this run updated. A run diverted
because its repository was unreachable (`is_diverted`) published nothing, and a digest of its
manifest would make the next close republish an older document over a fleet that changed. A
scheduled `finish` that waived the manifest removes it too. `precheck` prints one JSON line. Without `--scheduled`, or on any verdict but
`unchanged`, the line is `{"verdict": …, "closed": false, "reason": …}` and the SOP continues. On
`unchanged` with the flag, when the newest stored envelope of the ledger this run publishes to
(`stored_scheduled_document`: not diverted, `scheduled: true`, not `ledger_held_open`, this id
scheme, the run the record's `envelope_finished_at` names, a `document` with a findings list) is
there, and the open ledger issue
carries no `/remediate` request still owed an answer (`pending_ledger_requests`: a writer's
request, `all` included, that no acked or refused marker has answered, read with
`unanswered_remediate_comments`; a conversation `read_comments` could not read whole, a repository
`start` found unreachable (the diverted decision keeps its ledger in the store like a forge with no
issue tracker, but its issue could not be read at all), or any other lookup failure, counts as
pending, and a lost broker is raised as from any command), `precheck`
writes that document to `findings_path` and runs `finish --scheduled` on it with this run's
manifest. The request rule is there because the stored document answers no request: `finish`
opens a fix only for a `manifest` remediation, so a request on a `manual` finding would otherwise
wait until the fleet changed; an answered request holds nothing, since the markers are permanent
and the comment is never edited, and a non-writer's is refused the same on either path. The
document goes to `finish` with each remediation's note as the worker wrote it
(`_strip_route_notes`, as after a carry): the route notes and the Config Connector paragraph are
`finish`'s to write again from this run's manifest, and the note before a cut (`uncut_note`),
which `validate_findings` drops, would otherwise pass for the worker's own on a finding whose
excerpt moved and leave the store for good. It also goes without the previous run's
`declared_intent_searched`, and with each `declared[]` entry's `repo`, `path` and `excerpt` taken
from the declarations file this run's `start` filed (joined as `apply_declarations` joins):
`fold_searched_record` unions by slug, so the previous run's `owner/name@sha` would otherwise
stand in the ledger's search line beside `Declared at` links at this run's sha, and a note the
owner edited or moved would render as the previous run read it. The stored
document is the one `finish` left, after the passes that write on it, and the close runs those
passes again on a workspace `start` has reset, so `stored_document_replay_problem` refuses what
they could not reproduce, by the rule the carry already applies (`_remediation_may_carry`): a
finding whose remediation names a file (the worker's `manifest` fix, or a generated one, which
this run has not written, so the pass would degrade it or refuse the close) or carries a note
`finish` wrote (`HARNESS_NOTE_MARKS`: a declined fix, which the pass would refuse again for want
of the decline; a shield, which it would write twice); a document with `postures_withheld`; a
`declared[]` entry whose declaration this run's `start` did not file again (`read_declarations`,
joined on `_declaration_key`), which the close would otherwise keep silent after the owner removed
or narrowed it; and, where the document owes the declared-intent step, a run record whose own
`searched` does not cover every repository the step names, since the document's search record is
the previous run's and would hide a repository this run's `start` could not read. Each is a full
run, so a stream whose findings carry such a remediation does not take the saving until it is
closed or declined by a person; a pre-mutation copy of the document in the envelope would widen
the gate to them and is not made here. Nothing in §3.1–§3.6 or the ledger design changes:
the cross-check holds the stored document to the fresh manifest, the delta and the scheduled
baseline are `finish`'s, and `silent_ok` is its verdict. The line is then `finish`'s, plus
`precheck: unchanged`, and the stored envelope carries the same key
([`fleet-audit-report-store.md`](fleet-audit-report-store.md) §2); the record keeps its
`last_full_run_at`, so a static fleet is still drafted in full once a week. A `finish` that
rejects the stored document puts the findings file back as it was and reports `closed: false`
with the rejection, and a close that dies on anything else puts it back and fails as any command
does; on either the stream's in-flight note stays, since the run goes on and the SOP's own
`finish` releases it, and only a close that published releases it. A newer on-demand run, a run
that held the ledger open (its stored document is the empty set the held-open comment measured the
ledger against, and a replay would hold the ledger again and post the comment again on every
unchanged day, instead of the full run the comment asks for), a store with nothing, a document
from another scheme, a record of another run, a pending request or a document the close cannot
run `finish` on again are reasons to run in full, never errors. An
on-demand run never passes the flag, so it is never closed from a stored document.

What a close waives, by design: the SOP steps after the collector. On the stockout and cost
streams some sub-conditions are checked by hand rather than by the collector, and a closed run
republishes the previous document, whose `checks_run` attests them as that run ran them; a change
only such a step would catch is seen on the weekly full run (`periodic-refresh`), and those two SOPs
say so in their precheck step. Two shapes the digest does not see either, because the arm or the
content lives in a candidate's `excerpt` alone: `public-control-plane` when the DNS endpoint opens
or closes beside an open IP endpoint (the impact is the IP arm's either way), and
`fleet-consistency-drift` when a split cluster's set of diverging facets, or a facet's cohort
baseline, moves at the same severity. Both change how a cluster that already fails the check
fails, not whether; a key the collector declares as a candidate's non-prose identity would close
them and is not made here. The weekly refresh is the bound on everything the digest does not
see.

## 4. The waiver — `--no-collector-manifest <reason>`

For a run where the collector produced no manifest and every check came from the manual fallback.
The reason, passed through the same redactor as a skipped cluster's reason, is appended to
`coverage_gaps` as `the collector manifest was waived — <reason>`, which makes the run `partial`:
nothing is announced resolved, no remediation pull request is retired (the compliance shield's close aside), and the ledger is not closed,
by the same rule any other gap applies. A document-authored gap shows in the Scope table's rows; the
waiver has no row, so the ledger body lists it under a _Coverage_ heading in the Scope section and
the delta comment, when one is posted, repeats it. The other holds the document cannot express —
the lost-memory gaps a clean run files when its report store holds no trusted record of the open ledger
(§3.3) — arise only on a clean run, which comments rather than rewriting the body, so they are named
in that comment instead. The waiver and `--manifest-file`
are mutually
exclusive, a blank reason is a validation error, and `--dry-run` appends the same gap so the preview
shows the hold the real run will apply.

On a stream in `COLLECTOR_AUDITS` — every stream whose SOP runs a collector — one of the two flags
is required, and `finish` exits 2 without either, dry run included. The set is pinned to the
collectors that exist by a test, so a stream joins it in the change that gives it a collector. A
stream outside it runs `finish` with neither.

## 5. Where the roster meets the manifest — `AuditSpec.scopes`

Coverage is measured per target, not per stream: `audit_target_checks(audit_id, name)` is the
roster subset a `scope.clusters` entry owes, chosen by the kind its name encodes (`project/<id>`, a
`<project>/<region>/<subnet>` path, or a bare cluster name). A stream declares the partition in
`AuditSpec.scopes`; an empty `scopes` measures every target against the whole roster, and a kind
the run enumerated none of is reported as a stream-wide gap naming the checks it stranded. The cost
and stockout streams declare a `cluster` and a `project` kind; the GCE compute stream, whose targets
are all projects, declares `project` alone; the networking stream declares a `subnet` kind for
`subnet-ip-exhaustion` and a `project` kind for its other nine checks. A fleet that holds no cluster is not
a run that lost them, so their collectors write `clusters_listed: 0` on a `project/<id>` entry whose
`clusters list` completed empty or was refused by that project's own disabled Kubernetes Engine
API, never on a failed, zone-incomplete or unreached one, nor one another project's API refused, and the SOPs
carry it onto `scope.clusters`. The `cluster` kind's gap is lifted only when every `project/<id>`
target carries it; §3.1 holds each copy to the manifest.

## 6. Testing

`agents/platform/skills/fleet-audit/scripts/test_audit_report.py` holds a class per rule above, and
`TestFinishWithoutAManifestIsUnchanged` holds `finish` without either flag to transcripts recorded
from the harness before this contract existed — every `gh` argv, every body, stdout and stderr, byte
for byte, under `testdata/finish_without_manifest/`: the findings path with a delta and a promoted
pull request, the clean close, the clean run held over an unaccounted finding, the clean run held
open by a coverage gap, and the dry run. A change that is meant to alter the manifest-less run re-records them
from the changed harness with `FLEET_AUDIT_RECORD_GOLDEN=1`, and the diff of the fixtures is the
review's record of what moved.
