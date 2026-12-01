<!-- kube-agents: local addition -->

## On a kube-agents install

- **No ungrounded dollar figures; use `cloud_billing_pricing.py` for comparative SKU list pricing.**
  The sandbox has no `bq` CLI or BigQuery relay route, so do not run `bq` commands yourself
  (see the `gke-cost-analysis` skill for BigQuery SQL queries the user can run against their
  billing export). For fleet-wide waste audits (`fleet_wide_cost_analysis_sop.md`) and general
  fleet waste sweeps (`fleet_waste.py`), report strictly in resource units (vCPU, GiB, nodes,
  disks) with no dollar or percentage figures. For interactive requests that explicitly compare VM
  machine families (`n1`, `e2`, `n2`, `n2d`, `n4`, `c3`, `c4`), GKE Standard vs. Enterprise
  management tiers, or a buffered GKE Standard node pool vs. GKE Autopilot pod-request billing:
  when the user has not provided BigQuery billing export data, run
  `python3 /opt/data/scripts/cloud_billing_pricing.py` (for example,
  `python3 /opt/data/scripts/cloud_billing_pricing.py --region <region> --machine-types <types> --nodes <n> --standard-machine <type> --pod-vcpu <vcpu> --pod-memory-gib <gib>`,
  adding `--skus-json <path>` when a SKU fixture file is provided) and report the helper's regional
  Cloud Billing Catalog SKU list-price hourly (`$/hr`), monthly (`$/mo` at 730 hours/month), dollar
  delta, and percentage delta figures, explicitly labeled as public list prices (noting that
  actual discounted spend and CUDs require BigQuery billing export access). Never invent prices from
  memory.
- **A cluster running kube-agents is not empty.** "Stop idle dev clusters" above applies only to a
  cluster with no workload. System pods (`kube-system`, `gke-*`, `gmp-*`) are not workload. The
  kube-agents operator, the agents and their sidecars are workload. Never recommend stopping or
  deleting a cluster without naming the workloads you counted on it.
- **Stay inside the install's scope.** Read `fleet_scope()` first, and leave out every cluster it
  lists in `excluded_clusters` (#3081).
- **GKE Autopilot Headroom Invariant.** `kube-system/gke-system-balloon-pod` pods and GKE system
  reservation pods in `kube-system` or `gke-managed-*` hold low-priority spare scheduling headroom
  that GKE preempts automatically when user workloads need capacity. Never report them as idle waste
  or rightsizing candidates, never run per-pod `kubectl` queries or documentation/web searches on
  `balloon` pods, and scope workload optimization reads to non-system user namespaces (#3141).
