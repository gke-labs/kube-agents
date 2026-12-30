# bench/scale

## High level summary

The harness is the Platform Agent and its supporting components. This directory holds the plan and the results of a load measurement of the harness. The runner applies a fleet size to test clusters. It then runs agent operations and records what each container used. The admin console reads the results and gives container limits and a node size for a fleet.

## Details

Load and sizing measurements of the agent harness at fleet scale. The plan, the metrics and their
thresholds are in
[`docs/designs/agent-harness-bottlenecks.md`](../../docs/designs/agent-harness-bottlenecks.md).
The code is `kube_agents_bench/scale/`; this directory holds what it reads and writes, and the admin
console's Harness limits page reads `harness-limits.json`.

- `phase1.yaml`: the Phase 1 plan: target, factors and levels, operations and run counts. A later
  phase is another file of the same shape.
- `phase2.yaml`: the Phase 2 plan. Its base is Phase 1's, so an install that runs the same build
  reuses the Phase 1 base runs.
- `phase3.yaml`: the Phase 3 plan: every window 30 minutes, with the first-run audits that a new
  install starts late moved into a window of their own.
- `phase3-proxy-raised.yaml`: Phase 3's two windows at 2 and 16 clusters with the credential proxy's
  limits raised, so its CPU peak shows what it needs; set the limits before the runs and remove them
  after.
- `phase4.yaml`: the Phase 4 plan: an onboarded install's daily work (Stall Watch, one daily audit,
  fan-out questions) from 40 clusters down. Its test clusters are created before the run, outside
  the runner, each with its own subnet and small Pod and Service ranges, so the project's default
  network does not cap their number.
- [`real-install-test-plan.md`](real-install-test-plan.md) and its plan files: `real-install.yaml`
  (the fleet point, first-run flow, questions, restart, churn, soak and S-size red test),
  `real-install-concurrent.yaml` (questions at once), `real-install-failing.yaml` (20 failing Pods),
  `real-install-stress.yaml` and `real-install-stress-load.yaml` (stress beyond fair use),
  `real-install-scaling.yaml` (token cost at 80 and 20 clusters). Run each
  with `--only-factor combined`. [`real-install-results.md`](real-install-results.md) holds the
  results, and [`real-install-evidence.md`](real-install-evidence.md) the data behind them.
- `broker.yaml`: the credential broker's load for its exec-tier design: the first-run audits at 2 and
  8 clusters, the command path with kubectl and with gcloud, and 8 to 15 questions at once at 8
  clusters.
- `broker-proxy-raised.yaml`: the 8-cluster audit window with the credential proxy's CPU limit at 2
  cores; set the limit before the run and remove it after.
- `fleet-sizes.yaml`: the sized test fleet's sizes, S, M and L
  ([`sized-test-fleet.md`](../../docs/designs/sized-test-fleet.md)). `bench/tf/sized-fleet/` builds the
  clusters from it; `kube_agents_bench/scale/sized_fleet.py` (the workloads and the designed-state
  check), `sized_run.py` (the burst and soak windows and the verdict) and `sized_records.py` (the
  measurements and the cost record) run on it, and `hack/sized_fleet.py` drives them. After each
  run, `attribution.py` splits each window's model tokens by capability from the session records
  ([`capability-usage-attribution.md`](../../docs/designs/capability-usage-attribution.md)), into
  `capability-usage.json` and `capability-usage.md` beside the verdict.
  [`sized-fleet-results.md`](sized-fleet-results.md) holds the M and L runs' results and the
  monthly cost projection.
- `mock-profiles/`: the fleet profiles (`small.yaml`, `l3-enterprise.yaml`, `medium-250.yaml`, `large-2500.yaml`) of the
  mock fleet scale twin ([`mock-fleet-scale-twin.md`](../../docs/designs/mock-fleet-scale-twin.md)).
  `hack/mock_fleet.py` applies one to a running `mocks/fleet/` and grades a measurements file
  against its limits; `hack/mock_fleet_collect.py` runs `mocks/fleet/`, `credential_proxy.py`,
  `k8s-event-watcher` (with a restart cycle), and `kube-proxy` locally to collect and grade them,
  and `.github/workflows/mock-fleet-nightly.yml` gates nightly on `l3-enterprise` Tier 1. `hack/mock_fleet_collect_install.py`
  writes the measurements file from an install.
- `harness-limits.json`: every measured run. A run merges its records in and replaces only a record with the same key; a record leaves the file only by hand, as Phase 1's runs spoiled by an outside IAM change did before their re-runs.
- `harness-limits.sample.json`: a small fake data set the console page and its tests use when
  `harness-limits.json` does not exist.

## Running it

The plan names no project. Set the target in the environment; any key of the plan's `target` block
can be overridden as `SCALE_<KEY>`:

```bash
export SCALE_PROJECT_ID=<project>          # required
export SCALE_HOST_CLUSTER=scale-host       # the experiment install's cluster (default shown)
make scale-plan                            # print the matrix
make scale-run                             # run it, resuming from harness-limits.json
```

`SCALE_CONFIG` picks another plan file. The host context defaults to gcloud's name for the host
cluster, and the runner refuses a `SCALE_HOST_CONTEXT` that does not name it, because an onboarding
run resets the state volumes of the install that context reaches. The runner creates and deletes test
clusters named `<cluster_prefix>NN` in the target zone that carry the plan's `cluster_label`, and
creates or deletes no other cluster. On the host cluster, it restarts the agent's pods and, for each onboarding run, deletes and re-creates the install's state volumes; it refuses that reset unless the host cluster also carries the plan's `cluster_label`. The runner works on a private copy of your kubeconfig, deleted when it exits, so test-cluster contexts never reach your own kubeconfig and other tools' writes to it cannot drop a context mid-run.

`SCALE_PREFLIGHT` names a shell command the runner runs before each level and each run, for a
project where something outside the install can undo its preconditions: an organization's IAM
automation that strips service-account bindings, for one. A failing preflight is logged and the run
goes on.

The runner module takes more than the two targets. Install bench first (`make test-bench-deps`, or `uv sync` in `bench/`), so the harness the prompts go through can be imported:

```bash
cd bench
python3 -m kube_agents_bench.scale.runner run ../bench/scale/phase1.yaml --only-factor clusters --limit 3
python3 -m kube_agents_bench.scale.runner run <plan> --force          # re-run and replace existing keys
python3 -m kube_agents_bench.scale.runner apply <plan> --factor objects --level 4000
python3 -m kube_agents_bench.scale.runner teardown <plan>             # remove fixtures, shrink pools
python3 -m kube_agents_bench.scale.runner teardown <plan> --delete-fleet
```

`run --dry-run` prints what a run would do and changes nothing: each level's cluster creates and
deletes, and each run, marked where it makes model calls of its own. `run`, `apply` and `teardown`
hold the experiment install's live-test lease while they work
([`docs/designs/live-test-lease.md`](../../docs/designs/live-test-lease.md)), so a second runner or
an agent's live validation cannot change the install at the same time; a lease another holder has
refuses the command. The lease lasts `lease_ttl_minutes` (default 60) and the runner renews it
every third of that while it works. After two failed renewals in a row it stops the run, so it never
changes the install unleased; a runner that dies frees the lease within the TTL. A plan that
measures the broker at limits set by hand names them in `expect_proxy_limits`; `run` and `apply`
refuse to start while the live broker carries other limits, and `run --dry-run` says whether they
match.

An operation's `kind` says what a run does:

- `prompt` sends the operation's `prompt` through the gateway's inject door (below), and at a
  `concurrent` value of N sends N − 1 copies of its `follow_up` beside it;
- `soak` waits `window_seconds`; `restart_soak` restarts the gateway pod first; `reset_soak` resets
  the install's state volumes first;
- `proxy_load` runs the operation's `command` through `credential-proxy-exec` in the sandbox shell,
  from as many workers at once as the point's `proxy_concurrency` value, for `window_seconds`, with
  no model call;
- `trigger_soak` marks the cron `jobs` on the roster under `jobs_home` due at the window's start, as
  the OOBE job marks its first-run audits, and notes the ones not finished when the window ends. The
  next run waits up to `trigger_drain_seconds` (default 1800) for them; a later run that one still
  loads says so in `errors` and is left out of the resource fits.

A factor named `combined` has points rather than values as levels: level N applies the plan's Nth
`combined` point, which sets several factors at once. The levels run in the order the plan lists the
factors; with `base_last: true` the base point runs after them, so a plan whose levels shrink the
fleet ends at its smallest. The runner checks the plan before it starts, skips the settle time when
a level keeps the fleet of the one before, and stops with exit status 2 when a level cannot be
applied, so neither the next level nor a script's next step reshapes a half-applied fleet.

Settings with no default: `churn_pod_lifetime_seconds`, `fixture_machine_type`, `fixture_pool` and
`pods_per_node`. The others:

- `settle_seconds`: the wait after a level is applied;
- `trigger_reconcile`: run the Cluster Agent reconcile when the profiles differ from the test fleet,
  instead of waiting for its hourly run;
- `cluster_create_parallelism`: how many clusters or node pools change at once;
- `watcher_wait_seconds`: how long the event watcher may take to report every test cluster; the
  runner looks every 30 s and stops at the first match, but gives up no sooner than 180 s, one
  profile rescan plus the new cluster's initial list. Runs recorded before the runner waited for
  the rescan (before `restart_unwatched_watcher` existed) started on a gateway restart when the
  watch set differed; later runs do not, and an error marks a run whose watch set never matched;
- `restart_unwatched_watcher`: restart the gateway Pod when the event watcher still does not watch
  every test cluster after that wait, and record that a restart was needed (default off: the
  mismatch is recorded as an error instead);
- `default_pool_pods`: how many fixture Pods each cluster's default pool holds before a fixture pool
  is needed;
- `test_cluster_machine_type`: the machine type of new test clusters, for a zone short of the
  default one;
- `cluster_registration_timeout_seconds`: how long to wait for a Cluster Agent profile.
- `lease_ttl_minutes`: the live-test lease's TTL; the runner renews it every third of that.
- `expect_proxy_limits`: the credential broker's container limits the plan measures at, as in a pod
  spec (`cpu: "2"`, `memory: 2Gi`); `run` and `apply` refuse to start while the live pods differ.
- `trigger_drain_seconds`: how long the run after a `trigger_soak` waits for its jobs to finish.

Prompts take the eval harness's default transport, the gateway's inject door
([`bench/README.md`](../README.md#transports)): each prompt process port-forwards to the gateway's
Lease holder on a local port of its own, with the door's token read at run time from the
`platform-agent-a2a-inject` object. The operator renders the door only when it runs with
`A2A_INJECT_BACKEND=true`, so the experiment install must carry it: `hack/sized_fleet.py install`
sets it on the scale host's release. `run` reads the token once before it applies any level, when
its runs include a prompt, and stops there with that reason on an install without it (and
`hack/sized_fleet.py run --eval-cases` does the same before it takes the host's lease), rather than
failing each prompt run hours apart. Set it on a measured install only; a customer install never
carries it.

`SCALE_AGENT_TRANSPORT=api` sends the prompts through the legacy agent API door instead, over the
repository's `kubectl exec` relay (`scripts/hermes-dashboard-tunnel.py`), because the agent pod runs
under gVisor ([`bench/README.md`](../README.md#sandboxed-installs)); the runner starts and stops it.
That is kept for the one night that measures the change of door, and goes with the API
door. The two doors measure different paths: on the inject door a prompt's time and tokens include
the gateway, the bus and the hermes-bridge, its tokens come from the gateway's usage summary (input
includes cached reads; there is no cached split, so `run_tokens_cached` is absent), and a prompt
past the bridge's concurrency queues rather than meeting the API server's run-slot refusal. Each
record's `transport` says which door it took, and the key of an inject record ends in `|inject`, so
one build measured on both doors keeps both.

## `harness-limits.json`

```json
{
  "schema": 1,
  "records": [
    {
      "key": "eeb8a95c|next|clusters|8|fleet_audit|1",
      "commit": "eeb8a95ceb0a9efd66434161f87820b35b65360c",
      "mode": "next",
      "phase": "phase1",
      "factor": "clusters",
      "level": 8,
      "operation": "fleet_audit",
      "run": 1,
      "started": "2026-10-23T01:02:03Z",
      "ended": "2026-10-23T01:31:40Z",
      "image": "ghcr.io/gke-labs/kube-agents/platform-agent:eeb8a95ceb0a9efd66434161f87820b35b65360c",
      "runner": "537d72b571cc",
      "transport": "api",
      "values": {
        "clusters": 8,
        "nodes": 2,
        "objects": 100,
        "churn_per_minute": 10,
        "failing_pods": 1,
        "concurrent": 1,
        "listing_pods": 100
      },
      "totals": {
        "clusters": 8,
        "nodes": 24,
        "pods": 820,
        "namespaces": 104,
        "deployments": 210,
        "services": 190,
        "hpas": 120,
        "configmaps": 610,
        "events": 9100,
        "pvcs": 0
      },
      "limits": {
        "agent-api-auth": { "memory_bytes": 2147483648, "cpu_cores": 1.0 }
      },
      "requests": {
        "agent-api-auth": { "memory_bytes": 402653184, "cpu_cores": 0.15 }
      },
      "replicas": { "agent-api-auth": 1, "litellm-container": 2 },
      "metrics": [
        {
          "name": "memory_peak_bytes",
          "container": "agent-api-auth",
          "value": 734003200
        },
        { "name": "response_seconds", "value": 812.4 }
      ],
      "provider_429s": 0,
      "excluded_from": [],
      "errors": []
    }
  ]
}
```

`key` is `commit[:8]|mode|factor|level|operation|run`, with `|<transport>` after it for a record
whose prompts did not take the agent API door; a record with the same key replaces the old one.
`transport` is `inject` or `api`, and empty on a record written before the field, every one of which
took the agent API door. The console fits each door apart: an inject run is its own choice on the
mode axis (`next|inject`), so one build measured on both doors never mixes the two in a line. `commit` is the commit the agent image's tag pins (the tag itself when it is not a commit), read
from the install. The key holds the commit's first 8 characters, or the whole tag when the tag is not a commit, so a new build is a new set of keys. A base record has `factor` `base` and `level`
0; `values` holds every factor's planned value at the point, base records included. `totals` holds
what the test clusters really had, summed over the fleet; fits use the totals for the factors the totals count (clusters, nodes, objects), the achieved rate for churn (`churn_achieved_per_minute`), and `values` for the rest. `limits`, `requests` and
`replicas` are read from the live pods during the run (records written before the runner read requests have none), and `mode` from the install's `PlatformAgent` (`next` when its spec leaves the mode unset, which the CRD now defaults). `answers` holds the start of each prompt's answer, with the project ID replaced by `<project>` (the preview is cut before a word, never inside one; `reclassify` also redacts a cut-off start of the ID in records stored before that), so a response time can be checked against what the agent said. `runner` is the measurement runner's own commit, so a change in how a metric is read shows in the data. A metric without `container` belongs to the
run. `excluded_from` names the fits the record is left out of: `["response_seconds"]` when a prompt
run saw a provider 429 or an unfinished prompt, or, for a fleet audit or upgrade readiness record written
before answers were kept, when its completion cannot be checked. The CPU, memory and proxy metrics,
with the per-tool and throttle readings that split them, are left out too when work other than the run's own shared the broker: jobs an earlier `trigger_soak`
started were still running; a prompt or boot-burst run started inside a Stall Watch read (2 minutes
plus 50 seconds per cluster after :00 or :30) or held a tick; a proxy load run's broker ran a command its
workers did not send (its throughput and tokens are left out as well). A prompt answered without its
operation is left out of those and of the token metrics. `python3 -m kube_agents_bench.scale.runner reclassify <plan>` re-applies these rules to the stored records whose operation the plan names, and warns how many it passed over; with a data file several plans wrote, run it once per plan. `remonitor` reads every stored record's Cloud
Monitoring metrics again with the current queries, within Monitoring's retention, and writes its own
revision in the record's `remonitored`; a record it could not read keeps the field as it was. `errors` lists what made the run differ from its plan: a failed prompt, a
cluster the event watcher did not watch, a churn batch that failed, a monitoring read that failed.

Metric names:

- per container: `memory_peak_bytes`, `cpu_peak_cores`, `cpu_seconds` (the CPU used over the window,
  summed over replicas: the work, which a container held at its CPU limit cannot show as a peak),
  `restarts`, `oomkills`;
- the data volume: `pvc_used_bytes`, `pvc_capacity_bytes`, `profile_bytes_max`, `profiles`;
- the credential proxy: `proxy_wait_p50_seconds`, `proxy_wait_max_seconds`, `proxy_refusals`,
  `proxy_commands` (brokered commands run) and `proxy_command_seconds` (the seconds they ran, summed),
  the same two per tool as `proxy_commands_<tool>` and `proxy_command_seconds_<tool>` (tool
  kubectl, gcloud, ...), and `proxy_slot_cap`; per container `envoy-credential-proxy`,
  `proxy_slots_in_use_peak` (from Managed Prometheus where the cluster collects the gauge, else the record's errors list says it is unknown; scraped every 30 s, so a shorter burst is
  missed), `cpu_throttled_seconds` and `cpu_throttled_period_share` (the container's cgroup
  `cpu.stat` over the window);
- a proxy load run: `proxy_load_completed`, `proxy_load_errors`, `proxy_load_per_second` (commands
  completed per second), and `proxy_load_p50_seconds`, `proxy_load_p95_seconds`,
  `proxy_load_max_seconds` (each command's time as `credential-proxy-exec` saw it);
- the event watcher: `watcher_events_seen`, `watcher_events_seen_per_minute`,
  `watcher_session_creates`, `watcher_events_injected`, `watcher_quota_suppressed`;
- the agent: `triage_lost`, `run_slot_refusals`, `failed_prompts`, `unfinished_prompts`,
  `response_seconds` (the slowest prompt that completed its operation);
- tokens: `tokens_input`, `tokens_output`, `tokens_cached` (LiteLLM's counters over the run's window,
  every caller included; `tokens_input` counts the whole prompt, cached tokens included) and
  `run_tokens_input`, `run_tokens_output`, `run_tokens_cached` (the run's own prompts, as the harness
  reports them; on the api door `run_tokens_input` is the non-cached part of the prompt, so the
  run's share of the window is `run_tokens_input + run_tokens_cached` against `tokens_input`; on the
  inject door `run_tokens_input` already includes the cached reads and `run_tokens_cached` is
  absent, so the run's share is `run_tokens_input` alone);
- the fixtures: `churn_achieved_per_minute`.
- the jobs a triggered window started, read after the drain: `job_seconds` (the slowest completed job's run
  time) and `jobs_completed`.
