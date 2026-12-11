# KWOK scale lane

A pinned [KWOK](https://kwok.sigs.k8s.io/) cluster of the shape of a large multi-tenant GKE cluster
(2,000 nodes, 60,000 pods, 500 namespaces, 4,000 Services), seeded with the object shapes of the fake
API server generator in `k8s-operator/pkg/fakeapiserver` (re-exported via `k8s-operator/internal/testing/fakeapiserver`), and a baseline of the two stock
binaries that read a cluster at scale: `k8s-event-watcher` and `k8s-api-proxy`. It is the first step
of sizing the install for such clusters: measure before anything is sized. The lane measures and
records; it does not grade. The only gates are "it ran": a seeder request that fails or a Running
wait that times out, a binary that does not build, a proxy that never becomes healthy, a CLI read
that exits non-zero, or a proxy still running after the reads whose `requests_total` family is
empty, or a watcher synced on its gauge whose `cluster_up` is absent (those names are copied from
the Go sources, so an empty family on a live process means a rename, not a measurement; a proxy
that died during the reads is recorded and fails the run through its failed reads). A slow list or
a large resident set does not fail anything.

KWOK runs a real API server, etcd, controller-manager and its own node and pod simulator as plain
processes (no container engine), so a cluster of 2,000 nodes and 60,000 pods fits one machine.

## Pieces

- `kwok-cluster.sh`: `install-tools` downloads `kwokctl` and `kwok` (pinned version and sha256);
  `up NAME` creates a cluster (Kubernetes version pinned, scheduler off, Event TTL 24h); `down NAME`
  removes it and the files `baseline.sh` and `saturation.sh` kept beside its kubeconfig; `kubeconfig`, `ca`, `server` and `dir`
  print its coordinates; `pins` prints the two pinned versions, which the workflow uses as its
  download-cache key. Every CLI call passes `--kubeconfig`; nothing reads or writes
  `~/.kube/config`. The context is `kwok-NAME`.
- `k8s-operator/cmd/kwok-seed`: seeds namespaces, nodes, pods, services and events from a profile,
  through client-go, and writes a summary JSON.
- `baseline.sh NAME PROFILE`: builds the two binaries, measures them against the seeded cluster and
  writes the record.
- `saturation.sh NAME PROFILE`: sweeps the proxy's in-flight cap against a number of concurrent
  callers and writes a table, a JSON file and one proxy log per cell
  ([Proxy saturation sweep](#proxy-saturation-sweep)).
- `k8s-operator/cmd/kwok-load`: a load generator whose concurrent workers share one HTTP transport
  ([Load generator](#load-generator)). Nothing in the lane runs it yet.
- `profiles/`: the shapes, one JSON file each.
- `.github/workflows/scale-lane.yml`: the `smoke` profile on pull requests that touch this lane; the
  `large-cluster` profile nightly; on dispatch, the profile chosen from the input's list, `smoke` by
  default. A second job runs the saturation sweep on a `smoke` cluster of its own: the small sweep
  on pull requests, the full one nightly and on dispatch.

## Prerequisites

Linux on x86_64 (the only platform with pinned binaries), the Go toolchain `k8s-operator/go.mod`
names, `kubectl`, `jq`, `curl`, `openssl` and `sha256sum`; `saturation.sh` also needs `timeout`,
`pgrep` and `pkill`, and `sudo` on a cgroup v2 machine for its `cgroup` mode. No Docker. The smoke profile needs about
2 GB of free memory. The full profile needs about 16 GB: on an 8 vCPU machine at 60,000 pods and
150,000 Events the kwok API server peaked at 5.2 GB of resident memory, etcd at 0.9 GB, the
controller manager at 1.3 GB, and the CLI's unpaged list of every pod and the watcher's initial sync
each take their own share beside those.

## Run it locally

```bash
tests/scale/kwok/kwok-cluster.sh install-tools
tests/scale/kwok/kwok-cluster.sh up scale
(cd k8s-operator && go run ./cmd/kwok-seed \
  --profile ../tests/scale/kwok/profiles/smoke.json \
  --kubeconfig "$(../tests/scale/kwok/kwok-cluster.sh kubeconfig scale)" \
  --summary-out /tmp/seed.json)
BASELINE_SEED_SUMMARY=/tmp/seed.json tests/scale/kwok/baseline.sh scale smoke
tests/scale/kwok/kwok-cluster.sh down scale
```

`baseline.sh` prints a Markdown summary and writes `results/<profile>-<UTC timestamp>.json` next to the
proxy and watcher logs of the run (`results/` is gitignored). All three scripts print their
environment variables with `-h`; the ones you are likely to set are `KWOK_WORKDIR` (kwokctl's state and download
cache, default `~/.kwok`), `BASELINE_SKIP_BUILD` (reuse the binaries from an earlier run) and
`BASELINE_OUT_DIR`.

The lists run through the CLI, so its own JSON handling dominates the wall time. Every list is
therefore measured twice, straight at the kwok API server with the admin kubeconfig and through the
proxy, and the proxy's overhead is the difference between the two columns. The proxy runs
`--auth-mode=none` on loopback: the lane measures its list path, not caller authentication.

## Profiles

| Profile         | What it is for                                                             | Runs                             |
| --------------- | -------------------------------------------------------------------------- | -------------------------------- |
| `smoke`         | proves the lane itself on a pull request in about ten minutes              | pull request, dispatch (default) |
| `smoke-heavy`   | the smoke counts with padded pods, for pages as heavy as a real cluster's  | dispatch when chosen             |
| `large-cluster` | the shape of a large multi-tenant cluster, the measurement the lane is for | nightly, dispatch when chosen    |

The counts live in the profile files, not here: a profile is a JSON object with five counts,
`nodes`, `pods`, `namespaces`, `services` and `events`, each a positive integer, with `pods` at
least `nodes`, and optionally `pod_payload_bytes` (below). To add one, put `profiles/<name>.json`
next to these and run `baseline.sh NAME <name>`; to make it dispatchable, add the name to the
`profile` input's `options` list in the workflow as well, since that input is a fixed choice. The
nightly profile is fixed in the workflow.

`pod_payload_bytes` pads every pod with that many bytes of values, at most 262,144: half over eight
annotations, half over 32 environment variables of the pod's container. The API server stores and
returns both as sent. `smoke-heavy` sets 49,152, which with the keys and names around the values
adds 50,848 bytes of JSON to a pod and 24.2 MiB to a page of 500; the seeder's tests hold a
marshalled pod to those added bytes (`payload_test.go`). The totals are computed, not measured: a
`smoke` pods page was about 3 MiB in the lane's calibration read, so a `smoke-heavy` one comes to
about 27 MiB and a padded pod to about 56 KiB, against etcd's limit of 1.5 MiB for one object. The
values are base64 text of hash output, which by reasoning gzip shrinks by about a quarter; that is
not measured either.

Only a dispatch that names `smoke-heavy` runs it, in the baseline job; the sweep still seeds
`smoke`. It has not been run yet, so what it costs the kwok API server and etcd in memory is
unknown; its 3,000 pods come to an estimated 170 MiB.

## What the JSON holds

`schema_version` is 1. Bytes are bytes, durations are seconds, memory figures are `VmHWM` (peak
resident set) and `VmRSS` (resident set at the moment of reading) from `/proc/<pid>/status`.

- `git_commit`: the checkout the binaries were built from.
- `profile`: `name`, the five counts requested and `pod_payload_bytes` when the profile sets
  it.
- `versions`: `kwok`, `kube` (the API server), `cli`, `go`.
- `host`: `nproc`, `mem_total_bytes`.
- `cluster`: `name`, the counts found (`nodes`, `pods`, `services`, `events`, `namespaces`) and
  `apiserver` (`pid`, `vm_hwm_bytes`, `vm_rss_bytes`).
- `seed`: the seeder's summary when `BASELINE_SEED_SUMMARY` names it, else `null`.
- `proxy`: `exit_code`, `vm_hwm_bytes` and `vm_rss_bytes` after the lists; `lists`, one entry per
  read (`name`, `args`, and `direct` and `proxy` each with `seconds`, `exit_code`, `bytes`,
  `stderr`); `requests_total` and `request_duration_seconds` (the `_sum` and `_count` series), each a
  list of `{metric, labels, value}` from the proxy's metrics; `audit_outcomes`, the proxy's audit
  lines counted by `outcome`.
- `watcher`: `synced`, `sync_seconds` (start to the watcher's `cluster_up` gauge turning 1, or to
  its `informer synced` log line when the metrics port did not bind), `exited_early`,
  `timed_out`, `exit_code`; `at_sync` and `steady` (memory at sync and `seconds_after_sync` later);
  `events_seen_total` and `events_seen_by_reason` from its metrics; `cluster_up`;
  `apiserver_events_requests`, the API server's `LIST` and `WATCH` request counts for Events before
  and after the run and their `delta`, which says whether the informer's initial sync ran as a
  classic list or as a watch-list stream.
- `started_at`, `finished_at`.

## Proxy saturation sweep

`saturation.sh` runs N concurrent `kubectl` callers against one proxy process, at the default
value of its shared in-flight cap (`--max-in-flight`) and at higher candidates, and records what
the proxy did: slots in use, refusals, the reads that failed after `kubectl`'s own retries,
memory and CPU. [`docs/designs/kube-proxy.md`](../../../docs/designs/kube-proxy.md) has how the
cap was sized. The sweep reports and does not gate.

**It does not locate the proxy's saturation point, and its table must not be used to size the
in-flight cap.** Each read is a new `kubectl` process, with its own start-up, kubeconfig load and
TLS handshake and nothing reused, so on the lane's runner the request rate is set by the callers
and the runner's CPUs, not by the proxy: more callers do not mean proportionally more requests.
The refusal counts, slot peaks and proxy memory in the table are real observations at that rate,
and the two CPU columns show per cell which side was the limit. Locating the saturation point
needs a load generator that reuses one transport, and pages as heavy as a real cluster's. Both
exist, as the [load generator](#load-generator) and the `smoke-heavy` [profile](#profiles), and
the sweep uses neither yet; wiring them in is follow-up work in the scaling epic,
[issue 7998](https://github.com/gke-labs/kube-agents/issues/7998).

Each (cap, N) cell starts a fresh proxy as `baseline.sh` does, plus `--max-in-flight=<cap>`, and
runs N caller loops for 30 seconds. A caller makes three reads in order, over and over, each one
request for one 500-object page with the body discarded:

```bash
kubectl get --raw '/api/v1/pods?limit=500&fieldSelector=metadata.name%21%3Dsaturation-caller-<i>'
kubectl get --raw '/api/v1/events?limit=500&fieldSelector=metadata.name%21%3Dsaturation-caller-<i>'
kubectl get --raw '/api/v1/nodes?limit=500&fieldSelector=metadata.name%21%3Dsaturation-caller-<i>'
```

A page is the unit the cap was sized in. A raw read spares the client the decoding and holding
of a list, but not the process per read. The field selector excludes no
object; it makes each caller's request its own, because the proxy answers identical concurrent
reads from one upstream fetch and N callers would otherwise hold N slots over one body
(`SATURATION_DISTINCT_REQUESTS=0` sends every caller the same request). These numbers are not
comparable with the baseline's: that table times whole `kubectl get -o json` commands, which page
through a list, decode it and hold it.

client-go retries a raw read answered `429` with `Retry-After` as it does any other request (ten
times; `rest.Request.Stream` in client-go v0.37), and keeps the kubeconfig server's
`/clusters/<id>` prefix on a raw path. That `kubectl get --raw` goes through that call is read
from memory of kubectl's source, not checked here: on the first run, a cell with shared-cap
refusals and few or no failures after retries confirms it.

Before the first cell the script makes each read once and times it, through a proxy it starts
for that alone and stops afterwards, so every cell's proxy has served only its own warm-up read
when its callers start. If a read fails, or is still running after a cell's length, the run stops
there with the reason and writes no table: on a cluster that large no caller could finish a read inside a cell. The sweep is for a
`smoke`-sized cluster, and the workflow's `saturation` job always seeds one of its own.

A read in flight when a cell ends has 15 more seconds to finish. Meanwhile the script reads the
proxy's metrics and `/proc/<pid>/status` twice a second. On a seeded cluster:

```bash
tests/scale/kwok/saturation.sh scale smoke
```

It prints the table, appends it to the job summary, and writes into `results/` a table
(`saturation-<profile>-<UTC timestamp>.md`), a JSON file of the same stem (every row with its
request counts by outcome, exit-code counts and one sample of an unclassified failure; the
calibration timings) and one proxy log per cell and for the calibration.

Each cell's row is appended to `<stem>-rows.jsonl` when the cell ends, and the JSON file is built
from it. A sweep that stops after its first cell and before its last, when the script receives
SIGINT or SIGTERM or because a cell could not be measured, still writes the JSON file and the
table from the rows it has. The JSON says so under `sweep.interrupted`: a `reason`, the cell that
was running, the last cell with a row, and how many cells were planned, have a row, and were
dropped as unreadable lines; the table carries the same as an `Interrupted` line under its
heading. For a signal the `reason` names the signal. For a cell that could not be measured it
holds only the script's exit code: what went wrong is the `ERROR:` line in the script's output,
not in the record. A line of the rows file that cannot be read, such as a row cut short, is left
out and counted. The rows file is removed once the JSON file holds its rows, so it is left only
by a run that was killed outright or whose JSON could not be built. The cell that was running
when the sweep stopped has no row.

A shell runs a signal's trap only once the command in the foreground returns, so the script
bounds what it waits on outside a cell's callers, each by a constant at its top: a probe of the
proxy's health path (`HEALTH_PROBE_TIMEOUT_SECONDS`), a metrics read (`SCRAPE_TIMEOUT_SECONDS`),
the warm-up read and each calibration read (a cell's length, `SATURATION_CELL_SECONDS`), and the
proxy's stop (`STOP_TIMEOUT_SECONDS`, and `EXIT_STOP_TIMEOUT_SECONDS` in the exit trap). A job
killed before such a wait ends still leaves only the rows file. Setup is not bounded: the build
and the `kubectl` calls to the KWOK cluster itself (`kc_admin` and the context lookup) all run
before a record is owed. The job summary gets the table once at most:
the append is marked as started before it is made, so a signal that lands on the append cannot
add a second copy, and a signal that lands between the mark and the append leaves the table in
its file and on stdout only. In either case the exit trap builds the table again, so stdout has
it twice.

| Column                        | What it is                                                                                                                                                                                                                                                                                                             |
| ----------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| N, cap                        | callers and `--max-in-flight` of the cell                                                                                                                                                                                                                                                                              |
| peak slots in use             | the highest `in_flight_slots_in_use` a sample saw; sampled, so a lower bound                                                                                                                                                                                                                                           |
| capacity                      | `in_flight_slots_capacity`; the run fails if it is not the cap                                                                                                                                                                                                                                                         |
| shared-cap refusals           | `in_flight_slots_refused_total` after the callers                                                                                                                                                                                                                                                                      |
| throttled responses           | `requests_total{outcome="throttled"}`; equal to the refusals here, since no per-caller limit is set                                                                                                                                                                                                                    |
| kubectl runs                  | invocations that ended by themselves, successes and failures                                                                                                                                                                                                                                                           |
| kubectl failures              | of those, the ones that exited non-zero                                                                                                                                                                                                                                                                                |
| of them 429 after retries     | failures whose stderr matches `TooManyRequests` or `too many requests`, which is what `kubectl` prints once client-go's retries of a `429` are spent; the rest are in the JSON by exit code                                                                                                                            |
| cut off                       | invocations ended by their deadline 15 seconds after the cell's end, or that failed once the cell was being stopped or the proxy was gone; neither a run nor a failure                                                                                                                                                 |
| peak RSS MiB, VmHWM MiB       | the highest `VmRSS` a sample saw, and `VmHWM` at the last reading (after the callers; for a proxy that died, up to half a second before)                                                                                                                                                                               |
| RSS growth MiB per slot used  | peak RSS less the RSS before the callers started, over the peak slots in use, on the profile's pages (small ones on `smoke`); what the run showed, not what a slot costs, and not a figure to size the cap or the memory limit with                                                                                    |
| proxy CPU, average cores used | the proxy's CPU time over the cell divided by the cell's length: `usage_usec` of its cgroup's `cpu.stat` in `cgroup` mode, else user plus system time from `/proc/<pid>/stat`; the window opens after the warm-up read and closes when the callers have ended; for a proxy that died outside a cgroup, the last sample |
| whole-host CPU busy %         | the share of all CPUs' time over the same window that was not idle or waiting on I/O, from `/proc/stat`: the callers, the proxy and the kwok control plane together                                                                                                                                                    |
| limit mode                    | `cgroup` or `none`, below                                                                                                                                                                                                                                                                                              |
| outcome                       | `ok`; a proxy that was OOM-killed or exited, with its exit code, in which case the row's counters are the last sample before it died and its callers were stopped at once; callers stopped early and why; or a skipped cell, whose other columns are `n/a`                                                             |

Read the two CPU columns before the rest. A host near 100% busy with the proxy averaging a
fraction of a core means the runner, not the proxy, was the limit in that cell, and its row says
nothing about how much more the proxy could take. A row with refusals and no failures after
retries is a load, at that cell's request rate, that the retries absorbed; a non-zero count of
failures after retries says they were exhausted in that cell, not that the proxy's limit is
there.

The memory limit is real where the machine allows it. In `cgroup` mode each cell's proxy runs
alone in a cgroup v2 group made with `sudo`, with `memory.max` at the install's limit for the
proxy and no swap, and with `GOMEMLIMIT` at the share of it the operator sets; a proxy that
reaches the limit is OOM-killed, the row says so (`memory.events`), and the sweep goes on. In
`none` mode there is no limit and no `GOMEMLIMIT`, and the peaks are only reported beside the
limit. `SATURATION_MEMORY_LIMIT_MODE` is `auto` by default: `cgroup` when a group can be made,
else `none` with the reason printed. The workflow demands `cgroup` on a pull request, so a runner
that cannot apply the limit fails the step in its first seconds, and uses `auto` on the nightly
and on dispatch, so that night still yields rows. The script prints the mode it used, and every
row carries it.

Two sweeps. The durations are estimates at about 55 seconds a cell (30 of callers, up to 15 of
grace, about 10 to start and stop the proxy), not bounds: a proxy slow to answer its health path
(61 probes of up to 5 seconds, a second apart), a warm-up read that does not return (up to a
cell's length), a cell stopped the hard way (up to 70) or a proxy slow to stop (up to 30) takes
longer. The job adds about three minutes to create and seed the cluster and build the proxy.

| Sweep   | Caps           | N                  | Cells | Estimate           | Runs              |
| ------- | -------------- | ------------------ | ----: | ------------------ | ----------------- |
| `small` | 24 64          | 16 64              |     4 | 220 s, about 4 min | pull request      |
| `full`  | 24 32 48 64 96 | 8 16 32 64 128 250 |    30 | 1,650 s, 27.5 min  | nightly, dispatch |

Run by hand, the sweep is `small` for the `smoke` profile and `full` otherwise. `SATURATION_SWEEP`
picks one; `SATURATION_CAPS` and `SATURATION_CALLERS` replace its lists; `SATURATION_CELL_SECONDS`
and `SATURATION_GRACE_SECONDS` set the cell. The script prints its estimate before it starts, and
`-h` lists the rest.

What the sweep does not say:

- It is one proxy process, not the install's two-replica Deployment behind a Service.
- The proxy runs `--auth-mode=none`: no TokenReview cost, every caller is the same
  `unauthenticated` caller, and no per-caller or worker-group limit is in force. Only the shared
  cap refuses.
- Callers are local `kubectl` processes on the proxy's own machine and share its CPUs. Should
  they take the host's `MemAvailable` under `SATURATION_HOST_MEMORY_FLOOR_BYTES` anyway, the cell
  stops its callers, records what the proxy showed until then, and from there on the sweep skips
  every cell with at least the smallest caller count that did so, at any cap.
- A caller's read is one page, never a whole list, and every caller starts on the pods page at
  the same moment.
- The response cache is in the binary's default configuration, which
  [`k8s-api-proxy/README.md`](../../../k8s-api-proxy/README.md) describes.
- Each cell's counters include the one warm-up read made before the callers start.
- How a caller's read is classified (success, 429 after retries, other failure, cut off) is
  checked by `tests/test_scale_lane_wiring.py`, which reads the script's `classify_read` function
  and evaluates its branches in Python. No test runs the function in bash, nor the stop file and
  the proxy liveness check that feed it; only the sweep does.
- The same test reads and evaluates two more pieces: the loop the proxy's stop waits in, timed
  for every call and held under a ceiling set by where the call is (in `cleanup`, the stops'
  waits summed against the exit trap's; a cell's anywhere else; a loop anywhere in `cleanup`,
  or a stop in another function it reaches, fails, since such a stop cannot be summed), and the jq program
  that reads the rows file, applied in Python to a file with a row cut short. Everything else it
  holds is a wiring pin, a check of the script's text and its order. For an interrupted sweep:
  where the record becomes owed and where it stops being; the signal traps, and that they are
  the script's only traps; the `--max-time` on every `curl`; the `timeout`, with its length, on
  every `kubectl` in the script's code that is neither a listed mention that runs nothing (the
  table's text, a jq name, a log line, the `need` line) nor one of the two calls to the cluster
  itself (`kubectl --kubeconfig "$KC" --context "$CTX"` in `kc_admin`, and
  `kubectl config current-context --kubeconfig "$KC"`), which must name no other kubeconfig,
  context or server, keep the one assignment each variable has, and are made at the top level
  of setup, before the record is owed, apart from the one inside `kc_admin`; the lines that make
  a caller's `timeout` run to the cell's kill time; the single append to the job summary; that
  both readers of the rows file use that jq program, and how dropped lines are counted. Besides
  those: the RSS growth column's name; the readiness wait's loop,
  line by line, and the health probes' count, the loop's and the one after it, and their
  length, each against this page and the script's own message. Not checked: that the record's
  `rows` are the readable rows; which cell `last_finished_cell` names; how long the `wait` after
  the proxy's SIGKILL and the cgroup removal take; a command run through a variable or through
  a function that shadows it; a variable these pins read (`KC`, `CTX`, `kill_at`, `deadline`,
  `now`) set by anything but an assignment; how long the calls to the cluster itself take,
  which have no bound; and any interrupted run. No test and no run has interrupted a sweep.
- A runner is a shared machine. Compare rows within one run before comparing runs.

## Load generator

`k8s-operator/cmd/kwok-load` is the caller the sweep lacks: N workers in one process, each a
goroutine that sends a GET, reads the body to its end without keeping or decoding it, and sends the
next. They share one HTTP transport that keeps one connection per worker open (HTTP/1.1, idle and
total connections per host both capped at N), so a request costs the machine a round trip, not a
process start and a TLS handshake. **The sweep does not use it yet**, and no workflow runs it.

```bash
(cd k8s-operator && go run ./cmd/kwok-load \
  --base-url https://127.0.0.1:<port>/clusters/<id> --ca-file <proxy certificate> \
  --path '/api/v1/pods?limit=500' --path '/api/v1/events?limit=500' --path '/api/v1/nodes?limit=500' \
  --distinct-query 'fieldSelector=metadata.name%21%3Dkwok-load-worker-' \
  --workers 64 --duration 30s)
```

`--base-url` is the proxy's URL with the cluster's path prefix, as the sweep's kubeconfig carries
it, and each `--path` is appended to it; a worker makes the paths in order, over and over.
`--distinct-query` appends that parameter and the worker's index to every request, the sweep's
field selector that excludes no object, so the proxy cannot answer the workers from one upstream
fetch; without it every worker sends the same request. `--token-file` sends a bearer token and
`--ca-file` verifies the proxy's certificate. `--accept-gzip` (on, as the CLI asks) sends
`Accept-Encoding: gzip`, and the byte counts are then of compressed bytes. `--max-requests` ends
the run once that many requests have been started, if `--duration` has not ended it first. `-h`
prints the defaults.

A `429` is a refusal. The worker waits out its `Retry-After`, at most `--retry-after-cap`
(5 seconds), and sends the request again, up to `--max-retries` times (10, as client-go does). A
`429` whose body carries the opening of the proxy's own Status messages is the proxy's; any other
was sent by the API server (its priority and fairness answers `429` too) and relayed, and is
counted apart. The proxy's per-caller limits use the same opening as its shared cap, so with those
set, check `refusals` against the proxy's
`kubeagents_kube_proxy_in_flight_slots_refused_total`. At `--duration` the run's context is
cancelled and the workers stop.

The run prints one JSON object on stdout. Every request ends as exactly one of
`requests_completed`, `exhausted_after_retries`, `errors` and `cut_off`.

- `workers`, `duration_seconds` (as asked), `wall_seconds` (as run).
- `attempts`: responses received, the `429`s among them.
- `requests_completed`: requests answered with anything but a `429` and read to the end, whatever
  the status; `by_status_class` splits them into `2xx`, `3xx`, `4xx`, `5xx` and `other`. Only the
  `2xx` are reads the proxy served. A redirect is counted, not followed.
- `refusals`: the proxy's own `429` responses, every attempt of every request.
- `upstream_429`: the `429` responses that were not the proxy's.
- `exhausted_after_retries`: requests still answered `429`, by either, when their retries were
  spent.
- `errors`: requests that failed below HTTP (a refused dial, a reset, a body that broke off), with
  up to five distinct messages in `error_samples`.
- `cut_off`: requests the end of the run interrupted, in flight or waiting to retry; neither a
  completion nor a failure.
- `bytes_read`: body bytes of the responses read to their end, refusals included.
  `bytes_incomplete`: what arrived of the bodies an error or the end of the run broke off.
- `requests_per_second_2xx`: the `2xx` completions over `wall_seconds`.
- `latency_2xx_ms`: `p50`, `p90`, `p99` and `max` of the attempt that completed a request with a
  `2xx`, from sending it to the end of its body.
- `latency_including_retries_ms`: the same four over a request's whole time from its first attempt,
  refusals and waits included, for the requests that ended in a `2xx` and for those that spent
  their retries. Requests cut off, failed or answered another status are counted above and timed in
  neither series.

A request answered `4xx` or `5xx` is often answered faster than a page is served, which is why the
rate and the latencies leave those out: a run whose `by_status_class` is not all `2xx` measured a
fault, not the proxy's capacity.

The latencies come from a fixed histogram of 800 buckets, each 2% wider than the one before, so
memory does not grow with the run. Between 0.1 ms and about 12 minutes a percentile is its bucket's
upper bound, at most 2% over the true value. A shorter sample reads as 0.1 ms, or as `max` if that
is lower; a longer one reads as the last bound, about 12 minutes, so under its true value. `max` is
exact.

What the numbers are not:

- The workers are a closed loop: each sends its next request only when the last has ended. The
  percentiles are service times of the requests that were sent, not the waiting a caller arriving
  at a fixed rate would see (coordinated omission), and a proxy that stalls is under-sampled, since
  a stalled worker sends nothing while it waits.
- A worker waiting out a `Retry-After` is not sending, so under refusals the concurrency offered to
  the proxy is below `--workers`.
- There is no warm-up: each worker's first request includes its dial and TLS handshake.

The exit code is 2 for a usage error and 1 when the run could not start or no request completed
with a `2xx`; such a run still prints its JSON first, unless it could not start.

## Known limits

- One cluster, not a fleet. The watcher's fan-in across many clusters is not exercised.
- No model in the loop; the agent itself is not run.
- Whether the watcher's initial sync is a classic list or a watch-list stream depends on the API server
  and client-go feature gates, which is why the record carries the request deltas rather than assuming
  one path.
- The Event TTL is raised from the default 1h to 24h so a seeded cluster keeps its Events for a whole
  run; a real cluster forgets them sooner.
- The seeder strips `ownerReferences` (the generator points at ReplicaSets that do not exist and the
  garbage collector would delete the pods), and the scheduler is disabled (pods carry `nodeName`).
  Controllers that act on owners or on scheduling are not exercised. An Event's `involvedObject.uid`
  is the generator's, not the live pod's; its name and namespace do match, except for the one Event
  shape in ten that concerns the pod's ReplicaSet, an object the seeder never creates.
- The watcher exits on its own when no cluster has synced within its two-minute grace
  (`initialSyncGrace` in `k8s-operator/cmd/k8s-event-watcher`). A profile whose Event backlog
  outlasts that shows up as `exited_early: true` with a non-zero `exit_code` in the record. That is
  the measurement, not a fault in the lane; `BASELINE_WATCHER_TIMEOUT` is reached only by a watcher
  that neither syncs nor exits.
- The seeder waits for kwok to mark every pod Running (`--wait-timeout`, 30 minutes by default) and
  fails the job when that runs out, so a run on a machine far slower than measured loses its record
  before the baseline starts, with the cluster fully seeded. The seeder's own summary still says how
  far it got.
- Nodes keep the generator's status (8 CPUs, 32 GiB, 110 pods, a GKE kubelet version, eight images),
  which the API server accepts on create; kwok adds the conditions and keeps them Ready. Pods turn
  Running at kwok-controller's pace: `up` raises its stage parallelism from 4 to 64 so that pace
  matches the seeder's (about 60 pods a second at the default, which would hold the full profile
  for 17 minutes after the last create), and the seeder waits for the last pod before it exits.
- KWOK nodes run no kubelet: the API server's resident set is the only resource signal on the cluster
  side, and the CLI's peak memory is not recorded.
- Numbers from a shared or busy machine are noisy; compare the direct and proxy columns of one run
  before comparing runs.
