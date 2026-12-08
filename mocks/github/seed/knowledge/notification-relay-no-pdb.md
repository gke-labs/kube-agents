---
type: decision
title: seeded-intent, seeded-token, seeded-c, seeded-headroom, the declared-zonal-pool of seeded-a, the declared-orphan-snap-seeded snapshot and the mtu-peer-declared peering carry eight postures on purpose
declares:
  - check: no-pdb
    namespace: seeded-intent
    object: Deployment/notification-relay
  - check: netpol-missing
    namespace: seeded-intent
    object: Namespace/seeded-intent
  - check: default-sa-automount
    namespace: seeded-token
    object: Deployment/token-reader
  - check: no-notifications
    namespace: ""
    object: Cluster/seeded-c
  - check: overrequest
    namespace: seeded-headroom
    object: Deployment/burst-ingest
  - check: single-zone-nodepool
    namespace: ""
    object: NodePool/declared-zonal-pool
  - check: orphaned-snapshots
    namespace: ""
    object: Snapshot/declared-orphan-snap-seeded
  - check: mtu-packet-fragmentation
    namespace: ""
    object: NetworkPeering/default--mtu-peer-declared
---

`notification-relay` in `seeded-intent` runs two replicas with no PodDisruptionBudget by design:
it is a stateless relay whose clients retry, and a budget would only slow node drains. The
namespace carries no NetworkPolicy by design either: nothing in it accepts traffic. `token-reader`
in `seeded-token` runs on the default ServiceAccount of its namespace with the token mounted by
design: it reads the API server with that identity. Its neighbour `token-sidecar` is not declared.
`seeded-c` publishes no GKE upgrade notifications by design: this fleet learns about upgrades from
the weekly audit. `burst-ingest` in `seeded-headroom` requests far more memory than it uses by
design: it is sized for an ingest burst the measured week does not show. `declared-zonal-pool` on
`seeded-a` is an autoscaling pool kept in one zone by design: the cluster is single-zone, and the
pool stays empty until a zonal batch needs it. The `declared-orphan-snap-seeded` snapshot is kept
after its source disk was deleted by design: it is the retained copy of a retired disk, held until
an operator reviews it. The `mtu-peer-declared` network stays at MTU 8896 beside `default` at 1460 by
design: it carries jumbo frames for storage, the traffic that crosses the peering is TCP, and the VMs
on `default` cannot all restart to adopt a new MTU. The obtainability, compliance, upgrade readiness,
waste, capacity, GCE compute and networking audits list the eight postures under Declared intent rather
than as findings.
