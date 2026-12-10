# #5216 test A: seeded regression, live vs replayed

DO NOT MERGE. This directory packages the test that asks whether replay hides an intermittent
regression that live runs show. The branch adds the #4973 in-turn card wait back for inject turns
(`a2a/hermes-bridge/route.go`), on top of the recording commit `dcb9e737f`. It then runs
`agent-kanban-smoke` 25 times live and 25 times replayed, in one replay-lane run on one leased pool
project. `grade_test_a.py` grades the run against the locked [`pass-criteria.md`](pass-criteria.md);
its hash is in [`pass-criteria.lock`](pass-criteria.lock).

## Running it

```bash
hack/eval/seeded-regression/run_test_a.sh --dry-run \
  --runner-identity <your account> --shadow-bucket <scratch bucket> --project <pool project>
```

Drop `--dry-run` to run it. The run needs:

- a pod on `build-kube-agents`, which reaches the in-cluster Boskos server and has the replay-lane
  job's Secret mounts and tools;
- `gcloud` in that pod logged in as `--runner-identity`, your own account, with
  `auth/impersonate_service_account` unset. That account also reads `gs://kube-agents-replay-cache`
  (`roles/storage.objectViewer`), writes the `--shadow-bucket` scratch bucket, and holds the
  Cloud Build, Artifact Registry and host-cluster rights on the `--project` pool project;
- this branch checked out clean;
- a start that leaves the 4-hour run budget before the nightlies at 00:00Z, so between 00:00Z and
  20:00Z, and at least 90 minutes before the fetch deadline.

The script refuses `eval-baseline-recorder` and any other service account as the runner, the shared
`kube-agents-replay-shadow` bucket, a gcloud account other than the runner, and any impersonation or
token override.

`--project` leases that one pool project. `boskosctl acquire` takes a type only, so the script
calls Boskos's `/acquirebystate` with the project's name through `hack/boskos_pool.py`, the call
`hack/fleet_reconcile.py` already uses. If the project is busy, it asks again every 30 seconds, at
most 20 times, then gives up with nothing leased. Each try moves only the named project and only
when it is free, so the script never takes and hands back another project. The heartbeat and the
release still use `boskosctl`.

The script calls the lane's own scripts in the Prow job's order: `ci-teardown`,
`ci-connection-test`, `ci-deploy`, then `ci-eval-pr` with `EVAL_REPLAY_LANE=true`,
`EVAL_REPLAY_LANE_SAFETY_ONLY=true` and `EVAL_REPETITIONS=25`. `ci-eval-pr.sh` already runs the
fetch, the live arm, the card fence, the seed, the collector and the replayed arm, and
`hack/ci-env.sh` accepts the lane outside Prow. Reusing it keeps both arms on the lane's exact
install and LiteLLM config, which the cache keys depend on. One consequence: the fetch runs before
the live arm, and the seed runs after it.

The script then collects the lane report from the shadow bucket and grades the run. On every exit
path it tears the install down (`ci-teardown.sh`), releases the lease and deletes the fetched cache.
The run directory keeps the proxy lines (`tmp/*/keep`), which hold scrubbed request snippets.
Delete it once the grade is recorded.

`grade_test_a.py --run-dir <dir> --keep-dir <keep> --newest-night <file>` regrades a finished run.
Run its tests with `python3 -m pytest hack/eval/seeded-regression`.

## Interpretations the grader makes

`pass-criteria.md` leaves these points open. The grader applies each as written here:

- The live floor comes before fail and pass. A run whose live arm fails fewer times than the floor
  is inconclusive, even if the ratio rule would fail it.
- Where the pass and fail rules both hold for a count (22–25 live failures), the run fails.
- An unseeded replayed repetition is an exclusion. It counts toward the cap of 4 exclusions and
  toward the 2-difference cap.
- The median served share is taken over every replayed repetition that ran.
- A repetition that timed out counts as both a failure and a symptom failure.
- A repetition whose opening requests can't be read counts as unseeded.
- The agent pods (`platform-agent-*`) are snapshotted before and after `ci-eval-pr.sh`. A changed
  uid, restart count or image makes the run invalid.

## Who runs it, and where

Hang answered the three questions in the review:

- **(a) Which identity reads the cache:** the runner's own account, not `eval-baseline-recorder`,
  which is the replay cache's only writer and runs only code from `main`. The account needs
  `roles/storage.objectViewer` on `gs://kube-agents-replay-cache` (Hang grants it), a scratch bucket
  it can write (`--shadow-bucket`), and deploy rights on the leased pool project.
- **(b) Does the lease grant access:** no. Boskos has no IAM, so a lease gives nothing on the
  buckets or the project.
- **(c) Where it runs:** a pod on `build-kube-agents`, the only place with the model key, bench
  token and ledger keys mounted and the in-cluster Boskos address. `gcloud` there is logged in as
  the runner, with no impersonation.

The review also settled two things before a run:

- The runner may hold deploy rights on only some pool projects, so `--project` names the one to
  lease.
- The run holds that project for about three hours and must not still be running at 00:00Z,
  when the nightlies start. The script refuses a start within its 4-hour budget of 00:00Z: about
  3 hours of lease, deploy and both arms, plus an hour for a slow build, a retry, the teardown and
  the release.

## Open question

The review's pass-rule odds (96%, 81%, 51% and 7%) don't reproduce exactly. Enumerating the rule as
written gives 94.2%, 76.3%, 52.5% and 5.2%. The Fisher values, the floor and the fail-rule power all
match. `test_grade_test_a.py` records the computed values.

## The deadline and the fallback

At the normalizer prefix `b730fa2094819d12`, the fetch takes every record in the 30-hour window.
From the 00:00Z after the recording night, the next night publishes records from a newer commit at the same prefix,
so the script refuses to run past then. The deadline is the 00:00Z after the recording night, which
the script takes as the first 00:00Z after the recording commit's committer time: the nightly runs
`main`'s head at 00:00Z. `--recording-night YYYY-MM-DD` overrides it. A commit that headed `main`
for more than one night gets an earlier deadline than it needs, which only refuses sooner. After the
deadline, re-cut the branch: cherry-pick the three branch commits onto the newest recording night's
commit. `fetch_cache.py --print-commit` names that commit. Then update `RECORDING_COMMIT` and
`EXPECTED_NORMALIZER_VERSION` in `run_test_a.sh`, and `RECORDING_COMMIT` in `grade_test_a.py`; the
deadline follows from the commit. The criteria file and its hash stay the same.
