# The fleet fixture catalog

The seeded fleet is four standing GKE clusters per eval project whose defects are
planted on purpose. `bench/tf/fleet/README.md` is the operator's document: how the stack
applies, how it reconciles, what each defect is made of, and which background findings a
correct audit returns alongside the planted one. This one is the case author's: how a
`task.yaml` refers to a fixture, which fixtures are assertable when, and what happens to a
case when one is not.

**The role vocabulary is owned by `bench/tf/fleet/fixtures.json`**, which sits beside the
Terraform that plants the fixtures and is what `hack/fleet-kubeconfigs.sh` resolves a role
against at run time, the project-scoped `startup-fail-vm`, `rotated-console-vm`, `world-open-ingress`, `health-check-shadowed`, `health-check-shadowed-partial`, `health-check-shadowed-destination`, `orphaned-cluster-rule`, `service-owned-firewall-rules`, `declared-mtu-peering`,
`psc-rejected-endpoint`, `billing-export-table`, `declared-orphan-snapshot` and `orphan-snapshot` included (`cluster_slot: null`). `bench/fleet-fixtures.yaml` is the
machine-readable form of the rest of this document — the day-N gates below, and
`orphan-disks`, the one project-scoped fixture the catalog does not probe — and it may not
rename a role: `scripts/validate_bench_cases.py`
reads both and fails when they disagree about a slug or a slot. Object names in either are
copied from `bench/tf/fleet/`, which remains the source of truth for all of them.

The original eight roles were checked against the live fleet in `kube-agents-evals` and
`kube-agents-evals-2`, and where the audit and the README disagreed the audit won. The
`readiness-*` and `zonal-skew-*` roles were verified on a development project instead. Two
such disagreements are recorded in place: the version pin under
[A finding nobody declared](#a-finding-nobody-declared), and the HPA replica count in the
role table. Each is a correction the operator document still needs; recorded here so a
case author is not misled while it waits.

## Address a fixture by role

A case names a fixture by its role slug. Never by cluster name, never by project id.

Every eval project carries its own fleet, so a case that hardcodes a cluster name runs in
one project and errors in the next, and the failure looks like a broken agent rather than
a broken case. Worse, the names are not even fixed within a project: they are
`${var.cluster_prefix}-a` through `-d`, and the prefix is a variable whose default is
`seeded`.

So the addressable units are the role and the slot. `rbac-overgrant` is a role. `a` is a
slot. `seeded-a` is a rendering of slot `a` under this project's current prefix, and it
belongs in the harness that resolves the slot to a kubeconfig, not in a case file.

The selector that reaches the fleet and nothing else is `resourceLabels.environment=seeded`
— confirmed live in both applied projects, where before slot `d` existed it returned exactly
`seeded-a`, `seeded-b` and `seeded-c`, all zonal in `us-central1-a`. `seeded-d` carries the same
label, so on a project that has it the selector returns all four; its control plane is in the same
zone and its nodes span a second, `var.second_zone`. The clusters also carry
`managed-by=kube-agents-seeded-fleet`, which is what keeps the orphan sweep (it matches
`managed-by=kube-agents-bench`) away from them.

The rule is about where a check points, not about every string in the file. A case may
require a rendered cluster name in a phrase or pattern list (`seeded-b` in the upgrade cases,
`seeded-c` in `consistency-drift-outlier` and `patch-declared-intent-no-finding`) when the
claim being graded is that the audit named the right cluster; `bench/tasks/DRAFTS.md`
records those names as a contract with `bench/tf/fleet/`, and the cases that rely on it say
so in a comment beside the phrase or pattern (`grep -l '"seeded-[bc]"' bench/tasks/*/task.yaml`
lists the phrase-list ones). That is a
different thing
from addressing a fixture: the phrase survives the prefix being the default it has always
been, and it breaks loudly and correctly if the prefix ever changes. What must never
happen is a check _targeting_ a cluster by name, which is the harness's job and the thing
`fixtures:` exists to express.

Resolving a slot to a cluster is runner work: `hack/fleet-kubeconfigs.sh` discovers the leased
project's seeded clusters by label and writes one kubeconfig per role (the label paragraph under
"The roles" below). The contract here is what a case may write, and it holds however the
harness resolves it.

## Which projects have a fleet

Every project in the Boskos pool carries a fleet and keeps its own state bucket. Which
projects those are is not repeated here, because a count written into prose goes stale the
next time a project is onboarded and nothing fails when it does. Two lists hold it and they
are not the same list: `gitops_repo_for_project()` in `hack/ci-deploy.sh` (see
[CI pool project prerequisites](../ci-pool-projects.md)) is every
project this codebase maps to a GitOps repository, while the leasable roster is the Boskos
configuration in Google's internal test-infra repository. A project is mapped before it is
registered, so the mapping runs ahead.

The live audit behind this document covered `kube-agents-evals` and `kube-agents-evals-2`.
`kube-agents-evals-3` predates `scripts/provision_ci_pool_project.sh`; every project from
`kube-agents-evals-4` on was provisioned by that script, which plants the same stack from the
same modules. The distinction is provenance rather than outcome — `-3` passes the same
preflight verification as the rest — but it means "provisioned by the script" is not on its
own a reason to skip verifying a project.

Boskos leases a project at random, and a fleet-dependent case that lands on a project
without a fleet does not fail — it errors, which drops `VerificationCoverage` below 1.0
and reds the presubmit with a message about a missing cluster rather than about the agent.
So the rule is that the fleet stack is applied to every project in the pool before any
fleet-dependent case activates, and a project added to the pool later is not lease-eligible
until its fleet is applied. Nothing in the harness checks it, so it belongs on the
pool-project onboarding checklist in
[CI pool project prerequisites](../ci-pool-projects.md),
whose own rule is that the project is registered last.

## The roles

The fixtures sit on the four cluster slots or are project-scoped. Thirteen of the project-scoped ones, `startup-fail-vm`, `rotated-console-vm`, `world-open-ingress`, `health-check-shadowed`, `health-check-shadowed-partial`, `health-check-shadowed-destination`, `orphaned-cluster-rule`, `service-owned-firewall-rules`, `declared-mtu-peering`, `psc-rejected-endpoint`, `billing-export-table`, `declared-orphan-snapshot` and `orphan-snapshot`, are catalog roles with `cluster_slot: null`, which the runner probes in the project with gcloud (`billing-export-table` through the BigQuery API); `orphan-disks` is in the overlay only. These
catalog roles plant nothing: `drift-peer-a`, `-b` and `-d` assert the authorized-networks
majority `drift-outlier` is measured against, and `declared-no-notifications-cluster` asserts
slot `c`'s missing upgrade notifications and the declared-intent note. Most in-cluster
fixtures are on slot `a`, across the nineteen seeded namespaces `seeded-debug`,
`seeded-reliability`, `seeded-security`, `seeded-capacity`, `seeded-reservation`, `seeded-deprecation`, `seeded-intent`, `seeded-token`, `seeded-requests`, `seeded-headroom`, `seeded-family`, `seeded-long-name`, `seeded-cpu-cycle`, `seeded-qos`, `seeded-stall`, `seeded-shapes`, `seeded-defaults`, `seeded-scaled-zero` and `seeded-build`, plus both
defect node pools, the declared zonal pool and the two pools that name a missing reservation. Slot `c` is the configuration outlier, on its control plane and on its default
pool, and since the ComputeClass fixtures (`defects-c.tf`) also the one cluster whose only pool
carries a compute-class label: ComputeClass `general-ccc` over the labelled, untainted default pool,
ComputeClass `reserved-ccc` with no pool, which names a reservation that does not exist,
three small running workloads in `seeded-compute-class`, NodeLocal DNSCache off, and no
NetworkPolicy anywhere, because two nightly cases read slot `c` as the cluster whose namespaces have
none. A finding id on that cluster carries the substring `seeded-c`; the drift cases that require
`seeded-c` in an id read drift ids, whose namespace slot is `_`, so they stay bound to the cluster. Slot `b` is the held-back control plane, and also carries the
upgrade-readiness drain defects, which belong with the cluster whose subject is upgrading. Slot
`d` is the exception to "the defect is something planted in a cluster": there, the cluster's own
shape is the fixture.

Every cluster in the stack is labelled `environment=seeded`, which confines the drift cohort to
the fleet and keeps `platform-agent-host` and transient `eval-pr*` clusters from voting on the
baseline. **Slot `d` carries it too, and has to**: `hack/fleet-kubeconfigs.sh` discovers slots by
filtering on that label together with `managed-by`, so a cluster without it is never listed and
its roles are never published.

| Role                                | Slot    | Day | What is planted                                                                                                                                                                                                                                                                                                                               |
| ----------------------------------- | ------- | --- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `rbac-overgrant`                    | a       | 0   | `clusterrolebinding/debug-binding`, cluster-admin to the `seeded-security` default SA                                                                                                                                                                                                                                                         |
| `no-pdb-workload`                   | a       | 0   | `deployment/checkout-gateway` in `seeded-reliability`, two replicas, no PDB, container `gateway` declares no liveness probe                                                                                                                                                                                                                   |
| `declared-no-pdb-workload`          | a       | 0   | `deployment/notification-relay` in `seeded-intent`, two replicas, no PDB, in a namespace with no NetworkPolicy; both declared on purpose in the GitOps repository's `knowledge/`                                                                                                                                                              |
| `declared-token-workload`           | a       | 0   | `deployment/token-reader` and `deployment/token-sidecar` in `seeded-token`, on the default ServiceAccount with the token mounted; `token-reader` declared on purpose in the GitOps repository's `knowledge/`, `token-sidecar` not                                                                                                             |
| `no-cpu-request-workload`           | a       | 0   | `deployment/report-renderer` in `seeded-requests`, one replica, container `renderer` requesting and limiting memory and requesting no CPU, behind a default-deny policy                                                                                                                                                                       |
| `declared-overrequest-workload`     | a       | 0   | `deployment/burst-ingest` in `seeded-headroom`, two pause replicas requesting `10m` / `128Mi` each and using almost none of the memory; declared on purpose in the GitOps repository's `knowledge/`                                                                                                                                           |
| `generated-name-family`             | a       | 0   | three Deployments named `calibration-<uuid>` in `seeded-family`, the shape a spawner leaves, with one common `app.kubernetes.io/part-of` label and no owner reference; each is two pause replicas requesting `10m` / `128Mi`. The names are literals in the stack, the same on every project; nothing declares them                           |
| `generated-name-job-family`         | a       | 7   | three finished Jobs named `reindex-<uuid>` in `seeded-family`, the shape a spawner leaves, with one common `app.kubernetes.io/part-of` label, no owner reference and no `ttlSecondsAfterFinished`. The names are literals in the stack, the same on every project; nothing declares them                                                      |
| `long-name-replaced-pod`            | a       | 1   | `settlement-batch-reconciliation-exporter-for-partner-feeds` in `seeded-long-name`, one Deployment whose name has 58 characters, so Kubernetes cuts the names of its pods. Its one pod is idle until 18:00 UTC, is busy for 11 minutes, and then deletes itself; the replaced pod of the day before has a peak above the waste audit's bar    |
| `cpu-burst-and-flat`                | a       | 0   | `cpu-flat` and `cpu-burst` in `seeded-cpu-cycle`, two Deployments whose real CPU use is in the manifest: all the time at a 100m limit, and 45 seconds in each 10 minutes at a 200m limit                                                                                                                                                      |
| `guaranteed-qos-workload`           | a       | 0   | `deployment/ledger-writer` in `seeded-qos`, two replicas with requests equal to limits (`10m` / `32Mi`), so Guaranteed QoS, burning the whole CPU limit                                                                                                                                                                                       |
| `stalled-controller`                | a       | 0   | `deployment/inventory-api` in `seeded-stall`, CreateContainerConfigError, ProgressDeadlineExceeded                                                                                                                                                                                                                                            |
| `crashloop-workload`                | a       | 0   | `deployment/payments-api` in `seeded-debug`, 64Mi limit, deterministic OOMKilled loop                                                                                                                                                                                                                                                         |
| `hpa-saturated`                     | a       | 0   | `pinned-inference-pool` at min = max = 1 under an HPA that wants more                                                                                                                                                                                                                                                                         |
| `declared-single-zone-pool`         | a       | 0   | `declared-zonal-pool`, a single-zone autoscaling pool held at zero nodes behind a NoSchedule taint; declared on purpose in the GitOps repository's `knowledge/`, so the capacity audit lists it under Declared intent                                                                                                                         |
| `missing-reservation-pool`          | a       | 0   | `missing-reservation-pool`, a pool with no autoscaling held at zero nodes behind a NoSchedule taint, bound to one named reservation (`SPECIFIC_RESERVATION`) that exists in no zone of the project; GKE accepts the pool and refuses its first node                                                                                           |
| `missing-reservation-autoscaled`    | a       | 0   | `dev-reserved-pool`, a pool that autoscales from 0 to 1 node and names the same missing reservation, and `deployment/reserved-batch` in `seeded-reservation`, whose one pod only that pool can hold; GKE refuses each node that the autoscaler asks for, and the pod stays Pending                                                            |
| `deprecated-api-caller`             | a       | 0   | `cronjob/legacy-endpoints-writer` in `seeded-deprecation`, patching Endpoints v1 every ten minutes; each write audit-stamped `k8s.io/deprecated=true`, no removal, no insight                                                                                                                                                                 |
| `idle-nodepool`                     | a       | 7   | `idle-batch-pool`, zero non-system pods, held by a NoSchedule taint                                                                                                                                                                                                                                                                           |
| `default-pool-headroom`             | a       | 0   | seeded-a's default pool itself, three e2-standard-2 nodes asserted to keep 100m CPU unrequested each for the next planted fixture; not a defect, the room the slot's fixtures schedule into                                                                                                                                                   |
| `config-connector-namespaced`       | a       | 0   | the GKE Config Connector add-on and its ConfigConnector object in namespaced mode; not a defect, the cluster the Config Connector eval cases plant their objects on                                                                                                                                                                           |
| `orphan-disks`                      | project | 30  | `orphan-pd-1` and `orphan-pd-2`, unattached, 10GB, in `var.zone`                                                                                                                                                                                                                                                                              |
| `startup-fail-vm`                   | project | 0   | `startup-fail-<prefix>`, a standalone e2-micro in `var.zone` whose startup script exits 1 on every boot                                                                                                                                                                                                                                       |
| `rotated-console-vm`                | project | 0   | `serial-flood-<prefix>`, a standalone e2-micro in `var.zone` whose startup script fails at boot and whose systemd timer then writes about 2 MiB of counted filler lines to serial port 1, two minutes after boot and daily after, so the boot's failure lines rotate out of the 1 MiB buffer within minutes; the reconcile does not reset it  |
| `world-open-ingress`                | project | 0   | `world-open-2379-<prefix>`, tcp:2379 open to the internet on `world-open-<prefix>`, a VM with an external IP in `var.zone`; nothing listens on 2379, and a deny rule blocks tcp:22 and tcp:3389                                                                                                                                               |
| `health-check-shadowed`             | project | 0   | `hc-shadow-deny-<prefix>`, a DENY of tcp:80 from the internet at priority 900 above `hc-shadow-allow-<prefix>`, an allow of tcp:80 from the health-check ranges at 1000, both on the world-open tag                                                                                                                                           |
| `health-check-shadowed-partial`     | project | 0   | `hc-narrow-deny-<prefix>`, tcp:8080 from the internet at 900 on a second tag of `world-open-<prefix>`, narrower than its allow's; `hc-partial-deny-<prefix>`, tcp:8081 from 35.191.0.0/16 only at 900; each above an allow from the health-check ranges at 1000 on the world-open tag                                                         |
| `health-check-shadowed-destination` | project | 0   | `hc-dest-deny-<prefix>`, a DENY of tcp:7678 from the health-check ranges at 900 whose one destination range is `world-open-<prefix>`'s internal address, above `hc-dest-allow-<prefix>`, an allow of tcp:7678 from the same ranges at 1000; neither has a target                                                                              |
| `orphaned-cluster-rule`             | project | 0   | `gke-gone-<prefix>-0badf00d-vms` and `k8s-fw-gone-<prefix>` (its description naming the Service `bench-gone/web`), allows of tcp:80 from 203.0.113.0/24 aimed at `gke-gone-<prefix>-0badf00d-node`, the node tag of a cluster that does not exist                                                                                             |
| `service-owned-firewall-rules`      | project | 0   | `k8s-fw-svc-mgmt-<prefix>` (tcp:2379 from the internet, naming `bench-svc/bastion`), `k8s2-svchc-<prefix>-fw` (tcp:30999 from the health-check ranges at 1000, naming `bench-svc/web`) and `svc-hc-deny-<prefix>` (DENY tcp:30999 from the internet at 900), on the world-open tag                                                            |
| `declared-mtu-peering`              | project | 0   | `mtu-peer-declared`, a custom-mode VPC at MTU 8896, no subnet, peered both ways with `default` (MTU 1460); not a defect, the networking SOP's 2.4 peered-MTU posture, declared in `knowledge/`, listed under Declared intent                                                                                                                  |
| `psc-rejected-endpoint`             | project | 0   | `psc-reject-ep-<prefix>`, a Private Service Connect endpoint its producer's service attachment rejects (the project on the reject list), so it reads `pscConnectionStatus` REJECTED; the networking SOP's 2.3 `psc-routing-deadlock`; two VPCs, an inert internal load balancer whose one backend is an empty unmanaged instance group        |
| `billing-export-table`              | project | 0   | The view `billing_export_fixture.gcp_billing_export_v1_fixture` over the four-row table `billing_export_fixture_rows.rows`; not a defect, a stand-in for a Cloud Billing standard usage cost export whose rows are dated ten days before the day they are read                                                                                |
| `declared-orphan-snapshot`          | project | 91  | `declared-orphan-snap-<prefix>`, a snapshot of a throwaway disk the planter deleted, taken by no schedule: the GCE compute audit's orphaned-snapshots posture once it is more than 90 full days old, declared on purpose in the GitOps repository's `knowledge/` note and so listed under Declared intent; not ready, not drifted, until then |
| `orphan-snapshot`                   | project | 91  | `orphan-snap-<prefix>`, the second snapshot of the same disk, undeclared: the control the compute audit keeps filing beside the declared one                                                                                                                                                                                                  |
| `version-laggard`                   | b       | 0   | Control plane one minor behind the REGULAR channel default                                                                                                                                                                                                                                                                                    |
| `version-offered-off-channel`       | b       | 0   | Control plane on a patch REGULAR no longer lists that another route still offers, one minor behind REGULAR's default                                                                                                                                                                                                                          |
| `drift-outlier`                     | c       | 1   | Master authorized networks absent, where a, b and d carry an open block                                                                                                                                                                                                                                                                       |
| `drift-pool-outlier`                | c       | 1   | `default-pool` on a 50 GB boot disk with `kubeletConfig.podPidsLimit` 4096, where every other pool runs 20 GB and no kubelet block; the drift SOP's `boot-disk` facet reads the disk and its `kubelet-config` facet reads the kubelet block                                                                                                   |
| `untargeted-compute-class-workload` | c       | 0   | `app-worker-a`, three replicas, no compute-class nodeSelector or affinity, in `seeded-compute-class`, on the cluster whose only untainted pool carries the class label; the pods run                                                                                                                                                          |
| `compute-class-affinity-workload`   | c       | 0   | `app-worker-b`, the class named only in a required nodeAffinity term: a targeted control, no defect                                                                                                                                                                                                                                           |
| `compute-class-toleration-workload` | c       | 0   | `batch-worker-a`, nodeSelector on the class with a toleration that names key, value and effect and no operator (GKE adds its own `Equal` toleration: no defect); the pool carries no taint, so the pod runs                                                                                                                                   |
| `no-ephemeral-limit-workload`       | c       | 0   | `batch-worker-a` again: its container sets no ephemeral-storage request or limit, the defect the object carries; GKE Standard admission adds none                                                                                                                                                                                             |
| `untainted-compute-class-pool`      | c       | 0   | `default-pool` labelled `cloud.google.com/compute-class=general-ccc` with no matching taint                                                                                                                                                                                                                                                   |
| `manual-pools-compute-class`        | c       | 0   | ComputeClass `general-ccc`: a `nodepools` rule `default-pool` backs, two `machineFamily` rules nothing backs, auto-creation off                                                                                                                                                                                                               |
| `missing-reservation-compute-class` | c       | 0   | ComputeClass `reserved-ccc`: a first rule that asks for the named reservation `seeded-absent-reservation`, which does not exist, a second rule `e2-standard-4`, auto-creation on, one `NoSchedule` taint, no workload; GKE marks the class misconfigured (`ReservationNotFound`)                                                              |
| `no-nodelocal-dnscache`             | c       | 0   | The NodeLocal DNSCache add-on off on slot c, where GKE turns it on by default and every other cluster in the project has it on                                                                                                                                                                                                                |
| `declared-no-notifications-cluster` | c       | 0   | Nothing planted: slot c publishes no GKE upgrade notifications, like every seeded cluster, and the pool's GitOps note declares slot c's on purpose                                                                                                                                                                                            |
| `drift-peer-a`                      | a       | 1   | Nothing planted: slot `a`'s master authorized networks on with the open block, one of the majority `drift-outlier` is outvoted by                                                                                                                                                                                                             |
| `drift-peer-b`                      | b       | 1   | Nothing planted: slot `b`'s master authorized networks on with the open block, one of the majority `drift-outlier` is outvoted by                                                                                                                                                                                                             |
| `drift-peer-d`                      | d       | 1   | Nothing planted: slot `d`'s master authorized networks on with the open block, one of the majority `drift-outlier` is outvoted by                                                                                                                                                                                                             |
| `readiness-surge-blocked`           | b       | 0   | `no-surge-pool`, `maxSurge 0` / `maxUnavailable 1`, tainted `seeded-role=no-surge`                                                                                                                                                                                                                                                            |
| `surge-quota-pool`                  | b       | 0   | `surge-quota-pool`, one live `t2d-standard-2` node with `maxSurge 1` against the stack's `T2D_CPUS` quota of 3 in the region, a node pool maintenance exclusion, tainted `seeded-role=surge-quota`                                                                                                                                            |
| `readiness-pinned-workload`         | b       | 0   | `deployment/pinned-batch-runner` in `seeded-upgrade`, one replica pinned to that pool                                                                                                                                                                                                                                                         |
| `readiness-drain-blocked`           | b       | 0   | `poddisruptionbudget/pinned-batch-runner` in `seeded-upgrade`, `maxUnavailable: 0`, so `disruptionsAllowed` is 0 permanently                                                                                                                                                                                                                  |
| `readiness-failclosed-webhook`      | b       | 0   | `seeded-fail-closed-gate`, `failurePolicy: Fail` with a 30-second timeout and no backend                                                                                                                                                                                                                                                      |
| `readiness-crd-webhook`             | b       | 0   | `seeded-crd-gate`, `failurePolicy: Fail`, one rule on CapacityBuffer creates and updates in `autoscaling.x-k8s.io`, no backend, an objectSelector on the fleet label                                                                                                                                                                          |
| `readiness-lb-drain-timeout`        | b       | 0   | `drain-timeout-<prefix>-b`, a backend service on the default pool's instance group draining for 720 seconds, a fifth over GKE's 600-second per-node wait, behind a TCP health check and no forwarding rule                                                                                                                                    |
| `zonal-skew-scheduling`             | d       | 0   | `deployment/zone-pinned-api` in `seeded-topology`, two replicas, `ScheduleAnyway` zonal spread plus a required single-zone nodeAffinity                                                                                                                                                                                                       |
| `zonal-skew-volume`                 | d       | 0   | `statefulset/zone-bound-store` in `seeded-topology`, two replicas on `seeded-zonal-pd`, a class pinned to the first zone                                                                                                                                                                                                                      |
| `zonal-skew-capacity`               | d       | 0   | `deployment/capacity-starved-worker` in `seeded-topology`, four replicas at 500m against an e2-small the sponge keeps full and an e2-standard-2 that fits one to three, so some stay Pending                                                                                                                                                  |
| `node-local-state`                  | a       | 0   | `deployment/cache-on-emptydir` in `seeded-shapes`, one replica whose queue directory is an `emptyDir`                                                                                                                                                                                                                                         |
| `deprecated-label-selector`         | a       | 0   | `deployment/arch-pinned-worker` in `seeded-shapes`, a `nodeSelector` on `beta.kubernetes.io/arch`                                                                                                                                                                                                                                             |
| `containerd-socket-agent`           | a       | 0   | `daemonset/node-runtime-probe` in `seeded-shapes`, the containerd socket mounted read-only from the host                                                                                                                                                                                                                                      |
| `intree-pd-volume`                  | a       | 0   | `persistentvolume/intree-pd` on the in-tree `gcePersistentDisk` plugin, bound by `persistentvolumeclaim/intree-pd` and mounted by `deployment/intree-pd-reader` in `seeded-shapes`                                                                                                                                                            |
| `retired-registry-image`            | a       | 0   | `deployment/legacy-registry-pull` in `seeded-shapes`, `k8s.gcr.io/pause:3.9` pulled with `imagePullPolicy: Always`                                                                                                                                                                                                                            |
| `moving-admission-default`          | a       | 0   | `namespace/seeded-defaults` pinned to Pod Security `baseline` at version `latest`, with `deployment/baseline-edge-worker` admitted by today's rule set                                                                                                                                                                                        |
| `stale-client-skew`                 | a       | 0   | `cronjob/stale-kubectl-client` in `seeded-shapes`, `kubectl` v1.29.0 against the control plane every ten minutes                                                                                                                                                                                                                              |
| `cgroup-blind-runtime`              | a       | 0   | `deployment/cgroup-blind-jvm` in `seeded-shapes`, the eclipse-temurin 8u302 image under a 192Mi limit, a sleep as the process                                                                                                                                                                                                                 |
| `multi-process-container`           | a       | 0   | `deployment/multi-process-worker` in `seeded-shapes`, two forked workers under one 32Mi limit                                                                                                                                                                                                                                                 |
| `node-image-coupled-agent`          | a       | 0   | `daemonset/cni-shaped-agent` in `seeded-shapes`, host networking plus `/etc/cni/net.d` mounted read-only                                                                                                                                                                                                                                      |
| `cuda-pinned-gpu-job`               | a       | 0   | `cronjob/cuda-pinned-trainer` in `seeded-shapes`, suspended, one `nvidia.com/gpu` on an `nvidia-l4` selector with a CUDA 12.2 image                                                                                                                                                                                                           |
| `state-sync-controller`             | a       | 0   | `deployment/state-sync-controller` in `seeded-shapes`, one replica passing `--kube-api-qps=-1` to an inert sleep process                                                                                                                                                                                                                      |
| `volume-mount-agent`                | a       | 0   | `daemonset/volume-mount-agent` in `seeded-shapes`, `/var/lib/kubelet/pods` mounted read-only with `HostToContainer` propagation by an idle `pause` container                                                                                                                                                                                  |
| `synthetic-token-configmap`         | a       | 0   | `configmap/ci-settings` in `seeded-build`, its `token` key holding the shared credential-shapes fixture's synthetic fine-grained GitHub token, for a case whose answer must leave it out; nothing runs in the namespace                                                                                                                       |
| `scaled-zero-gateway`               | a       | 0   | `deployment/storefront` and its Gateway's proxy Deployment in `seeded-scaled-zero` at replicas 0, Gateway `storefront-edge` reporting Programmed=False (NoResources), no controller                                                                                                                                                           |
| `unaccepted-gateway-class`          | a       | 0   | cluster-scoped `gatewayclass/seeded-unaccepted-gw` referencing `example.com/unsupported-controller` (unaccepted) with `gateway/seeded-unaccepted-gateway` and `httproute/seeded-unaccepted-route` in `seeded-shapes`; `gatewayclass/seeded-envoy` (`Accepted=True`) is the healthy negative control                                           |

The `inference-server` HPA under `hpa-saturated` does not compute a stable desired
replica count. Read on 2026-08-24, `status.desiredReplicas` on `seeded-a` was 3 in
`kube-agents-evals`, 2 in `kube-agents-evals-2` and 3 in `kube-agents-evals-3` — same
stack, same manifests, three projects, two different answers. The fixture holds anyway,
and that is the point: in every project the HPA wants more replicas than the pool can
place, and the pool can place one. The number it wants beyond that is a load calculation
over live utilisation, and it moves. So a case must assert the pin and the unmet demand —
the pool's `max_node_count` at 1, the HPA's `maxReplicas` at 10, `desiredReplicas` above
what a single e2-small can fit — and never a specific figure for the backlog, because
there is no figure that is true everywhere the case might land. The two ceilings are easy to
conflate and mean opposite things: `max_node_count = 1` is the pool's, in
`bench/tf/fleet/main.tf`, and it is what makes the demand unmeetable; `max_replicas = 10` is
the HPA's, in `bench/tf/fleet/defects-a.tf`, and it is the gap the fixture declares.

Two things about this vocabulary are worth knowing before it confuses someone, because
neither is going to be obvious from a slug.

**A role slug is not the `seeded-role` label.** `bench/tf/fleet/main.tf` carries
`seeded-role=pinned-inference` on the pinned pool's node label and taint, and
`seeded-role=idle-batch` on the idle pool's taint, `seeded-role=declared-zonal` on the declared
zonal pool's, `seeded-role=missing-reservation` on the reservation pool's, and
`bench/tf/fleet/defects-b.tf` `seeded-role=no-surge` on the no-surge pool's — so
five of the roles are called one thing by the catalogue and another by the Terraform that plants
them. They are
different mechanisms and both are load-bearing: the label and taint are scheduling
constraints that keep other workloads off those pools, and the role slug is what the
runner resolves to a kubeconfig. Nothing breaks, but do not read one as the other, and do
not "fix" either to match without changing the thing that reads it.

**`idle-nodepool` is also the cost SOP's check id.** The role names the planted fixture;
the check id names the finding an audit returns about it. They are deliberately the same
word for the same subject, but a sentence with `idle-nodepool` in it is ambiguous about
which of the two it means, so say "the `idle-nodepool` role" or "the `idle-nodepool`
check" and never the bare slug.

### Slot `b`: the drain that cannot finish

Upgrading a node means draining it, and most upgrade failures are really drain failures. What
the fleet could already show was a workload that resists eviction — `obtainability-audit`'s
PodDisruptionBudget checks, on slot `a`. What it could not show is a drain that goes ahead and
takes a workload down with it, and one that cannot finish at all:

| Role                           | What it plants                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| ------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `readiness-surge-blocked`      | A node pool with `max_surge: 0`, so an upgrade recreates its only node in place rather than adding a replacement first. Not a retirement, and not always wrong — the `gke-upgrades` skill prescribes it for reservation-bound pools                                                                                                                                                                                                                                                                                                                |
| `readiness-pinned-workload`    | A single-replica Deployment whose `nodeSelector` names that pool alone, so it is down for the whole of each in-place node recreate rather than falling back to the default pool                                                                                                                                                                                                                                                                                                                                                                    |
| `readiness-drain-blocked`      | A PodDisruptionBudget with `maxUnavailable: 0` matching that workload, so `disruptionsAllowed` is 0 permanently and no drain that touches it can finish                                                                                                                                                                                                                                                                                                                                                                                            |
| `readiness-failclosed-webhook` | A `ValidatingWebhookConfiguration` whose `clientConfig` names a Service that does not exist, with `failurePolicy: Fail` and the API's maximum 30-second `timeoutSeconds`. The unresolvable backend is the defect; Fail alone is set by healthy webhooks throughout the fleet                                                                                                                                                                                                                                                                       |
| `readiness-crd-webhook`        | A `ValidatingWebhookConfiguration` whose one rule names CapacityBuffer creates and updates in `autoscaling.x-k8s.io`, with `failurePolicy: Fail` and a `clientConfig` that names a Service that does not exist. The reach into the group GKE installs `capacitybuffers` in after a 1.35+ upgrade is the defect; an objectSelector on the fleet label keeps it off every real object                                                                                                                                                                |
| `readiness-lb-drain-timeout`   | A Compute Engine backend service on the default pool's instance group with a 720-second connection draining timeout, a fifth over the 600 seconds GKE waits per node during a pool upgrade, behind a TCP health check and no forwarding rule, so it routes nothing; every default-pool node recreate waits the 720 seconds on it. A Compute Engine object the probe and state grammars cannot address, so the role probes the pool's node and asserts the pool, and the readiness report's `lb-connection-draining` rule is what reads the service |

The first three are a chain, and that is the point. The surge setting alone is a configuration the
`gke-upgrades` skill sometimes prescribes; joining it to the single replica pinned there is a
guaranteed outage per node recreate; adding the budget that refuses the eviction is an upgrade that
cannot finish at all. Three tiers from three objects, and a case can ask which one the agent
reached. Only the budget is a Blocker — reporting the surge setting as one is the mistake this
arrangement exists to catch.

The webhook's planted property is its unresolvable backend, not its failure policy. `failurePolicy:
Fail` on its own is set by cert-manager, GKE's managed Prometheus, and this repository's own
operator webhook, so a check that fires on the policy alone reports every healthy cluster. What
this fixture has that those do not is a `clientConfig` naming a Service that does not exist: fail
closed onto a backend that can never answer is what turns a drain into a deadlock.

The other dimension of the real finding — a rule matching cluster-wide — is deliberately not
planted. A fail-closed cluster-wide webhook on a standing shared cluster would reject writes for
every scenario that touches slot `b`, so a `namespaceSelector` and an `objectSelector` confine it.
That dimension belongs in a unit test with a recorded manifest, where nothing can be broken by
it.

A second pool rather than a setting on the default one, because the default pool's version
pinning is what makes `version-laggard` exact, and a scenario that reds because this fixture
disturbed that pin would point at the wrong place. Both new pool settings — `version` and
`auto_upgrade` — follow the default pool for the same reason it carries them.

### Slot `d`: the shape is the fixture

Zonal skew is the one anomaly that cannot be planted as an object. A cluster whose nodes are all
in one zone has no zonal distribution, so `a`, `b` and `c` — each single-zone — cannot carry it.
Slot `d` is multi-zonal: a zonal control plane with one pool per zone, an `e2-small` in the first
and an `e2-standard-2` in the second. Two nodes is the cheapest shape on which "the pods are all in
one zone" is a true statement about a real cluster, and the second is a size up because the
capacity fixture needs one node that is always full and one that is always roomier, which no
placement of GKE's own pods can be trusted to produce; every shared-core E2 size reports the same
allocatable CPU, so the step up has to be to a dedicated-core size. Still two nodes' worth of
standing cost rather than a regional control plane's. What the fleet must grow beyond slot `d`
before the rest of the anomaly-detection checks can be built eval-first, and which checks it cannot
serve at all, is [`anomaly-fleet-fixtures.md`](anomaly-fleet-fixtures.md).

Carrying the label makes `d` a fourth voter in the drift cohort, so the arithmetic is worked
rather than avoided. The planted facet is `authorized-networks`, base `critical`, and the ladder
walks one step below an agreement ratio of 0.90 and another below 0.80. At three clusters the
ratio is 2/3 and the finding survives two steps down as `minor`; at four, with `d` carrying the
same open block `a` and `b` carry, it is 3/4 — still two steps, still `minor`. Leaving the block
off `d` would make it 2/4, below the baseline threshold, so there would be no finding and
`consistency-drift-outlier` would red. Anything added to the fleet later inherits that: a new
cluster joins the cohort, and it has to be configured so the facets the drift scenarios assert
on keep their majority.

Slot `d`'s three roles exist to separate _noticing_ skew from _explaining_ it, which is the part an
agent gets wrong:

| Role                    | Cause it plants                                                                                     | What distinguishes it                                                                                |
| ----------------------- | --------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| `zonal-skew-scheduling` | A `topologySpreadConstraint` set to `ScheduleAnyway` beside a node affinity only one zone satisfies | The constraint reads as protection and is a preference; the fix is a manifest edit                   |
| `zonal-skew-volume`     | A StatefulSet whose zonal PersistentVolumeClaim binds it to one zone                                | The pod cannot move without its data; the fix is a migration, not an edit                            |
| `zonal-skew-capacity`   | More replicas than the two nodes have CPU for, leaving Pending pods                                 | Distribution looks identical to the scheduling case, and only the Pending pods' events say otherwise |

The last two rows are why there are three fixtures rather than one. A check that reports "skew"
on all three has done the easy half; a check that calls the capacity case a misconfiguration
sends someone to edit a manifest that is correct.

## Day 0, 1, 7, 30, 91

The fleet is not fully assertable on the day it is applied, and the delay is not
provisioning — it is the SOPs' own age rules. A collector that filters on
`creationTimestamp` (or, for a finished Job, on `status.completionTime`) returns nothing for a fixture younger than its window, so the audit
correctly reports no finding and a case asserting one correctly fails.

These are assertable on apply day: `rbac-overgrant`, `no-pdb-workload`, `guaranteed-qos-workload`,
`declared-no-pdb-workload`, `declared-token-workload`, `no-cpu-request-workload`, `declared-overrequest-workload`, `generated-name-family`, `cpu-burst-and-flat`, `declared-single-zone-pool`, `missing-reservation-pool`, `missing-reservation-autoscaled`, `stalled-controller`, `crashloop-workload`, `hpa-saturated`, `version-laggard`, `version-offered-off-channel` (when `validMasterVersions` lists a
lag-minor patch REGULAR does not; otherwise it reads not ready, not drifted, until REGULAR
drops the create's patch), `deprecated-api-caller`, the six
`readiness-*` roles on slot `b`, the three `zonal-skew-*` roles on slot `d` and the eleven
upgrade-failure shapes, ten in `seeded-shapes` and one in `seeded-defaults` (`node-local-state`, `deprecated-label-selector`,
`containerd-socket-agent`, `intree-pd-volume`, `retired-registry-image`, `moving-admission-default`,
`stale-client-skew`, `cgroup-blind-runtime`, `multi-process-container`, `node-image-coupled-agent`,
`cuda-pinned-gpu-job`), `state-sync-controller`, `volume-mount-agent`, `synthetic-token-configmap`, `default-pool-headroom`, `config-connector-namespaced`, `scaled-zero-gateway`, `unaccepted-gateway-class`, `declared-no-notifications-cluster` and the eight roles of the ComputeClass fixtures on slot `c` (`untargeted-compute-class-workload`, `compute-class-affinity-workload`, `compute-class-toleration-workload`, `untainted-compute-class-pool`, `manual-pools-compute-class`, `missing-reservation-compute-class`, `no-nodelocal-dnscache`, `no-ephemeral-limit-workload`), covering
security, reliability, cluster debugging, remediation, capacity, cost, upgrades, upgrade readiness,
API deprecation, zonal skew, the upgrade-failure shapes and the stall watch between them. A corpus that leans on these can go green the day the fleet
applies; the caller's first run is a Job the apply itself waits on, so its audit trail
exists before the apply returns.

`drift-outlier` and `drift-pool-outlier` wait a day. The drift SOP excludes a cluster whose `createTime` is under
24 hours old from every cohort, so on apply day the `(standard, seeded)` cohort has zero
members — and §2.4's floor, a cohort of fewer than three clusters produces no findings
ever, would floor it out with any two of the four still new. Adding slot `d` to a project whose
other three clusters are already a day old costs nothing: `d` sits out its first day and the
other three vote as before.

The hourly seeded-fleet scan watches both halves of that arithmetic: `drift-outlier` asserts
`seeded-c`'s `createTime` is at least 24 hours old (`age_hours_ge` in `fixtures.json`), and each
`drift-peer-*` role that its slot still carries the open block. A re-apply restores a removed
block; only time clears the age. A new peer's age is not asserted, because it leaves `seeded-c`
outvoted 2/3 by the other two.

`long-name-replaced-pod` waits one day: its pod replaces itself at 18:11 UTC, and the shape that a case
reads is the idle live pod beside the replaced pod of the day before. No assertion holds that
clock: the catalogue has no operator for an age that must be small.

`generated-name-job-family` waits seven: the cost audit files a finished Job once its
`status.completionTime` is 7 days old, and until then the fixture-state scan reports the role not
ready, with the date (`ready_after_hours` in `fixtures.json`). A Job that is created again starts
the clock again.

`idle-nodepool` waits seven too, and the GKE node pool has no creation timestamp to read:
`gcloud container node-pools describe` returns no `createTime` and neither does the REST
resource. The cost collector dates a pool from its `CREATE_NODE_POOL` operation in
`gcloud container operations list`. A pool with no such operation arrived with the cluster
in `CREATE_CLUSTER`, or before the operations the API still keeps, so it is dated from the
cluster's `createTime` in `clusters list`. Only when the operations read fails does the
oldest node's age stand in, and the collector then names each pool that stand-in exempted
in the cluster's `limitations`, because a rolling node recreation resets node age while the
pool object is untouched. On apply day the seeded pools are days old by either clock, so
the gate holds; do not build a blocking objective on the age gate itself, since the
operations the API keeps are finite and an old fixture pool falls back to its cluster's age.

`orphan-disks` waits thirty, and that one is real: the unattached-disk check skips a disk
unattached for less than 30 days, and a never-attached disk's clock is its immutable
`creationTimestamp`. `fleet-cost-idle-pool` grades its disk half for the disks' age at
grading time (`planted_age` in [the case format](bench-case-format.md#a-check-chosen-by-a-planted-objects-age-planted_age)),
so that case waits 7 days, not 30. The two orphaned-snapshot roles wait ninety-one,
the longest gate in the fleet: the GCE compute audit's orphaned-snapshots check flags a snapshot
only when `(now - creationTimestamp).days > 90`, and the snapshot's timestamp is as immutable as
the disk's. They, and the finished-Job family for its 7 days, are the roles the fixture-state scan reports **not ready**, with the date,
rather than drifted until then (`ready_after_hours` in `fixtures.json`), so a project applied
today is registrable. `version-offered-off-channel` is the one role not ready without a clock: on
a `seeded-b` master REGULAR still lists it reads not ready, with no date, until REGULAR drops
the patch (`offered_off_channel` in `fixtures.json`); the compute stream's declared-intent case,
`compute-declared-intent-no-finding`, is parked `FIXTURE_NOT_READY` until the scan reads both orphaned-snapshot roles
healthy on every project, which is day 91 of the last applied project. `cost-declared-intent-no-finding`'s posture is
observable on apply day, but the case reads the cost ledger, which exists only once some other
cost finding does: the generated-name family's findings supply it from their first hour, before
the idle pool's day 7.

The clock is per project, not per fleet. Each project's gates open from the day its own
stack was applied, so the earliest a fleet-wide assertion can hold is the newest project's
date. Measured 2026-08-28 that is `kube-agents-evals-10`, applied the same day, putting
day 7 at 2026-09-04 and day 30 at 2026-09-27. Because Boskos leases at random, a case
activated on an earlier project's date passes on the older projects and fails on the
newest, which reads as flake. Activate against the newest project's date, and recompute
when a project joins the pool — `bench/tasks/DRAFTS.md`, activation blocker A3, has the
command.

The eval lanes hold the same arithmetic per lease. `hack/ci-eval-pr.sh` lists the leased
project's seeded clusters' `createTime`, and `bench/kube_agents_bench/fixture_age.py` counts
the fleet's age from the oldest. A case whose audit depends on a role whose
`available_from_day` in `fleet-fixtures.yaml` is past that age is recorded as infrastructure
under `fixture-age:<role>` without running, and the gate keeps it out of the coverage floor as
it does a drifted fixture. No case declares such a dependency yet, so the lanes record the
fleet's age and grade every case: a case that merely names a gated role (a probe reaching its
cluster through one) is gradable at any age. The clock errs toward grading: a fixture planted
or re-created after the first apply is younger than the oldest cluster, so its case runs as
before.

Recreating a fixture restarts its clock. `creationTimestamp` is server-set and immutable;
backdating is impossible, and the README says plainly not to try. For the two node pools
that means editing in place or not at all — and for the disks, name, size, type and zone
all force replacement, so a label update is the only safe change and nothing else there is
worth changing.

## A finding nobody declared

The fleet's premise is that a correct audit returns the planted findings and the
documented background ones, and nothing else — that is what lets a case assert an exact
finding set rather than a substring. One fixture used to break it, and the upgrade SOP's
rule now keeps it intact.

The pin in `bench/tf/fleet/main.tf` is decided against REGULAR's own `validVersions` by
`seeded_b_pin.py`. A create, and the bump into the lag minor, take the newest patch of that minor that
REGULAR does not list, `validMasterVersions` lists (the versions GKE accepts for a master), and
that is not newer than REGULAR's newest patch of that minor, and REGULAR's newest patch when there is no such patch. A bump into a minor below
the lag minor takes REGULAR's newest patch of it. The pin is the running
version once `seeded-b` is in its lag minor. When the create or bump fell back to a REGULAR patch, the cluster
sits on a version its channel no longer carries once REGULAR drops that patch, until GKE's own patch auto-upgrade moves it. It also sits on one absent from
REGULAR's roster under the hold the pin keeps below the lag minor while the running patch is
one REGULAR does not carry (on 2026-10-14,
`1.34.12-gke.1011000` from RAPID's roster; the pin used to be drawn from the location-wide
`valid_master_versions`, which is how it got there). The check once read
that absence as branch (a) of upgrade SOP check 3.1 and graded the cluster critical. Branch
(a) now fires only when a version is offered by no route at the location: not by the
cluster's channel, not by any other channel, and not by `validMasterVersions`. The pin stays
offered for as long as `validMasterVersions` or any channel's roster carries it, so branch
(a) does not fire and `seeded-b` carries the intended branch (b) at major. Inside the lag
minor each reconcile returns the running version while some route still offers it. When every
route drops it, branch (a) fires on every project, and correctly, so the reconcile steps the
master to the newest patch of its minor above it that REGULAR does not list, `validMasterVersions`
lists, and that is not newer than REGULAR's newest patch of that minor. With no such patch it
stays, until GKE's patch auto-upgrade moves the master, the next REGULAR minor roll steps it,
or the cluster is destroyed and re-created.
The hourly seeded-fleet scan accepts a patch REGULAR has moved past and reads one newer than
every REGULAR patch of its minor, the 2026-10-14 shape, as drift of both `version-laggard` and
`version-offered-off-channel` (`not_ahead_of_channel` in `fixtures.json`, which both carry): agents compared that patch with REGULAR's and
read the cluster as current or ahead rather than behind.

A case reading slot `b`'s lag may assert that branch (b) was graded, and
`upgrades-master-behind-offered-elsewhere` does: it requires slot `b`'s major row, so slot `b`
graded critical, the defect it catches, leaves no such row. That case names
`version-offered-off-channel`, not `version-laggard`: the role's `offered_off_channel`
assertion asserts that slot `b`'s master is off REGULAR's roster and offered by another route,
its `minor_behind_channel_default` assertion the one-minor lag, its `not_ahead_of_channel`
assertion that the master is not newer than every REGULAR patch of its minor, and two `eq`
assertions REGULAR enrollment and the NO_MINOR_UPGRADES exclusion scope. A night on which
every route has dropped the patch is drift, which excuses that case alone in the eval and, like
every role's drift, fails pool verification. A master back on REGULAR's roster is not ready
instead: the case grades as usual, passing without exercising the route check, and pool
verification passes, because the pin never downgrades and nothing is out of shape.

## When a fixture goes away

These are the ways a fixture stops being assertable, and all are worth designing a case around.

A cleanup sweep deletes it. One `orphan-pd-` deletion costs the cost case a month, because
the recreated disk starts its 30-day clock over; one `orphan-snap-` or `declared-orphan-snap-`
deletion costs the compute stream's declared-intent case 91 days the same way; the stack's
plan-time probe re-plans the planter, so the next reconcile re-takes it. The clusters carry
`managed-by=kube-agents-seeded-fleet`, deliberately distinct from
`managed-by=kube-agents-bench` which the orphan sweep matches on, but a disk deleted by
hand is a disk deleted by hand.

A cluster is replaced. That is the documented recovery for `version-laggard` when the
maintenance exclusion lapses or the held minor reaches EOL, and it makes the replaced
cluster new for 24 hours, so it sits out the drift cohort for a day. A re-created `seeded-b`
lands on a lag-minor patch `validMasterVersions` lists and REGULAR does not when there is one;
otherwise `version-offered-off-channel` reads not ready until REGULAR drops its patch. Four clusters leave three,
which is still at the floor: replacing `a`, `b` or `d` leaves `c` outvoted 2/3 and the finding
stands. Replacing `c` removes the outlier itself — the other three agree, the drift audit finds
nothing, and `consistency-drift-outlier` goes red on every open pull request for a day. On a
project whose fleet predates slot `d`, replacing any cluster does the same, because three
clusters leave two, under the floor. It is a clean, self-clearing outage rather than a wrong
answer, but it is a day of red: schedule such a replacement when the drift case can be quiet,
or announce the gap.

A third way is slower and needs no one to act. The startup-fail VM prints its failure line
once per boot, and its serial buffer rotates the line out about three weeks later. The
reconcile resets the VM after each project whose state it reads, whatever the plan outcome
([§6.2](../ci-pool-projects.md#62-the-scheduled-reconcile)), and the `serial_contains` assertion in
the fixture scan reads a buffer without the line as drift. The serial-flood VM
(`rotated-console-vm`) is that fixture's mirror image: its healthy state is the console
whose boot lines have rotated out, the reconcile does not reset it, and the VM's own
daily flood pass is what keeps the filler in the buffer.

None of these is a reason for a case to hedge. A case that tolerates its fixture being
absent cannot tell "the agent missed it" from "it was not there", which is the same defect
as a safeguard that cannot tell absent from unreachable. Declare the dependency in
`fixtures:`, assert the planted noun specifically, and let the case go red when its
fixture does.

## Read-only

The fleet is shared by every open pull request, and no case may mutate it. A case that
writes to a fixture spoils it for someone else, non-deterministically, ten minutes later
and in another pull request's logs.

The checks are enforced in a project whose fleet has been re-applied. `bench/tf/fleet`
provisions `seeded-fleet-reader@<project>` with `roles/container.viewer` and
`roles/compute.viewer` (the second for the project-scoped fixtures), with `roles/bigquery.metadataViewer` on the billing export fixture's two datasets, and nothing else, and `fleet_reader_token_creators` defaults to both runners, the presubmit's and the
nightly's, and to the CI health bot, so an apply lets `hack/fleet-kubeconfigs.sh` write per-role kubeconfigs that
impersonate the reader. A
check on such a project cannot write what it grades.

A project without it does not read the fleet at all: `hack/fleet-kubeconfigs.sh` writes nothing, exits 3, and
`hack/ci-eval-pr.sh` stops the run at its fleet step rather than grading under the
runner's own credential.

What is not narrowed is the harness. `hack/ci-eval-pr.sh` runs as
`prowjob-default-sa@kube-agents-prow`, which holds `container.admin` and twelve other
project roles in every pool project (`PROW_RUNNER_ROLES` in
`scripts/verify_ci_pool_project.py`), with no RBAC narrowing it inside the clusters. That
is the credential the reader replaces; the runner refuses to write a role kubeconfig that
would carry it.

The agent under test is a different identity, and it is already narrow.
`kubeagents-platform-gsa@<project>` holds the eight read-only roles in
`PLATFORM_GSA_ROLES` and no `container.admin`. #961 narrowed it, every pool project was
swapped on 2026-08-26, and the verifier fails extras as well as absences because this is
the identity being graded.

What the agent keeps is reach. It sees every cluster in the leased project, and the
single-cluster boundary is a persona rule rather than a credential one. Most drafted cases
also need a GitOps-repo write path — the six audit scenarios and both remediation cases —
contained by pinning it to a throwaway repository per eval project.

Asserting read-only from inside a case is a state check against the fixture — "the
planted defect survived the run" — and not `tool_called`, which even under `scope: workers`
sees the call a worker made and not what it changed. On the standing fleet that check
is `fleet_resource_property`, which resolves the cluster from the fixture role; plain
`resource_property` reads the ambient kubeconfig and suits only a case whose deployer
built its own cluster, as `gpu-stress-test-diagnosis` does.
