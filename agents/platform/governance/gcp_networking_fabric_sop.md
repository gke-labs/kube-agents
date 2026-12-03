# SOP: GCP Networking Fabric & VPC IPAM Audit (Daily Governance)

**Purpose:** Sweep all managed VPC networks, subnets, Cloud NAT gateways, Private Service Connect (PSC) endpoints, Cloud Armor security policies, firewall rules and GKE cluster add-ons across target GCP projects for subnet IP exhaustion, NAT port allocation saturation, PSC routing deadlocks, MTU fragmentation mismatches, Cloud Armor policy anomalies, management ports open to the whole internet, DENY rules that block load-balancer health checks, Standard clusters without NodeLocal DNSCache, and firewall rules left by deleted GKE clusters. The question this audit answers for a platform admin is: _which subnets are running out of secondary IP ranges for GKE Pods, where are Cloud NAT gateways dropping connections due to port exhaustion, and which VPCs have MTU mismatches causing packet fragmentation?_ Output is this stream's single GitHub ledger issue, rewritten in place on every run, plus narrow remediation Pull Requests carrying Terraform or manifest fixes for the findings that get promoted.

**Cron:** id `gcp-networking-fabric-audit`, schedule `0 8 * * *` (daily 08:00 UTC).

**Data sources:** `gcloud compute networks ...`, `gcloud compute routers ...`, `gcloud compute forwarding-rules ...`, `gcloud compute security-policies ...`, `gcloud compute backend-services list`, `gcloud compute firewall-rules list`, `gcloud compute instances list`, `gcloud compute addresses list`, `gcloud compute project-info describe` and `gcloud container clusters list`, run once per project in the resolved project scope (§1). The collector, `networking_audit.py` (§2), runs all of them and writes the run manifest.

---

## Execution Checklist

### 0. Open the audit run

```bash
/opt/data/profiles/platform/skills/fleet-audit/scripts/audit_report.py start --audit gcp-networking-fabric-audit [--repo "<owner>/<repo>"]
```

The audit targets the repository with `role: gitops`. `start` and `finish` resolve it without `--repo`, also when more than one repository is registered in `$GITOPS_STATE_CONFIGMAP` (`managed_repos`):

- **Do not loop over the managed repositories, and do not ask the user to choose one.** Run `start` and `finish` once, without `--repo`. If `start` cannot find the `role: gitops` repository, it says so in its `no_forge` note and the run goes on with no forge; never choose a repository yourself.
- **Pass `--repo "<owner>/<repo>"` only when a person names a repository for this one run,** and pass the same `--repo` to `finish`.

Returns `{"issue": <int|null>, "repo":"org/repo", "workspace":"/opt/data/gitops/gcp-networking-fabric-audit/org__repo", "findings_path":"/opt/data/scratch/findings_gcp-networking-fabric-audit.json", "pending_remediation_requests": [<finding_id>, ...], "declared_intent_repos":[…], "declared_intent_searched":[…], "declared_intent_unsearched":[…], "declarations_path":"…"}`. Keep `findings_path`, `workspace`, `declared_intent_repos`, `declared_intent_searched` and `declared_intent_unsearched` from this call: you write into the first two and read the rest in §2a — `declared_intent_repos` is the set the search must cover, `declared_intent_searched` what `start` already read, `declared_intent_unsearched` the repositories (with their pinned `ref`) that are yours to copy and record; `declarations_path` is where `start` filed the notes it found. The obtainability SOP's Step 0 says what each holds in full.

If `pending_remediation_requests` is non-empty, inspect each requested finding in the open issue and write the updated manifest or Terraform file to `workspace` at `remediation.path` before proceeding to step 3 (`finish`).

### 1. Enumerate the target fleet

**Resolve the project scope first.** Call the platform_control `fleet_scope` tool first. When it reports `declared: true`, the scope is its `projects`, every project the install's declared scope resolved to and could read, and nothing else: pass its `collector_args` to the collector verbatim (`--scope-projects …`, with `--scope-unread …` naming the declared projects the install could not read, which the run records as a coverage gap), and run any manual per-project command over that list alone, never over `gcloud projects list`. It also carries `--scope-network-hosts …` when `spec.scope.sharedVpcHosts` declares a host the sweep does not cover: except on a run narrowed with `--project-id`, the collector runs the project-level checks there on Compute reads alone, so the host's firewall rules are measured against the service projects' instances, and the cluster check (2.7) is not applicable there. Its subnets are not swept yet. On such a run, a cluster on a Shared VPC host the run did not read gets a `limitations` line naming the host: never read a project the scope does not name. When no declared project is readable, `collector_args` carries `--scope-unread` alone: pass it anyway, and the collector reports that nothing was readable and exits with a top-level `error`, which §2 handles. An answer that starts with `ERROR:` means the scope is unknown: list nothing and report the error as your one-line summary. When it reports `declared: false` the install declares no scope, and the scope is the host project (`gcloud config get-value project`) plus every project `gcloud projects list --format="value(projectId)"` returns. Run every collection command once per project, passing `--project` explicitly — the ambient default silently audits one project and reports the result as a fleet sweep. On an install with no declared scope the scope is what the agent's identity can read, so an operator narrows it by narrowing the IAM grant; on one with a declared scope, `spec.scope` is the boundary, and the IAM grant follows it. A listing that exits non-zero, or that returns without the host project, cannot say how many other projects exist: sweep the projects you have and add one `scope.skipped` entry, `{"cluster": "project/UNENUMERATED_PROJECTS", "reason": "<the listing's rc and stderr excerpt, or the host project it omitted>"}`, so the run publishes as partial rather than as the whole fleet. A run narrowed on request — someone asks for one project, or the collector is given `--project-id` or `MONITORED_PROJECT_IDS` — records the same entry with the reason `scope narrowed to <projects> on request`: it read no other project, and without the entry `finish` resolves every ledger finding on a project the run never looked at. A project where the API this audit reads is disabled (`SERVICE_DISABLED`, `accessNotConfigured`, `has not been used in project`) holds nothing to audit and counts as empty, not skipped: recording it as a loss would pin every run partial for as long as the project exists. That holds only when the refusal names this project — its id, or the number `gcloud projects describe <project> --format='value(projectNumber)'` prints. A refusal naming another project, such as the credential's quota project, says nothing about this one: record it in `scope.skipped` as a failed read.

The collector (§2) applies all of this itself: it sweeps the `--scope-projects` you pass from `fleet_scope`, else resolves the scope as above, leaves out a project whose own Compute Engine API is off, and hands back `project/UNENUMERATED_PROJECTS` as a `gate-failed` target carrying the reason, the unread declared projects among them. The rules above are for a target you fall back on by hand.

- A target is either a subnet, named `<project>/<region>/<subnet>`, which owes `subnet-ip-exhaustion` alone, or a project, named `project/<project-id>`, which owes the other eight checks. Record `{name, location, project, checks_run}` into `scope.clusters` for each.
- **`checks_run` is mandatory on every scope entry:** Each entry is an object `{"check": "<slug>", "command": "<literal command>"}` naming the exact inspection command executed on that target.
- A project or target you cannot reach goes in `scope.skipped` with a reason string, **and the sweep continues** — one project's permission error never decides the outcome for the rest of the fleet. If a target is partially readable, record the refusal in its `limitations` string.

### 2. Diagnostic checks roster

**Run the collector after §0's `start` and before evaluating any check below by hand.** `finish` refuses a manifest that finished before `start` did, as an earlier run's.

```bash
python3 /opt/data/profiles/platform/skills/gcp-networking-fabric-audit/scripts/networking_audit.py <collector_args from the fleet_scope tool, verbatim, or nothing on an install that declares no scope> --output /opt/data/scratch/manifest_gcp-networking-fabric-audit.json && python3 /opt/data/profiles/platform/skills/fleet-audit/scripts/audit_report.py draft --audit gcp-networking-fabric-audit --manifest-file /opt/data/scratch/manifest_gcp-networking-fabric-audit.json --out /opt/data/scratch/findings_gcp-networking-fabric-audit.json
```

**Then run the precheck on the manifest, before reading it or evaluating any check by hand.**

```bash
python3 /opt/data/profiles/platform/skills/fleet-audit/scripts/audit_report.py precheck --audit gcp-networking-fabric-audit --manifest-file /opt/data/scratch/manifest_gcp-networking-fabric-audit.json
```

The cron prompt of a scheduled run names the flag to add to this command, the same one it names for `finish`; on a run a person asked for, add it to neither. It prints one JSON line. A line carrying `precheck: unchanged` is `finish`'s own line: the collector found the fleet exactly as the last scheduled run left it, so the run has been closed from that run's stored findings document, and nothing in the rest of this SOP is left for you to do — read `silent_ok` from that line and report as the closing step of this SOP says (exactly `[SILENT]` when it is `true`). Any other line (`verdict` with `closed: false`) means nothing was closed: continue this SOP from here as on any run. A `BROKER UNAVAILABLE` line means the credential proxy did not answer: wait for it and run the same `precheck` again. An exit 1 (`FATAL`) means the close died partway, with your findings file put back as it was: run the same `precheck` once more, and if it fails again continue this SOP from here.

`draft` writes the findings document from the manifest: the scope, `checks_run`, and one finding for each candidate with its evidence. Write each `recommendation` and `remediation` in that file, then give it to `finish` as `--findings-file`. Never give the manifest as `--findings-file`. The collector sweeps §1's scope once: the `--scope-projects` you pass from `fleet_scope`, else the scope it resolves itself. Pass `--project-id <id>` only to scope a run to one project the tool lists, with the `collector_args` beside it; the narrowing is recorded as `project/UNENUMERATED_PROJECTS`. On this install's sandbox the collector knows whether a scope is declared and, if it is, refuses a run without the `collector_args`, so the fall-through cannot cross the boundary. Read the manifest before doing anything else:

- Every entry in `manifest.clusters` is one target, carrying one `outcome`. `"collected"` means the collector read that target. A check whose read failed is in the target's `checks_unevaluated`, and its `limitations` names that check. Do not list that check in `checks_run` or `checks_not_applicable`. Do not run the other checks again by hand, except a rule that `limitations` names as undecided (§2.6, §2.8, §2.9). `"gate-failed"` means a read the whole target depends on failed: put it in `scope.skipped` with its `error` as the reason. `project/UNENUMERATED_PROJECTS`, `<project>/UNENUMERATED_SUBNETS` (a project whose subnets could not be listed, or whose listing warned that it may be incomplete and returned no subnet this check counts) and `<project>/UNREAD_SUBNET_USAGE` (a project whose usage reads failed but which owns no subnet entry to name them on) are always `gate-failed` and go in `scope.skipped` the same way. You may instead check a `gate-failed` project target by hand with this section's commands; then record what you ran in its `checks_run` and say in its `limitations` that the collector could not read it.
- A manifest with a top-level `error` read no target at all: do not call `finish`, and report the error as your one-line summary. The collector exits non-zero for it.
- For a `"collected"` target, copy its `commands` list into that target's `checks_run` — minus any entry whose `check` the same target lists in `checks_not_applicable` — and copy its `checks_not_applicable` and `limitations` verbatim. A target owes only the checks its own shape carries, so do not add `checks_not_applicable` entries saying a subnet owes no project-level check or the reverse.
- Every entry in a `"collected"` target's `candidates` is a verified finding: `check`, `object`, `severity`, `excerpt`, `impact` and the `command` that produced it are already computed, and `finish` overwrites your `evidence` with the collector's. What is still yours to write is the `title`, the `recommendation`, and for a `kind: manifest` remediation the file itself (§3).
- Pass `--manifest-file /opt/data/scratch/manifest_gcp-networking-fabric-audit.json` to `finish` (§5) so it cross-checks your `checks_run` against what the collector ran. This stream's `finish` requires it, or `--no-collector-manifest` with a reason, which reports the run partial.

#### 2.1 Subnet primary and secondary IP range exhaustion (`subnet-ip-exhaustion`)

- **Severity**: `critical`
- **Command**: the collector's subnet sweep, recorded on each subnet target as its `subnets list`, `container clusters list`, `instances list`, `addresses list` and `forwarding-rules list` reads joined with `&&`. `gcloud compute networks subnets list-usable` returns ranges but no usage, so it cannot answer this check.
- **What it measures**: Pod (secondary) ranges from GKE's own utilization fields in `gcloud container clusters list` (`defaultPodIpv4RangeUtilization`, each node pool's `podIpv4RangeUtilization`, `additionalPodRangesConfig`), which count allocated per-node blocks, the unit that runs out. Primary ranges as a lower bound: the unique internal IPs held by VM NICs, reserved internal addresses and forwarding rules, plus the 4 addresses GCP reserves in every range; serverless connectors and Google-managed endpoints are not counted. It skips proxy-only, PSC and NAT subnets (a `purpose` other than `PRIVATE` or `PRIVATE_RFC_1918`): Google manages their allocations and no read can count them, so they appear nowhere in the document — not measured, not as a gap. A Shared VPC host subnet in a swept project is measured against the clusters and VMs of every project in scope, not only the host's (a declared host outside `projects` has its subnets left unswept, and an entry for a host subnet that carries a swept cluster's Pod range says so), and a Pod range whose host subnet could not be listed is still reported, as an entry whose `limitations` says so.
- **Condition**: Subnet primary or secondary Pod IP range has < 15% available IP address capacity remaining.
- **Gaps**: a subnet target's `limitations` names the read of that subnet's own project that failed, such as Pod ranges not read; copy it with the target. A read that exits 0 but warns that its results may be incomplete (some regions or zones did not respond) is a partial read, and the `limitations` of that project's subnet targets names it the same way. A Pod range whose host subnet was not listed is still reported, on an entry whose `limitations` says only its Pod ranges were measured. A run with no subnet target reports the gap "no subnet targets were audited", and the run is partial. Do not try to remove that gap.
- **Remediation**: Expand subnet CIDR or allocate additional secondary IP range in Terraform VPC definition. The collector computes the finding; write it `kind: manual`, and promote it to `kind: manifest` per §3 only once you have found the Terraform file that defines the subnet.

#### 2.2 Cloud NAT gateway port allocation saturation (`cloud-nat-exhaustion`)

- **Discovery:** `gcloud compute routers list --project=$PROJECT --format=json` — binds `$ROUTER` and `$REGION`, and each entry of the router's `nats[]` binds a `$NAT`; run the command below once per gateway. A router with no `nats` entry is a BGP router, not a NAT gateway: skip it rather than reading its empty mapping as a gateway without IPs. A project with no NAT router has nothing to inspect: record the check in `checks_run` with the discovery command, not in `limitations`.
- **Command:** `gcloud compute routers get-nat-mapping-info $ROUTER --nat-name=$NAT --region=$REGION --project=$PROJECT --format=json`, corroborated by `routers list` (each NAT's `natIpAllocateOption`/`maxPortsPerVm`) and `routers get-status` (`result.natStatus[].autoAllocatedNatIps`).
- **`--nat-name` is not optional.** Unfiltered, `get-nat-mapping-info` returns every VM behind every gateway on the router. Compared against each gateway's own ceiling in turn, that measures one gateway's VMs against another's limit: a VM drawing 4096 ports from a dynamic gateway reads as 6400% of a static gateway's 64. Read once per gateway.
- **Flag when:** a NAT gateway is `AUTO_ONLY` with no auto-allocated external IP at all, or — **only where `enableDynamicPortAllocation` is on** — any VM's `interfaceNatMappings[].numTotalNatPorts` is `>= 80%` of that NAT's `maxPortsPerVm`. **A NAT that never overrode the field has no field:** `routers list` omits `maxPortsPerVm`, and the ceiling is then GCP's default of 65536. Use the default rather than passing over the gateway, which reads as clearing it.
- **Never measure a static gateway's ports.** With dynamic port allocation off, Cloud NAT reserves each VM exactly `minPortsPerVm`, so `numTotalNatPorts` _is_ the ceiling, the ratio is the constant 1.0, and every VM behind every stock gateway clears the 80% bar. Flagging on it reports `critical` port exhaustion fleet-wide, daily, on an install with no exhaustion anywhere. A static gateway that has genuinely run out shows up as a VM with no mapping at all — indistinguishable here from a VM that is simply idle, so report nothing rather than inventing a ratio.
- **Do NOT flag:** a `MANUAL` NAT IP allocation that still has addresses assigned; a VM under 80% of its port ceiling; any VM behind a gateway with dynamic port allocation off.
- **Severity:** `critical`.
- **Impact:** "VMs that exhaust their NAT port allocation see new outbound connections silently fail, which for a GKE node means pods lose egress with no error at the workload layer."
- **Remediation:** `kind: manifest`. Raise `maxPortsPerVm`, or add NAT IP addresses to the Cloud Router specification in Terraform. A port finding only ever names a dynamic-allocation gateway, so `minPortsPerVm` is never the ceiling that was breached.

#### 2.3 Private Service Connect endpoint routing deadlock (`psc-routing-deadlock`)

- **Command:** `gcloud compute forwarding-rules list --project=$PROJECT --format=json`
- **List unfiltered and select in the check.** `--filter="target:ServiceAttachment"` asks gcloud's `:` operator to match a plural, differently-cased substring inside a URL, and the check re-tests `serviceAttachments` in the target anyway. The filter therefore buys nothing, and if its semantics ever shift it returns an empty list, which reads as `CLEAN` rather than as an error — a blind check that reports the same word as a healthy one.
- **Flag when:** a forwarding rule targeting a Private Service Connect service attachment carries `pscConnectionStatus: REJECTED` or `pscConnectionStatus: CLOSED`.
- **Do NOT flag:** a PSC forwarding rule in `ACCEPTED` status; a forwarding rule whose target is not a service attachment at all.
- **Severity:** `major`.
- **Impact:** "Traffic aimed at this Private Service Connect endpoint cannot reach its target service; consumers see connection failures with no signal at the VPC layer."
- **Remediation:** `kind: manual`. Repair the target service attachment reference or update the forwarding rule's routing in Terraform — the correct target is a fact about the producer service this audit cannot read.

#### 2.4 VPC network MTU packet fragmentation mismatch (`mtu-packet-fragmentation`)

- **Command:** `gcloud compute networks list --project=$PROJECT --format=json`
- **Flag when:** two networks are joined by an `ACTIVE` VPC peering and their MTUs differ. This is a mismatch between two peered networks, never an absolute threshold — a single network's own MTU (1460, 1500, or otherwise) is a choice, not a defect, and packets only fragment where two different choices meet at a peering.
- **A missing `mtu` key means 1460, not unknown.** `networks list` omits the field on every network still at the default, so treating absence as unreadable skips the pair and leaves the check unable to fire on the mismatch that actually happens: a default network peered with one raised to 8896. Both sides would have to have been overridden, to different values, before that reading saw anything at all.
- **Do NOT flag:** a peering that is not `ACTIVE`; two peered networks at the same MTU, whatever the shared value is; a network with no peerings at all; a peering whose other end is not in this listing — a VPC in another project is genuinely unread, and defaulting it to 1460 would invent a mismatch.
- **Severity:** `major`.
- **Impact:** "Packets crossing this peering at the larger MTU get fragmented or dropped, which shows up as intermittent, hard-to-diagnose latency and retransmits rather than a clean failure."
- **Remediation:** `kind: manual`. Align both networks' MTU to the smaller of the two, or to 1500 if the larger side can be raised — either changes a network's core configuration, which this audit does not have enough context to propose automatically.

#### 2.5 Cloud Armor security policy evaluation anomalies (`cloud-armor-false-positive`)

- **Command:** `gcloud compute security-policies list --project=$PROJECT --format=json`, cross-referenced against `gcloud compute backend-services list --project=$PROJECT --format=json` to find which policies protect a production-looking backend.
- **Flag when:** a security policy attached to at least one production-looking backend service carries a rule in `preview` mode (excluding GCP's implicit default rule at priority `2147483647`), or the policy has two or more rules sharing one `priority`.
- **Do NOT flag:** a policy attached only to backends whose name has a token equal to a non-production token (`test`, `staging`, `stage`, `dev`, `sandbox`, `qa`), after the name is split on each character that is not a letter or a digit and the digits at the end of each token are removed (`api-dev2` is non-production; `device-gateway` is not); a policy attached to no backend service at all, which governs no traffic; the implicit default rule's own priority collision with itself. The production-backend condition governs both limbs above, the priority collision as much as the preview rule — an unenforced policy is a housekeeping note, not a finding this stream publishes.
- **Severity:** `minor`.
- **Impact:** "A preview-mode rule on a production backend logs matches without enforcing them, so the WAF looks like it is protecting traffic it is only observing; conflicting priorities make the effective policy unpredictable."
- **Remediation:** `kind: manual`. Take the validated rule out of preview mode and resolve the conflicting priorities — which of two colliding rules should win is a policy-intent judgment this audit cannot make.

#### 2.6 Management ports open to the whole internet (`firewall-world-open-ingress`)

- **Command:** `gcloud compute firewall-rules list --project=$PROJECT --format=json`, cross-referenced against `gcloud compute instances list --project=$PROJECT '--format=json(name,selfLink,zone,status,networkInterfaces,tags,serviceAccounts)'` to find which instances the rule can actually reach, and against `gcloud compute forwarding-rules list --project=$PROJECT --format=json` to find the load balancers the rule names. The subnet sweep and this check share one `instances list` read per project. If the `forwarding-rules list` read fails, the project target's `limitations` says that the load-balancer path was not measured. This check reads only the firewall rules of the network. Hierarchical firewall policies apply first and can deny what a rule allows. A network firewall policy can allow what no rule allows. This check reads neither policy, and the excerpt says so.
- **Flag when:** an enabled `INGRESS` rule names `0.0.0.0/0` or `::/0` in `sourceRanges`, its `allowed` block covers a management port over TCP, and at least one instance on that network holds an external IP inside the rule's target scope. Only a live instance counts: `RUNNING`, `STAGING`, `PROVISIONING` or `REPAIRING`. A stopped instance can keep a static IP but accepts no connection. The collector does the test for each external address of the instance on the rule's network. Internet traffic arrives only at an external address, so internal addresses do not count. If the allow has `destinationRanges`, the address must be in one of them. The management ports are remote access (22, 3389), the control plane's own (2379, 2380, 10250), and the datastores (1433, 3306, 5432, 6379, 9200, 27017) — ports whose service admits a caller on a credential, so opening one to the internet makes that credential the whole perimeter.
- **The instance read is not optional, for the reason §2.5 refuses to flag an unattached Cloud Armor policy.** A firewall opens a port on the instances it targets. An instance with no external address gets no internet traffic directly. Such a rule is a latent misconfiguration, not the exposure this check's impact describes, and publishing it as one would be a `critical` finding nobody can reproduce. An external passthrough Network Load Balancer is the exception: it keeps its own IP as the packet destination, so its backends get internet traffic with or without an external address. The collector decides this path only where the allow's `destinationRanges` name the IP of an external passthrough forwarding rule as a single address (`/32` or `/128`), and the forwarding rule carries the port and sends to a backend service, a target pool or a target instance, not to a proxy. That is the shape a GKE `LoadBalancer` Service writes. The excerpt then names the forwarding rule and its IP. The collector does not read the load balancer's backends, so it names each live instance in the rule's target, and the excerpt says so. Other load-balancer paths are a blind spot.
- **The instance count is a floor, and the excerpt says "visible to the audit identity" because of it.** `compute instances list` does not return GKE Autopilot node VMs to a caller holding project `roles/compute.viewer`: they answer 404 rather than 403, with no deny policy, IAM condition or org policy involved, and the grant that does return them is Owner. Understating a `critical` finding's blast radius costs nothing; what the blindness can cost is a finding, when a rule scoped by `targetTags` matches only invisible nodes and is dropped below as governing no traffic. A _target-scoped_ rule is undecided when no visible instance carries its target. A rule without a target is undecided when it reaches no visible instance and its network holds a GKE Autopilot cluster: the collector finds those networks in the subnet sweep's `clusters list` read. A rule without a target on a network with no Autopilot cluster stays clear. The collector names each undecided rule in the project target's `limitations`, which holds the run partial. That sentence and its §2.8 and §2.9 counterparts are the only places on a `collected` target where a check is yours to confirm by hand, for example where the tag names an Autopilot cluster's node pool. A rule whose visible target instances are all stopped, all without an external address, or all blocked by a DENY is decided for those instances, and the collector does not flag it. Invisible Autopilot nodes that carry the same target stay a blind spot.
- **An `allowed` entry with no `ports` key opens every port, not none.** That is the API's encoding — it is how `default-allow-internal` and every `gke-<hash>-all` rule are written — so reading absence as "names no ports" lets the rule that opens all 65535 read cleaner than the one that names 22.
- **Do NOT flag:** a rule opening only web ports (80, 443, 8080) — GKE writes one `k8s-fw-<hash>` rule per LoadBalancer Service, opening exactly that to `0.0.0.0/0` because the Service asked it to, and admitting the web ports reports every LoadBalancer in the fleet as `critical` daily; a rule whose `sourceRanges` are all narrower than the whole internet; a disabled rule or an `EGRESS` one; a rule scoped by `targetTags` or `targetServiceAccounts` that no instance holding an external IP carries; a port that an `INGRESS` DENY blocks on an instance — precedence makes the allow unreachable there, and a hardened VPC often puts a blanket deny under narrow allows. A DENY blocks a port on an instance when it has higher or equal priority (a lower or equal number: a deny wins a tie), is on the same network, has a world source range in the family of the external address (`::/0` alone does not block traffic to an IPv4 address), has a target that includes the instance (no target, a tag the instance carries, or its service account), and has `destinationRanges` that contain that external address, if it has any. The collector decides this for each external address of the instance on the rule's network. The instance read carries the tags, the service accounts and the addresses, so the collector decides this for each instance. An instance where a DENY blocks every port the allow opens, on every external address, is not reachable through that allow. The excerpt names only the ports that are reachable on the reported instances. Also do NOT flag an IPv6-only allow on an instance with no external IPv6 address: the allow reaches only an external IPv6 address.
- **Severity:** `critical`.
- **Impact:** "Any host on the internet can open a TCP connection to these ports on the instances named, so whatever authenticates on the far side of the port is the entire perimeter."
- **Remediation:** `kind: manifest`. Declare a Config Connector `ComputeFirewall` for the rule in the reconciled GCP directory, with `spec.sourceRanges` narrowed to `35.235.240.0/20` — the IAP TCP-forwarding range — in place of the world range, and everything else copied from the live rule. Config Connector acquires an existing rule of the same name rather than failing on it, so the object adopts the rule the finding names instead of creating a second one. Narrow rather than delete: `gcloud compute ssh --tunnel-through-iap` keeps working through the IAP range, so the fix closes the internet without removing the access path, and a manifest that deletes the rule outright leaves nothing for a reviewer to compare against. **A rule the excerpt says GKE wrote for a Service** (`the rule written by GKE for Service(s) <namespace>/<name>`) is the exception: GKE reconciles it back, so do not adopt it, and name no `gcloud compute firewall-rules delete` or `update` for it in the recommendation or the note (a carried one gives way to yours only when yours names none). Write it `kind: manual`, and in `recommendation.action` name the Service and set its `spec.loadBalancerSourceRanges` to the ranges that need the port, which GKE then writes into the rule. **Do not propose private nodes as the fix**, however obviously it presents itself when every instance in the excerpt is a GKE node holding a public address. Taking the external IPs away is the larger correct change and the wrong one to derive from this finding: a private node reaches Artifact Registry only through Cloud NAT, so on a project whose `cloud-nat-exhaustion` scope entry recorded no NAT gateway (only the `routers list` read, no `get-status`) — §2.2's own read establishes this, at no extra cost — flipping `enablePrivateNodes` stops every image pull in the fleet. Name it in `recommendation.rationale` as the alternative considered and rejected, with the router count as the reason.

#### 2.7 Standard cluster without NodeLocal DNSCache (`missing-nodelocal-dnscache`)

- **Command:** `gcloud container clusters list --project=$PROJECT '--format=json(name,id,location,subnetwork,networkConfig,ipAllocationPolicy,nodePools,autopilot,addonsConfig,nodePoolAutoConfig)'`. The subnet sweep and this check share one `clusters list` read per project. On a declared Shared VPC host outside the sweep the install holds no cluster read, and the check is in `checks_not_applicable`.
- **Flag when:** a cluster that is not Autopilot does not carry `addonsConfig.dnsCacheConfig.enabled: true`. Without the add-on every Pod DNS lookup is a UDP request to the `kube-dns` ClusterIP that takes a conntrack entry on the node, and `ndots:5` search-path expansion turns one application lookup into several.
- **A missing `dnsCacheConfig` key means off, not unknown.** The listing omits the block on a cluster that never enabled the add-on, so reading absence as unread would skip exactly the clusters this check is for.
- **Do NOT flag:** an Autopilot cluster, where the cache is always on and cannot be turned off; a cluster that uses Cloud DNS for GKE (`networkConfig.dnsConfig.clusterDns: CLOUD_DNS`), whose Pods resolve at the metadata address and send no lookup to `kube-dns` once its nodes are re-created (a Standard cluster that moved to Cloud DNS keeps `kube-dns` for its Pods until then, and the listing does not show which DNS provider the nodes of each node pool use, so this check does not see that interval); a cluster the declared scope excludes (`--scope-exclude-clusters`), which the collector drops before it judges; a cluster whose listing carries no `addonsConfig` at all, which is unread and is named in the target's `limitations`; a project whose Kubernetes Engine API is off, which holds no cluster (the collector lists the check in that target's `checks_not_applicable`).
- **Severity:** `minor`. The finding names a latency and dropped-lookup risk under load, not an outage in progress.
- **Impact:** "Every Pod DNS lookup goes to the kube-dns ClusterIP and takes a conntrack entry on its node, so lookups slow down under load and are dropped when the table fills."
- **Remediation:** `kind: manual`. `gcloud container clusters update <cluster> --location <location> --update-addons=NodeLocalDNS=ENABLED`, in a maintenance window: the change re-creates the cluster's nodes. This audit never runs it.

#### 2.8 A DENY that blocks load-balancer health checks (`firewall-health-check-shadowed`)

- **Command:** the same two reads as 2.6: `gcloud compute firewall-rules list --project=$PROJECT --format=json` and the `instances list` read, made once per project and shared. A Shared VPC host's rules are measured against the instances of every project in scope, as in 2.6.
- **Flag when:** an enabled `INGRESS` DENY overrides an enabled `INGRESS` allow of the Google Cloud health-check probe ranges, and at least one live instance (`RUNNING`, `STAGING`, `PROVISIONING` or `REPAIRING`) is in both rules' targets. The probe ranges are `35.191.0.0/16`, `130.211.0.0/22` (gone from Google's probe table, but GKE still writes it into its health-check rules and managed-instance-group autohealing still names it), the regional external passthrough Network Load Balancer ranges `209.85.152.0/22` and `209.85.204.0/22`, the global external passthrough Network Load Balancer ranges `136.124.104.0/22` and `136.124.108.0/22`, and the IPv6 ranges `2600:2d00:1:b029::/64`, `2600:1901:8001::/48`, `2600:1904:7::/48` and `2600:1904:8::/48`. A DENY overrides the allow when all of these hold:
  - it is on the same network, at the allow's priority or above (a lower or equal number: a deny wins a tie);
  - its `destinationRanges`, if it has any, hold the instance's internal IPv4 address (`networkIP`) or overlap one of its alias IP ranges, on its interface on that network: proxy load balancers probe the first, `GCE_VM_IP_PORT` NEGs a Pod IP in the second. Which Pod IPs hold a backend is not read, so a range over one Pod IP reports the whole node; the excerpt names the instances that matched only through part of an alias range. Such a DENY blocks only the probes of an address family it has a destination range in, so an IPv4 destination blocks no IPv6 probe;
  - its source ranges contain at least one probe range the allow names, in that address family (`0.0.0.0/0` contains the IPv4 ones, `::/0` the IPv6 ones). It blocks the probes from those ranges and no others, and the excerpt names the ones no higher-priority allow admits;
  - it applies to the instance: no target, or a target tag or service account the instance carries. GCP decides each rule per instance, so a DENY with a narrower target than the allow still blocks the instances that carry both;
  - it denies every TCP port the allow opens. An entry with no `ports` key covers every port, and `all` and the IANA number `6` count as TCP.
- **The instance read is not optional, for the reason 2.6 gives.** A DENY over the probe ranges on a network with no backend blocks nothing anyone is using: a latent misconfiguration, not a load balancer losing its backends. The instance count is a floor, as in 2.6: GKE Autopilot nodes are not visible to the audit identity. A DENY whose shadowed allows reach no visible instance is undecided when an allow is target-scoped and no visible instance carries its target, or when an allow has no target and its network holds an Autopilot cluster or the clusters of its project or network could not be read. A DENY whose `destinationRanges` are all single addresses (GKE's per-load-balancer rules, aimed at an IP no instance holds) is never undecided; one with a wider range follows the same rule as any DENY. The collector names each undecided DENY in the project target's `limitations`; confirm each by hand.
- **Blind spots, which the excerpt names.** No load balancer is read: a backend here is any live instance in both rules' targets, whether or not a load balancer sends to it. Hierarchical and network firewall policies are not read either. A hierarchical policy is evaluated before the VPC rules, so an organisation-level "allow Google health checks" rule in one makes the DENY harmless; a network firewall policy is evaluated after them by default. Envoy-based load balancers probe hybrid or regional internet network endpoint groups from the proxy-only subnet, not from these ranges. The probe's port is not read either, so a DENY that blocks only some of the ports an allow opens is not flagged. Destination ranges are matched against the instances' own addresses, not a load balancer's IP, so a passthrough Network Load Balancer's probes, which keep its IP as their destination, are not measured; nor are IPv6 destination ranges.
- **One finding per DENY, not per pair.** A blanket DENY can shadow several allows. The finding's object is the DENY, and the excerpt names the shadowed allows that reach a visible instance (the first three, then a count), without a `FirewallRule/` prefix. When GKE wrote a shadowed allow for a LoadBalancer Service, the excerpt names that Service (`the shadowed allow(s) written by GKE for Service(s) <namespace>/<name>`; §2.9 says how): name it in the recommendation as the load balancer whose backends lose their probes.
- **Do NOT flag:**
  - a DENY whose `destinationRanges` hold no address of a live visible instance in both targets, such as GKE 1.35.1+'s `k8s-fw-<hash>-deny` and `k8s2-…-deny` rules from `0.0.0.0/0`, aimed at one load balancer's IP, which no instance holds;
  - a DENY at a lower priority than the allow (a higher number), or an instance that other enabled allows matching it, with no `destinationRanges` and at a higher priority than the DENY, admit first: between them they open every port the allow opens to each probe range the DENY blocks, each range inside one of their source ranges. GCP applies the highest-priority rule that matches each instance, so a fix allow on another tag the backends carry counts. That is the remediation below;
  - a DENY that names only source tags or source service accounts;
  - a DENY whose ports cover only part of the allow's, such as GKE's `gke-<cluster>-<hash>-exkubelet` (tcp:10255) or a "deny tcp:22 from the internet" rule under a tcp:1-65535 health-check allow;
  - a DENY whose target holds none of the allow's live visible instances, unless it is undecided as above;
  - a disabled or `EGRESS` rule;
  - an allow none of whose live instances the audit can see, unless it is undecided as above.
- **Severity:** `major`. The finding names instances a load balancer would mark unhealthy if they are its backends, not data exposed.
- **Impact:** "Health-check probes to the instances named are dropped on these ports, so a load balancer whose backends they are marks them unhealthy and stops sending them traffic, with no error at the workload layer."
- **Remediation:** `kind: manual`. Add an allow of the probe ranges for the backends' ports at a higher priority than the DENY (a lower number), or narrow the user-owned DENY with a target tag or destination ranges that leave out the backends' internal and alias IP addresses; the next run verifies either. **Never adopt or edit a GKE-managed rule** (`k8s-*`, `k8s2-*` or `gke-*`) through Config Connector or `gcloud`: GKE reconciles those rules back, and the change is lost or fights the controller. This audit never runs the change.

#### 2.9 A GKE firewall rule left by a deleted cluster (`firewall-orphaned-cluster-rule`)

- **Command:** the 2.6 `firewall-rules list` and `instances list` reads, the subnet sweep's `clusters list` read (2.7), and `gcloud compute project-info describe --project=$PROJECT '--format=json(xpnProjectStatus)'`, which says whether the project is a Shared VPC host; each is made once per project, except that a declared Shared VPC host the run reads outside the sweep makes only the `firewall-rules list` and `instances list` reads. Each project's rules are measured against the clusters and instances of every project in scope.
- **Flag when:** a rule named like the ones GKE writes (`gke-…`, `k8s-…` or `k8s2-…`) has target tags, and every one is a GKE node tag, `gke-<cluster>-<id>-node`, whose `<id>` (the first eight hex characters of a cluster's `id`) belongs to no cluster that any clusters read of the run returned, and no listed instance (its `tags.items`, whatever its state) or listed cluster (a node pool's `config.tags`, or Autopilot's `nodePoolAutoConfig.networkTags.tags`) still carries any of those tags. GKE gives every node of a cluster that tag and aims every rule it writes for the cluster and its load balancers at it, so a rule whose every target names a cluster that is gone governs no node. GKE can cut the cluster name in the tag short, so the collector matches on the id, never on the name.
- **Undecided, not flagged.** The collector names each such rule in the project target's `limitations`, with the reason; confirm each by hand. A rule is undecided when its project is a Shared VPC host (`xpnProjectStatus: HOST`, or a declared host the run reads outside the sweep, which makes neither that read nor a clusters read: its GKE rules can serve service projects the scope does not hold; the reason then also names a run that did not read every project in scope and any failed or partial clusters read), when that read failed (the reason carries its error), when the rule's own project's clusters read was partial or gave a cluster no `id`, when its instances read was partial (a VM left out can carry the tag; for a host, any project's partial or failed instances read), when clusters or instances of another project in scope sit on the rule's network (a Shared VPC network, whose host can serve service projects outside the scope), when a listed instance or node pool still carries one of its target tags (the reason names them: the tag outlived its cluster but is in use), or when the rule was created after the run began. A project that is not a host serves only its own clusters, so another project's failed read, a run narrowed to one project, or its own Kubernetes Engine API being off does not hold its rules. A failed `firewall-rules list` or clusters read of the rule's own project puts the check in `checks_unevaluated`. Copy the `limitations` sentence verbatim either way. Write a finding for an undecided rule only when your hand check listed the clusters of every project that can use the rule's network (for a host, each project `gcloud compute shared-vpc list-associated-resources <project>` names), none carries the tag's id, no instance or node pool there carries the tag, and no managed instance group there (`gcloud compute instance-groups managed list --project=<each>`) can bring one back from a template you have not ruled out with its owner, since the audit's commands cannot read instance templates; its `evidence.excerpt` starts `confirmed by hand:` and its `command` is the reads you ran. Otherwise it stays in `limitations` alone.
- **Which Service a rule belongs to.** GKE writes the owning Service into the description of each rule it makes for one LoadBalancer Service, as JSON: `kubernetes.io/service-name` on `k8s-fw-…` and per-Service `k8s-…-http-hc` rules, `networking.gke.io/service-name` on `k8s2-…` rules. The collector reads it from the rule itself, with no other read, and the excerpt says `the rule written by GKE for Service(s) <namespace>/<name>`; 2.6 excerpts carry the same clause, and 2.8 excerpts `the shadowed allow(s) written by GKE for Service(s) …`. Best effort: a rule with no description, one that is not JSON or a hand-written one names no Service, and a named Service may no longer exist. The L7 Ingress rule (`k8s-fw-l7--…`) and the shared health-check rules (`k8s-<id>-node-http-hc`, `k8s-<id>-node-hc`, `k8s2-<uid>-l4-shared-hc-fw`) name no Service; they target the node tag like the rest, so they are judged the same way.
- **Do NOT flag:** a rule with any other name, even one aimed at a GKE node tag (a person wrote it); a GKE rule with no target, with a target service account, or with a target tag that is not a GKE node tag; a rule with a target tag of a cluster that some project in scope lists, in any state (a cluster being deleted is listed until it is gone, and GKE deletes its rules with it).
- **Blind spot, which the excerpt names.** The check trusts GKE's naming: a rule a person named like GKE's (`gke-…`, `k8s-…`) and aimed at a gone cluster's node tag reads as GKE's. The verdict holds for the clusters and instances listed when the run read them; GKE Autopilot node VMs are not listed, so their tags are read from `nodePoolAutoConfig`. Instance templates are not read: a managed instance group scaled to zero whose template carries the tag reads as nothing carrying it. A dead GKE DENY (such as `gke-…-exkubelet`) acts the other way, and the excerpt says which way each rule acts. Every host's rules are undecided, so the clusters that can own a flagged rule are its own project's, and those were all listed.
- **Severity:** `minor`. Nothing the audit read carries the rule's tag today.
- **Impact:** "The rule outlived the cluster whose nodes it targets: no VM or node pool the audit read carries its tag, but it still applies to any VM that later carries the tag, and nothing will remove it."
- **Remediation:** `kind: manual`. In `recommendation.action`, confirm the cluster is gone in every project that can use the network (`gcloud compute shared-vpc list-associated-resources <project>` when the project is a Shared VPC host, then `gcloud container clusters list --project=<each>`) and that nothing there carries the tag (`gcloud compute instances list --project=<each> --filter='tags.items=<tag>'`, each cluster's node-pool and Autopilot tags in that clusters listing, and each managed instance group's template, asked of its owner), and only then delete the rule: `gcloud compute firewall-rules delete <rule> --project=<project>`. Deleting a confirmed orphan is the only change to a GKE rule this audit proposes: never edit, narrow or adopt one (2.8), and never propose deleting a rule this run did not flag. This audit never runs the change.

### 2a. Check declared intent before reporting a posture

One check judges a **posture** — a shape an owner may have chosen on purpose — rather than a fault: 2.4 `mtu-packet-fragmentation`. It compares two values the owner set, the MTU of each peered network, and reads nothing live. Two peered networks kept at different MTUs on purpose — a jumbo-frame storage or Interconnect network beside a 1460 network whose VMs cannot all restart to adopt a new MTU, where the traffic that crosses the peering is TCP and MSS negotiation absorbs the difference — is a choice an owner may declare. Every other check in §2 is a fault no declaration excuses: a range with under 15% free, a VM at its NAT port ceiling, a rejected PSC connection, a preview or duplicate-priority Cloud Armor rule on a production backend, a management port open to the internet on a live external address, a DENY that blocks the health-check probes of live backends, a Standard cluster without NodeLocal DNSCache, a GKE rule left by a deleted cluster. Each of those declared in a repository is a declared bug, and it stays a finding.

The step is the one the obtainability SOP's §4a describes, and the harness does its half the same way here:

- **The harness searches first.** `start` reads every repository in `declared_intent_repos` (the GitOps repository plus each `context_repos` entry) for OKF notes whose frontmatter carries a `declares:` list, files what it finds at `declarations_path`, and lists each repository it read completely under `declared_intent_searched`. `finish` moves every 2.4 finding a filed declaration covers to `declared` (§4) itself. A candidate a note covers is still written to `findings`: `finish` is what moves it, and a candidate you leave out because you found the note yourself is declared by `finish` from the collector's manifest when a note covers it, without your evidence.
- **What counts as a declaration.** An item `{check, namespace, object}`, optionally `cluster` and `expires`, with `check` the slug `mtu-packet-fragmentation`, `namespace` the empty string written out as `namespace: ""` (the finding sits on a project target with no namespace; an omitted key or a YAML null is skipped with a WARNING, not read as empty, and a namespace written on the item, or on the finding, is read as empty) and `object` as the finding names it: `NetworkPeering/<a>--<b>`, the two network names in the order the finding spells them (the collector sorts the pair), never a `Network/` or a `Project/` — the validator rejects a `declared` entry whose object is anything but a `NetworkPeering/`. `cluster`, when present, is the finding's `project/<project-id>`; omitted, the item is fleet-wide and covers every project whose pair matches. The match is case-blind on those fields, scoped `(check, cluster, namespace, object)` first and fleet-wide second. An item with any other slug, a missing field or an `object` that is not `Kind/name` is skipped with a WARNING (an item that belongs to another stream is noted, not warned about), and the rest of the note still counts. Body text is never read. `expires` is the last day the item stands (`YYYY-MM-DD`, UTC); what a lapsed item does is the obtainability SOP's §4a: the posture stays a finding, with a _Declared intent expired_ line naming the note and the date.
- **Where the harness looks**, how it records the commit it read, what you do for a repository it could not read, and what a search you could not complete means are the obtainability SOP's §4a, word for word: a repository `start` read completely needs nothing from you; one it could not read is one you copy, grep and record yourself under `declared_intent_searched` as `owner/name@sha`, or leave as the coverage gap it is. Never write a `declared` entry for a declaration you did not read.
- **A step you skipped is visible, not silent.** Whenever any project target's `checks_run` names 2.4, `finish` requires `declared_intent_searched` to cover every slug in `declared_intent_repos`. Anything less is no search: `finish` withholds every 2.4 finding, the other eight checks publish, the ledger names each withheld posture under _Declared intent not searched_, and the run is `partial`.

### 3. Generate remediation artifacts

For promoted findings requiring `kind: manifest` remediation, write the updated Terraform or manifest file to `remediation.path` resolved within the `workspace` GitOps repository:

- Discover the target configuration from existing repository paths (e.g., `terraform/modules/vpc/subnets.tf`).
- Never invent phantom paths or write manifests to directories outside the reconciled GitOps hierarchy.

### 4. Emit findings.json

Fill the drafted document at `findings_path` in place, as step 3 of the skill says and never as one tool call that carries the whole document, with `audit: "gcp-networking-fabric-audit"`, `scope.clusters` listing every target you queried — each carrying the `checks_run` list §2 required and, where §2 recorded them, that target's `checks_not_applicable` entries and `limitations` string — and `scope.skipped` listing only the targets you could not read.

`command` in `checks_run` is the literal inspection command executed, and anything under eight characters is rejected.

Every finding must conform to the full findings schema:

```json
{
  "audit": "gcp-networking-fabric-audit",
  "scope": {
    "clusters": [
      {
        "name": "proj-1/us-central1/gke-pods-subnet",
        "location": "us-central1",
        "project": "proj-1",
        "checks_run": [
          {
            "check": "subnet-ip-exhaustion",
            "command": "gcloud compute networks subnets list --project=proj-1 '--format=json(name,region,ipCidrRange,secondaryIpRanges,purpose,selfLink)' && gcloud container clusters list --project=proj-1 '--format=json(name,id,location,subnetwork,networkConfig,ipAllocationPolicy,nodePools,autopilot,addonsConfig,nodePoolAutoConfig)' && gcloud compute instances list --project=proj-1 '--format=json(name,selfLink,zone,status,networkInterfaces,tags,serviceAccounts)' && gcloud compute addresses list --project=proj-1 --filter=addressType=INTERNAL '--format=json(address,subnetwork)' && gcloud compute forwarding-rules list --project=proj-1 '--format=json(IPAddress,subnetwork)'"
          }
        ]
      },
      {
        "name": "project/proj-1",
        "location": "global",
        "project": "proj-1",
        "checks_run": [
          {
            "check": "cloud-nat-exhaustion",
            "command": "gcloud compute routers list --project=proj-1 '--format=json(name,region,nats)' && gcloud compute routers get-status nat-router --region=us-central1 --project=proj-1 --format=json"
          },
          {
            "check": "psc-routing-deadlock",
            "command": "gcloud compute forwarding-rules list --project=proj-1 --format=json"
          },
          {
            "check": "mtu-packet-fragmentation",
            "command": "gcloud compute networks list --project=proj-1 '--format=json(name,selfLink,mtu,peerings)'"
          },
          {
            "check": "cloud-armor-false-positive",
            "command": "gcloud compute security-policies list --project=proj-1 '--format=json(name,rules)' && gcloud compute backend-services list --project=proj-1 '--format=json(name,securityPolicy)'"
          },
          {
            "check": "firewall-world-open-ingress",
            "command": "gcloud compute firewall-rules list --project=proj-1 --format=json && gcloud compute instances list --project=proj-1 '--format=json(name,selfLink,zone,status,networkInterfaces,tags,serviceAccounts)' && gcloud compute forwarding-rules list --project=proj-1 --format=json"
          },
          {
            "check": "missing-nodelocal-dnscache",
            "command": "gcloud container clusters list --project=proj-1 '--format=json(name,id,location,subnetwork,networkConfig,ipAllocationPolicy,nodePools,autopilot,addonsConfig,nodePoolAutoConfig)'"
          },
          {
            "check": "firewall-health-check-shadowed",
            "command": "gcloud compute firewall-rules list --project=proj-1 --format=json && gcloud compute instances list --project=proj-1 '--format=json(name,selfLink,zone,status,networkInterfaces,tags,serviceAccounts)'"
          },
          {
            "check": "firewall-orphaned-cluster-rule",
            "command": "gcloud compute firewall-rules list --project=proj-1 --format=json && gcloud compute instances list --project=proj-1 '--format=json(name,selfLink,zone,status,networkInterfaces,tags,serviceAccounts)' && gcloud compute project-info describe --project=proj-1 '--format=json(xpnProjectStatus)' && gcloud container clusters list --project=proj-1 '--format=json(name,id,location,subnetwork,networkConfig,ipAllocationPolicy,nodePools,autopilot,addonsConfig,nodePoolAutoConfig)'"
          }
        ]
      }
    ],
    "skipped": []
  },
  "findings": [
    {
      "check": "subnet-ip-exhaustion",
      "severity": "critical",
      "title": "Pod range gke-pods of subnet gke-pods-subnet in us-central1 has 6% available",
      "cluster": "proj-1/us-central1/gke-pods-subnet",
      "namespace": "",
      "object": "SecondaryRange/gke-pods",
      "impact": "GKE cannot add nodes that take their Pod block from gke-pods once it is fully allocated, so autoscaling and surge upgrades on those node pools fail.",
      "evidence": {
        "command": "gcloud container clusters list --project=proj-1 '--format=json(name,id,location,subnetwork,networkConfig,ipAllocationPolicy,nodePools,autopilot,addonsConfig,nodePoolAutoConfig)'",
        "excerpt": "Pod range gke-pods (10.4.0.0/18): GKE reports 93.8% allocated (cluster prod-1, node pool default-pool); about 4 more /24 node blocks fit"
      },
      "recommendation": {
        "action": "Add an additional Pod range to cluster prod-1 (additionalPodRangesConfig), or lower maxPodsPerNode on new node pools so each node takes a smaller block.",
        "rationale": "GKE allocates one fixed block of the Pod range per node, whatever the node runs.",
        "risk": "An additional range needs unused VPC space that overlaps no other range; maxPodsPerNode applies only to new node pools, so existing pools must be recreated to benefit."
      },
      "remediation": {
        "kind": "manifest",
        "path": "terraform/modules/vpc/subnets.tf"
      }
    }
  ]
}
```

What §2a adds:

- `declared_intent_searched`: a top-level list of `owner/name@sha` strings, one per repository §2a searched. Required in effect whenever any project target's `checks_run` names 2.4: together with the list `start` printed under the same key, it must cover every slug `start` printed under `declared_intent_repos`, or `finish` withholds every 2.4 finding as a coverage gap (§2a). Omit the key only on a run where 2.4 ran nowhere.
- `declared`, optionally: one entry per peering you moved out of `findings` yourself — `finish` adds the entries for the notes `start` filed, and declares a collector candidate you left out of the document when a note covers it, so omitting a declared peering does not hold it on the ledger — each carrying `check` (2.4 only), `cluster` (the `project/<project-id>` target), `namespace` (`""`), `object` (`NetworkPeering/<a>--<b>`), `title` and `declaration` with `repo`, `path` and `excerpt`. No severity, no remediation, no id; a declared fault exits 2 and publishes nothing.

### 5. Close the audit run

```bash
/opt/data/profiles/platform/skills/fleet-audit/scripts/audit_report.py finish --audit gcp-networking-fabric-audit \
  --findings-file /opt/data/scratch/findings_gcp-networking-fabric-audit.json \
  --manifest-file /opt/data/scratch/manifest_gcp-networking-fabric-audit.json \
  [--repo "<owner>/<repo>"]
# -> {"status":"CLEAN"|"HELD"|"OPENED"|"UPDATED"|"NO_FORGE"|"STORE_LEDGER","issue_url":...,"new":n,"resolved":m,
#     "prs_opened":[...],"prs_closed":[...],"partial":false,"coverage_gaps":[],
#     "silent_ok":true}
```

- On a **scheduled** run, `silent_ok: true` -> your final response is exactly `[SILENT]`.
- **An on-demand run is never silent.** `finish` returns `silent_ok: true` only for a scheduled run. On a run that a person asked for, `silent_ok` is always `false`, so report the outcome and the ledger URL.
- `status == "NO_FORGE"` → no forge is configured, or the broker cannot reach the repository, so nothing was published and there is no ledger URL: unless the run is silent by the rule above, your report is `summary` verbatim (the skill's "No forge configured" section, `/opt/data/profiles/platform/skills/fleet-audit/references/finish.md`).
- `status == "STORE_LEDGER"` → the forge has no issue tracker, or no labels, so the ledger is in the report store and there is no ledger URL: unless the run is silent by the rule above, your report is `summary` verbatim, which names the remediation pull requests (the skill's "A forge with no issue tracker" section, `/opt/data/profiles/platform/skills/fleet-audit/references/finish.md`).
- Repo writers can trigger remediation by commenting `/remediate <finding-id>` or `/remediate all` on the ledger issue.
- `partial` is `true` when the run could not read the whole scope: any target in `scope.skipped`, any target kept in scope with a `limitations` note, or a §2a search that did not cover every repository in `declared_intent_repos`, which withholds every 2.4 finding and names each under _Declared intent not searched_. `coverage_gaps` names each one in a sentence.

---

## Red Lines

- **Read-only audit.** Never delete VPC subnets, modify live firewall rules, or tear down NAT gateways directly.
- **No hand-written issues or PRs.** `audit_report.py` owns the entire git and forge write path.
- **Never print raw credentials.** Secret tokens, certificates, private keys, and authorization headers must never reach an excerpt.
- **No unstable finding identity.** Name the durable resource identifier (`Subnet/<name>`, `Router/<region>/<name>`), never an ephemeral execution timestamp.
- **Never emit a manifest that directly deletes a network or subnet.** Deletion remediations are `kind: manual` or `kind: gcloud` only.
