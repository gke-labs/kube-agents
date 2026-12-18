# KWOK scale lane

A pinned [KWOK](https://kwok.sigs.k8s.io/) cluster of the shape of a large multi-tenant GKE cluster
(2,000 nodes, 60,000 pods, 500 namespaces, 4,000 Services), seeded with the object shapes of the fake
API server generator in `k8s-operator/pkg/fakeapiserver`, and a baseline of the two stock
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
  ([Load generator](#load-generator)). `saturation.sh` builds it and runs one per cell as the
  sweep's callers, unless told to use `kubectl`.
- `k8s-operator/cmd/kwok-fake-upstream`: one fake cluster on a loopback port, serving nodes, pods
  and events at a profile's counts from the generator, and Secrets for a profile that sets them,
  each page encoded once and replayed
  ([Fake upstream](#fake-upstream)). `saturation.sh` builds and starts it when told to put it
  behind the proxy in place of the KWOK cluster.
- `profiles/`: the shapes, one JSON file each; `profiles/fake/` holds the ones only the fake
  upstream takes.
- `.github/workflows/scale-lane.yml`: the `smoke` profile on pull requests that touch this lane; the
  `large-cluster` profile nightly; on dispatch, the profile chosen from the input's list, `smoke` by
  default. A second job runs the saturation sweep, the small one on pull requests and the full one
  nightly and on dispatch, in three legs: behind a `smoke` KWOK cluster of its own, behind the
  fake upstream serving the `smoke` counts, with no cluster, and behind the fake upstream reading
  Secret lists ([Secret lists](#secret-lists)).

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
marshalled pod to those added bytes (`payload_test.go`). The padding lives in
`k8s-operator/pkg/fakeapiserver` (`payload.go`), so the fake upstream serves the same padded pods
for the same profile. For a seeded KWOK cluster the totals are computed, not measured, since no
run has read one: a `smoke` pods page was about 3 MiB in the lane's calibration read, so a
`smoke-heavy` one comes to about 27 MiB and a padded pod to about 56 KiB, against etcd's limit of
1.5 MiB for one object. Behind the fake upstream one run by hand has read it
([Memory axis](#memory-axis)): the pods page was 28,315,228 bytes, 27.0 MiB. The values are base64
text of hash output, which gzip can shrink by a quarter at most; in that run the three reads
together weighed about 18.9 MiB in gzip against 28.3 MiB in identity bytes.

In the workflow only a dispatch that names `smoke-heavy` runs it, in the baseline job; no leg of
the workflow's sweep runs it. It has not been run there yet, so what it costs the
kwok API server and etcd in memory is unknown; its 3,000 pods come to an estimated 170 MiB. By
hand, a sweep behind the fake upstream takes it with no cluster ([Memory axis](#memory-axis)).

`profiles/fake/` holds profiles only the fake upstream takes, named to `saturation.sh` as
`fake/<name>`. They add two keys: `secrets`, how many Secrets the fake serves, and
`secret_payload_bytes`, the bytes of annotation values on each, at most 131,072. The seeder
creates no Secrets and refuses a profile that sets either key, by name, so these files sit in a
directory of their own and are not dispatch choices; the workflow's sweep runs
`fake/smoke-secrets` in a leg of its own ([Secret lists](#secret-lists)). A record and
its files are named by the profile's file name without the directory, so a name here must not be
one of `profiles/`.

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

`saturation.sh` runs N concurrent callers against one proxy process, at the default value of its
shared in-flight cap (`--max-in-flight`) and at higher candidates, and records what the proxy
did: slots in use, refusals, what the callers counted, memory and CPU.
[`docs/designs/kube-proxy.md`](../../../docs/designs/kube-proxy.md) has how the cap was sized.
The sweep reports and does not gate.

`SATURATION_CALLER` picks what a caller is, for the whole sweep:

- `generator`, the default and what the workflow runs on every event: a cell's N callers are the
  workers of one [`kwok-load`](#load-generator) process, which share one HTTP transport and keep
  one connection each. A read costs the runner a round trip, and the row carries the generator's
  own counts: the 2xx rate, the p50 and p99 of 2xx, the proxy's refusals as the workers received
  them, and the requests still refused after their retries.
- `kubectl`: N loops in which every read is a new `kubectl` process. It is the only caller that
  goes through the real client's retries, and the one every sweep before the generator used: set
  it to see how the CLI fares, or to compare with such a run.

`SATURATION_UPSTREAM` picks what is behind the proxy, for the whole sweep:

- `kwok`, the default and one leg of the workflow's sweep on every event: the seeded KWOK
  cluster's API server, read as the `kube-proxy` ServiceAccount. Use it for what a real API server adds: its
  storage and its pages as a cluster returns them, its authorization, its priority and fairness,
  TLS between the proxy and its upstream, and the `kubectl` caller. Its limit is that the API
  server shares the runner: where it is busy before the proxy is, every cell shows the API server's
  rate.
- `fake`, the other two legs on every event: one [`kwok-fake-upstream`](#fake-upstream) process, which
  the script builds, starts once
  and stops when it ends, and which every cell's proxy is given as a static upstream
  (`--upstream-url=http://127.0.0.1:18445`). Use it to load the proxy with an upstream that
  replays encoded pages and limits nothing. It needs no cluster: `NAME` only labels the record and the files, and the ServiceAccount,
  its RBAC and its token are not made. It is refused with `SATURATION_CALLER=kubectl`, because no
  sweep has run the CLI against the fake and the script's own reads behind it are `curl`
  requests. A profile that sets `pod_payload_bytes` is served with its pods padded, which is the
  sweep's [memory axis](#memory-axis).

What a `fake` table can say: a 2xx rate that stops rising down one cap points to the proxy,
provided the whole-host CPU column is well under 100%, the `fake CPU cores` column is low and
`errors and non-2xx` is 0. The three CPU columns, `proxy CPU, average cores used`,
`fake CPU cores` and `generator CPU cores`, say which process used the machine. Where the host
was busy, at 85% or more, the table's own rule says the machine was the limit: the supported
reading of such a run is that this machine saturates at about that rate with the proxy its
largest consumer, not that the rate is the proxy's limit. Two ways to go further: pin the
generator and the fake upstream to cores the proxy does not use, so the proxy has cores to
itself; or run the generator with `--accept-gzip=false`, by hand, and compare the proxy's CPU to
see how much of it is bytes moved. Do not compare a `fake` row with a `kwok` row: the pages, the
upstream's cost and the proxy's path to its upstream all differ.

What the static-upstream path does not exercise: upstream TLS; credentials and their refresh,
since the proxy sends the fake no token; RBAC, since nothing is authenticated or authorized
upstream; and HTTP/2, since the upstream leg is HTTP/1.1 through the proxy's static transport,
which keeps at most 32 idle connections to the upstream, so a cell with more slots in use than
that may close a connection and dial again. The pages are the generator's objects, not what a
cluster stores and returns. The sizes in the table's list of reads, and under `sweep.reads`, are
of identity JSON, since the calibration's `curl` asks for no encoding; the answers in the cells
are gzip, since the generator asks for it and reads the bytes without inflating them, and
`MiB on the wire per 2xx` is what one of them weighed. The fake's memory has no limit of its own,
but its page cache is capped (256 MiB by default) and the `fake peak RSS since start MiB` column
shows what it reached; should it take the host under its memory floor all the same, the cell's
outcome says the callers were stopped for the host's memory, not which process used it.

In a `generator` sweep, read down one cap: the N at which the 2xx rate stops rising while the p99
and the refusals grow is where this proxy process stopped serving more. Trust that only in rows
whose whole-host CPU column is well under 100%, where the runner was not the limit, and whose
`upstream 429` and `errors and non-2xx` columns are 0: the KWOK API server behind the proxy runs
on the same runner, and what it throttles or fails lowers the rate without the proxy refusing
anything. There is no warm-up, so each worker's first request includes its dial and TLS handshake,
and at a high N the p99 can be those. What still limits the reading: the workers are a closed
loop, so the latencies are service times and a worker waiting out a refusal sends nothing; the
generator speaks HTTP/1.1 on one connection per worker, where the CLI negotiates HTTP/2; the
`smoke` profile's pages are small, and the `smoke-heavy` [profile](#profiles), with pages as heavy
as a real cluster's, is not what the workflow's sweep runs ([Memory axis](#memory-axis)); and it is
one proxy process, not the install's two replicas. The generator's numbers have not been used to size anything, and the table alone is
not what to size the in-flight cap with.

**A `kubectl` sweep does not locate the proxy's saturation point, and its table must not be used
to size the in-flight cap.** Each read is a new `kubectl` process, with its own start-up,
kubeconfig load and TLS handshake and nothing reused, so on the lane's runner the request rate is
set by the callers and the runner's CPUs, not by the proxy: more callers do not mean
proportionally more requests. The refusal counts, slot peaks and proxy memory in the table are
real observations at that rate, and the two CPU columns show per cell which side was the limit.

Each (cap, N) cell starts a fresh proxy as `baseline.sh` does, plus `--max-in-flight=<cap>`, and
runs its N callers for 30 seconds. A caller makes three reads by default, in order, over and over, each one
request for one 500-object page with the body discarded. As `kubectl` callers:

```bash
kubectl get --raw '/api/v1/pods?limit=500&fieldSelector=metadata.name%21%3Dsaturation-caller-<i>'
kubectl get --raw '/api/v1/events?limit=500&fieldSelector=metadata.name%21%3Dsaturation-caller-<i>'
kubectl get --raw '/api/v1/nodes?limit=500&fieldSelector=metadata.name%21%3Dsaturation-caller-<i>'
```

As the generator, one process for the cell, under a `timeout` of the cell's length plus the
grace below, with its JSON on stdout and its stderr in the cell's generator log:

```bash
kwok-load --base-url https://127.0.0.1:18443/clusters/in-cluster --ca-file <proxy certificate> \
  --workers <N> --duration 30s \
  --path '/api/v1/pods?limit=500' --path '/api/v1/events?limit=500' --path '/api/v1/nodes?limit=500' \
  --distinct-query 'fieldSelector=metadata.name%21%3Dsaturation-caller-'
```

The generator appends the worker's index to the distinct query. Workers count from 0 and `kubectl`
callers from 1, so worker `<i>` sends what caller `<i>` would, and worker 0 sends the selector of
the calibration reads. That shares nothing: the calibration has a proxy of its own, stopped before
the first cell, every cell starts a fresh proxy with an empty cache, and within a cell no two
workers have the same index. It sends no token: the proxy runs `--auth-mode=none` and reads none.
Its exit code 1 with a result printed is a cell in which no request was answered 2xx, which is a
row, and the outcome says so. Exit code 2, its usage code for a command line it refuses and also
what a Go panic exits with, or no result from a generator that nothing ended, stops the sweep with
its stderr. A generator the cell stopped early, or one still running when its `timeout` ended it,
still prints what it counted until then. One that was killed, by that `timeout` or by the kernel
when the host ran out of memory (callers are the first it takes), prints nothing: its row has
`generator.result` `null` and `exit_code` 137, the generator's columns read `n/a`, the outcome
says it ended before it printed a result, and the proxy's columns are still what the samples saw.

A page is the unit the cap was sized in. In a `kubectl` sweep a raw read spares the client the
decoding and holding of a list, but not the process per read. The field selector excludes no
object; it makes each caller's request its own, because the proxy answers identical concurrent
reads from one upstream fetch and N callers would otherwise hold N slots over one body
(`SATURATION_DISTINCT_REQUESTS=0` sends every caller the same request). These numbers are not
comparable with the baseline's: that table times whole `kubectl get -o json` commands, which page
through a list, decode it and hold it.

In a `kubectl` sweep, client-go retries a raw read answered `429` with `Retry-After` as it does
any other request (ten times; `rest.Request.Stream` in client-go v0.37), and keeps the
kubeconfig server's
`/clusters/<id>` prefix on a raw path. That `kubectl get --raw` goes through that call is read
from memory of kubectl's source, not checked here: on a `kubectl` run, a cell with shared-cap
refusals and few or no failures after retries confirms it.

Before the first cell the script makes each read once and times it, through a proxy it starts
for that alone and stops afterwards, so every cell's proxy has served only its own warm-up read
when its callers start. Behind a KWOK cluster those reads and each warm-up read are `kubectl`
reads; behind the fake upstream each is one `curl` request through the proxy, the warm-up for a
single node. If a read fails, or is still running after a cell's length, the run stops
there with the reason and writes no table: on a cluster that large no caller could finish a read inside a cell. The sweep is for a
`smoke`-sized cluster: the `kwok` leg of the workflow's `saturation` job always seeds one of its
own, and the `fake` legs serve that profile's counts.

A `kubectl` read in flight when a cell ends has 15 more seconds to finish; the generator cuts
its requests off at the cell's end and has those 15 seconds to end by itself. Meanwhile the
script reads the proxy's metrics and `/proc/<pid>/status` twice a second, whatever the caller.
On a seeded cluster:

```bash
tests/scale/kwok/saturation.sh scale smoke
SATURATION_CALLER=kubectl tests/scale/kwok/saturation.sh scale smoke
```

With no cluster at all, behind the fake upstream (the first argument is a label):

```bash
SATURATION_UPSTREAM=fake tests/scale/kwok/saturation.sh fake-run smoke
```

It prints the table, appends it to the job summary, and writes into `results/` a table
(`saturation-<profile>-<UTC timestamp>.md`), a JSON file of the same stem (every row with its
request counts by outcome and what its callers counted; the calibration timings), one proxy log
per cell and for the calibration, and in a `generator` sweep one generator log per cell. A row
carries one caller's counts and never both. In a `generator` sweep that is `generator`: its
`exit_code`, its `log` and `result`, the [generator's JSON](#load-generator) whole, or `null`
when it printed none; and `sweep.caller` is `generator`. In a `kubectl` sweep it is `kubectl`,
with exit-code counts and one sample of an unclassified failure, and the JSON has no
`sweep.caller`: that record and its table are what they were before the generator. In the same
way `sweep.upstream` is `fake` in a `fake` sweep and absent from a `kwok` one, whose record and
table are what they were before there was a choice; a `fake` sweep also leaves the fake
upstream's log, `<stem>-fake-upstream.log`, and each of its rows carries `upstream`: the fake's
`cpu_seconds`, `cpu_window_seconds` and `cpu_cores_average` over the cell, from
`/proc/<pid>/stat`, and `vm_hwm_since_start_bytes`, its peak resident set since it started; and
`caller_cpu`, the same three CPU figures for the generator's own process, as its last sample
before it exited read them (up to one sample, half a second, short).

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
the warm-up read and each calibration read (a cell's length, `SATURATION_CELL_SECONDS`, behind
a KWOK cluster; `FAKE_READ_TIMEOUT_SECONDS`, 10 seconds, behind the fake upstream), the wait for
the fake upstream's serving line (31 looks at its log, a second apart: `FAKE_UPSTREAM_START_PROBES`
in a loop and one more after it), the proxy's stop
(`STOP_TIMEOUT_SECONDS`, and `EXIT_STOP_TIMEOUT_SECONDS` in the exit trap) and the fake upstream's
(`FAKE_UPSTREAM_STOP_TIMEOUT_SECONDS`, in the exit trap, after the proxy's). A job
killed before such a wait ends still leaves only the rows file. Setup is not bounded: the builds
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
| kubectl runs                  | `kubectl` sweeps: invocations that ended by themselves, successes and failures                                                                                                                                                                                                                                         |
| kubectl failures              | `kubectl` sweeps: of those, the ones that exited non-zero                                                                                                                                                                                                                                                              |
| of them 429 after retries     | `kubectl` sweeps: failures whose stderr matches `TooManyRequests` or `too many requests`, which is what `kubectl` prints once client-go's retries of a `429` are spent; the rest are in the JSON by exit code                                                                                                          |
| cut off                       | `kubectl` sweeps: invocations ended by their deadline 15 seconds after the cell's end, or that failed once the cell was being stopped or the proxy was gone; neither a run nor a failure                                                                                                                               |
| 2xx requests per second       | `generator` sweeps: the generator's 2xx completions over its wall time (`requests_per_second_2xx`); the figure to follow down one cap                                                                                                                                                                                  |
| 2xx p50 ms, 2xx p99 ms        | `generator` sweeps: `latency_2xx_ms`, the attempt that completed a request with a 2xx, from sending it to the end of its body; service times, since the workers are a closed loop, a worker's first with its dial and TLS handshake; `n/a` when nothing was answered 2xx                                               |
| refusals the generator got    | `generator` sweeps: the proxy's own `429` responses as the workers received them, every attempt (`refusals`); the shared-cap refusals seen from the callers' side                                                                                                                                                      |
| upstream 429                  | `generator` sweeps: `429` responses that were not the proxy's own (`upstream_429`): the API server's priority and fairness, relayed; not 0 means the API server, not the proxy, held the rate down                                                                                                                     |
| exhausted after retries       | `generator` sweeps: requests still answered `429` once their ten retries were spent (`exhausted_after_retries`), the counterpart of `of them 429 after retries`                                                                                                                                                        |
| errors and non-2xx            | `generator` sweeps: `errors` (requests that failed below HTTP) plus `requests_completed` less the 2xx among them (every 3xx, 4xx, 5xx and other answer); not 0 means the cell measured a fault; `n/a` in these columns when the generator printed no result                                                            |
| peak RSS MiB, VmHWM MiB       | the highest `VmRSS` a sample saw, and `VmHWM` at the last reading (after the callers; for a proxy that died, up to half a second before)                                                                                                                                                                               |
| RSS growth MiB per slot used  | peak RSS less the RSS before the callers started, over the peak slots in use, on the profile's pages (small ones on `smoke`); what the run showed, not what a slot costs, and not a figure to size the cap or the memory limit with                                                                                    |
| proxy CPU, average cores used | the proxy's CPU time over the cell divided by the cell's length: `usage_usec` of its cgroup's `cpu.stat` in `cgroup` mode, else user plus system time from `/proc/<pid>/stat`; the window opens after the warm-up read and closes when the callers have ended; for a proxy that died outside a cgroup, the last sample |
| whole-host CPU busy %         | the share of all CPUs' time over the same window that was not idle or waiting on I/O, from `/proc/stat`: the callers, the proxy and what is behind it (the kwok control plane, or the fake upstream) together                                                                                                          |
| fake CPU cores                | `fake` sweeps: the CPU time the fake upstream used over the same window divided by the window's length, from `/proc/<pid>/stat`; low beside a busy proxy says the proxy was the one working                                                                                                                            |
| fake peak RSS since start MiB | `fake` sweeps: the fake upstream's `VmHWM` at the cell's end, its peak resident set since it started and not the cell's, so it only rises down the table                                                                                                                                                               |
| generator CPU cores           | `fake` sweeps: the CPU time the generator's own process used, divided by the same window's length, as the last sample before it exited read it, so up to half a second short; `n/a` when no sample saw it                                                                                                              |
| MiB on the wire per 2xx       | `fake` sweeps: the generator's `bytes_read` over its 2xx count: compressed bytes, since it asks for gzip and does not inflate (identity bytes for a `secrets` read, which the proxy encodes itself), the bodies of refusals included; `n/a` without a 2xx                                                              |
| limit mode                    | `cgroup` or `none`, below                                                                                                                                                                                                                                                                                              |
| outcome                       | `ok`; a proxy that was OOM-killed or exited, with its exit code, in which case the row's counters are the last sample before it died and its callers were stopped at once; callers stopped early and why; what the generator's exit says; or a skipped cell, whose other columns are `n/a`                             |

Read the two CPU columns before the rest, whatever the caller. A host near 100% busy with the
proxy averaging a fraction of a core means the runner, not the proxy, was the limit in that cell,
and its row says nothing about how much more the proxy could take. A row with refusals and
nothing exhausted or failed after retries is a load, at that cell's request rate, that the
retries absorbed; a non-zero count after retries says they were exhausted in that cell, which in
a `kubectl` sweep is not where the proxy's limit is.

The memory limit is real where the machine allows it. In `cgroup` mode each cell's proxy runs
alone in a cgroup v2 group made with `sudo`, with `memory.max` at the install's limit for the
proxy and no swap, and with `GOMEMLIMIT` at the share of it the operator sets; a proxy that
reaches the limit is OOM-killed, the row says so (`memory.events`), and the sweep goes on. In
`none` mode there is no limit and no `GOMEMLIMIT`, and the peaks are only reported beside the
limit. `SATURATION_MEMORY_LIMIT_MODE` is `auto` by default: `cgroup` when a group can be made,
else `none` with the reason printed. The workflow demands `cgroup` on a pull request, so a runner
that cannot apply the limit fails the step in its first seconds, and uses `auto` on the nightly
and on dispatch, so that night still yields rows, on every leg: the limit is on the proxy,
whatever is behind it. The script prints the mode it used, and every row carries it.

Two sweeps. The durations are estimates, not bounds: about 40 seconds a cell with the generator (30
of callers, about 10 to start and stop the proxy) and about 55 with `kubectl` (up to 15 more of
grace). A proxy slow to answer its health path (61 probes of up to 5 seconds, a second apart), a
warm-up read that does not return (up to a cell's length, or up to 10 seconds behind the fake
upstream), a cell stopped the hard way (up to 70) or
a proxy slow to stop (up to 30) takes longer. The job's `kwok` leg adds about three minutes to
create and seed the cluster and build the proxy and the generator; its `fake` leg creates no
cluster and adds an estimated two, to build those and the fake upstream; the
[Secret lists](#secret-lists) leg is built the same way and runs the same cells. Each leg is a job
with its own time limit (60 minutes for `kwok`, 45 for each of the other two) and its own artifact
(`scale-saturation-<sweep>-<run id>`, `scale-saturation-fake-<sweep>-<run id>` and
`scale-saturation-secrets-<sweep>-<run id>`), and a leg that fails does not cancel the others. The
`Runs` column holds for every leg.

| Sweep   | Caps           | N                  | Cells | Estimate, `generator` | Estimate, `kubectl` | Runs              |
| ------- | -------------- | ------------------ | ----: | --------------------- | ------------------- | ----------------- |
| `small` | 24 64          | 16 64              |     4 | 160 s, about 3 min    | 220 s, about 4 min  | pull request      |
| `full`  | 24 32 48 64 96 | 8 16 32 64 128 250 |    30 | 1,200 s, 20 min       | 1,650 s, 27.5 min   | nightly, dispatch |

Run by hand, the sweep is `small` for the `smoke` profile and `full` otherwise. `SATURATION_SWEEP`
picks one; `SATURATION_CAPS` and `SATURATION_CALLERS` replace its lists; `SATURATION_CELL_SECONDS`
and `SATURATION_GRACE_SECONDS` set the cell; `SATURATION_CALLER` is `generator` unless set to
`kubectl`; `SATURATION_UPSTREAM` is `kwok` unless set to `fake`; `SATURATION_READS` replaces the
reads a caller makes, `pods events nodes` by default ([Secret lists](#secret-lists)). The script
prints its estimate before it starts, and `-h` lists the rest.

### Memory axis

On `smoke` behind the fake upstream a 2xx answer weighs about 0.09 MiB on the wire and the proxy's
peak resident set stays between 50 and 74 MiB on the workflow's runner, far under its limit, so
those rows say nothing about memory. A `fake` sweep on a profile with `pod_payload_bytes` is the
run for that: how much the proxy's resident set grows per slot in use when responses are large,
and whether a cell stays under the limit. The fake pads its pods as the seeder does, and the
script passes the profile file through, so the profile is the one place that says how heavy a page
is:

```bash
SATURATION_UPSTREAM=fake SATURATION_SWEEP=small tests/scale/kwok/saturation.sh fake-run smoke-heavy
```

`SATURATION_SWEEP` is set because a run by hand on any profile but `smoke` is the full sweep.

What it loads the proxy with. A `smoke-heavy` pods page of 500 is the generator's page plus
24.2 MiB of padding: 27.0 MiB of JSON as the one run below read it. The padding is base64 text of
hash output, six bits of entropy a byte, which gzip cannot take under three quarters. The Go tests
hold less than that, on smaller pages: a padded page stays at two thirds or more in gzip
(`pkg/fakeapiserver`), and a page of 100 padded pods stays over the 2 MiB an entry of the proxy's
response cache may hold (the fake upstream's). The events and nodes pages are the `smoke` ones,
and a worker makes the three reads in turn. Every worker's request is its own, so the proxy
fetches each from the fake and shares none. A body over that 2 MiB is not kept whole: as
`cache.go` in `k8s-api-proxy` reads, the proxy buffers up to that size and streams the rest to the
caller.

One run by hand, the small sweep on 8 CPUs, with no limit on the proxy (`none` mode: the machine
had no cgroup v2, so no `memory.max` and no `GOMEMLIMIT`). The calibration reads were 28,315,228
bytes of pods in 1.036 s, 564,888 of events and 785,822 of nodes; every row had 6.3 MiB on the
wire per 2xx, no errors and no upstream 429.

|   N | cap | peak slots in use | 2xx requests per second | 2xx p99 ms | peak RSS MiB | RSS growth MiB per slot used |
| --: | --: | ----------------: | ----------------------: | ---------: | -----------: | ---------------------------: |
|  16 |  24 |                16 |                     327 |      181.7 |           87 |                          3.3 |
|  64 |  24 |                24 |                     356 |      259.6 |         94.7 |                          2.5 |
|  16 |  64 |                15 |                   342.9 |      171.3 |         92.7 |                            4 |
|  64 |  64 |                63 |                   373.8 |      698.7 |        116.2 |                          1.3 |

The N 64, cap 24 row had 1,141 shared-cap refusals. The host was 95 to 97% busy in every row (the
proxy 4.5 cores, the generator 2.2, the fake 0.9), so the machine was the limit and the rates are
not the proxy's. The fake's peak resident set was 237 MiB. A run of the same four cells one
revision earlier, when the fake still kept a second copy of the pods page, peaked at 205 MiB in
the N 64, cap 64 cell against 116 MiB here: with no `GOMEMLIMIT` the collector's timing moves the
peak, so two runs differ by that much. They are two runs, of four cells, without the limit, and
nothing has been sized from them.

How to read the table:

- The list of reads above the table gives each read's size in identity bytes, so the pods line is
  the uncompressed page. `MiB on the wire per 2xx` is the average over the three reads,
  compressed. A value near the `smoke` run's 0.09 means the padding did not reach the page.
- `peak RSS MiB` and `VmHWM MiB` are the proxy's, to hold against the limit named above the table:
  whether the cell stayed under it. `RSS growth MiB per slot used` is how much the resident set
  grew per slot in use in that cell, on these pages: what that cell held, not a per-slot cost to
  size the cap or the limit with.
- `limit mode` and `outcome` say whether the limit was real. In `cgroup` mode a proxy that reaches
  it is OOM-killed, the row says so, and the sweep goes on. In `none` mode nothing holds the proxy
  and it has no `GOMEMLIMIT`, so a peak under the limit shows the cell fitting without the
  collector's help, and a peak over it does not show an OOM kill, since under the limit the
  collector would have run sooner.
- `shared-cap refusals` and `exhausted after retries` say what the cap turned away meanwhile.

To move along the axis, give the script the path of a profile file with another
`pod_payload_bytes`, at most 262,144, and compare with a `smoke` run behind the fake as the point
without padding; the record carries the profile's keys under `profile`.

The fake keeps each page it replays, as JSON and as gzip, within `--page-cache-bytes`, 256 MiB by
default, and the script leaves that default and offers no setting for it. The calibration read
sends no `Accept` header, as the generator sends none, so the fake holds one copy of each read's
page and not two. Computed from that run's page, not measured: at the largest payload the pods
page is about 129 MiB of JSON and, where gzip keeps three quarters, about 97 MiB more, which with
the other two reads is about 227 MiB, inside the default. Should a page not fit all the same, the
fake generates or compresses it for every request and its log says so once
(`<stem>-fake-upstream.log`); the `fake CPU cores` column then rises, and the way round it is to
run the fake by hand with a larger `--page-cache-bytes`, which the script cannot do.

What it does not show:

- Secret lists, which take another path through the proxy and a run of their own
  ([Secret lists](#secret-lists)).
- A page just under the cache entry size, which the proxy holds whole. On `smoke-heavy` only the
  pods page is heavy and it is far over that size; a profile file with a payload of a few KiB
  reaches the other case, and none has been run.
- A slow caller. The generator reads a body at loopback speed and discards it, so a slot is held
  for as long as the bytes take to move, not for as long as a client takes to decode them.
- The workflow's sweep runs no profile with `pod_payload_bytes`; its
  [Secret lists](#secret-lists) leg is the one that loads the proxy's memory.

#### Secret lists

A Secret list is the response the proxy holds whole: to redact it the proxy reads the whole
answer, up to 16 MiB, and answers `502` for a larger one. Redaction is on by default in the binary
(`--redact-secrets`) and the script passes the proxy no flag for it;
[`docs/designs/kube-proxy.md`](../../../docs/designs/kube-proxy.md#7-secret-metadata-rewrite-and-response-redaction-pkgk8sapiproxysecretsgo)
has the request rewrite and what is redacted. The script refuses the `secrets` read where
`KUBE_PROXY_REDACT_SECRETS` is set to `0`, `false` or `no`, which the proxy it starts would
inherit.

What the proxy buffers is metadata: it asks its upstream for partial metadata, and the fake
answers that header as an API server does, so a Secret's `data` never reaches the proxy. The fake
therefore pads a Secret where the weight does arrive, in eight annotations. The padding is
deliberately the kind that survives redaction: the proxy holds the body as read, its decoded form
and the body encoded again, three copies, and sends the padding on. The heavy annotation of a real
cluster, a last-applied configuration, is buffered and decoded the same way and then deleted, so
the answer of a real cluster is lighter than the fake's. `profiles/fake/smoke-secrets.json` is the
`smoke` counts with 1,000 Secrets of 28,672 bytes each: a page of 500 carries 14,336,000 bytes of
values, under the 16 MiB with the metadata around them. The Go tests hold that page between 12
and 16 MiB as the fake serves it (`pkg/fakeapiserver`).

```bash
SATURATION_UPSTREAM=fake SATURATION_SWEEP=small SATURATION_READS=secrets \
  tests/scale/kwok/saturation.sh fake-run fake/smoke-secrets
```

`SATURATION_READS=secrets` makes every request a Secret list, so the slots in use are all on the
buffering path; `pods events nodes secrets` has a worker take the four in turn. The script refuses
the `secrets` read behind a kwok cluster and on a profile without Secrets.

The workflow runs that command's reads and profile as the third leg of its sweep job, on every
event, in the sweep and the limit mode the event gives every leg
([Proxy saturation sweep](#proxy-saturation-sweep), the paragraph on the memory limit). Under
`cgroup` the proxy cannot take more than its limit from the runner, the fake keeps one copy of
the page and the generator discards each body as it arrives, so the full sweep's 250 workers do
not need the runner's memory. Where `auto` falls back to `none` the proxy is unlimited, its rows
are not under a limit, and the host's memory floor, which stops a cell's callers and skips that
caller count and larger ones at every cap, is what protects the runner.

One run by hand, the small sweep on 8 CPUs, with no limit on the proxy (`none` mode: the machine
had no cgroup v2, so no `memory.max` and no `GOMEMLIMIT`). The calibration read was 14,691,440
bytes of redacted Secrets in 0.356 s; every row had 14.01 MiB on the wire per 2xx, identity bytes,
no errors and no upstream 429.

|   N | cap | peak slots in use | 2xx requests per second | 2xx p99 ms | peak RSS MiB | RSS growth MiB per slot used |
| --: | --: | ----------------: | ----------------------: | ---------: | -----------: | ---------------------------: |
|  16 |  24 |                16 |                    27.3 |      886.1 |       1405.6 |                         85.5 |
|  64 |  24 |                24 |                    28.2 |     1265.6 |         2042 |                         83.6 |
|  16 |  64 |                16 |                    27.9 |      802.6 |       1493.4 |                         91.2 |
|  64 |  64 |                64 |                    28.6 |       3544 |         4676 |                         72.5 |

The N 64, cap 24 row had 1,243 shared-cap refusals, and 51 requests ran out of retries. Every peak
is over the limit of 1,024 MiB, which was not applied: under it the collector would have run
sooner, so the run does not show an OOM kill. The cells held 72 to 91 MiB of growth per slot in
use on a 14.0 MiB page, where the padded pods page grew 1.3 to 4: what those cells held, not a
per-slot cost. The proxy was the CPU limit: 6.7 to 6.8 of the 8 cores at about 28 answers a
second, with the host 94 to 95% busy, the fake on 0.1 cores (115 MiB at its peak) and the
generator on 0.5.

A second run of the same four cells, on the same kind of machine, peaked at 1656.1, 2014.7 and
1518.2 MiB in the first three, 69 to 101 MiB of growth per slot in use, at 19 to 20 answers a
second. Its fourth cell did not finish: with 64 slots in use the proxy reached 4447.2 MiB, the
host's available memory fell under the script's floor 4 s in, and the callers were stopped, which
the cell's outcome says. They are two runs, of four cells, without the limit, and nothing has been
sized from them.

One run of the workflow's leg, the small sweep on a pull request, on a runner with 4 CPUs, in
`cgroup` mode: `memory.max` at 1024 MiB, no swap, `GOMEMLIMIT` at 85% of it. The first three rows
had 14.01 MiB on the wire per 2xx and no errors.

|   N | cap | peak slots in use | 2xx requests per second | 2xx p99 ms | peak RSS MiB | RSS growth MiB per slot used | outcome                              |
| --: | --: | ----------------: | ----------------------: | ---------: | -----------: | ---------------------------: | ------------------------------------ |
|  16 |  24 |                16 |                    18.3 |       1343 |        896.2 |                         53.8 | ok                                   |
|  64 |  24 |                24 |                    15.5 |       2385 |        894.7 |                         35.8 | ok                                   |
|  16 |  64 |                16 |                    18.8 |     1240.7 |        914.3 |                         54.9 | ok                                   |
|  64 |  64 |                64 |                       0 |        n/a |        896.5 |                         13.5 | proxy OOM-killed at its memory limit |

The N 64, cap 24 row had 1199 shared-cap refusals, and 48 requests ran out of retries. With up to
24 Secret lists in flight the proxy stayed under the limit, its `VmHWM` between 917.5 and 938.6
MiB, and kept answering; with the cap at 64 and 64 in flight it was killed. The proxy used 3.4 of
the 4 cores in the first three rows, with the host 96 to 98% busy, and the fake peaked at 113.6
MiB. At 16 in flight that is 18 answers a second on 3.4 cores of 4, against 27 on 6.8 of 8 in the
first run by hand, on another machine and without the limit, so the two rates do not compare. It
is one run, of four cells, on one runner, and within a cell the peaks are within about a tenth of
the limit, so nothing has been sized from it. A proxy alive after the callers that does not
answer its metrics port, below, did not happen in it.

How to read it:

- The `secrets` line of the reads above the table is the redacted page as the proxy answered it,
  in MiB (the record has the bytes): 14 in that run. A fraction of one means the padding did not
  arrive.
- `MiB on the wire per 2xx` is identity bytes for a Secret read, the size of the page, since the
  proxy encodes the redacted answer itself; the table's note says which reads of the run are
  which.
- `peak RSS MiB` and `VmHWM MiB` against the limit, beside `peak slots in use`: how much the proxy
  held with that many Secret lists in flight.
- `outcome` in `cgroup` mode says whether the proxy was OOM-killed. In `none` mode the peak is
  what the proxy took with no limit and no `GOMEMLIMIT`, as above.
- `errors and non-2xx` must be 0 in a row whose proxy lived. A profile whose page exceeds 16 MiB
  ends the run at the calibration read instead, with the `502`; no run has exercised that.

A cell whose proxy is OOM-killed is a row, and does not fail the step. Its `outcome` opens with
`proxy OOM-killed at its memory limit (exit 137); the counters are its last sample`, and the
record has `proxy.oom_kills` above 0 (from the group's `memory.events`), where the kernel reports
it `proxy.cgroup_peak_bytes` at the limit, and usually `proxy.exited_during_cell` true: a proxy
killed while it was being stopped has it false. The killed row above is what one looks like: no
answer, 256 errors, and the outcome going on with `generator: still running 15s past the cell,
ended there (exit 124); its counts are up to then`. Read such a row this way:

- `peak slots in use` and `peak RSS MiB` are the highest a sample saw and `VmHWM MiB` the last
  reading; the refusals are those of the last metrics read that answered, and
  `metrics.failed_samples` in the record counts the reads that did not. All are lower bounds.
- The callers are told to stop as soon as the script sees the proxy gone. `cell_seconds` in the
  record is how long they ran, which is the proxy's time only when they ended at once; in the row
  above the generator outlasted the cell.
- The generator's columns count up to its end. Requests in flight when the proxy died failed, and
  so did every one after it, so `errors and non-2xx` is not 0 there.
- The sweep goes on: the next cell starts a fresh proxy in a group of its own.

A cell that ends `ok` under `cgroup` held that many Secret lists inside the limit; its
`proxy CPU, average cores used` and 2xx rate, beside a row with fewer in flight, may show what
staying inside it cost. A cell that could not be measured ends the sweep with the rows it has and
fails the step, so the leg is red, as on any leg. Under memory pressure the likely one is a proxy
still alive after the callers that does not answer its metrics port in five attempts.

What it does not show: the answer of a real cluster, which carries no padding the redaction
keeps; a Secret's `data` on the wire; a `Table`, which is what `kubectl get secrets` asks for and
the fake does not serve; `managedFields`, from which the proxy reads a Secret's keys and which the
fake writes none of; a get or a watch; and a kwok cluster. The runs by hand do not show the
proxy under its limit; the one run of the workflow's leg does, for four cells.

What the sweep does not say:

- It is one proxy process, not the install's two-replica Deployment behind a Service.
- The proxy runs `--auth-mode=none`: no TokenReview cost, every caller is the same
  `unauthenticated` caller, and no per-caller or worker-group limit is in force. Only the shared
  cap refuses.
- Callers run on the proxy's own machine and share its CPUs, as one generator process or as N
  `kubectl` processes. Should they take the host's `MemAvailable` under
  `SATURATION_HOST_MEMORY_FLOOR_BYTES` anyway, the cell stops its callers, records what the proxy
  showed until then, and from there on the sweep skips every cell with at least the smallest caller
  count that did so, at any cap.
- A caller's read is one page, never a whole list, and every caller starts on the first read, the
  pods page by default, at the same moment.
- The response cache is in the binary's default configuration, which
  [`k8s-api-proxy/README.md`](../../../k8s-api-proxy/README.md) describes.
- Each cell's counters include the one warm-up read made before the callers start. Behind a KWOK
  cluster it is a `kubectl` read whatever the caller, and the calibration reads are `kubectl`
  reads too; behind the fake upstream each is one `curl` request.
- The fake upstream is checked once, straight after its serving line: one that exited by then
  ends the run by name. Nothing checks it during a cell. One that died later shows as a cell
  whose `errors and non-2xx` column is not 0, and stops the sweep at the next cell's warm-up
  read, whose message names the proxy. The estimate is still checked against the token's two hours, though no
  token is made, and `kubectl` must still be on `PATH`, though nothing runs it.
- The generator retries a `429` as often as client-go does, but it is not the CLI: a `kubectl`
  sweep is the check of the real client.
- How a `kubectl` caller's read is classified (success, 429 after retries, other failure, cut
  off) is checked by `tests/test_scale_lane_wiring.py`, which reads the script's `classify_read` function
  and evaluates its branches in Python. No test runs the function in bash, nor the stop file and
  the proxy liveness check that feed it; only the sweep does.
- The same test reads and evaluates two more pieces: the loop the proxy's stop waits in, timed for
  every call and held under a ceiling set by where the call is (in `cleanup`, the stops' waits
  summed against the exit trap's; a cell's anywhere else; a loop anywhere in `cleanup`, or a stop
  in another function it reaches, fails, since such a stop cannot be summed), and the jq program
  that reads the rows file, applied in Python to a file with a row cut short. For the generator it
  evaluates three things: every flag `run_generator` passes, against the flags `main.go`
  registers; every key the script reads from a row's `generator.result`, against the JSON tags of
  the structs `load.go` and `histogram.go` print, column by column in the header's order; and the
  request a worker makes, worked out from the lines that build it as `load.go` joins it, against a
  `kubectl` caller's. For the fake upstream it evaluates two: every flag `start_fake_upstream`
  passes, against the flags its `main.go` registers, and how long the wait for its serving line
  may take, from the loop read line by line. Everything else it holds is a wiring pin, a check of
  the script's text and its order. For the generator: the lines that build its command line; its run of a cell's length
  under a `timeout` of that plus the grace; every place the code holds `$GENERATOR_BIN`, each a
  listed mention or that `timeout`'s command, and every place it holds the generator's name,
  `GENERATOR_BINARY` or the literal, each a listed mention that runs nothing; every place the code
  branches on the caller, whole, and every other use of the setting; no token while the proxy runs
  the auth mode that reads none; the two exit codes, against `main.go`; the order of
  `generator_result`'s decisions, and the branch with a result, whole, which ends nothing; the
  row's `generator` object; the form of the latency cells, shown only with 2xx answers, and of the
  failures cell; that it runs in the background with its pid among the callers', which the cell
  and the exit trap stop; the caller's default, in the script and per event in the workflow; that
  the record names the caller for a generator sweep only; the two notes under the table's heading
  and what each says; and the cell counts of each caller's header, rule, row and skipped row. For
  the fake upstream: its command line, and that it passes no seed while its default is the
  seeder's; that it is alive after the wait; the serving line's prefix and scheme and the
  binary's name, against `main.go`; the profile's keys and the three counts handed to the
  generator, against `kwok-seed`'s; every place the code holds `$FAKE_UPSTREAM_BIN`, each a listed
  mention or that one command, every place it holds the name, each a listed mention that runs
  nothing, and every place it holds what it is built from or its pid (`FAKE_UPSTREAM_PACKAGE`,
  `FAKE_UPSTREAM_MODULE_DIR`, `FAKE_UPSTREAM_PID`), each listed; that the three default ports
  differ; the selector's `!=` and the warm-up's one object; its build, start and bounded wait
  at the top level before the record is owed; its one stop, in the exit trap after the proxy's;
  every place the code branches on the upstream, whole, and every other use of the setting; that
  the variables only a `kwok` sweep sets (`KC`, `CA`, `SERVER`, `CTX`, `PROXY_TOKEN_FILE`) and
  every `kc_admin` call stand in a `kwok` branch; the proxy's upstream flags, one set per
  upstream, with the static upstream's flag against `server.go`; the refusal of `fake` with the
  `kubectl` caller; that the record names the upstream for a `fake` sweep only, and a row its
  `upstream` object; the two readings of the fake's CPU, made as the proxy's is outside a group,
  and its peak resident set since it started; the read of the generator's CPU, whole: its own
  process, found under its `timeout`, behind the fake only; the four columns only a `fake` table
  has, in its header, rule, row and skipped row, the last from keys the generator prints; the
  note's sentence that the cells' answers are gzip and the listed reads identity; the heading, the passage of the generator's note and the naming of the reads
  that follow the record's upstream, and what the `fake` passage says, with the static
  transport's idle connections against `static.go`. For the [memory axis](#memory-axis): every
  call of the padding function and of the function that makes its text, and every mention of the profile's payload in the operator's Go
  sources, counted per file; that the fake upstream hands the payload to the generator and holds
  it to the seeder's limit; that the calibration read behind the fake sends no `Accept` header,
  as the generator sends none, where the fake keeps a page per `Accept` header; that the script passes the profile file whole, records it whole and
  names no payload in its code; that `smoke-heavy` is the `smoke` counts with a payload whose pods
  page stays over the proxy's cache entry size in gzip; this page's command; and that the
  workflow's sweep does not name the profile. For the [Secret read](#secret-lists): the pins
  that test's docstring lists (`test_secret_read_is_chosen_in_one_place_and_served_by_the_fake_alone`). For the workflow's three legs: each one's
  upstream, of the script's two, profile and reads, in order, on every event; the one place each
  of the three is set, from the job's matrix; that every leg's profile holds the `smoke` counts
  and its reads are the script's; each leg's artifact, that the names differ, the `kwok` leg's
  time limit, and each limit
  against the full sweep's estimate; the job's keys; the steps that may run on every leg, by name,
  with every other step, whatever it does, on the `kwok` leg alone, and those found by what marks
  a cluster step among them; every mention of the matrix, in any spelling, counted against its
  dotted references and the one `matrix:` key, and no reference to `strategy`; the fork guard on
  every job; and every action pinned to a commit with its version beside it. For
  an interrupted sweep: where the record becomes owed and where it stops being; the signal traps,
  and that they are the script's only traps; the `--max-time` on every `curl`; the `timeout`, with
  its length, on every `kubectl` in the script's code that is neither a listed mention that runs
  nothing (the table's text, a jq name, a log line, the `need` line) nor one of the two calls to
  the cluster itself (`kubectl --kubeconfig "$KC" --context "$CTX"` in `kc_admin`, and
  `kubectl config current-context --kubeconfig "$KC"`), which must name no other kubeconfig,
  context or server, keep the one assignment each variable has, and are made at the top level of
  setup, before the record is owed, apart from the one inside `kc_admin`; the lines that make a
  caller's `timeout` run to the cell's kill time; the single append to the job summary; that both
  readers of the rows file use that jq program, and how dropped lines are counted. Besides those:
  the RSS growth column's name; the readiness wait's loop, line by line, and the health probes'
  count, the loop's and the one after it, and their length, each against this page and the
  script's own message. Not checked: that GitHub evaluates the legs' conditions as written, which
  only a run shows; that the record's `rows` are the readable rows; which cell
  `last_finished_cell` names; how long the `wait` after the proxy's SIGKILL and the cgroup removal
  take; a command run through a variable or through a function that shadows it; a variable these
  pins read (`KC`, `CTX`, `kill_at`, `deadline`, `now`) set by anything but an assignment; how
  long the calls to the cluster itself take, which have no bound; the generator run through a
  variable, other than `$GENERATOR_BIN`, that holds its name or its path; what `kwok-load`,
  `timeout` and the jq programs do with the lines pinned here, since no test runs the script, the
  generator or jq; that a `kwok` sweep's record and table are byte for byte what they were, which
  is read from the branches and not run; what the fake upstream serves and what the proxy does
  with a static upstream, which their own Go tests cover; the fake upstream started, or its pid
  or its build inputs read, through indirection (`${!name}`, a glob, a second variable); and any
  interrupted run. No test and no
  run has interrupted a sweep.
- A runner is a shared machine. Compare rows within one run before comparing runs.

## Fake upstream

`k8s-operator/cmd/kwok-fake-upstream` serves one fake cluster of
`k8s-operator/pkg/fakeapiserver` on a loopback address until it is signalled: core nodes, pods
and events at a profile's counts, with `limit` and `continue`, beside the package's discovery and
its 25 default namespaces, and the Secrets of a profile that sets `secrets`
([Secret lists](#secret-lists)); the package's other kinds are left at zero. `saturation.sh` builds
and runs it for a `fake` sweep ([Proxy saturation sweep](#proxy-saturation-sweep)); by hand:

```bash
(cd k8s-operator && go run ./cmd/kwok-fake-upstream \
  --listen-addr 127.0.0.1:18445 --profile ../tests/scale/kwok/profiles/smoke.json)
```

`--listen-addr` must name a loopback address, since nothing is authenticated; port 0 picks a free
one. `--profile` is a profile file as the seeder reads it, of which the fake serves the `nodes`,
`pods` and `events` counts under the seeder's rules for them, its pods padded by the file's
`pod_payload_bytes`, and the `secrets` of a file under `profiles/fake/`, which the seeder
refuses; `--nodes`, `--pods` and `--events`
replace single counts, or stand for the file when all three are given. `--seed` is the generator's
seed, 0 by default as the seeder's is: the fake serves the generator's objects the seeder starts
from, before the seeder moves them into its namespaces and drops the pods' `ownerReferences` and
status. Once its listener is open it prints one line on stdout, `serving http://<address>`, which
is what the sweep waits for. It exits 2 for a command line or a profile it refuses and 1 when it
cannot listen.

The cluster never changes, so a list page is a function of its request. The command generates and
encodes a page the first time it is asked for and replays the bytes after that, per wire format,
and sends a page over 128 KiB in gzip to a request whose `Accept-Encoding` names gzip with a
weight above zero, as an API server does, keeping the compressed bytes too. A replayed page
carries no `Content-Length`, as the fake's own answer carries none, so the server sends it in
chunks: a proxy in front reads a length and takes another path for a body that announces one,
and an API server sends its lists in chunks. `--page-cache-bytes` caps what it keeps (256 MiB by
default; 0 keeps none and compresses nothing). A page that does not fit is generated, and
compressed, for every request, and the command logs one line the first time that happens. A
`metadata.name!=<value>` selector whose name no object of the resource has excludes nothing, so
all such requests, which is every request of the sweep's callers, share the one page; the names
are listed once at start. A selector that does name an object is answered by the fake each time,
with that object left out, and is not compressed. The cache is this command's:
`fakeapiserver` itself keeps no page, and its other users get every answer generated.

What it is not: an API server. It takes no writes, and of the field selectors only
`reason=<value>` on events and `metadata.name!=<value>`. Only the cluster-wide lists of nodes,
pods, events and Secrets are replayed from the cache; discovery, namespaced paths and single objects are
answered by the fake each time. `kubectl` has not been run against it or through a proxy in
front of it. A profile's `pod_payload_bytes` pads the pods it serves with the bytes the seeder
adds for the same seed, under the seeder's limit, so `smoke-heavy` is served with its heavy pods
page; the fake keeps that page too, 27.0 MiB of JSON and its gzip
([Memory axis](#memory-axis) has what the default allowance holds).

## Load generator

`k8s-operator/cmd/kwok-load` is the sweep's default caller: N workers in one process, each a
goroutine that sends a GET, reads the body to its end without keeping or decoding it, and sends the
next. They share one HTTP transport that keeps one connection per worker open (HTTP/1.1, idle and
total connections per host both capped at N), so a request costs the machine a round trip, not a
process start and a TLS handshake. `saturation.sh` builds it and runs one per cell
([Proxy saturation sweep](#proxy-saturation-sweep)); by hand:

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
