# An Opt-In Multi-Project Scope for the Platform Agent

> **STATUS — design of record; phase 1's mechanism is implemented: `spec.scope` on the CR, the operator's rendering of it, the reconcile's per-project outcomes and `fleet_scope.json` snapshot, the bootstrap gate's reading of it, and the event console links. Step 2's mechanism is implemented too: `folders` and `organizations` on the CR, the Cloud Asset Inventory resolver and its allowlist entry, container outcomes with the freeze and `over-cap` rules, the index-versus-declaration rule (§7: a member the index no longer places is kept for a day, the declaration retires it sooner), and `via` and `containers` in the snapshot. Step 3's runtime half is implemented too: `sharedVpcHosts` and `metricsScopes` on the CR, their two lookups and allowlist entries, the naming of monitored projects by number, their rows in `containers` and the freeze through them. Steps 1 and 2's IAM bindings, installer paths and the chart's rendering of `spec.scope` are implemented too: the `kube-agents-iam` module's `scope` input binding `scope_roles` per explicit project and `scope_roles` plus `roles/cloudasset.viewer` on each folder and organisation, the composition's `scope` variable feeding the module and the chart from one value and enabling `cloudasset.googleapis.com` when a container is declared, the installer's `SCOPE_PROJECTS`, `SCOPE_FOLDERS`, `SCOPE_ORGANIZATIONS`, `SCOPE_EXCLUDE_PROJECTS` and `SCOPE_EXCLUDE_CLUSTERS` keys, and the pre-apply preflight for container IAM and the Asset API under organisation policy. Step 3's IAM bindings and installer path are implemented too: the composition resolves `shared_vpc_hosts` and `metrics_scopes` at plan time through the `kube-agents-scope-resolver` module, with the provider's own token (`data "http"` against the Compute, Monitoring and Resource Manager APIs), and `kube-agents-iam` binds `scope_roles` in every project resolved and in each scoping project, and `roles/compute.viewer` alone in a host not otherwise in scope, a failed read failing the plan; the composition and the installer's `SCOPE_SHARED_VPC_HOSTS` and `SCOPE_METRICS_SCOPES` keys carry both to the module and the chart from one value, and the pre-apply scope check weighs them. The declared resolved-set cap (`spec.scope.maxProjects`, the phase 2 follow-up) is implemented: the CRD field, the operator's render of it into the declaration, the reconcile's scaled listing and parallel prune, the gate's ceiling, the composition's `scope.max_projects` through both modules and the chart, and `SCOPE_MAX_PROJECTS` on the installer path. The scoped service account pool is keyed per project (§6): `spec.security.scopedServiceAccountPool` with `enabled` and derived `serviceAccounts` rows replaces the hand-listed `scopedServiceAccounts`, the `kube-agents-iam` module derives the members from the host project, `scope.projects` and the selectors' members and arms nothing unless `scoped_pool_enabled` is set, the composition and `SCOPED_SA_POOL_ENABLED` carry the switch, and the broker keys on the project; while the pool is armed the plan lists each declared folder's and organisation's members through the `kube-agents-scope-resolver` module's Cloud Asset Inventory search and gives them pool accounts on that apply, with the container's grant and discovery untouched, and `install.sh` enables the Asset API before such a plan. Step 5's architecture edits (§9) and site edits (§8) are in. Step 1's `platform_mcp_server.py` change does not ship yet; of step 4, the drift detector's join registers every project's profile, the fleet-audit SOPs sweep the declared scope, read from the snapshot by the platform MCP server's `fleet_scope` tool and handed to the collectors (listing every visible project only on an install that declares none), and the drift ingress follows the scope (the `drift-pubsub` module's `source_projects`, fed from `kube-agents-iam`'s `scope_export_projects`: one sink per project the declaration lists, `scope.projects` and the selectors' members, into the host topic, less a project an `exclude.projects` glob matches and less the composition's `drift_pubsub_source_exclude_projects`; never a container's Asset-Inventory members, whose listing has no grace and would churn the sink; the installer probes `logging.sinks.create` in each `SCOPE_PROJECTS` entry the sinks will cover before the apply, and warns rather than refuses where the state already holds the project's sink), while the cost skills iterating the snapshot do not ship yet.** Without a declared `spec.scope` the Platform Agent discovers clusters in one GCP project, its service account holds roles in one project, and the
> architecture documents defined it as one agent per project until step 5 moved them to the declared
> scope (§9). This document records replacing that single project with a declared scope, and the order
> the change landed in. Each section
> says what is true on `main` now and what the design changes.

**Scope:** Which GCP projects a single kube-agents install manages, how that set is declared,
resolved, granted, and kept current as projects come and go, and what in the codebase assumes there
is only one.
**Owns:** the scope model on the `PlatformAgent` resource, the discovery path that resolves it to
clusters, the IAM that makes the discovery readable, the membership snapshot and its drift signal,
and the sequencing. What a credential may do once it reaches a cluster belongs to
[`../credential-isolation-design.md`](../credential-isolation-design.md); the per-project service
account pool it feeds is `terraform/modules/kube-agents-iam/scoped_pool.tf`; how
per-cluster profiles are scheduled once they exist is
[`spec-subagent-profiles.md`](spec-subagent-profiles.md).

---

## 1. The problem

The cluster profile sync is single-project by construction. `cluster_agent_reconcile.py`, the hourly
job that gives every GKE cluster a Cluster Agent profile, resolves exactly one project and lists it
exactly once:

- `_project()` (`agents/platform/scripts/cluster_agent_reconcile.py:87-96`) returns one string:
  `RECONCILE_PROJECT` from the environment, else the GCE metadata server's `project/project-id`,
  else `gcloud config get-value project`. All three answer "the project the management cluster runs
  in".
- `_all_clusters(project)` (`:99-132`) runs one `gcloud container clusters list --project <P>` and
  tags every row with that project.
- `reconcile()` (`:261-262`) calls it once. When the project cannot be resolved, or that one list
  call fails, the CREATE direction is skipped for the run. The hourly job then exits 0 in prune-only
  mode; only the bootstrap gate, which passes `--require-create-pass`, sees a non-zero exit. #566 is
  that path, with the broker refusing the list call.
- The header (`:7-10`) states the policy: "every cluster in the project gets a Cluster Agent
  profile". The only opt-out is `RECONCILE_EXCLUDE`, a list of cluster names (`:63`).

IAM matches the code. `terraform/modules/kube-agents-iam/main.tf:57-68` binds `project_roles` to the
agent's service account with `google_project_iam_member` in `var.project_id` and nowhere else, and
`terraform/examples/full-install/main.tf:229-234` passes the install's one `project_id`. Widening the
list call without widening IAM would produce a 403 per extra project, which `_all_clusters` reports
and then treats as "skip create this run".

The documents agreed with both when this was written. `docs/architecture/01-vision-scope.md:75` gave the
Platform Agent a cardinality of "1 per project"; `02-agent-personas.md:280` said it was "scoped to its one
project" and "cannot read or reach another project"; `03-security-model.md:114` listed "any other project"
under what it is forbidden to touch; `06-api-and-data-contracts.md:82` keyed the `platform` tier on a
single `projectId`. Single-project was the documented end-state, so this was a scope change to the
architecture, not a gap in the implementation of it; §9 records the edit, and the pages now read "one
per install, over a scope of one or more projects".

The cost today is that an organisation with clusters in several projects installs kube-agents
several times: one management cluster, one operator, one Pub/Sub topic, one chat front door per
project, with no view across them. A question like "which of our clusters run a version behind" has
no single agent that can answer it.

**Prior art.** PR #588 added `--monitored-projects` to `install.sh` and per-project IAM to the
bash provisioning scripts. The provisioning scripts were replaced by Terraform in #797 while that
branch was open; a force-push then dropped the IAM code without porting it, and the branch was
closed on 2026-08-28 with a comment that `main` handles multi-project IAM and reconciliation
natively through Terraform and Helm. It does not: the IAM module above takes one project, and no
reconciler reads more than one. Epic #618 filed multi-project onboarding as its phase 3 and pointed it at #588.
#953 (the agent cannot route a request that does not name a cluster) and #1126 (the broker's read
allowlist withheld discovery reads a leaf read needs) are the same problem seen from the agent's
side: the fleet it can enumerate is narrower than the fleet it is asked about.

## 2. What already generalises

The profile model is project-qualified end to end, so multi-project discovery does not change how a
Cluster Agent is named, stored, or driven:

- Profile names are `cluster-{project}-{cluster}-{location}`, derived in `profile_name()`
  (`agents/platform/scripts/cluster_agent_profile.py:66`), and the profile's `config.yaml` carries a
  `cluster_identity: {project, cluster, location}` block (`:99`). `read_cluster_identity()` reads it
  back (`:103-124`).
- PRUNE works per stamped identity, not per resolved project: `_cluster_exists`
  (`cluster_agent_reconcile.py:135-163`) runs `describe --project=<identity.project>`, so a profile
  for a cluster in another project is verified against the right project today.
- `create_profile()` fetches credentials with `--project=<P>` (`cluster_agent_profile.py:366-369`).
- The credential broker passes `--project` through as a value-taking flag
  (`_GCLOUD_FLAGS_WITH_VALUE` in `agents/platform/scripts/command_policy.py`), takes the project from the kubeconfig context
  name (`credential_proxy.py:1168-1190`), and re-issues `get-credentials` with the target's project
  (`:2496`). It does not pin a project. Only IAM stops a cross-project call.
- The scoped service account pool is keyed on the project (§6). `scoped_pool.tf` in
  `terraform/modules/kube-agents-iam` derives one account per project in the plan-time resolved
  set when `scoped_pool_enabled` is set; the CRD mirror is
  `spec.security.scopedServiceAccountPool` (`k8s-operator/api/v1alpha1/common_types.go`), whose
  `serviceAccounts[].projectId` need not be the project the agent runs in.

What changes is therefore confined to four places: how the set of projects is declared, how it is
resolved to clusters, how the service account is granted into it, and which documents describe the
boundary.

## 3. The scope model

A new block on `PlatformAgent`, `spec.scope`, declares an opt-in set. The name is provisional; there
is no `spec.fleet` or similar today; the top-level spec has `harness`, `integration`, `mode`, `deployment`, `security`, `telemetry`,
`networkPolicy`, and now `scope`.

```yaml
spec:
  scope:
    projects: # explicit project IDs
      - payments-prod
      - payments-staging
    folders: # Resource Manager folder IDs (numeric), resolved to every project beneath them
      - "123456789012"
    organizations: # organisation IDs (numeric); see §9 before using this
      - "987654321098"
    exclude:
      projects: # IDs or shell-style globs; dropped after resolution, even if a folder above contains them
        - payments-sandbox
        - "*-sandbox"
      clusters: # one cluster, fully qualified; replaces RECONCILE_EXCLUDE
        - projectId: payments-staging
          location: us-central1
          clusterName: scratch-cluster
```

Rules:

- **Empty scope means today's behaviour.** Selectors are set when at least one of `projects`,
  `folders`, `organizations`, `sharedVpcHosts` or `metricsScopes` is non-empty. No `spec.scope`, `spec.scope: {}`, and a scope with
  only `exclude` populated all resolve to the management project alone, found the way `_project()`
  finds it now. Rendering is a separate question from resolution: the operator renders the scope file on every install, marked absent when the CR has no scope block and present with empty lists when the block is there and empty, so the reconcile can tell three things apart: a present block whose `projects` is empty is the declaration that drops projects and is the one case that prunes; an absent block declares nothing and marks nothing newly `retiring` (§7; a mark an earlier present block made still counts); and a scope file the pod cannot read at all reads as no declaration and as an unclean run, so nothing is marked or pruned. An install that migrates only its exclusions gets them applied like any other declaration.
- **The management project is always in scope.** It is the project the metadata server names,
  and it cannot be excluded, because the management cluster's own alerts need a profile to be
  delegated to (the reasoning in `cluster_agent_reconcile.py:17-27` still holds).
  `RECONCILE_PROJECT` is an override of that lookup, not a synonym for it: an install that runs
  with it pointed at another project today migrates by naming that project in `projects`. The operator pins the variable empty in the managed `.env` from phase 1 on, because a management identity that changes now retires the old project's profiles and a line in the agent-writable PVC `.env` must not be able to move it; the empty value reads as unset.
- **Selectors union; exclusions subtract afterwards.** A project reached through a folder and named
  explicitly appears once. An excluded project is dropped whether it was reached through a list or a
  container.
- **`exclude.projects` entries are project IDs or shell-style globs.** A glob (`*-sandbox`) is
  matched against the resolved project ID with `fnmatch`, after every selector has contributed, and never against a project number, the handle a Metrics Scope names a monitored project by, which an entry matches by equality alone, as the install path's exact filter does.
  Globs are deterministic, so §5's byte-identical snapshot rule holds. An entry, ID or glob, that
  matches the management project, by ID or by the number a Metrics Scope named it by, does not exclude it, by the rule above; the run keeps the project, logs the
  match, and records the first such entry under the snapshot's `ignoredExcludes` (§5), because a silently ignored
  exclusion is the kind of outcome §4 forbids. Decided 2026-09-21, from the first enterprise request for this feature.
- **The resolved set is the management project plus every project a selector produced and no
  exclusion removed, each with an outcome.** Exclusions subtract before anything else is
  counted, so an excluded project is outside the set exactly as a project no selector produced
  is: both are the declaration speaking, and §7 retires their profiles under the same three
  conditions. A project in the set is never "absent" from it in §7's sense, whatever its outcome
  says. Two orders apply to it: the fill order below decides which projects the cap
  lets the run list, and the sorted order of the "Resolution is deterministic" rule decides how
  the snapshot is written.
- **Two caps, enforced in different places: each list at 100 on the CRD, the resolved set at the declared cap.** Each declared list (`projects`, `folders`,
  `organizations`, `sharedVpcHosts`, `metricsScopes` and both `exclude` lists) carries
  `MaxItems=100` on the CRD, so an oversized declaration is refused at admission. That cap outlives the pool's move to per-project accounts (§6) for a reason of its own: a hand-written list past a hundred entries is the shape containers exist for, and the cap is where the CRD says so; an estate with more than a hundred explicit projects declares folders rather than raising anything. The reconcile lists at most a cap's worth of projects of the resolved set, the management project included, because one folder can resolve to any number. The cap is the declared `spec.scope.maxProjects`, 100 by default (`RESOLVED_SET_CAP` in the reconcile is that default, and what a declaration rendered by an operator that predates the field is read under); the reconcile sizes its listing workers and budget from it (four workers at every cap, the requests the credential proxy admits at once at the operator's default memory limit, and a listing budget of 300 seconds that grows by 300 seconds per default cap's worth of projects), the bootstrap gate its ceiling, and the install's Terraform refuses a plan whose explicit projects and selector members exceed it, while a selector is declared or the cap is below its default, and renders the same value on the CR from the composition's `scope.max_projects` (`SCOPE_MAX_PROJECTS` on the installer path). The default sits below the estate that asked for this design, about 200 projects with one cluster each grouped by folder (#1354), and that install declares its folders and a higher cap rather than splitting in two; an estate that wanted two hundred explicit projects is refused at admission and declares folders instead; what bounds an install above the default is the pod, not the reconcile (§11). The set is
  filled in a fixed order so the cap binds the same way on every run: the management project, then
  explicit projects sorted by ID, then the phase 3 selectors' projects sorted by ID, then
  containers sorted by ID; a container that does not fit is skipped and the next one is still tried (its members are carried `over-cap` and count against a later container only when that container would list them),
  and the members of a frozen container carry the container's outcome for the run (§4), never the `ok` they may have read last hour. An explicit project beyond the cap (100 by default) stays in the set and reads
  `over-cap` as its project outcome (§4: profiles kept, CREATE skipped); a container whose members would cross the cap reads `over-cap` as its container outcome: its members are carried forward reading `over-cap` and get no CREATE, as under §4's freeze, but because the lookup itself succeeded and the run
  holds the full member list, `over-cap` does not hold back §7's prune the way a failed lookup
  does. Nothing is truncated silently and the snapshot
  stays deterministic. Decided 2026-09-21 as two fixed caps of 100; the resolved-set cap became a declared value on 2026-09-23, when the estate on #1354 turned out to be twice the fixed number.
- **`exclude.clusters` names one cluster, not one name.** Entries are the triple of `projectId`,
  `location`, and `clusterName` that compose a GKE cluster's resource name, because cluster names
  are unique only within a project and location; `prod` and `cluster-1` recur across a folder, and
  an exclusion prunes. `RECONCILE_EXCLUDE` is project-blind today: `cluster_agent_reconcile.py`
  compares the bare name against every stamped profile on the PVC (`:266`, `:296`), so a
  hand-onboarded cross-project namesake is already pruned by it. That is today's behaviour, not a
  hypothetical, and it is what the triple replaces. The variable keeps that project-blind meaning
  for one release, and nothing an operator relies on today is dropped by adding a scope: the script
  applies the union of the file's `exclude.clusters` and the variable's bare names for that
  release, logs every exclusion that came from the variable so the operator can move it to the
  triple, and the variable is then removed. This matters because the security page tells an operator on a
  `custom` role set to exclude the management cluster by that variable; a scope that silently
  ended the exclusion would recreate the one profile they were told to prevent. The places that
  name the variable as the opt-out (§8) change with it.
- **A declared Shared VPC host is a Compute-only target for the networking audit.** Decided
  2026-11-30 (#2587). The `fleet_scope` tool hands each `sharedVpcHosts` entry that is not
  swept, unread or excluded to the collectors as `--scope-network-hosts`, beside a sweep only.
  The networking audit runs its project-level checks there on Compute reads, so the host's
  firewall rules meet the service projects' instances, with the `roles/compute.viewer` the
  host already holds; its cluster check is not applicable there, and its subnets are
  swept against the use of the service projects in the sweep: one attached but outside it, or
  unread, makes the count a floor that the subnet's `limitations` names, not a clean verdict. A run narrowed to one project reads no host. The stockout collector counts the hosts in the declared scope when it splits a shared reservation's consumers (#2588); the other collectors accept the flag and ignore it. A cluster on a host the
  scope does not declare gets a `limitations` line naming the host, and nothing reads the host:
  reading outside the declaration is what the boundary forbids.
- **`exclude.clusters` bounds fleet answers and the per-cluster audits, not only the roster.** Decided 2026-10-15
  (#3081). An excluded cluster gets no Cluster Agent. The platform MCP server's `fleet_scope` tool
  lists it under `excluded_clusters` and hands the collectors `--scope-exclude-clusters`, which
  drop it from their listing before reading anything. It is not a coverage gap, because the
  operator left it out on purpose. The onboarding sweep card names it so Step 3 does not audit it
  by hand, and the Platform Agent's fan-out gives it no card. Among what still covers it is the
  daily upgrade-readiness watch (#3026): it runs the report with `--project` flags and no
  exclusion, so its report covers excluded clusters on purpose. The same report script run by the
  agent gets the exclusion with `fleet_scope`'s arguments and leaves them out. The networking audit still counts its subnet usage (its pods hold real IPs) and the GCE audit
  still lists its node VMs. Output from the third-party `gke` MCP server's `list_clusters` is not filtered.
  Per-tool result filtering would belong in a brokered MCP relay (#2940).
- **Resolution is deterministic.** The resolved project set is sorted by ID before it is written
  anywhere (listing follows the fill order above), so two runs against an unchanged fleet produce byte-identical snapshots (§5) and an
  unchanged roster.
- **Two further selectors, `sharedVpcHosts` and `metricsScopes`.** Teams group projects by Shared
  VPC as often as by folder, and "every service project attached to host `H`" is answerable from
  the Compute API; a Monitoring Metrics Scope's monitored-project list answers the same question
  for teams that group by observability. Both come after folders because neither is a Resource
  Manager container: IAM cannot be granted on a VPC or a Metrics Scope, so §6's inheritance
  argument does not apply and every project they reach needs its own binding. They resolve to explicit projects, which then take the phase 1 path for IAM and creation; the lookup itself is a runtime lookup like a container's, so one that fails freezes the selector's members and the prune under §4's rule, and its outcome sits in the snapshot's `containers` array (§5). §10 places them.

## 4. Resolution

Resolution turns the declared scope into a set of `(project, cluster, location)` tuples, plus a
per-project outcome. It runs inside the existing reconcile job under the agent's identity, through
the credential broker, because the operator deliberately holds no GCP credential. The reconcile and the scope
publisher are the two processes in the install that talk to GCP on a schedule.

The scope publisher is the second scheduled caller. The operator
starts it as a Job every 15 minutes, and soon after the membership fields of `spec.scope` change,
for any scope (#7106): with explicit projects alone or no scope block it only lists the clusters
of the management project and the explicit projects. It resolves the declared members through the broker's `scope` role, under a ServiceAccount of its own, and writes them
to the `<name>-resolved-scope` ConfigMap, which the A2A gateway reads before it admits a target
that `spec.scope.projects` does not list. The broker confers that role only where the chart
renders the gateway pod admission policy. The operator still holds no GCP credential.

**Explicit projects** are listed once per project. Since #3703 this is the GKE API's
`projects.locations.clusters` list (`v1/projects/<P>/locations/-/clusters`), read through the
broker's Cloud API relay, with
`gcloud container clusters list --project <P> --format=value(name,location)` as the fallback
when the relay cannot be used. PRUNE's describes take the same path, through the relay's get route.

**Folders and organisations** use Cloud Asset Inventory rather than walking the tree:

```bash
gcloud asset search-all-resources \
  --scope=folders/123456789012 \
  --asset-types=container.googleapis.com/Cluster \
  --format='json(name,location)'
```

One call returns every cluster under the container, including in projects created since the last
run, and needs `roles/cloudasset.viewer` on the container plus the Cloud Asset API enabled in the
host project only. The project ID is the segment after `projects/` in the asset `name`, and the location is the
`location` field, not the path segment: regional clusters render as
`//container.googleapis.com/projects/<ID>/locations/<L>/clusters/<C>` and zonal ones as
`.../projects/<ID>/zones/<Z>/clusters/<C>` (both measured), so a parser written to one shape drops
the other with the container still reading `ok`. The ID is not read from the
`project` field: that field carries the project _number_ (`projects/757207957170`, measured against
`bhoekstra-gkedemos`), and a cluster keyed by number would get a second profile beside the one its
explicit project ID produces, and would never match an `exclude.projects` entry. Everything
downstream keys on the ID.

Cloud Asset Inventory is the only resolver this design builds (decided 2026-09-21). The composition already owns
host-project API enablement (`google_project_service.required` in
`terraform/examples/full-install/main.tf`), and `cloudasset.googleapis.com` joins that list when a
folder or organisation is declared and not otherwise: an install that names explicit projects only
never calls the Asset API, and must not fail under an organisation policy that forbids it. Where a
container is declared, the installer preflights before the apply that the API is enabled in the
host project or that no enforced organisation policy forbids it (read through gcloud's active
account, whose answer does not depend on who asks) and that the identity Terraform applies with,
read the way the google provider reads its credentials, can set IAM policy on the container; the
agent's own `roles/cloudasset.viewer` is bound by the apply that follows. A policy that forbids the API is reported by name (§6, §10). A Resource Manager walk (`projects list` per folder, recursing into every
sub-folder) was considered and dropped from this design: it is one call per folder plus one per
project, needs `resourcemanager.folders.list` and `resourcemanager.projects.list` at the
container on top of the viewer roles, and `parent.id` matches the immediate parent only, so a
walk that stops early misses every project in a sub-folder silently. That full recursive walk is
the fallback for an installation whose policy forbids the Asset API, filed and built when such an
installation appears rather than ahead of one; the snapshot's `resolver` field (§5) exists so the
two can be told apart.

The discovery verb was absent from the broker's read allowlist until phase 2: `GCLOUD_READ_COMMANDS` in `command_policy.py` admitted `container clusters list` and `projects list` but no `asset` command. This is the class of gap #1126 describes: a discovery read the leaf reads depend on,
refused fail-closed with no signal. Phase 2 added `("asset", "search-all-resources")` with the resolver that needs it, and `--scope` and `--asset-types` to `_GCLOUD_FLAGS_WITH_VALUE`: the broker refuses a
flag it does not know the arity of before it matches the command path, so a verb whose flags are
not listed is admitted and unreachable at once, which the set's own comment records as having
happened to `logging read`. Phase 3 added `("compute", "shared-vpc", "list-associated-resources")` and
`("beta", "monitoring", "metrics-scopes", "describe")` for the two selectors; neither needs a flag the table
did not already know.

**Every project gets an outcome, and no outcome is silent.** For an explicit project the outcome
comes from its `clusters list`. For a project reached through a container, Asset Inventory has
listed its clusters without any per-project call, so the outcome starts as `ok` and is revised by
the two per-cluster calls the run already makes: a 403 from CREATE's `get-credentials` or from
PRUNE's `describe` for any cluster in the project sets the project to `denied` (an IAM deny policy
on a member project blocks the inherited grant without hiding the cluster from the asset index).
PRUNE is the one that matters in the steady state, because CREATE runs only for clusters without a
profile, and a binding revoked after every profile exists would otherwise never be observed. The
`create_failed` and `skipped_error` buckets the script already keeps name the clusters. The
outcome is one of:

| Outcome        | Meaning                                                                             | Effect on profiles                     |
| -------------- | ----------------------------------------------------------------------------------- | -------------------------------------- |
| `ok`           | Listed; zero or more clusters returned                                              | CREATE runs for its clusters           |
| `denied`       | 403: the service account is not granted in this project                             | Existing profiles kept; CREATE skipped |
| `api-disabled` | `container.googleapis.com` is off in this project                                   | Existing profiles kept; CREATE skipped |
| `unreachable`  | Timeout, network, quota, or a `gcloud` error not classified                         | Existing profiles kept; CREATE skipped |
| `over-cap`     | Beyond the cap on the projects the run lists (§3; 100 by default); stays in the set | Existing profiles kept; CREATE skipped |

A container carries the same vocabulary with one shift in meaning: `api-disabled` on a container
is the Asset API rather than `container.googleapis.com`, and every container outcome other than
`ok` freezes the container's members, as the next paragraph says; an `over-cap` container has not
failed its lookup and freezes only its members.

**Every container gets the same outcome, and a container whose lookup failed freezes its members
and the prune.** A folder or organisation whose resolution call failed (`denied`; `api-disabled`
on the Asset API, which the preflight catches at install time and this rule catches when a policy
lands afterwards; `unreachable`) has produced no project list, and "no projects" and "could not
list projects" must not read the same. For such a container the run carries its member projects
forward from the previous snapshot (on a first run there is none, so the container contributes no members until a lookup succeeds), writes each of them with the container's outcome for the run rather than the `ok` it read last hour, so that the table above holds for them (CREATE skipped) and the bootstrap gate's rule in §5, name every project whose outcome is not `ok`, reports them as not covered rather than as a complete roster, skips CREATE for them, and prunes nothing anywhere (§7). The rule is about a lookup that failed, not about Resource Manager: the phase 3 `sharedVpcHosts` and `metricsScopes` selectors (§3) are not containers, but each is a runtime lookup that can fail the same way, so each appears in the snapshot's `containers` array under its `via` name with the same outcome vocabulary, freezes its members on a failed lookup, and holds back the prune with the containers in §7's second condition. Without this rule one failed folder lookup would make every project beneath it "out of
scope" and §7's prune would delete every profile under the folder in a single tick, which is the
one thing `cluster_agent_reconcile.py:11-15` exists to never do.

`denied` and `unreachable`, for projects and containers alike, are counted in the report the job
already prints (`report` at `cluster_agent_reconcile.py:228-236`). The report already carries one
bit of this kind, `create_pass_ran`, and the bootstrap gate already acts on it: it runs the script
with `--require-create-pass`, treats a non-zero exit as "roster not reconciled", and retries up to
a ceiling. Per-project outcomes extend that from one bit for the whole run to one per project, so
the gate can hand the sweep a roster that is partial in a named way rather than a roster it can
only call reconciled or not. This is the lesson of #566: a project the agent was told to manage and
cannot list is a finding, and folding it into an empty list turns a permission gap into a clean
fleet.

## 5. Where the resolved membership lives

The `PlatformAgent` resource carries the declaration only. The resolved set lives with the
profiles, on the data PVC, in a snapshot the reconcile run rewrites every hour:

```json
{
  "resolvedAt": "2026-09-03T14:11:07Z",
  "present": true,
  "readable": true,
  "boundary": true,
  "declared": { "projects": [...], "folders": [...], "organizations": [...], "sharedVpcHosts": [...], "metricsScopes": [...], "exclude": {...} },
  "maxProjects": 100,
  "resolver": "asset-inventory",
  "ignoredExcludes": [{ "project": "ops-mgmt", "pattern": "ops-*" }],
  "excludedProjects": ["legacy"],
  "numbers": { "111222333444": "team-a" },
  "containers": [
    { "id": "folders/123456789012", "outcome": "ok", "projects": 3 }
  ],
  "projects": [
    { "id": "ops-mgmt", "via": ["management"], "outcome": "ok", "state": "in-scope", "clusters": 1 },
    { "id": "payments-prod", "via": ["folders/123456789012"], "outcome": "ok", "state": "in-scope", "clusters": 4 },
    { "id": "payments-staging", "via": ["explicit"], "outcome": "denied", "state": "in-scope", "clusters": null },
    { "id": "payments-legacy", "via": [], "outcome": "ok", "state": "retiring", "clusters": 1 }
  ],
  "unmanaged": [
    { "profile": "cluster-shared-tools-ci-us-east1", "project": "shared-tools", "reason": "never in scope" }
  ],
  "profiles": {
    "cluster-ops-mgmt-kube-agents-us-central1": "ops-mgmt",
    "cluster-payments-legacy-api-us-east1": "payments-legacy",
    "cluster-shared-tools-ci-us-east1": "shared-tools"
  }
}
```

`present` is whether the CR carried a `spec.scope` block this run: a present block with empty lists is the host-only boundary, which the audits' `fleet_scope` tool reads as a declared scope, and an absent block declares nothing. `boundary` is the reconcile's own answer to whether a declaration is in force: the block was read this run, or the render could not be read and the last run that could had one; it is false for a readable render with no block (an operator who removed the scope) and for an install that never declared one, whatever lists the reconcile still carries. The `fleet_scope` tool keys on `boundary` first; a snapshot from before it is read by its lists. With no snapshot that answers, the tool reads the operator's render: a present block is the management project alone (nothing, when the pod knows the host by number only) and a run that is partial by construction (a fixed unresolved row, plus every project the render names), until the next tick writes the resolved set; a named render the tool cannot read is an error answer, never "no scope". On a readable tick the tool also reads `containers`: a folder, organisation or selector lookup recorded with any outcome but `ok` makes the sweep partial by construction, since the members the lookup never returned have no rows. The operator also sets `KUBEAGENTS_SCOPE_DECLARED` on the shell sandbox container from the same fact, so a collector run there without the tool's `collector_args` reports that and lists nothing, rather than sweeping every project the identity can see. An AgentProfile worker pod carries the same variable as `profile-task`: a profile task's scope is the project its task names and the pod has no `fleet_scope` tool, so a collector run there that names no project (no scope flags, no `--project` or `--project-id`) refuses, naming those flags, and lists nothing, while a run naming its one project runs it as given, since the broker's task confinement, not the collector, holds it to the task's project; a collector from before that value reads it as unset. The composition always passes the block, so every installer-made install declares a scope and its audits sweep the host project alone until `SCOPE_PROJECTS` names more; a role granted by hand no longer widens them, as it did while the audits listed every visible project. `maxProjects` is the resolved-set cap the run listed under, `spec.scope.maxProjects` or its default (§3), so a reader of an `over-cap` outcome sees the number it crossed. `resolver` names how containers were resolved: `explicit` when no container is declared, which is
the only value phase 1 writes, `asset-inventory` once a folder or organisation is, and a fallback resolver,
if one is ever built, names itself here. It says nothing about the other selectors: each project's
`via` carries its source, and the phase 3 selectors record theirs there (§10). The management project's `via` is `["management"]`; an explicit project's is `["explicit"]`;
a project a container produced names the container. `containers` lists every selector the run resolved at runtime, with its outcome and member count: the declared folders and organisations, and each `sharedVpcHosts/<host>` and `metricsScopes/<scope>` entry under its `via` name, so that a failed lookup of any of them is visible where the freeze rule (§4) and §7's second condition read it. `excludedProjects` lists the explicit projects an `exclude.projects` entry dropped this run, by id or by the number a Metrics Scope named them by, so the `fleet_scope` tool skips them rather than carrying a declared project with no row as unresolved; a carried tick repeats the last readable tick's list. `ignoredExcludes` records the first `exclude.projects` entry that matched the management project and was not applied (§3), with the project and the pattern, so an
exclusion the run declined to honour is visible in the snapshot rather than only in a log line.
`profiles` maps every profile on the volume to its project as the run read it, or as the last run
that could read it did: a profile whose `cluster_identity` cannot be read this run is attributed
through this map, so a `retiring` project whose remaining profile is unreadable stays `retiring`
rather than leaving the snapshot and reading as never in scope once the identity is readable again.

A row named through a Metrics Scope also carries `number`, the project number the Monitoring API returned it under, and every later row for the project keeps it, explicit, management, container and `retiring` rows included, so a later run whose naming call is refused can still report the project under its ID (§10 step 3). `numbers` keeps every number-to-ID pair the naming pass has returned while a selector still reports the number, so the pair outlives the project's row: a project an `exclude.projects` number names has no row, and without the pair a run whose naming call is cut would tie nothing to the ID and admit the project again on a route that names it by ID, creating profiles the next run retires. A number no selector reports any more leaves the map unless an `exclude.projects` entry names it, since the entry is what still needs the tie (a row keeps its number only until the project's last profile is pruned, and an entry that lost its tie with the row would admit the project again and re-create the profiles it had just deleted); every pair is kept on a run whose selector lookup failed or whose declaration could not be read.

A project entry carries two fields that answer different questions. `outcome` (§4) says whether
the run could read the project this tick. `state` says what the declaration wants: `in-scope` for
a project the current scope resolves, `retiring` for one the scope has dropped and whose profiles
§7 is still removing. `unmanaged` is a separate list, per profile rather than per project, of
profiles on the PVC whose project the scope never produced.

Today the roster is the set of profiles under `$HERMES_HOME/profiles/` that finished
scaffolding and carry a cluster identity, read by the bootstrap gate
(`agents/chat/scripts/bootstrap_scan_gate.py`) through `cluster_agent_profile.list_profiles()`,
`profile_scaffold.is_scaffolded()`, `cluster_agent_reconcile.SCAFFOLD_ARTIFACTS` and
`read_cluster_identity()` (`cluster_agents()`).
The gate keeps reading that; the snapshot sits beside it as `$HERMES_HOME/fleet_scope.json` and,
when the scope holds more than one project, the gate's instructions to the sweep worker name any
project whose outcome is not `ok`, so a partial roster is reported as partial rather than audited
as complete.

The operator renders `spec.scope` to the pod the way it renders other agent configuration, as a
mounted file rather than an environment variable: the lists are unbounded and the CRD already
carries `spec.deployment.env` (`common_types.go:368-372`) only as a generic passthrough. The
rendered file's hash joins the ConfigMap hash that rolls the agent workload, so editing the scope
takes effect at the next pod start and the next reconcile tick, whichever is later.

The A2A gateway also needs the membership, to check a delegated task's
target cluster before it mints a grant, and it cannot read this volume. The design adds a
separate publisher for it. `scope_publisher.py` ships in the agent image: it runs the reconcile's
own lookups, exclusion rules and cap with a runner that sends each gcloud command to the
credential broker, probes each container and selector member with `container clusters list`, and
merge-patches the result into the `<name>-resolved-scope` ConfigMap as one compact JSON document.
The document holds the schema version, `resolvedAt` (the last run in which at least one source
lookup answered), a `memberHash` of the declaration's membership fields (so a reader can tell a
document resolved for an older declaration), a `state` (`ok`; `too-large` past 900 KiB; `error`
when the declaration cannot be read, or when every source lookup failed and no earlier run
resolved), the members an `exclude.projects` entry dropped, and one row per container or selector
member with its `via`, its probe `outcome`, and `confirmedAt`, the last run in which a source
listed it and its probe answered `ok`. Explicit projects and the management project have no rows.
A failed source carries its members' rows forward with their outcome and `confirmedAt`, and two
fields the gateway does not read carry the rest of what the reconcile's own snapshot carries: the
number-to-ID memo and the members counted against the cap that have no row. A third field,
`clusters` (added 11/11, #5621), keeps what each member's probe listed,
`{"<project>": {"at": <when>, "clusters": [[location, name], ...], "complete": <bool>, "missingLocations"?: [location, ...]}}`. Its readers are the agent's
helper scripts (`fleet_scope_targets.list_scope_clusters`;
[`scheduling-on-profiles.md`](scheduling-on-profiles.md), section 8) and the A2A gateway's
`scopeClusters` page for a delegating profile task
([`spec-a2a-payloads.md`](spec-a2a-payloads.md), "Scope clusters"), which reads unknown when the
map is absent. The gateway admits targets on the rows alone, never on this map. It also covers
the management project and the explicit projects the reconcile keeps (not excluded, not over the
cap): the publisher lists those after every member probe, for the map alone, and they still get
no row. Since #10388 each entry also says whether its listing was complete:
`"complete": true`, or `"complete": false` with `"missingLocations"`, the sorted locations a
`clusters list` that exited 0 said did not respond; the clusters it did list are published all
the same. The publisher lists through `rec._list_project`, gcloud through the broker's
`/v1/exec`, and reads that from gcloud's "did not respond" warning on stderr. The reconcile,
which lists through the broker's GKE relay first, reads the relay's `missingZones` too, and logs
the silent locations it creates nothing for. An entry with no
`complete`, as a publisher from before #10388 wrote it, is not known complete, and readers that
predate the field ignore it. A probe that fails keeps the previous entry, `at` and completeness
included, and never writes an empty list for a project it could not read. The `projects` rows don't change with it. The publisher
writes the map to its own ConfigMap, `<agent>-scope-clusters`, as gzip JSON under one `binaryData` key, before the document
(#9662), and since #10680 only there: the document carries no copy, so the map never counts toward its 900 KiB budget. The document
points to it with `clustersRef`: that object's name, the run's `resolvedAt`, and a sha256 of the gzip bytes. Readers (the gateway's
`scopeClusters` page and `fleet_scope_targets.list_scope_clusters` through an optional mount) use the listing when its bytes and
run match the pointer; otherwise they have none, and every member's clusters read as unread, never as no clusters. The two
ConfigMaps are separate volumes the kubelet refreshes apart, so just after a run the helpers' document and listing files can
be from different runs: on a digest mismatch the helpers read both again every 10 seconds for up to 90 before reading
unread (the Slack Home tab's snapshot, built inside a request, doesn't wait). A listing
over about 700 KiB of gzip (some 30,000 clusters at one per project), or that would inflate past the 16 MiB readers allow, is not written, and the document is marked `clustersListingOverflow` instead.
A listing whose write is refused is marked `clustersListingUnwritten`, with a fixed code (`forbidden`, `not-found` or `api-error`,
never the API's message) and the number of projects; the next run that writes clears it. The operator reads only the pointer and
those two marks, for its `ScopeClustersListed` condition (`Listed`, `False`/`ListingTooLarge`, `False`/`ListingNotWritten`), and
the gateway logs either mark once per document. A previous run's listings, which carry each project's last good probe forward, are
read back from the object the previous document pointed to.
For the web console's scope page on the gateway path (#10228), the document also carries three
optional keys, which every other reader ignores. `containers` lists each folder, organization,
Shared VPC host and selector the declaration names, with this run's outcome and member count, in
the reconcile's own shape. `boundary` says whether a scope block is declared; an `error` document
carries none, and neither does a `too-large` one (nor `containers`). `retiring` lists the member
projects that lost their row because the declaration no longer resolves them: their id, the
sources that last placed them, and `absentSince`. Only a member with a row can retire; an
explicit or management project, or a carried member, never had one. A project starts retiring on
the first clean run that no longer resolves it, whatever its outcome would have been (a member
over the cap has not left), and goes on the next clean run. A clean run has a scope block
declared, every source answered and every member placed; any other run starts nothing retiring
and drops nothing, so removing the whole block retires nothing, as in the reconcile. `absentSince`
is the first clean run that found the project gone, which can be later than when it left, and
there is no hold for a lagging folder index, so a project moving between declared folders can
show as retiring for a run.
A retiring project is never a row. Readers admit on `projects` rows alone, and a row with a state
would read as admissible to every reader that predates the state, so an id is in one list or the
other, never both. `retiring` is display only: when the document would pass its budget it goes
first, before the `clusters` map, marked `retiringOmitted` with the count.
The operator applies that ConfigMap empty and owns it. The operator starts
it as a Job every 15 minutes, when the membership fields change, and at creation. The broker's
`scope` caller role admits only the lookups' five argv shapes, each on an argument the broker's
own copy of `scope.json` declares or an earlier lookup returned. The read-only
`container clusters list --project` shape also takes the management project, which the operator
renders on the broker as `CREDENTIAL_PROXY_SCOPE_MANAGEMENT_PROJECT` from `spec.harness.projectId`
and which no `exclude.projects` entry removes, and a project `scope.json` names in `projects` that
no `exclude.projects` entry matches, by the reconcile's own rule; no other shape takes them. The gateway checks a profile
task's target against the document, as described below. The reconcile and its snapshot do not change.

Whether the snapshot should also be lifted into `.status` is open (§11). It would make `kubectl get
platformagent -o yaml` answer "which projects does this install manage" without a pod exec, but the
pod has no channel to the operator today and building one for this alone is out of proportion.

The A2A gateway reads the scope publisher's `<name>-resolved-scope` ConfigMap (section 4) to
check a profile task's cluster target, with a `get` on that one name, and fails closed. It admits
a project that only a container or selector reaches only from a document of the current
`memberHash` and state `ok`, a row with outcome `ok`, and a `resolvedAt` and `confirmedAt` within
two publisher cycles (2 × (15 min + 300 s × ceil(maxProjects / 100))), a stamp more than a
minute in the future counting as stale. Explicit projects, the management project and
`exclude.clusters` keep their direct checks from `scope.json`.

## 6. IAM

`kube-agents-iam` gains a `scope` input mirroring `spec.scope`, and the full-install composition
generates it from the same `terraform.tfvars` the installer front doors already write. Grants
follow the selector type:

- **Host project.** Unchanged: `google_project_iam_member` for each role in `project_roles`.
- **Explicit project.** `google_project_iam_member` for each role in `scope_roles`, in that
  project.
- **Folder.** `google_folder_iam_member` for each role in `scope_roles`, plus
  `roles/cloudasset.viewer`, on the folder.
- **Organisation.** `google_organization_iam_member`, same roles, on the organisation.
- **Shared VPC host and Metrics Scope selectors (phase 3).** Resolved at plan time and bound as
  explicit projects; nothing is inherited through either. The resolution is a module of its own,
  `terraform/modules/kube-agents-scope-resolver`, which the composition calls beside
  `kube-agents-iam` and whose `members` output is that module's `scope_selector_members` input:
  three `data "http"` reads, the Compute API's `getXpnResources`, the Monitoring API's
  `metricsScopes.get` and Resource Manager to name each monitored project, made with the google
  provider's own access token so they are answered for the identity that applies. Not inside
  `kube-agents-iam`, because the composition calls that module with a module-level `depends_on`
  (the Workload Identity pool before its binding), which defers every data source in it to apply
  time whenever a target has a planned change, a first install above all, and a `for_each` keyed
  on a deferred read fails the plan as unknown; `kube-agents-iam` refuses a declared selector with
  no entry in the input instead. The Metrics Scope's scoping project is bound with `scope_roles`
  too, and a Shared VPC host not otherwise in scope with `roles/compute.viewer` alone, even when an
  exclude entry names them, because the reconcile's lookups read them (`compute.projects.get` in
  the host; `resourcemanager.projects.get` and `.list` in the scoping project, which both managing
  roles carry) and an unbound one would read `denied` every tick and freeze the selector (the
  networking audit also reads a host's Compute objects with that role); the plan
  is refused when the intersection lacks `roles/compute.viewer` beside a host. A read that fails
  fails the plan, with the selector and the API's answer in the error, before anything is applied,
  which is why the installer runs no preflight for the selectors' reads: a container's failure
  lands inside the apply, a failed read in the plan with nothing changed. The bindings are the
  explicit projects' case, a project the applying identity cannot set IAM policy in failing inside
  the apply, and a `testIamPermissions` probe over the resolved set is a follow-up for both. An `exclude.projects` entry that names a resolved member exactly (by
  ID for a Shared VPC service project, or by the number the Monitoring API returned for a
  monitored project) keeps it out of the bindings, the one place an exclusion reaches IAM, because
  a selector's member has no list to be dropped from; a monitored project excluded by ID keeps its
  grant, because the reconcile names every monitored project with the agent's credentials before it
  can match the entry and an unnamed member holds the scope prune; a project that is not a Shared
  VPC host resolves to no members, as at runtime.

`scope_roles` is a fixed allowlist of read roles intersected with `project_roles`, never
`project_roles` itself, and it is what every grant outside the host project carries, whether the
project was named or reached through a container. The allowlist is `container.clusterViewer`,
`container.viewer`, `compute.viewer`, `monitoring.viewer`, `logging.viewer`, `gkehub.viewer`,
`recommender.viewer` and `iam.securityReviewer`: the read roles in the list the composition binds, `local.read_only_roles`
in `terraform/examples/full-install/main.tf`, which the module default (`variable "project_roles"`
in `terraform/modules/kube-agents-iam/variables.tf`) mirrors. The intersection matters on the
`custom` permission set, where the operator names `project_roles` outright: a list that carries
`roles/container.admin` for the host project must not carry it to another project, where
`container.clusters.impersonate` would apply to every cluster, and a
quota-consuming role such as `roles/serviceusage.serviceUsageConsumer` must not consume quota in
projects the agent only reads. Widening `project_roles` widens the host project alone; widening
what the scope carries is an edit to the allowlist, in one file, on purpose. The module refuses the
plan when `scope.projects`, `scope.folders`, `scope.organizations`, `scope.shared_vpc_hosts` or `scope.metrics_scopes` is non-empty and the intersection carries neither
`roles/container.clusterViewer` nor `roles/container.viewer`, the two allowlist roles that carry
`container.clusters.get` as well as `container.clusters.list`: `roles/iam.securityReviewer` lists
but cannot get, so a project bound with it alone would read `ok` and fail every profile create.

The default roles outside the allowlist are outside it by design, and so is any role a later
change adds to the default list that is not a read role. `roles/cloudtrace.user` is the case in
point: Google's Trace User role carries create, delete and update on analysis-report tasks and
trace scopes beside `traces.get` and `traces.list`, no predefined Trace role grants the two reads
alone, and the observability helpers that need the reads look at the host project's own traces
through the broker's `GET`-only relay, so the role is bound at home and nowhere else (a token minted
on the annotated ServiceAccount itself, which the gateway Pod and an `AgentPlugin` can do, carries
its console permissions in the host project with every other role on the identity).
`roles/iam.serviceAccountUser` is
`iam.serviceAccounts.actAs`, held so the agent can run jobs as service accounts in its own project;
inherited across a folder it would let the one agent identity act as every service account in every
project beneath, including ones created tomorrow. `roles/mcp.toolUser` lets the agent call the GKE
MCP server; whether that check runs in the host project or in the project a call targets is not
measured here, so it stays host-only until it is (§11).

Inheritance is the point of offering containers at all. A folder-level binding reaches every
project beneath it, including one created tomorrow, so onboarding a new project under a declared
folder is zero-touch for discovery and IAM: it appears at the next hourly reconcile with no change to the CR, the tfvars, or the IAM. With the pool armed (below), its account arrives with the next apply, and its clusters are refused by the broker until then. The plan-time listing is one answer from the same eventually consistent index, and unlike the reconcile's rule below it has no grace, since a plan carries no state to grace with: a project the index leaves out on one plan loses its pool account on that apply and gets a new one, under a new unique ID, on the next; the resolver warns when a container answers no member at all, and a project pinned in `scope.projects` does not depend on the index. That is the answer to "maintaining the list over time": the list is a container, and
GCP maintains it.

The same inheritance widens the blast radius of the one service account that holds these roles,
which §9 takes up.

Prerequisites the design has to state and the installer has to preflight:

- The identity running Terraform needs `resourcemanager.folders.setIamPolicy` on each folder, or `resourcemanager.organizations.setIamPolicy` for an organisation; with the pool armed it also lists the container's projects at plan time, which needs `cloudasset.googleapis.com` searchable in the management project (`install.sh` enables it before the plan) and `roles/cloudasset.viewer` on the container for that identity too; the installer's container preflight probes that permission beside `setIamPolicy` while the pool is armed, and the plan refuses the read itself if the grant arrives late. Before phase 2 it needed only
  project-level IAM admin. The installer's preflight reports which containers it cannot bind rather
  than failing on the first, and makes the IAM probe as the credentials Terraform applies with, read
  the way the google provider reads them, rather than as gcloud's active account.
- The identity running Terraform needs `logging.sinks.create`, `resourcemanager.projects.get` and
  the Service Usage call that mints the Logging service agent in each project the declaration
  lists, for the drift audit-log sink the apply creates there (step 4; the `drift-pubsub` module's
  README). The installer's preflight probes the first in each `SCOPE_PROJECTS` entry the sinks
  will cover, beside the container probe and as the same identity, and refuses the apply naming
  the project, the role and the `drift_pubsub_source_exclude_projects` lever, or warns when the
  install's state already holds that project's sink, since an apply that leaves it as it is needs
  only `logging.sinks.get` while one that changes, recreates or removes it still fails there; the
  other two, and a
  selector's members, are left to the plan or the apply, as the module's README sets out.
- A project in scope with `container.googleapis.com` disabled reads `api-disabled` (§4: its
  profiles kept, CREATE skipped); Terraform must not enable the API in other people's projects.
- For a Shared VPC host or a Metrics Scope, the identity running Terraform needs
  `compute.projects.get` on each host, to read the Metrics Scope in its scoping project with
  `monitoring.googleapis.com` enabled there, `resourcemanager.projects.get` on each monitored
  project, and `setIamPolicy` in every project resolved. No shell preflight probes them: a read
  the identity cannot make fails the plan itself, before anything is applied, and a binding it
  cannot make fails inside the apply exactly as an explicit project's does (the phase 3 bullet
  above says why). The reads name the management project as their consumer project, so they use
  its `cloudresourcemanager` and `monitoring` APIs for a Metrics Scope and its `compute` API for a
  Shared VPC host, whichever credential type applies; the composition enables those in the apply,
  per selector, so `install.sh` enables whichever the declared selectors read is off before an
  apply that carries one (nothing on an existing install, where they are on), the one
  out-of-Terraform step the selectors add; its dry run skips the plan while one is off; and the
  resolver's refusal names that project when the API's answer says the API is off, and the
  `serviceusage.services.use` the identity lacks there when it says the consumer project refused
  it. The resolved-set cap (`spec.scope.maxProjects`, 100 by default) is on the whole set, so the plan counts what it can of it as the
  reconcile does, the management project, the explicit projects and every selector's members once
  each less an exact exclude entry (by ID on either side, by number on the selector's as well; a project both explicit and excluded by its number alone stays counted, since the plan does not name a number the exclusion keeps it from reading, and is dropped from `projects` instead), and refuses a declaration past it while a selector is declared or the cap is below its default: the members past the cap
  would read `over-cap` with nothing created, so their bindings would be reach the agent never
  uses. Without a selector and at the default cap the count is `projects` and the management project, which the CRD's list cap bounds and the plan admitted before, so such a declaration is not refused for it; a cap declared below the default is held with or without one. A single selector past the cap is refused at its read, before the naming reads.
- When a folder or organisation is declared, `cloudasset.googleapis.com` has to be enableable in
  the host project. The preflight checks, before the apply that then binds the agent's
  `roles/cloudasset.viewer` on each container, that the API is enabled already or that no enforced
  organisation policy forbids it, and names the policy rather than failing inside
  `google_project_service`; whether the applying identity holds `serviceusage.services.enable` is
  left to the apply. An install that declares only explicit projects skips this check and never
  enables the API (§4).
- `project_roles` stays the list bound in the host project, and the mirror between it and
  `read_only_roles` that `tests/test_scoped_sa_pool_iam.py` checks is unchanged. The `scope_roles`
  allowlist lives beside it with a test that every entry is also in the default `project_roles`,
  so the allowlist cannot name a role the agent does not otherwise hold.

Uninstall revokes what install granted: `terraform destroy` removes the bindings because Terraform
owns them, which is the property #588 lost when its revocation lived in a bash function.

**The scoped service account pool moves to per-project accounts.** Decided 2026-09-23, implemented since. When this was decided the pool was keyed on the cluster (`scoped_pool.tf`, one account per `{project_id, location, cluster_name}` row, hand-listed in `spec.security.scopedServiceAccounts` under a cap of 100), and the broker refused a request for a cluster with no member rather than widening. At one cluster per project that cap is the ceiling on the fleet, and a hand-maintained list of 200 rows duplicates what resolution already found. The pool therefore becomes one account per project in the resolved set: Terraform derives the members from the same `scope` input that binds `scope_roles`, without reading the runtime snapshot, so an explicit project gets its account when it gets its grant, and a folder's or organisation's members are listed at plan time, with the same Asset Inventory search the reconcile runs, and get theirs on that apply: pool membership under a container lags to the next `upgrade.sh`, as §10 step 3 says of the phase 3 selectors, while the container-level grant and discovery stay zero-touch, so a project created under the folder between applies is discovered and gets its profile, and every kubectl for it is refused until the next apply adds its account. The broker's mapping key becomes the project, the mapping the operator renders becomes one row per project (`projectId`, `serviceAccountEmail`) in place of the per-cluster triple, and the refusal rule is unchanged, a request for a cluster in a project with no account is refused, not served on the ambient credential. The blast radius of a compromised sandbox becomes the project rather than the cluster: two clusters in one project share an account. The design accepts that because the project is the IAM unit the declaration is written in and the unit the customer's estate is cut in. Arming stays a separate, explicit switch, off by default and independent of the scope: `spec.security.scopedServiceAccountPool.enabled` on the CR and `scoped_pool_enabled` in the composition (the follow-up settles the spelling), so declaring `projects` on its own arms nothing, the mode is read from that field and from the broker's `CREDENTIAL_PROXY_SCOPED_SA_POOL` as today, and the pool is turned off without touching the scope; the hand-listed `spec.security.scopedServiceAccounts` rows give way to the derived mapping. The move is a follow-up to phase 2, before `organizations` is offered in a release (§9). Implemented, with two readings settled: the CR spelling is `spec.security.scopedServiceAccountPool` with `enabled` (false by default; a CEL rule refuses `enabled` beside an empty list, since the broker refuses to start on one) and `serviceAccounts` rows of `projectId` and `serviceAccountEmail`; and the plan-time listing of a folder's or organisation's members followed in its own change: while the pool is armed, the `kube-agents-scope-resolver` module makes one Cloud Asset Inventory search per declared container, with the provider's own token, and the members it names get pool accounts and nothing else (no per-project binding, no place in the resolved-set cap), less an exact `exclude.projects` entry; a second page of the answer refuses the plan, as a Shared VPC host's does. One bound the move adds: the accounts are created in the host project, whose service-account quota is 100 by default, so an estate above that raises the quota first and `scoped_pool_max_accounts` with it, and the module refuses a plan whose derived set exceeds the declared bound rather than failing partway through the apply.

## 7. The onboarding lifecycle

**Adding a project.** Under a declared folder or organisation: nothing to do; it is discovered at
the next tick. As an explicit project: add it to `SCOPE_PROJECTS` in `install.env` (a hand-driven
composition edits `scope.projects` in its tfvars) and run `upgrade.sh --upgrade-mode=full`, which
binds the IAM and renders the CR from the same value (a hand-applied CR is
edited separately, and §11 says why that split is the weak point). The binding then exists before
the reconcile tries the list, and the project's
outcome goes from `denied` to `ok` at the following tick. The order matters and the snapshot shows
it: a project added to the CR before Terraform has run reads `denied`, which is correct and visible,
not an error to suppress.

**Removing a project from scope.** Its clusters' profiles are pruned the way `RECONCILE_EXCLUDE`
prunes a cluster today, on the strength of the declaration rather than of a cloud error. The rule
has three conditions, all required: the project is absent from this run's resolved set (§3),
because no selector produced it or because an `exclude.projects` entry removed it -- a project in
the set is present in the snapshot with whatever outcome it read, `ok` or not, and is never pruned
by this rule; every selector the run resolves at runtime, the declared containers and the phase 3 shared-VPC-host and metrics-scope lookups alike, resolved this run, `ok` or `over-cap` (§4), no project of any kind came back `unreachable`, the management project itself resolved and listed its own clusters, and the declaration file was read, so that the absence is the declaration speaking and not a failed lookup; and the project was present in the previous snapshot's `projects` array, as `in-scope` or
`retiring`, so that removal is a transition the scope made and not a state it merely finds. A CR that carries no `scope` block at all declares nothing: the run lists the management project alone, keeps the last recorded declaration's exclusions, carries its projects forward as in scope, and marks nothing newly `retiring`; a project an earlier present block already marked `retiring`, or a management project whose identity changed, is still pruned on a clean no-block run, because that mark came from a real declaration. The management project stays the default on a no-block run and on a present block with empty lists (decided 2026-11-06, on a PoC report of two single-cluster installs that each adopted an out-of-region neighbour): a host-cluster-only default would change every existing install with an empty scope, so the operator surfaces the default instead, as the `ScopeUndeclared` condition on the CR, written from the event watcher's `cluster_up` series while no membership list names anything and a cluster in the management project other than `spec.harness`'s is registered (`docs/designs/usage-counters-producer.md`); the reconcile cannot write the CR itself. A block goes missing on its own when a CR write passes an older operator's webhook; dropping projects is done by emptying `projects` inside a present block. The rule therefore binds the renderer: once an install carries a scope value, the chart's `PlatformAgent` template emits `spec.scope` as a present block, empty lists included, rather than dropping the group the way its other optional groups are dropped when every value is empty, so that removing the last project from the tfvars and running `upgrade.sh` reads as the declaration that drops it and not as no declaration. The absent marker exists for CR writes the chart did not make. The prune takes two clean runs: the first clean run that finds a project absent writes it to the snapshot as `retiring`, and the next clean run that still finds it absent deletes its profiles, so a declaration edit has one clean run to be reverted before anything is removed. A run that is not clean neither marks nor counts: a project newly absent on it is carried forward as `in-scope` with the `via` it had, so a later freeze still finds the member, and one already `retiring` stays so. A management project that changes identity (`RECONCILE_PROJECT` re-pointed, or the metadata server naming another project) is marked `retiring` on the run the change is seen, once the new project has listed its own clusters, unless the declaration names the old one and no `exclude.projects` entry matches it; an answer from the gcloud config fallback that disagrees with the previous snapshot is treated as unresolved, not as a change. The third condition is what
protects profiles the scope never produced. The `manage-cluster` skill onboards a cluster with an
explicit `--project` today, and those profiles exist on installs that will upgrade into phase 1
with an empty scope; without it, the first tick would delete every one of them, which is the
deletion `cluster_agent_reconcile.py:11-15` exists to never do. A profile whose project is outside
the scope and was never in it is kept, verified by PRUNE against its own project as today, and
listed in the snapshot's `unmanaged` array (§5) so the operator can declare it or delete it. That is decision 3 of 2026-09-21 on #1354 as the design behaves: discovery never aborts over a stray profile; a project the scope dropped retires under the three conditions; a profile whose project was never in scope is kept and reported. The issue's wording, "pruned and recorded in the snapshot with the reason", holds for the dropped project and not for the never-in-scope one, which is recorded and kept. A project the rule has decided to retire is written to the snapshot with `state: retiring` and stays there, still
eligible for the prune, until every one of its profiles is gone; otherwise a delete that failed on
the one tick the third condition held would leave the profile `unmanaged` for good. A project that
became `denied` because a binding was revoked without editing the scope is not pruned; the
profiles stay, the outcome is reported, and an operator resolves it one way or the other.

**A project that disappears.** Deleted, or moved out from under a declared folder: the index stops
placing it under the container while the container itself still resolves `ok`. The reconcile does not
retire it on that reading alone, because the index lags a move by minutes and a run in that window
would otherwise retire a project that merely moved: the member is kept, with `absentSince` stamped on
its row, for a day (`INDEX_LAG_GRACE_SECONDS`), and only after that does it retire over the ordinary
two clean runs; the declaration speaking, an `exclude.projects` entry or the container removed from
the CR, retires it sooner, on the ordinary two runs. PRUNE's per-profile lookup in `<P>` (the relayed
`clusters.get`, or `describe --project=<P>` on the gcloud fallback) meanwhile returns a 403, because
the folder binding no longer covers it, which `_read_get` or `_cluster_exists` classifies as unknown
and keeps. Moved to a different declared folder: no change, because resolution
is by project; the `via` field records the new path and any placement clears the stamp, including a
placement during the lag by the folder the project left. Dropped from `projects`, or from a folder the same edit removes, in the edit that
declares the folder it moved into, a project is held the same day, since the index may not place it yet
and its previous route names no declared container to keep it by.

**Never on ambiguity.** The rule at `cluster_agent_reconcile.py:11-15` holds: auth, network, quota,
and unclassified errors leave profiles untouched.

## 8. Everything else that assumes one project

Discovery and IAM are the mechanism; these are the places that will read wrong once the mechanism
works. Each is listed with whether it blocks the first phase or follows it: `1` is phase 1 of §10,
`2` means after it, `docs` means the documents step, and `done` means `main` already carries the change; the column is not §10's step numbering.

| Where                                                                                                                                                                            | What it assumes                                                                                                                                                                                                                                                                                                                   | Phase |
| -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----- |
| `agents/platform/scripts/session_kv_server.py:1572`                                                                                                                              | `GCP_PROJECT_ID` was the project for every event's console links; the link now takes the event's project first, the env as fallback                                                                                                                                                                                               | done  |
| `agents/platform/scripts/platform_mcp_server.py:290-312`                                                                                                                         | `get_project_id()` reads one `project:` line from `USER.md` (the default project of `verify_gke_cluster` and `audit_log_searcher`); the server's `fleet_scope` tool now serves the resolved scope from the reconcile's snapshot, which the audits cannot read from the shell sandbox, so the audits no longer depend on that line | 1     |
| `agents/platform/skills/cluster-agent-lifecycle/SKILL.md`                                                                                                                        | Delegation needs `--project` from the requester; #953 asks for enumeration first                                                                                                                                                                                                                                                  | 1     |
| `k8s-operator/cmd/drift-detector`                                                                                                                                                | The `managedFields` join dropped every Cluster Agent profile whose cluster was outside `--project`; it now registers every profile, so a cross-project fleet's clusters are joined once their projects' records reach the subscription                                                                                            | done  |
| `terraform/modules/drift-pubsub`                                                                                                                                                 | One log sink in `var.project_id`; other projects' audit logs needed a sink each into the host topic, which `source_projects` now creates for every project the declaration lists (`scope_export_projects`: `scope.projects` and the selectors' members, never a container's Asset-Inventory members)                              | done  |
| Fleet-audit SOPs (the `gke-cost-*` skills take the project from their caller)                                                                                                    | Queried "the project" for quotas, recommendations, and IAM, then every project the identity could list; the SOPs now call the platform MCP server's `fleet_scope` tool first and pass its resolved set to the collectors (the `--scope-*` flags, cluster exclusions included), listing only on an install that declares none      | done  |
| `docs/site/src/content/docs/concepts/cluster-agents.md:24`                                                                                                                       | "sweeps the project"; now "sweeps every project in scope"                                                                                                                                                                                                                                                                         | done  |
| `docs/site/src/content/docs/reference/security-and-iam.md:80`                                                                                                                    | "reads Kubernetes objects in **every** cluster in the project" becomes "in every cluster in the scope"                                                                                                                                                                                                                            | done  |
| `docs/site/src/content/docs/reference/credential-isolation.md:205`                                                                                                               | Described the metadata lookup, with `RECONCILE_PROJECT` as its override, as how the script finds its one project; the page now says the override is pinned empty in the managed `.env`                                                                                                                                            | done  |
| `docs/site/src/content/docs/reference/security-and-iam.md:28`, `agents/platform/skills/manage-cluster/SKILL.md:41`, `agents/platform/skills/cluster-agent-lifecycle/SKILL.md:81` | Named `RECONCILE_EXCLUDE`, a bare cluster name matched project-blind, as the opt-out; each now names `spec.scope.exclude.clusters` with the variable as the one-release fallback                                                                                                                                                  | done  |
| `agents/platform/scripts/stall_watch.py`                                                                                                                                         | Listed one project's clusters (`STALL_WATCH_PROJECT`, else `GCP_PROJECT_ID`); it now also lists every project a Cluster Agent profile's identity names                                                                                                                                                                            | done  |
| `agents/platform/scripts/upgrade_readiness_watch.py`                                                                                                                             | Ran the readiness report script with a bare `--project` per project, which a scoped sandbox refuses; on a declared install it now hands the script the resolved scope (`--scope-projects`, `--scope-unread`, from `fleet_scope_targets`) beside each `--project`, read inside the scope and refused outside it                    | done  |

Event delivery from other projects is the largest of these. The event watcher watches through each
profile's kubeconfig and already labels every metric with `project` and `location`, so Kubernetes
events fan in as soon as profiles exist. Reaching a private cluster in another VPC needs the DNS
endpoint, which `create_profile()` already selects per cluster; that is why cross-project reach
works, not an assumption that breaks. Cloud audit-log drift,
which `drift-pubsub` exports through a log sink, is per project by construction, so the module
creates one sink per project the declaration lists, each in its project and routed into the
host topic (`source_projects`, fed from `scope_export_projects` and never from a container's
Asset-Inventory members, whose listing has no grace); a folder-level aggregated sink could cover
a container's members, and that is its own design.

## 9. The boundary changes, and what does not

The architecture documents move from "its one project" to "its declared scope":

- `01-vision-scope.md:75` and `:121`: cardinality becomes "1 per install, over a scope of one or more projects".
- `02-agent-personas.md:16`, `:31`, `:262`, `:280-282`, `:477`: the persona is scoped to the projects
  in `spec.scope`, and the containment sentence becomes "it cannot read or reach a project outside
  its declared scope".
- `03-security-model.md:114`, `:123`, and `:381`: the forbidden column and the containment sentence
  read "any project outside its scope".
- `06-api-and-data-contracts.md:82`: the `platform` tier's required scope field stays `projectId`,
  the management project, with the scope declaration optional beside it; its cardinality key is the
  install.

What does not change: read-only stays read-only. Every grant outside the host project carries the
`scope_roles` allowlist of §6 and nothing else; the non-viewer roles in `project_roles`
(`iam.serviceAccountUser`, `mcp.toolUser`, `cloudtrace.user`, and whatever a `custom` set adds)
stay in the host project, and nothing here grants a write anywhere. What does change is how much one credential can
read. The
agent's service account carries `roles/container.viewer`, which "lets an identity read Kubernetes
objects in every cluster in the project" (`kube-agents-iam/main.tf:30-31`); bound on a folder it
reads every cluster in every project beneath, and the `asset search-all-resources` allowlist entry
lets the agent, not only the reconcile job, search the container's asset index for GKE clusters, since the allowlist admits the verb for that one asset type at any scope, declared or not. Both are
reads, and both are wider than today. That is the argument for landing the scoped service
account pool's authority (`scoped_pool.tf`, currently granting nothing) before offering
`organizations` in a release: a per-project credential (§6) bounds what a compromised sandbox reads to
one project regardless of how wide discovery is. Until then the design recommends `projects` and
`folders` for a fleet an operator would be comfortable reading with one account, and documents
`organizations` as available but wide.

### A scope is one trust domain, by operator assertion

The widening above is about what a credential may read. The scope change also decides what
happens to what it has read, and the design's answer is that declaring a scope is the
operator asserting these projects may share findings.

Cross-project reach is not itself new: the broker never pinned a project (§2), the
`manage-cluster` skill takes `--project` today (§7), and §5's own snapshot example carries
a profile in another project. What the stock IAM grant did was make an operator arrange
each one deliberately. A scope makes reading across projects the supported default, and
the aggregation stage is where that lands — the sweep fans out per cluster, so each Cluster
Agent's context holds one, but the roll-up in the Platform Agent holds all of them and
nothing there keeps them apart. For the case this document motivates, one organisation and
several of its own projects, that is what the operator wants. For a scope drawn across
projects whose findings should not meet, it is not.

The check is one sentence: _every project in this scope may see every other project's
findings._ An install that cannot say yes wants two Platform Agents with disjoint scopes,
which is where §11's cardinality question also points — though disjointness is a
declaration too, and nothing prevents two installs from declaring overlapping scopes.

Nothing in `spec.scope` verifies any of this. The platform enforces the scope; the trust
boundary is the operator's claim that the scope is drawn where the trust is. Where those
diverge, the divergence is silent.

## 10. Implementation order

Each step is shippable alone and live-testable on a shared install by granting its service account
into a second project the tester controls.

1. **Explicit projects.** `spec.scope.projects` and `spec.scope.exclude` on the CRD; the operator renders the scope file on every install, empty and marked absent when the CR has no scope block, so that a block stripped by a CR write through an older operator's webhook reads as no declaration (management project alone, nothing retired) rather than as every project dropped, while an empty `projects` list in a present block is the declaration that drops projects; `cluster_agent_reconcile.py` iterates the list,
   applies the three-condition prune, and writes `fleet_scope.json` with per-project outcomes and
   `unmanaged` and `retiring` entries; `kube-agents-iam` binds `scope_roles` per explicit project; the chart's `PlatformAgent`
   template renders `spec.scope` as a present block, empty lists included, whenever the install
   carries the value (§7 says why an omitted block must not stand in for an emptied one); the
   bootstrap gate names non-`ok` projects; `session_kv_server.py` and `platform_mcp_server.py` read the
   project from the event or the profile identity rather than one environment value; the
   `RECONCILE_EXCLUDE` mentions §8 lists point at the new field. Phase 1 also carries the
   `MaxItems=100` caps on its lists, `over-cap` as a project outcome for an explicit project past
   the resolved-set cap, glob matching in `exclude.projects`, and `resolver` and `ignoredExcludes`
   in the snapshot (§3, §5). This is the smallest change that manages two projects from one install.
2. **Folders and organisations.** Asset Inventory resolution, its allowlist entry, and its two value flags;
   `cloudasset.googleapis.com` in the composition's API list, conditional on a declared container;
   container outcomes, the freeze rule and `over-cap` as a container outcome (§3); folder- and
   organisation-level bindings of `scope_roles` plus `roles/cloudasset.viewer`; the installer
   preflight for container IAM permissions and for the Asset API under organisation policy (§6);
   `via` and `containers` in the snapshot. A follow-up to phase 2, shipped, made the resolved-set
   cap a declared value (`spec.scope.maxProjects`, default 100) with the listing workers and budget
   scaled to it and the bootstrap gate's ceiling following the budget, and runs PRUNE's per-profile
   `describe` under the same bounded parallel map as the listing, because at 200 clusters a
   sequential walk was minutes of every hourly tick; its budget is sized per describe rather
   than per round of workers, because the describes share the sandbox's CPU (a round of eight
   took as long as eight in a row on a two-CPU sandbox), so the map finishes early where it can
   and never cuts the walk short where it cannot; the snapshot records the cap in force
   (`maxProjects`). A second follow-up moved the pool to per-project accounts (§6), and a third listed a container's members at plan time for it.
3. **Shared VPC and Metrics Scope selectors.** `sharedVpcHosts` from the Compute API and
   `metricsScopes` from the Monitoring API (§3), each resolving to explicit projects with a
   per-project binding, since nothing is inherited through them. Terraform resolves the project
   list at plan time, because the bindings are Terraform's and it cannot read the runtime snapshot
   (§11), so a service project attached or a project added to the scope after the last apply reads
   `denied` until the next `upgrade.sh`: zero-touch onboarding (§6) is a property of Resource
   Manager containers and these two selectors do not have it. The reconcile resolves the same
   selectors at runtime so the snapshot names the project and its `denied` outcome rather than
   omitting it: each such project's `via` names its source (`sharedVpcHosts/<host>` or
   `metricsScopes/<scope>`), the projects fill the set after explicit projects and before containers (§3), a failed lookup freezes the selector's members and the prune exactly as a failed container lookup does (§4, §7), and the two read verbs join the broker allowlist the way §4 adds `asset`. Moved ahead of the consumers and the documents on 2026-09-21 because the first
   enterprise request named both. The runtime half shipped with three rulings. The Monitoring
   API names monitored projects by project number, so the reconcile names each with
   `projects describe` and reports one it cannot name by number under the naming call's outcome (`denied` for a 403), or under the ID an
   earlier snapshot recorded for that number (the row keeps the number). A project that is not a Shared
   VPC host resolves to no members rather than to a failed lookup, because a host whose service
   projects were all detached is exactly that, and a failure would hold the prune for the whole
   install over one misdeclared host. The selectors' projects read `over-cap` one by one past
   the cap, like explicit projects, and there is no index-lag hold behind either lookup, since
   neither has an index: a project detached or unlinked retires under §7's ordinary rule. And a
   fourth, from review: a monitored project whose naming call failed but that a Shared VPC host, a
   folder, an explicit entry or the management project names by ID is listed on that route, its own
   listing decides its outcome, and every row a scope named by number keeps the number, `retiring`
   rows included. A fifth: a monitored project whose ID the scope model cannot carry (a legacy
   domain-scoped ID) reads `denied` by number, a stable fact reported and never a lookup failure
   that would hold the prune; `exclude.projects` by number drops it, and a number entry matches every row a scope named by that number, the ones a past run named to an ID included, so the number stays the lever once the install path has withheld the grant and the naming call is refused. A sixth: a member the run
   could not name and no run has named holds the scope prune like a frozen container, because
   the bare number could be any project, the one the same edit dropped from `projects` included,
   and §7's prune never runs on a guess; naming it once, or excluding the number, releases it.
4. **Downstream consumers.** The row §8 marks 2: the cost skills iterating the snapshot. The
   drift detector's join registers every project's profile, the fleet-audit SOPs sweep the
   declared scope the `fleet_scope` tool reads from the snapshot, and the drift ingress exports
   each project the declaration lists into the host topic, with the installer probing
   `logging.sinks.create` in each listed project the sinks will cover before the apply (§8, all done); what the join joins is
   bounded by which projects' records the sinks export, and an aggregated sink for a container's
   members is its own design.
5. **Documents.** The architecture edits in §9 and the site pages in §8, in one PR once
   phase 1 has merged, so the documents describe what runs.

## 11. Open questions

- **Snapshot in `.status`?** §5 keeps the resolved membership on the PVC because the pod has no
  channel to the operator. If one arrives for another reason, the snapshot should ride it.
- **Cardinality at organisation scale.** One Platform Agent for hundreds of projects means one chat
  front door, one reconcile job, and one hourly sweep for all of them. The cap question is settled (§3: a declared value with 100 as its default, the follow-up §10 step 2 names) and the pool no longer counts clusters (§6), so what bounds an
  install above the default is the pod: 200 cluster profiles means 200 sweeps per hourly tick and a
  200-profile PRUNE walk, and no install has run at that size. #1913 measures it with synthetic
  profiles before a real fleet; until it does, the design states the mechanism and not the number a
  pod can carry, nor the size at which an install wants two Platform Agents with disjoint scopes.

- **`mcp.toolUser` across projects.** If the GKE MCP server checks `roles/mcp.toolUser` in the
  project a call targets rather than in the caller's project, MCP-backed reads of a scoped project
  fail while `gcloud` reads succeed, and the role has to join `scope_roles`. One call against a
  second project settles it.
- **Who may widen the scope.** Editing `spec.scope` is a Kubernetes RBAC question on the
  management cluster; granting into a folder is a GCP IAM question. They are enforced by different
  systems and can disagree. The design assumes the tfvars is the source of both and the CR is
  rendered from it on the installer path, which holds for `install.sh` and not for a hand-applied
  CR.
