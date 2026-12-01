# SOP: Upgrade & Patch Readiness Audit (Weekly Governance)

**Cron id:** `security-patch-orchestrator` — `20 7 * * 1` (Mondays, 07:20 UTC).

**Purpose:** Report whether every GKE cluster in the fleet runs a version GKE still offers at its location, and whether it is configured to _stay_ current on its own — and, for a cluster that is behind, how the upgrade it needs would go. This audit is **read-only and reports readiness**. It never upgrades anything: upgrading is a human decision, and the audit's job is to make that decision cheap, evidence-backed, and repeatable week over week.

**Data sources:** `gcloud container ...`, `gcloud compute regions describe`, `gcloud compute instance-groups managed list`, read-only `kubectl`, the `gke` MCP server, and the `platform_control` MCP tools (`list_cc_pods`, `get_cc_pod_diagnostics`, `list_cc_healthchecks`, `get_cc_operator_status`, `audit_log_searcher`). **Nothing else.** No BigQuery, no Prometheus, no Container Analysis or Artifact Registry vulnerability scanning, no Security Command Center, no external blueprint or CVE feed, and no delegation to Cluster Agents via kanban. **You have no vulnerability feed, so you never enumerate CVEs** — every finding here is version currency, upgrade-policy hygiene, or — for 3.11, 3.12, and 3.13 — upgrade readiness, regional GCE surge-quota headroom, or whether webhooks block GKE 1.35+ system CRDs, and must be worded that way.

---

## Execution Checklist

### 0. Open the audit run

```bash
/opt/data/profiles/platform/skills/fleet-audit/scripts/audit_report.py start --audit security-patch-orchestrator [--repo "<owner>/<repo>"]
```

The audit targets the repository with `role: gitops`. `start` and `finish` resolve it without `--repo`, also when more than one repository is registered in `$GITOPS_STATE_CONFIGMAP` (`managed_repos`):

- **Do not loop over the managed repositories, and do not ask the user to choose one.** Run `start` and `finish` once, without `--repo`. If `start` cannot find the `role: gitops` repository, it says so in its `no_forge` note and the run goes on with no forge; never choose a repository yourself.
- **Pass `--repo "<owner>/<repo>"` only when a person names a repository for this one run,** and pass the same `--repo` to `finish`.

Returns `{"issue": <int|null>, "repo":"org/repo", "workspace":"/opt/data/gitops/security-patch-orchestrator/org__repo", "findings_path":"/opt/data/scratch/findings_security-patch-orchestrator.json", "pending_remediation_requests":[…], "declared_intent_repos":[…], "declared_intent_searched":[…], "declared_intent_unsearched":[…], "declarations_path":"…"}`. Keep `findings_path`, `workspace`, `declared_intent_repos`, `declared_intent_searched` and `declared_intent_unsearched` from this call: you write into the first two and read the rest in §4a — `declared_intent_repos` is the set the search must cover, `declared_intent_searched` what `start` already read, `declared_intent_unsearched` the repositories (with their pinned `ref`) that are yours to copy and record; `declarations_path` is where `start` filed the notes it found. The obtainability SOP's Step 0 says what each holds in full. The audit pod does not start inside a git checkout: `start` clones the GitOps repository to `workspace` itself, and that clone is where every `remediation.path` in step 4 is resolved and where every grep for an existing declaration belongs. `start` creates and resets no branch; there is no report branch. `issue` is this stream's open ledger issue, or `null` when it has none — either way you never create it. `pending_remediation_requests` lists finding ids a repo writer asked for with a `/remediate` comment on the ledger; write the manifest for each of those in step 4. The helper owns all git and forge work and renders the ledger issue body and every remediation PR body — **never hand-write a body, never run `git commit`/`vcs.py issue create`/`vcs.py proposal create`/`vcs.py issue comment` yourself, and do none of it any other way.** **Never comment on the ledger yourself:** `/remediate` is a human reviewer's instruction to this harness, not a step in the audit, and an agent that posts it — including when someone asks for a fix in chat — is authorizing its own pull request. `finish` ignores a `/remediate` from a machine account, so posting one achieves nothing but noise on the issue.

### 1. Enumerate the target fleet

1. Resolve the project scope: call the platform_control `fleet_scope` tool; when it reports `declared: true`, its `projects` are the scope, less every cluster it lists in `excluded_clusters` (never read, listed or reported), and its `collector_args` go to the collector verbatim (when no declared project is readable they carry `--scope-unread` alone; pass them anyway, and the collector reports that nothing was readable and exits with a top-level `error`, handled below); when it reports `declared: false`, `gcloud config get-value project`, plus every project `gcloud projects list --format="value(projectId)"` returns. An answer that starts with `ERROR:` means the scope is unknown: list nothing and report the error as your one-line summary. All of them are in scope, whether or not they hold a cluster — step 2 is what finds that out, and it lists each project exactly once. A project whose `clusters list` fails stays in scope too, so the manifest records the loss rather than dropping it silently — except one whose Kubernetes Engine API is not enabled, which reads as empty rather than unread, because no cluster can exist there and recording it as a loss would pin every run partial for as long as the project exists. `--project <id>` scopes the whole run to one project and skips discovery, and the manifest says so: every other project is recorded as unenumerated, so the run publishes as partial and `finish` resolves nothing at all — not even inside the project you named. 3.3's spread is then measured across that one project.
2. Snapshot each project once — `clusters list` returns the **full** Cluster resources, node pools included, so one call is the whole inventory:
   ```bash
   gcloud container clusters list --project=<project> --format=json
   ```
3. Record every cluster you audit in `scope.clusters` as `{name, location, project, checks_run}`, plus an optional non-empty `limitations` string when some checks did not run or do not apply there. `scope.clusters` must be non-empty; if the fleet is genuinely empty, that is a hard failure of discovery, not a clean run — stop and report the error rather than emitting an empty scope.

   **`checks_run` is mandatory on every cluster,** and each entry is an object, never a bare string:

   ```json
   {
     "check": "no-maintenance-window",
     "command": "gcloud container clusters describe prod-usc1 --location us-central1 --project acme-prod --format='value(maintenancePolicy.window)'"
   }
   ```

   `check` is the backticked slug from the §3 heading that defines it — `master-behind`, `no-maintenance-window`, and so on — never the section number and never prose. (`start` prints the full roster of thirteen; the SOP still says what each check _is_.) `command` is the literal invocation you issued on that cluster for that check, with its `--location`/`--project` or `--context`. It must name one of `kubectl`, `gcloud`, `bq`, `helm`, or `curl`, or the readiness reporter `fleet_upgrade_report.py` that 3.11 records; `echo`, `cat`, `python3 -c`, and a call back into `audit_report.py` are all rejected, as is anything under eight characters.

   The validator rejects an unknown slug, a duplicate, a missing or unusable command, the field being absent, and an empty list unless that cluster's `limitations` says why nothing ran: a cluster you could read but ran nothing against is not a clean cluster, it is an audit that did not happen. Anything short of the checks that apply to that cluster makes the run **partial** exactly as a `limitations` note does, so the ledger stays open and nothing is announced as resolved. Append the entry when its check completes, not when you intend to run it, and paste the command rather than reconstructing it — every one is published verbatim in the ledger under _How this run checked the fleet_.

   **A check the cluster's shape rules out is not a gap — declare it.** Alongside `checks_run`, a cluster may carry `checks_not_applicable` as a list of `{check, reason}`:

   ```json
   {
     "check": "<slug>",
     "reason": "<the property of this cluster that rules the check out>"
   }
   ```

   Same slugs as `checks_run`, and the `reason` must say why the check _cannot_ apply here — "N/A" and "not applicable" are rejected; name the property of the cluster that rules it out. Those checks leave the denominator instead of counting as missing.

   **No GKE cluster shape rules any of the ten metadata checks out, so the only entries this list ever carries are 3.11's `upgrade-blocked` (in the two cases its _Not applicable_ bullet names), 3.12's `upgrade-surge-quota-insufficient` (on Autopilot clusters, where Google provisions node capacity outside project GCE surge quotas), and 3.13's `upgrade-system-crd-webhook-block` (on clusters running below GKE 1.35 that do not target GKE 1.35+), copied from the manifest.** Autopilot is not exempt from the ten metadata checks: §1 point 6 explains why its node pools are read like any other's. Before declaring a check inapplicable, confirm from the API response that the field it reads is genuinely absent, rather than reasoning from what the platform is documented to manage — that reasoning is exactly what put four checks in this list on every Autopilot cluster while the response carried the data all along. Use it only for checks the cluster's shape rules out. A check you could have run and did not is a `limitations` note and a real gap, and the validator rejects a slug in both lists, a duplicate, an unknown slug, and a reason under sixteen characters.

4. **One question decides the scope list.** A cluster appears in exactly one scope list. Could you read it? Yes → `scope.clusters`; if some checks did not run there, name them in that cluster's `limitations`. No → `scope.skipped`. Nothing goes in both, and nothing in `scope.skipped` may appear in a finding. The validator rejects a document whose two lists overlap, and any finding whose `cluster` names a `scope.skipped` entry.
5. Record every cluster you could **not** read in `scope.skipped` with a specific reason. The collector decides the first two of these for you, and they are the exception: a cluster it enumerated but rules out carries `outcome: "out-of-scope"` in the manifest, with the reason in `error`, and goes in **neither** scope list. The harness does not hold the document to an out-of-scope target and counts no gap for it; listed in `scope.skipped`, it would mark every run `partial` for as long as the cluster stays that way. Skip, do not flag:
   - `status` is `PROVISIONING`, `STOPPING`, or `ERROR` — the object is mid-flight or broken; version data is meaningless.
   - `enableKubernetesAlpha: true` — alpha clusters cannot be upgraded and auto-expire by design.
   - A project that errors on list (permission denied, timeout). A project whose Kubernetes Engine API is disabled is not one of these: it reads as empty (1.1). Record it as `{"cluster": "project/<project>", "reason": "…"}` — that exact spelling, because it is the one the collector already put in the manifest, and the cross-check rejects the document if the two disagree.
6. Record every cluster you **could** read but could not fully check in `scope.clusters`, with the gap in its `limitations` — a location whose baseline could not be fetched (§3) is the usual case. Autopilot (`autopilot.enabled: true`) is **not** such a case and is **never** skipped: **all ten metadata checks run there**, node-pool checks included, and 3.11 and 3.13 apply on the same terms as anywhere (while 3.12 is declared inapplicable on Autopilot, below). `clusters list` returns an Autopilot cluster's node pools like any other's, each carrying `version`, `config.imageType`, and a `management` block with `autoUpgrade` and `autoRepair` populated — five pools per cluster on the fleet measured 2026-09-05. The four node-pool checks used to be declared inapplicable there on the grounds that no such pool or field existed, which describes a response GKE does not return.

   What Autopilot takes away is the knob, not the reading. A check is inapplicable when the cluster's shape means the question cannot arise; here it arises and the API answers it, so declining to look means asserting Google's guarantee rather than confirming it — and the run where the API disagrees with the guarantee is the only one that would have mattered. Remediability is the separate axis, and the per-check Remediation lines carry it (3.2, 3.5, 3.6, 3.9): a node-pool finding on an Autopilot cluster is `kind: manual`, because the operator has nothing to set.

   So an Autopilot cluster is covered at ten of ten metadata checks by running all ten, not at six of six by excusing four, and declares 3.12 (`upgrade-surge-quota-insufficient`) inapplicable because Google manages Autopilot node capacity outside project GCE quotas. Nothing about this makes a run partial: these are checks that ran and passed or are genuinely inapplicable.

### 2. Establish the version baseline

Fetch the server config **once per distinct location** and cache it in memory. Do not refetch per cluster — a 40-cluster fleet in 4 regions makes 4 calls, not 40.

```bash
gcloud container get-server-config --location=<location> --project=<project> --format=json
```

Use `channels[]` (each entry: `channel`, `defaultVersion`, `validVersions[]`, and `upgradeTargetVersion` where present), plus `validMasterVersions[]`, `validNodeVersions[]`, and `validImageTypes[]`. If you are unsure whether a field exists in your gcloud version, inspect the raw `--format=json` output before relying on it — never assert a field you have not seen.

**Version comparison rule (use this everywhere, no exceptions).** Parse `MAJOR.MINOR.PATCH-gke.BUILD` into the integer 4-tuple `(MAJOR, MINOR, PATCH, BUILD)`; a version with no `-gke.N` suffix gets `BUILD = 0` (`1.30.5-gke.1355000` → `(1,30,5,1355000)`). Compare tuples element-wise as integers. **Never string-compare GKE versions** — lexically `"1.30.9" > "1.30.10"`, which is wrong — and never compare `-gke.BUILD` across different patch levels. `minor(v) = (MAJOR, MINOR)`; "N minors behind" is the difference in the second element when the first elements match, and any difference in the first element is unbounded skew.

**Universal suppression gates.** Before emitting _any_ version-drift finding (3.1, 3.2, 3.3), drop it if the cluster `status` is `RECONCILING` or the node pool `status` is `RECONCILING`/`PROVISIONING` — that is an upgrade in progress, and reporting it is noise. Policy checks (3.4–3.10), 3.12 (on `RUNNING` pools), and 3.13 read stable configuration and still run against a `RECONCILING` cluster. 3.11 runs only on clusters with a 3.1 or 3.2 candidate, so on a `RECONCILING` cluster, where those are suppressed, the collector records it as not applicable with the in-flight reason: an upgrade is running, nothing further is due, and whether the running one completes is the next run's to grade.

**Confirm before you emit — where the collector did not.** The `clusters list` snapshot finds candidates; it does not justify them. For a finding with no matching `candidates` entry, re-run a targeted, copy-pasteable command that isolates the offending field, and record _that literal command_ in `evidence.command` with its output in `evidence.excerpt`, trimmed to the 40 lines / 2000 characters the helper keeps and centred on the value that triggered the flag. **A finding you cannot reproduce is dropped, not softened.** Prefer gcloud's own `--format` projections over shell post-processing; do not assume `jq` is installed. A finding that _does_ match a candidate needs none of this — §3 already treats those as verified, and `finish` replaces both evidence fields with the collector's computed pair before publishing, so a `describe` per cluster here buys a command and an excerpt the ledger never shows. Fill the two fields from the manifest instead: the candidate's own `excerpt`, and the `commands` entry for that check on that cluster. That is what publishes either way, so writing it yourself leaves the document saying what the ledger will.

**Never paste a credential into an excerpt.** `clusters describe` returns `masterAuth` — client certificates, client keys, and any basic-auth password — and a service-account key can appear in a node config. None of that goes in `evidence.excerpt`. Re-run with a `--format="value(...)"` projection naming only the field you flagged, or a `-o jsonpath` that omits the secret. The harness redacts high-confidence credential shapes as a backstop, not as the primary control.

**Finding identity.** **Do not write an `id`.** The harness derives it from `check`, `cluster`, `namespace` and `object`, and ignores any `id` in the file. `check` is the backticked token in the check's heading below; a slug outside this SOP's roster is rejected. All findings here are cluster-scoped, so `namespace` is always `""`.

That leaves `object` carrying the whole distinction between one node pool and the next, so a per-pool finding must name the pool — `NodePool/<pool>`, not `Cluster/<cluster>`, or every pool in the cluster collapses into one finding and the harness refuses the document. A cluster-wide metadata check or 3.11 names `Cluster/<cluster>`, with the bare cluster name; 3.12 names `NodePool/<pool>`; 3.13 names the cluster-scoped object it judged (`ValidatingWebhookConfiguration/<name>`, `MutatingWebhookConfiguration/<name>`, or `CustomResourceDefinition/capacitybuffers.autoscaling.x-k8s.io`). **Never embed a version string, timestamp, date, or count in `object`**: the same problem must keep the same identity across weeks, or the new/resolved delta is worthless — and worse than worthless, because a problem that changes identity is announced as fixed.

A GKE cluster name is unique only inside one project and location, so the collector names every cluster `<project>/<location>/<name>` — in the manifest entry's `name`, and so in `scope.clusters[].name` and every finding's `cluster`. Carry that form verbatim: `finish` matches `scope.clusters[].name` against the manifest, so a name shortened back to the bare one reads as a collected cluster the document omitted. `object` keeps the bare resource name, because `cluster` already carries the qualified one beside it. The `project` and `location` fields stay as they are, and commands still take the real `--project`.

### 3. Checks

**Run the collector before evaluating any check below by hand.**

```bash
python3 /opt/data/profiles/platform/skills/fleet-audit/scripts/patch_readiness.py <collector_args from the fleet_scope tool, verbatim, or nothing on an install that declares no scope> --config-connector > /opt/data/scratch/manifest_security-patch-orchestrator.json
```

It reads the whole fleet (including 3.12's regional GCE surge-quota check for Standard clusters) and, for each cluster found behind, runs the readiness reporter over
that cluster alone (`--cluster`), then runs 3.13 over every cluster running or targeting GKE 1.35+:
give the terminal call `timeout: 600`, the foreground
maximum, because a shorter one kills it partway and leaves no manifest. The ten metadata checks
and 3.12 run for every project before any reporter starts, so 3.11 and 3.13 never cost a project its other
checks; the 3.11 reporter runs then share one seven-minute budget measured from the collector's
start, four minutes at most per run, and a cluster whose run overruns or misses it loses 3.11
(it lands in `checks_unevaluated`), not the manifest. The 3.11 runs go least recently reported
first, across projects and within each, so a spent budget lands on a different tail each week.
Phase 3 (3.13) then reads webhooks, Services, EndpointSlices, Namespaces, and the `capacitybuffers`
CRD per applicable cluster under an eight-minute fleet budget from the collector's start (at most
60 seconds per cluster), landing any skipped cluster in `checks_unevaluated` rather than losing the
manifest.

**Then run the precheck on the manifest, before reading it or evaluating any check by hand.**

```bash
python3 /opt/data/profiles/platform/skills/fleet-audit/scripts/audit_report.py precheck --audit security-patch-orchestrator --manifest-file /opt/data/scratch/manifest_security-patch-orchestrator.json
```

The cron prompt of a scheduled run names the flag to add to this command, the same one it names for `finish`; on a run a person asked for, add it to neither. It prints one JSON line. A line carrying `precheck: unchanged` is `finish`'s own line: the collector found the fleet exactly as the last scheduled run left it, so the run has been closed from that run's stored findings document, and nothing in the rest of this SOP is left for you to do — read `silent_ok` from that line and report as the closing step of this SOP says (exactly `[SILENT]` when it is `true`). Any other line (`verdict` with `closed: false`) means nothing was closed: continue this SOP from here as on any run. A `BROKER UNAVAILABLE` line means the credential proxy did not answer: wait for it and run the same `precheck` again. An exit 1 (`FATAL`) means the close died partway, with your findings file put back as it was: run the same `precheck` once more, and if it fails again continue this SOP from here.

This stream's targets are GKE control-plane and node-pool metadata, with three in-cluster reads (the PodDisruptionBudgets 3.11 takes from the readiness grade, the admission webhooks, Services, EndpointSlices, Namespaces and `capacitybuffers.autoscaling.x-k8s.io` CRD that 3.13 reads on GKE 1.35+ clusters, and, with `--config-connector`, one Config Connector read per running collected cluster), so its collector is its own script, as the drift stream's `fleet_drift.py` is — see the script's own module docstring for why one `clusters list` call and one `get-server-config` call per location back the ten metadata checks (3.1–3.10) below, with no per-pool `describe` ever issued. It sweeps every project §1 puts in scope; pass `--project <id>` to scope a run to one, with the cost §1 names. After the reporter and 3.13 phases, with `--config-connector` (the command above passes it) or while this stream's audit run is in flight, the collector fetches credentials for each running collected cluster and makes that one Config Connector read there (`kcc_health.py`: discovery, then list requests for each of `ContainerCluster` and `ContainerNodePool` (500 objects a page), the kinds this stream's findings can own). These reads end nine minutes after the collector starts, so the manifest prints before the terminal call ends; a cluster whose read cannot start in time gets `kcc_unread`, not a lost manifest. The read needs list access on the Config Connector objects; without it, the entry gets `kcc_unread` and the checks are not changed. Read the manifest before doing anything else:

- Every entry in `manifest.clusters` carries an `outcome`. `"collected"` comes with a `commands` list — copy that list verbatim into the cluster's `checks_run`. A project whose `clusters list` failed contributes one `project/<id>` entry at `"gate-failed"` instead, naming what gcloud said: its clusters were never enumerated, so put that project in `scope.skipped` with the error as the reason rather than leaving it out of the document, which would read as a project holding no clusters. The same `project/<id>` entry sits beside that project's collected clusters when `clusters list` answered but warned that some zones did not respond: the clusters it returned are covered, the ones in the silent zones are not, and `scope.skipped` is where that loss is reported. One target is not a project at all. Under a declared scope `project/UNENUMERATED_PROJECTS` names the declared projects the install could not read (the tool's `--scope-unread`, listed in the row's `error`), and the run is partial for them. Without one, `project/UNENUMERATED_PROJECTS` appears when `gcloud projects list` failed or returned a filtered list, or `--project` skipped discovery, so the rest of the fleet was never named. Treat it exactly like a failed project — `scope.skipped` with the collector's error as the reason — because the clusters it stands for are the ones this run cannot speak for. Every cluster entry also carries an `autopilot` boolean — the mode, already resolved; take it from there rather than re-deriving it from `clusters list`. It changes no check's coverage (§1 point 6), only the remediation `kind` of a node-pool finding (3.2, 3.5, 3.6, 3.9). The `project/<id>` entry stands for a project rather than a cluster, so it carries no mode.
- A `commands` list missing `master-behind` or `stale-image-type` means that check had no baseline to judge against: `get-server-config` failed for the location (both go), or its response lacked what that one check reads (the cluster's channel roster, default version or `validMasterVersions`; or `validImageTypes`). A `currentMasterVersion` that does not parse drops `master-behind`, `pool-skew` and `fleet-spread` the same way. A node pool whose `version` does not parse drops `pool-skew`, and one with no `config.imageType` drops `stale-image-type`, together with that check's candidates on the cluster; confirm those checks with the commands under their headings. Whether 3.8 flags a freeze, and at what severity, rests on 3.1 and 3.2, so a cluster under an in-effect blocking exclusion also drops `blocking-exclusion` when either of them dropped and neither found a critical or major: confirm 3.1 and 3.2 by hand, then grade 3.8 from what they found. A blocking exclusion whose `startTime` or `endTime` does not parse drops `blocking-exclusion` too; read its window with the command under 3.8. Write a `limitations` note naming only the slug or slugs absent from `commands`, rather than treating the cluster as unreachable; every other check on it is still fully collected.
- `upgrade-blocked` (3.11) is in one of three places on every collected cluster: in `commands`, when the cluster had a `master-behind` or `pool-skew` candidate and the readiness reporter graded it; in the entry's `checks_not_applicable`, with the reason, in the two cases 3.11's _Not applicable_ bullet names; or in `checks_unevaluated`, with the reason, when the reporter could not grade a behind cluster or when 3.1 `master-behind` or 3.2 `pool-skew` was never judged (no baseline, a version that did not parse). Copy the first two into the same field of the document; the third is a `limitations` line naming the check and the reason, as 3.11 says.
- `upgrade-surge-quota-insufficient` (3.12) is likewise in one of three places on every collected cluster: in `commands` (recording the cached `gcloud compute regions describe <region> --project <p> --format="json(quotas)"` read) on every Standard cluster whose regional GCE quotas answered; in `checks_not_applicable` on every Autopilot cluster (Google manages Autopilot node capacity outside project GCE surge quotas); or in `checks_unevaluated` when `compute regions describe` failed (`PERMISSION_DENIED`, API disabled, timeout, or unparseable output). The collector also makes one best-effort `gcloud compute instance-groups managed list --project <p> --format="json(name,zone,targetSize,selfLink)"` read per project so live node counts bound surge and blue-green requirements (falling back to `initialNodeCount` if that read fails). Copy `commands` and `checks_not_applicable` verbatim, and turn `checks_unevaluated` into a `limitations` line.
- `upgrade-system-crd-webhook-block` (3.13) is in one of three places on every collected cluster: in `commands`, when the cluster runs or targets GKE 1.35+ and the collector read its admission webhooks, Services, EndpointSlices, Namespaces, and `capacitybuffers.autoscaling.x-k8s.io` CRD; in `checks_not_applicable`, when the cluster runs below GKE 1.35 and does not target 1.35+; or in `checks_unevaluated`, when credentials, webhook reads, version parsing, or baseline resolution failed or the budget ran out. Copy the first two verbatim; turn the third into a `limitations` line naming the check and the reason.
- Candidates sit inside each cluster entry, at `manifest.clusters[].candidates`; the manifest has no top-level `candidates` key, so code that reads one and falls back to an empty list publishes nothing. Every one of those entries is a verified finding: `check`, `object`, `severity`, and `excerpt` are already computed, including `pool-skew`'s per-condition severity fork and `blocking-exclusion`'s escalation alongside a critical/major version finding on the same cluster. What is still yours to write is the `recommendation` (§5) and, for a `kind: manifest` remediation, the manifest file itself (§4).
- A manifest with a top-level `error` and no clusters is §1.3's empty-fleet case: do not call `finish`, and report the error as your one-line summary. Two things produce it, and the collector exits non-zero for both. The project scope named no project: on an install that declares no scope, neither the active project nor `projects list` answered, or both answered and named nothing; on an install that declares one, the run stopped at the collector, whose `error` names why — nothing in the declared scope was readable, the flags from the `fleet_scope` tool were missing, or a `--project` named a project the scope does not list. Or at least one project failed its `clusters list` and no project returned a cluster, so the manifest holds `project/<id>` entries and no collected cluster, only any `out-of-scope` entries the answering projects listed; the error counts the failed projects and quotes the first.
- The collector closes with the count on stderr: `N cluster(s) collected[, K project(s) unread]; M candidate(s) to report`, with the per-check breakdown. `M` is what `findings` owes: every candidate is reported, and none is a `resolved_because` entry — that key is for a previous ledger finding this run's collector no longer emits.
- Pass `--manifest-file <path>` to `finish` (§6) so it cross-checks your `checks_run` against what the collector actually ran.

**A cluster the collector covered is not a cluster you query again.** The commands below exist for a cluster whose baseline the collector could not fetch and for a project the fleet's own discovery missed — not for re-confirming a candidate, whose evidence `finish` takes from the collector's manifest.

#### 3.1 Control plane behind its release-channel baseline (`master-behind`)

- **Command:** `gcloud container clusters describe <cluster> --location=<loc> --project=<p> --format="value(currentMasterVersion,releaseChannel.channel)"`
- **Flag when:** let `C` = `releaseChannel.channel` and `B` = the cached `channels[]` entry for `C`. (a) `currentMasterVersion` is offered by **no** route at this location — absent from `B.validVersions[]`, from every _other_ channel's `validVersions[]`, and from `validMasterVersions[]`. (b) `minor(currentMasterVersion) < minor(B.defaultVersion)`. (c) same minor, but the full tuple is below `B.defaultVersion`. A cluster on no channel has no `B`: its only route is `validMasterVersions[]`, so (a) is absence from that list alone, and (b) and (c) do not apply.
- **Do NOT flag:** a master _newer_ than `defaultVersion` (channel rollout waves are staged, and RAPID's newest is routinely ahead of its default); a master that equals `defaultVersion`; a master merely below `max(validVersions)` — `defaultVersion` is the rollout target, `max()` is not.
- **Absence from `B.validVersions[]` is not (a) on its own.** A channel's roster drops a build the moment that channel promotes past it, so every cluster a staged rollout has not yet reached is off its own channel's list while GKE goes on patching it — reachable through `validMasterVersions[]` or through a slower channel. Judge (a) on all three lists, then grade the cluster by (b)/(c) as normal; the collector appends "and no longer on that channel's roster" to those excerpts so the fact survives without becoming a severity.
- **Severity:** (a) **critical** — nothing at this location serves the version, so it is outside the supported window and cannot be patched in place. (b) **major**. (c) **minor**.
- **Impact:** for (a), "Control plane `<v>` is offered by no channel at `<loc>`; the cluster is outside the supported window and receives no further patches." For (b) and (c), the cluster is still being patched — say it is behind `<B.defaultVersion>` and carries whatever the intervening builds fixed, not that it is unsupported. The collector's candidate carries the arm's impact and `finish` publishes it over yours.
- **Remediation:** `kind: gcloud`, human-executed — `gcloud container clusters upgrade <cluster> --location=<loc> --project=<p> --master --cluster-version=<B.defaultVersion>`. When the jump crosses more than one minor, use `kind: manual` instead and state that GKE upgrades one minor at a time, so the path runs through each intermediate minor.

#### 3.2 Node-pool version skew against the control plane (`pool-skew`)

- **Command:** `gcloud container node-pools describe <pool> --cluster=<cluster> --location=<loc> --project=<p> --format="value(version,status)"`
- **Flag when:** compare each `nodePools[].version` against `currentMasterVersion`. Major versions differ or the pool is **≥ 3 minors** behind; the pool is exactly **2 minors** behind; the pool is exactly **1 minor** behind; the pool is on the same minor but an older `(PATCH, BUILD)`. Separately, flag a pool whose version is **ahead of** the control plane — GKE never produces that state, so it signals a broken or hand-edited pool.
- **Do NOT flag:** a pool `RECONCILING`/`PROVISIONING`, or a cluster `RECONCILING`; a pool at most one patch behind the control plane, the same patch on an older build included. GKE upgrades the control plane first and drains pools afterwards, so that lag is a rollout in flight. That last exclusion is also what makes this check safe on Autopilot, where the staged node rollout is the only innocent way a pool trails: Autopilot pools carry a real `version` and are checked, and a gap of a whole minor there is the skew policy running out rather than a rollout in flight. It is `kind: manual` — worth a support case, with no knob for the operator.
- **Severity:** ≥ 3 minors or major mismatch → **critical** (outside GKE's documented skew policy: nodes may be no more than two minor versions behind the control plane). Exactly 2 minors → **major** (at the ceiling — the next control-plane minor upgrade is blocked until the pool moves). Exactly 1 minor → **major** if `management.autoUpgrade` is `false`, else **minor**. Patch-only drift → **minor**. Pool ahead of control plane → **major**.
- **Impact:** "Node pool `<pool>` runs `<v>`, `<n>` minor versions behind control plane `<m>` — at or beyond GKE's two-minor skew ceiling, which blocks the cluster's next control-plane upgrade."
- **Remediation:** `kind: gcloud` — `gcloud container clusters upgrade <cluster> --location=<loc> --project=<p> --node-pool=<pool> --cluster-version=<currentMasterVersion>`; `kind: manual` on Autopilot.

#### 3.3 Fleet-wide minor-version spread (`fleet-spread`)

- **Command:** `gcloud container clusters list --project=<p> --format="table(name,location,currentMasterVersion,releaseChannel.channel)"`
- **Flag when:** the set of distinct `minor(currentMasterVersion)` across all audited clusters spans **≥ 2 minors** (newest minor minus oldest minor ≥ 2), or two majors, which §2 counts as unbounded skew. Emit exactly **one** finding, attached to the single most out-of-date cluster, with `object: "Cluster/<laggard>"`; name the full spread in the title and impact.
- **Do NOT flag:** a one-minor spread (normal for a fleet split across RAPID/REGULAR/STABLE); spread caused only by clusters already skipped in step 1; a second finding per laggard cluster — one fleet finding, always.
- **Severity:** **minor** — this is a fleet-consistency signal, and each individual laggard is already reported by 3.1.
- **Impact:** "The fleet spans `<oldest>`–`<newest>`, `<n>` minor versions wide; API-compatibility testing and rollout playbooks must cover every one of them."
- **Remediation:** `kind: manual` — note which clusters sit on the oldest minor and that consolidating them onto one channel narrows the spread.

#### 3.4 Cluster not enrolled in a release channel (`no-channel`)

**This audit owns upgrade-policy hygiene** — release-channel enrolment (here), node-pool auto-upgrade (3.5), and the maintenance window (3.7). The Fleet Consistency Drift audit defers those three to it and keeps only the half this audit does not cover: which of two _real_ channels a cluster sits on relative to its cohort (its §4.1). Enrolment is an absolute question with a right answer; which channel is a cohort question, and only one stream answers each.

- **Command:** `gcloud container clusters describe <cluster> --location=<loc> --project=<p> --format="value(releaseChannel.channel)"`
- **Flag when:** the field is empty, absent, or `UNSPECIFIED` — the cluster is pinned to a static version and receives **no** automatic control-plane patches.
- **Do NOT flag:** any cluster reporting `RAPID`, `REGULAR`, `STABLE`, or `EXTENDED`. Autopilot clusters are always enrolled, so this check should never fire on them.
- **Severity:** **major** — nothing is broken today, but the cluster has opted out of the mechanism that keeps it patched, so every future patch is manual work someone must remember.
- **Impact:** "`<cluster>` is on a static version with no release channel; it will not receive automatic control-plane security patches."
- **Remediation:** `kind: gcloud` — `gcloud container clusters update <cluster> --location=<loc> --project=<p> --release-channel=regular`. If the cluster is managed as a Config Connector `ContainerCluster` in the working tree, use `kind: manifest` instead (see step 4).

#### 3.5 Node-pool auto-upgrade disabled (`no-autoupgrade`)

- **Command:** `gcloud container node-pools describe <pool> --cluster=<cluster> --location=<loc> --project=<p> --format="value(management.autoUpgrade)"`
- **Flag when:** `management.autoUpgrade` is `false` or absent. Autopilot pools included — GKE keeps it on there and the response says so on every pool, which is a thing to confirm rather than assume.
- **Do NOT flag:** pools in a cluster already skipped in step 1.
- **Severity:** **major** — the pool will drift out of the skew window on its own and eventually block the control plane.
- **Impact:** "Node pool `<pool>` has auto-upgrade disabled; its nodes will fall behind the control plane until someone upgrades them by hand."
- **Remediation:** `kind: gcloud` — `gcloud container node-pools update <pool> --cluster=<cluster> --location=<loc> --project=<p> --enable-autoupgrade`; or `kind: manifest` when the pool is a Config Connector `ContainerNodePool`. On an Autopilot cluster it is `kind: manual`: the setting is Google's, so the action is a support case, and the finding means GKE returned something its own contract says it will not.

#### 3.6 Node-pool auto-repair disabled (`no-autorepair`)

- **Command:** `gcloud container node-pools describe <pool> --cluster=<cluster> --location=<loc> --project=<p> --format="value(management.autoRepair)"`
- **Flag when:** `management.autoRepair` is `false` or absent. Autopilot pools included, for the reason 3.5 gives.
- **Do NOT flag:** pools in a cluster already skipped in step 1.
- **Severity:** **minor** — an availability and node-hygiene gap rather than a patch-currency gap.
- **Impact:** "Node pool `<pool>` has auto-repair disabled; unhealthy nodes stay in the pool until an operator notices."
- **Remediation:** `kind: gcloud` — `gcloud container node-pools update <pool> --cluster=<cluster> --location=<loc> --project=<p> --enable-autorepair`; `kind: manual` on Autopilot.

#### 3.7 No maintenance window configured (`no-maintenance-window`)

- **Command:** `gcloud container clusters describe <cluster> --location=<loc> --project=<p> --format="json(maintenancePolicy)"`
- **Flag when:** neither `maintenancePolicy.window.dailyMaintenanceWindow` nor `maintenancePolicy.window.recurringWindow` is present. Without a window, GKE may start automatic upgrades at any hour.
- **Do NOT flag:** a window that exists but looks narrow or awkwardly timed — that is an operator's deliberate choice, not a defect; a cluster skipped in step 1.
- **Severity:** **minor** — upgrades still happen, just at an uncontrolled time.
- **Impact:** "`<cluster>` has no maintenance window; automatic upgrades can begin during business hours."
- **Remediation:** `kind: gcloud` — `gcloud container clusters update <cluster> --location=<loc> --project=<p> --maintenance-window-start=<RFC3339> --maintenance-window-end=<RFC3339> --maintenance-window-recurrence="FREQ=WEEKLY;BYDAY=SA,SU"`.

#### 3.8 Upgrade-blocking maintenance exclusion (`blocking-exclusion`)

- **Command:** `gcloud container clusters describe <cluster> --location=<loc> --project=<p> --format="json(maintenancePolicy.window.maintenanceExclusions)"`
- **Flag when:** an exclusion is **currently in effect** (`startTime ≤ now ≤ endTime`, comparing epoch seconds via `date -u -d '<ts>' +%s` against `date -u +%s`) **and** its `maintenanceExclusionOptions.scope` blocks upgrades (`NO_UPGRADES` or `NO_MINOR_OR_NODE_UPGRADES`), **and** either it ends more than 30 days from now or the cluster already carries a critical/major finding from 3.1 or 3.2.
- **Do NOT flag:** expired exclusions; exclusions that start in the future; short freeze windows (< 30 days) on a cluster with no outstanding version finding — a holiday freeze is legitimate operational practice; `NO_MINOR_UPGRADES` scope, which still permits patch upgrades.
- **Severity:** **major** when it is holding back a cluster with a critical/major version finding, otherwise **minor**.
- **Impact:** "Maintenance exclusion `<name>` (scope `<scope>`, until `<endTime>`) is currently suppressing upgrades on `<cluster>`, which is already behind its channel baseline."
- **Remediation:** `kind: manual` — name the exclusion and its end date, and state that a human must decide whether to shorten it or accept the delay. Do not propose deleting an exclusion automatically.

#### 3.9 Deprecated or unoffered node image variant (`stale-image-type`)

- **Command:** `gcloud container node-pools describe <pool> --cluster=<cluster> --location=<loc> --project=<p> --format="value(config.imageType)"`
- **Flag when:** `config.imageType` is absent from the cached `validImageTypes[]` for that location, **or** it is exactly `COS`, `UBUNTU`, or `WINDOWS_SAC` — the pre-containerd and deprecated-servicing variants.
- **Do NOT flag:** any image type present in `validImageTypes[]` and not on the deprecated list (`COS_CONTAINERD`, `UBUNTU_CONTAINERD`, `WINDOWS_LTSC_CONTAINERD`, and whatever else that location currently offers); casing differences — compare case-insensitively. Autopilot pools are checked: they carry a `config.imageType` like any other (`COS_CONTAINERD` on the fleet measured 2026-09-05), and a finding there is `kind: manual` since Google picks the image.
- **Severity:** **major** — a node image the location no longer offers cannot receive node-image patches and blocks future upgrades.
- **Impact:** "Node pool `<pool>` runs image type `<t>`, which `<loc>` no longer offers; the pool cannot take node-image patches."
- **Remediation:** `kind: gcloud` — `gcloud container clusters upgrade <cluster> --location=<loc> --project=<p> --node-pool=<pool> --image-type=<target>`; `kind: manual` on Autopilot. Image type changes go through `clusters upgrade`, not `node-pools update`; confirm the flag with `gcloud container clusters upgrade --help` before recording it.
- **`<target>` is per pool, read off the pool's own observed image type. Never hardcode it.** Emitting `COS_CONTAINERD` for an Ubuntu or a Windows pool is not a runtime migration, it is a node-OS replacement, and it will be applied verbatim by whoever pastes the command:

  | Observed `config.imageType` | `--image-type` to emit    | What the move is                                                                             |
  | --------------------------- | ------------------------- | -------------------------------------------------------------------------------------------- |
  | `COS`                       | `COS_CONTAINERD`          | Docker → containerd on the same OS.                                                          |
  | `UBUNTU`                    | `UBUNTU_CONTAINERD`       | Docker → containerd on the same OS.                                                          |
  | `WINDOWS_SAC`               | `WINDOWS_LTSC_CONTAINERD` | Also a servicing-channel change (SAC → LTSC); say so in the note and have the owner confirm. |

  For the other trigger — an image type absent from `validImageTypes[]` that is not one of these three — there is no derivable target: emit `kind: manual`, name the image types `validImageTypes[]` actually offers at that location, and leave the choice to the pool's owner.

#### 3.10 Upgrade notifications not configured (`no-notifications`)

- **Command:** `gcloud container clusters describe <cluster> --location=<loc> --project=<p> --format="json(notificationConfig)"`
- **Flag when:** `notificationConfig.pubsub.enabled` is `false` or absent, or it is enabled but `notificationConfig.pubsub.filter.eventType[]` is set and excludes the upgrade-available event. Confirm the exact enum spelling in the raw JSON before quoting it — do not assert an enum you have not seen in output.
- **Do NOT flag:** Pub/Sub enabled with no `filter` block at all (an absent filter means _all_ event types are delivered); a pool with `management.upgradeOptions.autoUpgradeStartTime` set — that is GKE having already scheduled an upgrade, which is the system working. Attach that scheduled time to the cluster's other findings as context instead.
- **Severity:** **minor** — a visibility gap; the fleet learns about available upgrades only when this audit runs.
- **Impact:** "`<cluster>` publishes no GKE upgrade notifications, so upgrade-available signals reach no one between weekly audits."
- **Remediation:** `kind: gcloud` — `gcloud container clusters update <cluster> --location=<loc> --project=<p> --notification-config=pubsub=ENABLED,pubsub-topic=projects/<p>/topics/<topic>`; verify the flag's filter syntax with `--help` before recording it.
- **When the excerpt names a topic the fleet already publishes to, that is the topic — do not conclude there is none.** The collector appends `; other clusters in this fleet publish upgrade notifications to <path>` to every `no-notifications` excerpt when every enrolled cluster publishes to the same topic, because a cluster with Pub/Sub disabled has no topic of its own to tell you. Use that path verbatim in the remediation. A cluster flagged for its filter already publishes to its own topic, gets no such suffix, and keeps that topic: its fix is the filter. A cluster with no declared topic is still a `gcloud` finding, not a `manual` one: the topic's absence from GCP is a reason to order the work, not to decline it.

#### 3.11 The upgrade would be held or refused (`upgrade-blocked`)

Checks 3.1–3.10 say whether a cluster is **due** an upgrade. This one says how the upgrade
would **go**, which is the difference between a report an operator reads and one an operator can
act on. A cluster three minors behind with a healthy drain path is a scheduling decision. The same
cluster with a budget that refuses eviction is a workload GKE forces off its node an hour into the
drain, the same cluster with a pool past the skew ceiling is an upgrade GKE refuses to start, and the same cluster with a readiness rule's block (a load balancer draining longer than GKE waits per node, a Node whose instance is gone, a cluster held by an operation, a withdrawn target patch) is an upgrade that would not go through cleanly;
each is waiting for whoever schedules it.

- **Command:** the collector runs it; do not re-implement the detection, and do not run it by hand
  on a cluster the collector collected. For every cluster with a 3.1 or 3.2 candidate, the
  collector runs the `fleet-upgrade-verification` skill's reporter once, for that cluster alone —
  `python3 <skills>/fleet-upgrade-verification/scripts/fleet_upgrade_report.py --project <p> --cluster <loc>/<cluster> --readiness --output /opt/data/scratch/upgrade-readiness_<p>_<loc>_<cluster>.json --state-dir /opt/data/scratch/upgrade-readiness-state/<p>` — and joins its `members[]` row to the cluster. The reporter writes to a per-run file beside that path, which the collector moves onto the path once the row is graded, so a run that times out or fails leaves last week's report where the command points, and nothing stale is read back. On an install that declares a scope the collector puts `--scope-projects <p>`, naming the one project it is reading, between `--project` and `--cluster`: the reporter is a collector too and refuses a bare `--project` there, and with `--project` it reads the scope only to see that the project is inside it, so the one project is the whole scope it needs. The full `collector_args` stay with the collector: a sweep of fifty to a hundred and fifty project ids would push the recorded command past the 2000-character limit `finish` holds every `checks_run` command to, and refuse the whole document. The `commands` entry it records for `upgrade-blocked` is that invocation with that path, flags and all; copy it with the rest. The report stays at that path if you
  need the row behind a candidate.
- **Flag when:** a behind cluster's `readiness.status` is `blocked` **and** the block comes from
  `readiness.pdbs.blocking` (a drain-blocking PodDisruptionBudget), `readiness.skew.blocking` or `readiness.rule_blocking` (a per-entry readiness rule's block, each row carrying the rule's id, its one-line text and `holds`, the moves its mechanism stops; it counts for the move the lag makes due, a node-pool rule on a pool move and a cluster rule on both, and a failed budget read beside it is no gap).
  The collector applies this rule, and the candidate it emits is the finding.
- **Do NOT flag:** a block that rests only on `readiness.maintenance.blocking_exclusions` or only on
  GKE 1.35+ system CRD webhook matches (`system_crd_matches`). The
  skill grades a `NO_MINOR_UPGRADES` exclusion as blocking; 3.8 here deliberately does not, because
  an exclusion holds back GKE's automatic upgrade and does not stop a manual one — that exclusion is
  3.8's subject, and it is neither a held drain nor a refused move. Likewise, a `blocked` grade
  resting solely on `system_crd_matches` is 3.13's subject and leaves 3.11 clean in `commands`. Nor a cause that cannot block
  the upgrade that is due: a budget alone on a cluster whose only lag is a pool ahead of its control
  plane (the control-plane move drains no node), or a skew ceiling alone on a cluster whose only
  lag is a pool behind its control plane (the pool's move is what closes the skew, and 3.2 carries
  the pool). The collector records the check as run there and emits no candidate.
- **Not applicable**, in two cases and no other. A cluster 3.1 and 3.2 both judged, with no candidate
  from either, has no upgrade whose completion could be blocked; a `RECONCILING` one,
  whose version checks §3 suppresses, is declared in the same case with its own reason (an
  upgrade is in flight; nothing further is due; the next run grades it once it has settled). A behind cluster on no release channel has an
  upgrade but no target version for the reporter to grade the skew ceiling against, so its row
  comes back `unknown` on a clean read every week; the collector still reads its budget grade,
  and the version finding stands on its own. Which arm that row takes follows from which cause
  can block the upgrade that is due, never from what the budget read found. Where a budget can
  hold that upgrade (a behind control plane, or a pool behind its control plane) the check ran
  on the half that applies: a clean read is the check running clean, in `commands` (an exclusion the reporter grades as blocking on that row is 3.8's subject and leaves it clean, as on any cluster; the ungraded ceiling is no gap there), and a
  blocking budget is a candidate as on any behind cluster, so the check never flips between
  declared and run as budgets come and go. The declaration is for the one lag where nothing
  that applies could be graded: a static cluster whose only lag is a pool ahead of its control
  plane, where the control-plane move drains no node, so no budget can hold it, and the ceiling
  has no target to be graded against; a budget there changes nothing. The collector declares it
  from the cluster's own channel and lag before any reporter run, so it costs no reporter run and
  no skipped, failed or stopped run can turn it into a limitation; it writes `upgrade-blocked` into that entry's `checks_not_applicable` with the reason; copy the
  entry into the document's `checks_not_applicable` verbatim, or the ledger stays partial on a
  current fleet. It is one of the three checks in this audit the collector ever declares inapplicable (the others are 3.12 on Autopilot clusters and 3.13 on clusters below GKE 1.35), and
  it never declares it on a cluster 3.1 or 3.2 did not judge, nor on a channel cluster whose
  target the reporter failed to fetch this run: those entries have the check in
  `checks_unevaluated` instead.
- **Unevaluated:** a behind cluster the reporter could not grade — its objects could not be
  read, a readiness rule that can block could not read on the move due (the row's `unknown`, with the rule's reason), the reporter failed for that cluster or ran out of its four-minute budget, or it graded
  `blocked` for a cause this check does not know — and a cluster 3.1 or 3.2 never judged, carry
  `upgrade-blocked` in the entry's `checks_unevaluated` with the reason. An `unknown` the reporter owes to a maintenance exclusion it could not decide is not one of these: the exclusion is 3.8's subject, the budget read answered and the ceiling was graded, so the check ran clean, in `commands`, as on a block resting on an exclusion alone. A `blocked` grade whose
  cause is node-pool skew is a finding even when the budget read failed beside it, when the
  ceiling can block the upgrade due (a behind control plane, or a pool ahead of it): the skew is
  definite. On a cluster whose only lag is a pool behind its control plane the ceiling blocks
  nothing that is due, so that row is unevaluated with the read error, as it is without the skew. On a cluster whose only lag is a pool ahead of its control plane the control-plane move drains no node, so a failed budget read is no gap there and the ceiling's grade decides. That
  is a `limitations` line naming the check and the reason, never an asserted blocker and never a
  clean pass; `finish` refuses the slug in `checks_run` or `checks_not_applicable` there. Do not
  run the reporter yourself to fill it: the cross-check rejects a `checks_run` the manifest does
  not back.
- **Severity:** **critical**. A budget's hold ends in a forced eviction of the workload it protects,
  a skew ceiling stops the upgrade outright, and a readiness rule's block says in its own text what stops it.
- **Object and evidence:** `object` is `Cluster/<cluster>`, like every cluster-wide metadata check in this audit (§2:
  `namespace` is `""`), so the finding keeps one identity week over week. The candidate's
  `excerpt` carries the blocking budgets in name order, each with its field, the workloads it
  covers and `disruptionsAllowed`, taken from the `members[].readiness.pdbs.blocking[]` entries;
  past what the ledger's evidence clip can hold it names the first eight and counts the rest,
  pointing at the readiness report that lists every one. When a skew ceiling blocks on the same
  row, the pool clause comes first; a readiness rule's block follows it as `readiness rule <id> blocks it: <the rule's text>`, one clause per rule (past the clip, the first eight and a count of the rest), and the budgets follow the rules. Paste it as it is.
- **Impact:** the candidate's, whose tail names the mechanism for its cause, and the three causes
  make different claims. A budget delays the upgrade and costs the workload its pod; it does not
  stop the upgrade: a surge upgrade respects the budget for up to an hour per node and then
  evicts anyway. For a budget: "`<cluster>` is `<n>` minor(s) behind and its upgrade would be
  held, not stopped: PodDisruptionBudget `<namespace>/<budget>` (`maxUnavailable: 0`,
  disruptionsAllowed 0) refuses eviction of `<workload>`, so GKE holds each node's drain for up to
  an hour and then evicts `<workload>` anyway." With many budgets it names three and counts the
  rest, pointing at the readiness report that lists every one, so the tail stays inside the
  ledger's clip. A skew ceiling
  does stop it. For skew: "`<cluster>` is `<n>` minor(s) behind and its upgrade would not
  complete: node pool(s) `<pool>` would exceed
  the version-skew ceiling against the target control plane, so GKE will not move the control
  plane until the pool moves." For a readiness rule's block the rule's text is the claim and the tail adds none of its own: "`<cluster>` is `<n>` minor(s) behind and its upgrade would not go through cleanly: readiness rule `<id>` blocks it: `<the rule's text>`." Alone or beside budgets the rule's arm governs the sentence, since a rule's block stops the upgrade where a budget only holds it, and the budget clauses follow the rule's in the cause; under a skew ceiling the ceiling's tail stands and the rule's clause sits in the cause after the pool clause. When a ceiling and budgets block on one row, the ceiling governs, because GKE
  refuses the move before any drain starts, and the tail names both in that order: "`<cluster>`
  is `<n>` minor(s) behind and its upgrade would not complete: node pool(s) `<pool>` would exceed
  the version-skew ceiling against the target control plane; PodDisruptionBudget
  `<namespace>/<budget>` (`maxUnavailable: 0`, disruptionsAllowed 0) refuses eviction of
  `<workload>`, so GKE will not move the control plane until the pool moves, and once it has,
  holds each node's drain for up to an hour and then evicts `<workload>` anyway." Never write
  "would not complete" or "stalls" on the budget arm: an operator reads it as a drain that waits
  for them, and the forced eviction is what they need to know about. Never write "held, not
  stopped" on a row the reporter graded refused, nor on one a readiness rule blocks.
- **Remediation:** `kind: manual`, and for a budget the fix is not filed here a second time. The
  obtainability audit owns PodDisruptionBudgets: its 3.4 `blocking-pdb` reports the same budget
  daily in its own ledger as `critical`, with the `maxUnavailable: 1` manifest that `/remediate`
  there turns into a pull request when the workload runs two or more replicas, and as `manual`
  when it runs one. Point this finding at that one: name the budget and say that the fix is the
  obtainability ledger's `blocking-pdb` finding for it, so an operator who reaches for `/remediate`
  here is sent to the finding that carries the manifest rather than refused with no pointer. Never
  propose deleting a PodDisruptionBudget, which trades a held drain for an unprotected workload.
  For skew, name the pool and the version it has to reach before the control plane can move; no
  other ledger carries that. For a readiness rule's block, carry the action in the rule's text (the `gcloud compute backend-services update` command, `kubectl delete node`, the support case for a held cluster, the active patch to retarget); no other ledger carries it either. When more than one blocks, do each: the pool and its version and the rule's action here, and the
  pointer to the obtainability finding for the budget.

**Why this is a join and not a new detector.** Drain safety is the obtainability audit's subject,
and its 3.4 already finds these budgets daily. What no run produced before is the pairing: that
audit reports a reliability risk with no notion of an upgrade, and checks 3.1 to 3.3 here report a
version lag with no notion of whether it can be closed. Neither alone tells an operator that the
upgrade they are about to schedule will be held to a forced eviction, or refused. Read the grade,
join it to the lag, and say so; the budget's fix stays with the obtainability finding, so one
budget carries one remediation across the two ledgers. 3.11 defers the `surge-capacity` rule's
regional quota half to 3.12 below so each shortfall is reported once on its `NodePool/<pool>`.

#### 3.12 Insufficient regional GCE quota for node-pool surge or blue-green upgrades (`upgrade-surge-quota-insufficient`)

- **Command:** `gcloud compute regions describe <region> --project=<p> --format="json(quotas)"` (cached once per `(project, region)` via the shared helper in `collector_run.py`, paired with one best-effort `gcloud compute instance-groups managed list --project=<p> --format="json(name,zone,targetSize,selfLink)"` per project for live per-zone node counts).
- **Flag when:** on a Standard cluster, a `RUNNING` node pool's next upgrade needs more regional GCE headroom than `limit - usage` leaves in any checked quota metric:
  - **Surge nodes required:** for `SURGE` (the default when `upgradeSettings` is absent, with `maxSurge: 1` and `maxUnavailable: 0`), sum `min(maxSurge, live_nodes_in_zone)` across the pool's active zones; for standard `BLUE_GREEN`, the full live node count across all zones (green pool duplicates the blue pool).
  - **Checked regional quotas:** for N1 and E2 pools, regional `CPUS` (or `PREEMPTIBLE_CPUS` when Spot/Preemptible and `limit > 0`); for every other machine family (e.g., `n2`, `n4`, `c3`, `c4`, `c4d`, `n4d`, `m1`–`m4`, `x4`, `t2d`, `h3`, `h4d`, `a2`, `a3`, `a4`, `g2`, `z3`), its dedicated `<FAMILY>_CPUS` metric (`C3_CPUS`, `C4D_CPUS`, `N2_CPUS`, etc.; for Spot/Preemptible pools, `PREEMPTIBLE_<FAMILY>_CPUS` when `limit > 0`, else `PREEMPTIBLE_CPUS` when `limit > 0`, else `<FAMILY>_CPUS`, never falling back to N1/E2 `CPUS`); regional GPU family quotas (`NVIDIA_L4_GPUS`, `NVIDIA_A100_GPUS`, etc., with `PREEMPTIBLE_*` when `limit > 0`); regional boot disk quota (`SSD_TOTAL_GB`, `DISKS_TOTAL_GB`, or Hyperdisk metrics); and `IN_USE_ADDRESSES` when nodes are not private (neither `pool.networkConfig.enablePrivateNodes`, `cluster.privateClusterConfig.enablePrivateNodes`, nor `cluster.networkConfig.defaultEnablePrivateNodes` is `true`).
- **Do NOT flag:** pools scaled to zero (`live_nodes == 0`, including scale-to-zero MIGs where `targetSize == 0`), `SURGE` pools configured for in-place replacement (`maxSurge == 0`), `BLUE_GREEN` pools using `autoscaledRolloutPolicy` (which start the green pool empty), or pools already in `RECONCILING` or `PROVISIONING` (their surge nodes are already reflected in regional quota usage). Shared-core machine shapes with no whole vCPU count (`e2-micro`, `e2-small`, `e2-medium`) skip CPU quota checks only; their boot-disk and public `IN_USE_ADDRESSES` quotas are still evaluated.
- **Not applicable:** Autopilot clusters (`autopilot.enabled: true`), where Google manages node provisioning outside project GCE surge quotas. The collector writes `upgrade-surge-quota-insufficient` into `checks_not_applicable`; copy it verbatim.
- **Unevaluated:** when `gcloud compute regions describe` fails (`PERMISSION_DENIED`, API disabled, timeout, or unparseable JSON), the collector records `upgrade-surge-quota-insufficient` in `checks_unevaluated` with the error. Turn it into a `limitations` line rather than assuming headroom is clear.
- **Severity:** **major** — a node-pool upgrade that runs out of regional GCE quota stalls midway or fails to start surge or green replacement nodes until quota is raised or the upgrade strategy changes.
- **Object:** `NodePool/<pool>` (bare node-pool name, `namespace: ""`), so each pool keeps one stable finding identity across runs.
- **Impact:** "Node pool `<pool>` (`<machineType>`, `<strategy>`, `<live>` live node(s) -> `<surge>` surge node(s)) needs `<needed>` from `<metric>` in `<region>`, exceeding remaining headroom (`<headroom>`: usage `<usage>/<limit>`), so its next node-pool upgrade will stall waiting for regional GCE quota."
- **Remediation:** `kind: manual` — request a regional quota increase for the named metric(s) before the maintenance window, migrate the pool to a machine family with headroom, or lower `max-surge` / switch a blue-green pool to surge (or set in-place `max-surge=0, max-unavailable=1` where the workload can tolerate unavailability). Never run a mutating `gcloud` or quota-request command yourself.

#### 3.13 Admission webhook blocking GKE 1.35+ system CRDs (`upgrade-system-crd-webhook-block`)

On GKE 1.35 and later, the control plane installs and watches `capacitybuffers.autoscaling.x-k8s.io` and reconciles system CRDs through `apiextensions.k8s.io`. A fail-closed admission webhook that intercepts those writes without exempting `kube-system` (or intercepts cluster-scoped `customresourcedefinitions`, which `namespaceSelector` cannot exempt) stalls Cluster Autoscaler informer initialization and ComputeClass scaling when the webhook rejects or times out, and fails closed outright when its backend Service is unreachable.

- **Command:** the collector runs it on every collected cluster running or targeting GKE 1.35+; do not run it by hand on a cluster the collector covered. It reads `validatingwebhookconfigurations`, `mutatingwebhookconfigurations`, `services`, `endpointslices`, and `namespaces` through the paged reader and reads `CustomResourceDefinition/capacitybuffers.autoscaling.x-k8s.io`. Copy its `commands`, `checks_not_applicable`, or `checks_unevaluated` entry from the manifest.
- **Flag when:** a Service-backed `ValidatingWebhookConfiguration` or `MutatingWebhookConfiguration` (excluding GKE-managed add-on configurations carrying `addonmanager.kubernetes.io/mode` or `components.gke.io/component-name`) has `failurePolicy: Fail` (or absent, the v1 default) and rules intercepting CREATE or UPDATE on `apiextensions.k8s.io/v1` `customresourcedefinitions` (regardless of `namespaceSelector`), `autoscaling.x-k8s.io` `capacitybuffers` when `namespaceSelector` admits `kube-system`, or `*.gke.io` / wildcard-resource `*.x-k8s.io` groups when cluster-scoped or admitting `kube-system`. Also flag `CustomResourceDefinition/capacitybuffers.autoscaling.x-k8s.io` when present and not `Established=True`. `objectSelector` and `matchConditions` are not read as exemptions, matching `upgrade_readiness.py`.
- **Do NOT flag:** webhooks with `failurePolicy: Ignore`, URL-backed webhooks (including GKE's built-in webhooks), webhooks with empty `rules`, GKE-managed add-ons, or namespaced rules whose `namespaceSelector` exempts `kube-system`.
- **Not applicable:** clusters running below GKE 1.35 whose channel target is also below 1.35 (or static clusters below 1.35).
- **Severity:** **critical** when the webhook's backend Service is unreachable (missing Service, missing port, or no ready endpoints) or `capacitybuffers.autoscaling.x-k8s.io` is not Established (including when absent on GKE 1.35.2+); **major** when the backend is reachable and the CRD is Established, on clusters below 1.35.2 where the CRD is not yet expected, or when the CRD could not be read.
- **Object:** `ValidatingWebhookConfiguration/<name>` or `MutatingWebhookConfiguration/<name>` (or `CustomResourceDefinition/capacitybuffers.autoscaling.x-k8s.io` when unestablished with no offending webhook), with `namespace: ""`.
- **Remediation:** `kind: manual` — restore a live backend Service and endpoints, narrow the webhook's rules off `apiextensions.k8s.io` and `autoscaling.x-k8s.io` (or add a `kube-system` exemption on `namespaceSelector` for namespaced rules), or set `failurePolicy: Ignore` where the hook is not a required security control. Never mutate or delete the webhook automatically.

**Deliberately not checked.** State these in the ledger only if asked; never fabricate coverage. CVE enumeration and image vulnerability scanning are **dropped** — they need Container Analysis, Artifact Registry scanning, or an external feed, all forbidden. Calendar end-of-life ("this minor goes EOL in 45 days") is **dropped** — GKE exposes no EOL date in the API and a support-window calendar would be an external input; 3.1(a)'s "offered by no route at this location" is the closest tool-derivable proxy and is what the audit actually reports. In-cluster component versions and workload image tags are out of scope. This audit covers GKE control planes and node pools, plus the regional GCE quotas 3.12 reads and the in-cluster objects 3.11 and 3.13 read (PodDisruptionBudgets, admission webhooks with their Services/EndpointSlices/Namespaces, and `capacitybuffers.autoscaling.x-k8s.io`).

### 4. Generate remediation artifacts

Choose `kind` by who owns the object. Grep the `workspace` clone for the cluster's Config Connector manifest (`grep -rl "name: <cluster>" --include='*.yaml' <workspace>`): if it is managed declaratively, a `gcloud` fix would be reverted on the next reconcile, so emit `kind: manifest`; otherwise emit `kind: gcloud`. Use `kind: manual` only when no single command closes the finding. **Never trust that grep unopened.** `grep` is kind-blind and unanchored, so `name: <cluster>` also matches every `app.kubernetes.io/name:` label line and every object whose name merely starts with the cluster's — open each hit and confirm it is a `ContainerCluster` or `ContainerNodePool` declaring the cluster you flagged before you let it decide the kind. A false hit here is worse than a missed one: it sends the fix into a `manifest` PR against a file that governs nothing, and the real cluster stays unpatched while the ledger records a merge. Every remediation carries a `note`; **`path` is permitted only when `kind` is `manifest`** — setting it on a `gcloud` or `manual` remediation hard-fails the run. A `kind: gcloud` `note` is rendered into the ledger issue — and into the remediation PR if one ever exists — **inside a bash fence**, so it must be shell-pasteable: the command on its own line, and any caveat (a multi-minor path, a pool that will be drained and recreated, a flag whose syntax you confirmed with `--help`) as a `#` comment line above it. Prose in a `gcloud` note renders as broken shell; `kind: manual` notes are rendered as prose and should read as prose.

**Only a `manifest` finding can become a remediation PR.** Most of this audit is `gcloud` and `manual`, and those stay prose in the ledger for a human to run — a `/remediate` naming one is refused with a comment, because a PR with no diff is what this model exists to avoid. Every `/remediate` gets exactly one reply on the ledger and never a second: either an acknowledgement naming each finding it targeted and what happened to each, or a single refusal stating the reason — no write access, an id that is not in the current document, a target that is not a `manifest`, or a command not written at the start of its own line and so never parsed as one. A hidden marker records that the answer was given, so a standing request is not re-answered every morning. Of the manifest findings, `finish` promotes automatically only those graded `critical` (a `major` one only on the three checks `finish` clears for it, none of them in this audit) whose branch carries no **live** pull request — a PR the harness itself closed as stale is labelled `audit:stale-closed` and is eligible again, whereas a human's close and a merge are both final — at most five per run, and names in the ledger the ones it withheld and the ones graded below the floor; every other manifest finding waits for a repo writer to comment `/remediate <finding-id>` or `/remediate all`. In practice this audit's `critical` findings (3.1a, 3.2) are `gcloud` and 3.11's, 3.12's, and 3.13's are `manual`, so nothing here auto-promotes: 3.4's release-channel enrolment and 3.5's auto-upgrade flag are `major` manifests against a Config Connector declaration, and both can start an upgrade, so they ship on request. Write the manifest for each id in `pending_remediation_requests` from step 0 whose finding still reproduces, or its promotion fails for want of a file. Findings whose manifest paths intersect share a single PR.

For `kind: manifest`, **edit the Config Connector declaration the grep above found — do not write a new file.** Its POSIX path relative to the `workspace` root is the `remediation.path` (no leading `/` or `:`, no `..`, no glob metacharacters `*`, `?`, `[`, `]`), and the file must be on disk when `finish` runs. If it is not, the run does not die: that finding degrades to `kind: manual` with its evidence and recommendation intact and a line in the ledger saying the audit named the fix but never wrote it, and the report publishes without it. A fix the sweep would open is the exception: on a run `start` opened, `finish` exits 2 until it is written or passed to `--decline-fix` (fleet-audit `SKILL.md`, "Write every `manifest` remediation file"). The report survives; the mergeable diff does not — so write the file. Rewrite it as the resource's **complete** desired manifest — every field it already carried, plus the one you are changing: `spec.management.autoUpgrade: true` (or `autoRepair: true`) on a `ContainerNodePool`, or `spec.releaseChannel.channel: REGULAR` or the `spec.maintenancePolicy.recurringWindow` block on a `ContainerCluster`. `apiVersion`, `metadata.name`, and `metadata.namespace` stay identical, so the diff is the one field. **Never emit a fragment carrying only `metadata.name` and the changed field, and never write a second file for a resource the repo already declares** — a fragment is not valid `kubectl apply` input, and two files claiming one object is a duplicate resource id that Config Sync and Argo both reject. If the grep finds no declaration, the object is not managed declaratively, so the remediation is `kind: gcloud` (or `kind: manual` where no single command closes it) and no file is written. This audit has no create case at all — every manifest here edits a declaration the grep already found. Should one ever be added, the new file belongs beside the Config Connector declarations already applied for that project, discovered from a sibling; **never a new top-level directory and never a parent directory that is not already in the clone**, because the repository is reconciled by a tool that applies a fixed set of paths and a file outside them is applied by nothing. Never generate a manifest that changes a cluster or node-pool **version** — version moves are the human's call and belong in `kind: gcloud`/`manual` notes.

### 4a. Check declared intent before reporting a posture

Six checks judge a **posture** — a setting an owner may have chosen on purpose — rather than a fault: 3.4 `no-channel`, 3.5 `no-autoupgrade`, 3.6 `no-autorepair`, 3.7 `no-maintenance-window`, 3.8 `blocking-exclusion` and 3.10 `no-notifications`. A cluster pinned to a static version, a pool an owner upgrades or repairs by hand, a cluster with no window, a change freeze, and a fleet that learns about upgrades some other way are choices an owner may declare. The other seven are faults, and no declaration excuses one: 3.1 `master-behind` is where a channel cluster ends up because of a rollout in flight or an exclusion — the exclusion is the choice, and 3.8 is where it is declared — 3.2 `pool-skew`, 3.3 `fleet-spread` and 3.9 `stale-image-type` report a state GKE cannot patch or a spread no single cluster owns, 3.11 `upgrade-blocked` reports an upgrade that would be held to a forced eviction or refused, 3.12 `upgrade-surge-quota-insufficient` reports a node pool whose surge or blue-green upgrade exceeds remaining regional GCE quota, and 3.13 `upgrade-system-crd-webhook-block` reports a fail-closed webhook blocking GKE 1.35+ system CRDs, none of which an owner chooses. A repository that declares a pool two minors behind its control plane has declared a bug, and it stays a finding.

The step is the one the obtainability SOP's §4a describes, and the harness does its half the same way here:

- **The harness searches first.** `start` reads every repository in `declared_intent_repos` (the GitOps repository plus each `context_repos` entry) for OKF notes whose frontmatter carries a `declares:` list, files what it finds at `declarations_path`, and lists each repository it read completely under `declared_intent_searched`. `finish` moves every finding a filed declaration covers to `declared` (§5) itself. A candidate a note covers is still written to `findings`: `finish` is what moves it, and a candidate you leave out because you found the note yourself is declared by `finish` from the collector's manifest when a note covers it, without your evidence.
- **What counts as a declaration.** An item `{check, namespace, object}`, optionally `cluster` and `expires`, with `check` one of the six slugs above, `namespace` the empty string written out as `namespace: ""` (every finding here is cluster-scoped, §2; an omitted key or a YAML null is skipped with a WARNING, not read as empty) and `object` as the finding names it: `Cluster/<cluster>` for 3.4, 3.7, 3.8 and 3.10, `NodePool/<pool>` for 3.5 and 3.6, both with the bare resource name. `cluster`, when present, is the qualified `<project>/<location>/<name>` the manifest and every finding carry; omitted, the item is fleet-wide and covers every cluster whose object matches. The match is case-blind on those fields, scoped `(check, cluster, namespace, object)` first and fleet-wide second. An item with any other slug, a missing field or an `object` that is not `Kind/name` is skipped with a WARNING (an item that belongs to another stream is noted, not warned about), and the rest of the note still counts. Body text is never read. `expires` is the last day the item stands (`YYYY-MM-DD`, UTC); what a lapsed item does is the obtainability SOP's §4a: the posture stays a finding, with a _Declared intent expired_ line naming the note and the date.
- **Where the harness looks**, how it records the commit it read, what you do for a repository it could not read, and what a search you could not complete means are the obtainability SOP's §4a, word for word: a repository `start` read completely needs nothing from you; one it could not read is one you copy, grep and record yourself under `declared_intent_searched` as `owner/name@sha`, or leave as the coverage gap it is. Never write a `declared` entry for a declaration you did not read.
- **A step you skipped is visible, not silent.** Whenever any cluster's `checks_run` names one of the six checks, `finish` requires `declared_intent_searched` to cover every slug in `declared_intent_repos`. Anything less is no search: `finish` withholds every finding of the six checks, the other seven publish, the ledger names each withheld posture under _Declared intent not searched_, and the run is `partial`.

### 5. Emit findings.json

Write the document to the `findings_path` from step 0 with `audit: "security-patch-orchestrator"` (it must match `--audit` exactly), the populated `scope.clusters`/`scope.skipped`, and the findings array — `[]` for a clean audit. Every finding needs a non-empty `check`, `severity`, `title`, `cluster`, `object`, `impact`, `evidence.command`, `recommendation`, and `remediation.kind`; `namespace` is `""` here, and no finding carries an `id` — the harness derives it (§2). Two top-level keys belong to §4a: `declared_intent_searched`, a list of `owner/name@sha` strings, one per repository you searched yourself, required in effect whenever any cluster's `checks_run` names one of the six §4a checks — together with the list `start` printed under the same key it must cover every slug in `declared_intent_repos`, or `finish` withholds the six checks' findings as a coverage gap; and, optionally, `declared`, one entry per posture you moved out of `findings` yourself, each carrying `check` (one of the six), `cluster`, `namespace` (`""`), `object`, `title` and `declaration` with `repo`, `path` and `excerpt` — `finish` adds the entries for the notes `start` filed, so a posture a note covers goes in `findings` like any other. Before writing, self-check: no two findings sharing a `(check, cluster, object)` triple, and no `object` carrying a version or a date; every `evidence.command` a literal command you actually ran; `remediation.path` set for and only for `kind: "manifest"`, and present on disk; `scope.clusters` non-empty, every entry carrying a `checks_run` list of `{check, command}` objects naming the §3 checks that actually ran on that cluster and the commands that ran them — never the full thirteen because the SOP lists thirteen — every entry's `limitations` non-empty where present, and every `scope.skipped` entry carrying both `cluster` and `reason`, with the two lists disjoint and no finding naming a skipped cluster. A schema violation publishes nothing — `finish` exits 2 and the ledger is untouched — so validate here rather than discover it there.

Read your `checks_run` lists once more before you write. Padding one to thirteen because §3 lists thirteen checks is the one entry in this document that converts a partial audit back into a false all-clear — the harness cannot see the check you skipped, so it takes the list at its word. The `command` on each entry is what makes that padding falsifiable rather than free: it is published verbatim, so an invented command is a false statement in a public issue. `checks_not_applicable` is the same lie wearing a different field: it removes checks from the denominator, so a slug parked there because you ran out of turns is a coverage gap the ledger will never show. It is published too — every exclusion and its reason render under _Not applicable_, where a reviewer who knows the cluster can call it. An honest seven-of-thirteen costs you nothing but an open ledger; an Autopilot cluster owes the ten metadata checks plus 3.11 and 3.13 (declared only in the cases their _Not applicable_ bullets name) and declares 3.12 (`upgrade-surge-quota-insufficient`) inapplicable because Google manages Autopilot node capacity outside project GCE surge quotas.

**`recommendation` is required on every finding.** Three sub-fields, all non-empty strings, no exceptions. Almost nothing in this audit is promotable, and that is precisely why: a `gcloud` finding a human runs by hand needs the argument for the fix more than a mergeable diff does, and the reasoning is only cheap while the evidence is in front of you.

- `action` — what to do, imperative, one or two sentences.
- `rationale` — why this fix and not the obvious alternative; name the alternative you considered and why you rejected it.
- `risk` — what breaks on apply, and the read-only check to run first.

Worked example, for a 3.5 finding on node pool `batch-a`:

```json
"recommendation": {
  "action": "Re-enable auto-upgrade on node pool batch-a with gcloud container node-pools update batch-a --cluster=prod-usc1 --location=us-central1 --project=acme-prod --enable-autoupgrade.",
  "rationale": "Auto-upgrade is the only mechanism that keeps this pool inside GKE's two-minor skew window without a human remembering to act. The obvious alternative — leaving it off and upgrading the pool by hand each quarter — is rejected because that is the process that already failed here; the pool is behind today.",
  "risk": "GKE will drain and recreate these nodes during the maintenance window, so workloads on the pool are evicted. Confirm the window is outside business hours first with gcloud container clusters describe prod-usc1 --location=us-central1 --project=acme-prod --format=\"json(maintenancePolicy)\"."
}
```

**Size budget.** The harness caps the rendered ledger body at 60,000 characters, trims each excerpt to 40 lines / 2,000 characters and each command to 2,000, and caps the scope tables at 60 rows. On a fleet large enough to overflow, the description is truncated from the least-severe end and says so, while the title's counts remain the true totals. Trim your own excerpts to the lines that prove the finding rather than leaving that to the clipper.

### 6. Close the audit run

```bash
/opt/data/profiles/platform/skills/fleet-audit/scripts/audit_report.py finish --audit security-patch-orchestrator \
  --findings-file /opt/data/scratch/findings_security-patch-orchestrator.json \
  --manifest-file /opt/data/scratch/manifest_security-patch-orchestrator.json \
  [--repo "<owner>/<repo>"]
```

Pass `--manifest-file`: it is what lets `finish` check the document against what the collector actually ran. Given a manifest, `finish` rejects a `checks_run` entry on a `"collected"` cluster that names a check the manifest never ran for it, rejects a `"collected"` cluster the document leaves out of `scope.clusters` altogether, rejects a `"gate-failed"` target the document is silent about, and takes each finding's `evidence` from the matching candidate. On a run where §3's collector produced no manifest — every check on every cluster came from the commands below each heading — pass `--no-collector-manifest "<why>"` in its place; that publishes, but reports the reason as a coverage gap, so the run is partial.

One JSON line comes back with `status`, `issue_url`, `new`, `resolved`, `prs_opened`, `prs_closed`, `partial`, `coverage_gaps`, `silent_ok`, `declared` (how many postures §4a kept off the ledger) and `postures_withheld` (the ids of the six §4a checks' findings `finish` held back because the document recorded no complete §4a search). Exit 2 means the validator rejected the document and nothing was published — fix the document, do not retry blind. The exception is a `BROKER UNAVAILABLE` line: the document was fine and the broker went away, possibly after the ledger was already rewritten, so do not report that nothing was published; re-run `finish` once the broker answers (`/opt/data/profiles/platform/skills/fleet-audit/references/finish.md`, "Step 3 — `finish`"). Exit 1 is fatal. Exit 0 means it published.

**`partial` is the coverage flag.** It is `true` when any cluster landed in `scope.skipped`, any audited cluster carries a `limitations` note, or a §4a search the document does not record in full held the six checks' findings back, and `coverage_gaps` lists those gaps as readable sentences. An upgrade audit that could not reach a cluster has no idea whether that cluster's node pools are still behind, so the harness will not let the run act as if it does: `resolved` is forced to `0` with no resolved-delta posted, no remediation PR is closed as stale, and even a findings-free run keeps the ledger open — `status: "CLEAN"`, but the issue stays and gains a comment naming the gaps. A check declared in `checks_not_applicable` is not a gap and does not raise the flag: it left the denominator. This audit declares three: 3.11's `upgrade-blocked`, 3.12's `upgrade-surge-quota-insufficient` on Autopilot clusters, and 3.13's `upgrade-system-crd-webhook-block`, in the cases their _Not applicable_ bullets name, copied from the manifest (§1 point 3). It is a coverage flag and nothing more: `true` if and only if `coverage_gaps` is non-empty. The step 5 size budget does not raise it, because a description that could not carry every finding still counted them all in the title and names in the body what it dropped.

**`silent_ok` decides silence. Do not re-derive it.** `finish` returns `silent_ok: true` only when this run moved nothing an operator needs to hear about: nothing new, nothing resolved, no new or changed coverage gap, no remediation PR opened or closed. Read the flag rather than reassembling that from `status`, `new`, `resolved`, and `partial` yourself — that arithmetic is where a run talks itself into silence it has not earned. Two rules, and they are the whole rule:

- On a **scheduled** run, `silent_ok: true` → your final response is **exactly** `[SILENT]`. Otherwise report, and every report carries `issue_url` in full, except a `NO_FORGE` or `STORE_LEDGER` run, which has none (below).
- **An on-demand run is never silent.** `finish` returns `silent_ok: true` only for a scheduled run. On a run that a person asked for — from a kanban card or straight from chat — `silent_ok` is always `false`, so report the outcome and the ledger URL.
- `status == "NO_FORGE"` → no forge is configured, or the broker cannot reach the repository, so nothing was published and there is no ledger URL: unless the run is silent by the rule above, your report is `summary` verbatim (the skill's "No forge configured" section, `/opt/data/profiles/platform/skills/fleet-audit/references/finish.md`).
- `status == "STORE_LEDGER"` → the forge has no issue tracker, or no labels, so the ledger is in the report store and there is no ledger URL: unless the run is silent by the rule above, your report is `summary` verbatim, which names the remediation pull requests (the skill's "A forge with no issue tracker" section, `/opt/data/profiles/platform/skills/fleet-audit/references/finish.md`).

What to report in each case:

- `silent_ok: true` → `[SILENT]` on a scheduled run, nothing else and no preamble. On `CLEAN` the helper commented, closed the ledger issue **as completed**, and closed every open remediation PR for this stream; on `UPDATED` the ledger was rewritten but nothing moved.
- `status: "CLEAN"` with `resolved: > 0` → the fleet is fully patched and no longer behind its channel. Report the issue URL and how many findings closed with it. On a patch audit this is the sentence someone has been waiting for, and silence would bury it.
- `status: "CLEAN"` with `partial: true` → nothing reproduced, but the ledger and its PRs stay open on incomplete coverage. One line reporting the clean result and the `coverage_gaps`, then the issue URL.
- `status: "HELD"` → zero findings, but the ledger stayed open because the run did not account for findings it was carrying (`start` listed them under `carried`; `unaccounted` names the ones held): one line reporting the clean result, the held ids and the issue URL, then stop. On the next run, report each one, or list it under `resolved_because` if you re-ran its check and saw it gone.
- Any other outcome → one line, then the issue URL. For example: `Upgrade & patch readiness: 3 new findings (1 critical), 2 resolved, across 11 clusters — <issue_url>`. Name any remediation PRs opened or closed in the same line.

## Red Lines

- **Never mutate.** No `gcloud container clusters upgrade`, `clusters update`, `node-pools update`, `kubectl apply/patch/delete`, or any write through the `gke` MCP server. Every remediation is a command for a human or a manifest in a remediation PR.
- **Never claim CVE coverage.** You have no vulnerability feed. "Unpatched", "vulnerable", and "CVE-XXXX" do not appear in your findings; "outside the supported window" and "behind the channel baseline" do.
- **Never invent a field.** If you have not seen a key in `--format=json` output on this fleet, do not reference it — inspect first, then assert.
- **Never emit an unreproducible finding.** No `evidence.command`, no finding.
- **Never write an unstable `object`.** The id is derived from `check`, `cluster`, `namespace`, and `object`, so an `object` that moves between runs destabilises it — a node pool named for the version it is currently on, or the pool one week and the cluster the next. Name the durable object the check judged. A finding whose identity moves is reported as fixed and re-reported as new, on a ledger people trust to tell them what is still outside the supported window.
- **Never hand-write the ledger issue body or a PR body, and never touch git or the forge directly.** `audit_report.py` owns that surface: it creates and rewrites this stream's one ledger issue, and it opens, refreshes, and closes every remediation PR. Never open a second ledger issue, never open a remediation PR for a non-`manifest` finding, and never reopen a merged one.
- **Never paste a credential into evidence.** No `masterAuth` block, client key, token, or service-account key in an `evidence.excerpt`; re-read with a projection that omits it.
- **Never delegate to a Cluster Agent** or open kanban cards from this audit; it is a self-contained fleet read.
