---
name: gcp-networking-fabric-audit
description: Audits VPC subnet IPAM capacity, Cloud NAT port exhaustion, Private Service Connect routing, VPC peering MTU mismatches, Cloud Armor WAF policies, management ports open to the whole internet, Standard clusters without NodeLocal DNSCache, firewall DENY rules that block load-balancer health checks, firewall rules left by deleted GKE clusters or LoadBalancer Services, and default-deny VPCs missing required GKE firewall rules.
---

# Task

Audit Google Cloud VPC subnet IPAM allocation headroom, Cloud NAT port capacity, Private Service Connect (PSC) reachability, VPC peering MTU mismatches, Cloud Armor WAF policies, world-open management ports, Standard clusters without NodeLocal DNSCache, DENY rules that block load-balancer health checks, firewall rules left by deleted GKE clusters or LoadBalancer Services and default-deny VPCs missing required GKE firewall rules, emitting findings for the `fleet-audit` reporting harness.

# Workflow

## 1. Open the Run, Then Run the Collector

Open the run first with the `fleet-audit` harness's `start` (SOP §0): `finish` refuses a manifest that finished before `start` did, as an earlier run's. Then call the platform_control `fleet_scope` tool (SOP §1) and run the collector with its `collector_args`, verbatim, which hand it the install's declared scope: on an install that declares one the collector refuses a run without them, and a `--project-id` must name a project the tool lists; an install that declares none passes nothing and the collector resolves the SOP §1 project scope itself. It writes the run manifest:

```bash
python3 /opt/data/profiles/platform/skills/gcp-networking-fabric-audit/scripts/networking_audit.py <collector_args from the fleet_scope tool, verbatim, or nothing on an install that declares no scope> --output /opt/data/scratch/manifest_gcp-networking-fabric-audit.json && python3 /opt/data/profiles/platform/skills/fleet-audit/scripts/audit_report.py draft --audit gcp-networking-fabric-audit --manifest-file /opt/data/scratch/manifest_gcp-networking-fabric-audit.json --out /opt/data/scratch/findings_gcp-networking-fabric-audit.json
```

`draft` writes the findings document (`findings_gcp-networking-fabric-audit.json`) from the manifest. Write each `recommendation` and `remediation` in it. The manifest is not a findings document.

## 2. Evaluate Findings Against SOP Checks

Read the manifest and follow `/opt/data/profiles/platform/governance/gcp_networking_fabric_sop.md` §2, which owns the copy rules for `commands`, `checks_not_applicable`, `limitations` and `candidates`. All eleven roster checks are collector-verified; none is yours to hand-run unless a target is `gate-failed` or its `limitations` names a §2.6, §2.8, §2.9 or §2.11 rule as undecided. The rules `firewall-orphaned-service-rule` could not decide are in the target's `notes` when the reason lasts, or its `limitations` when a later run can decide them: copy both verbatim and never check those rules by hand. A check whose read failed is in the target's `checks_unevaluated`, and its `limitations` names that check. Run the collector as the SOP does, without `--check`: that flag narrows a run to the subnet sweep or the project checks, and the manifest it writes leaves the other checks out.

- `subnet-ip-exhaustion`, on each `<project>/<region>/<subnet>` target: Pod ranges from GKE's own utilization fields, primary ranges as a lower bound from VM NICs, internal addresses and forwarding rules.
- `cloud-nat-exhaustion`, `psc-routing-deadlock`, `mtu-packet-fragmentation`, `cloud-armor-false-positive`, `firewall-world-open-ingress`, `missing-nodelocal-dnscache`, `firewall-health-check-shadowed`, `firewall-orphaned-cluster-rule`, `firewall-orphaned-service-rule` and `firewall-default-deny-missing-gke-rules`, on each `project/<project>` target. `firewall-orphaned-service-rule` reads the Services of each cluster a per-Service rule targets, the collector's one Kubernetes read.

Not in this audit: Istio ServiceEntry host collisions are in-cluster objects, checked by `compliance-audit` §2.19 (`serviceentry-host-collision`, in `/opt/data/profiles/platform/governance/compliance_audit_sop.md`).

A manifest with a top-level `error` read no target: do not call `finish`, and report the error.

## 3. Hand Findings to Fleet Audit

Finish the run you opened in step 1 with the `fleet-audit` harness's `finish`, passing `--manifest-file` as the SOP's §5 directs. This stream's `finish` requires that flag, or `--no-collector-manifest` with a reason.
