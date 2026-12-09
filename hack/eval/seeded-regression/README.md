# #5216 test A: seeded regression, live vs replayed

DO NOT MERGE. This directory packages the test that asks whether replay hides an intermittent
regression that live runs show. The branch adds the #4973 in-turn card wait back for inject turns
(`a2a/hermes-bridge/route.go`), on top of the recording commit `e17add12be`. It then runs
`agent-kanban-smoke` 25 times live and 25 times replayed, in one replay-lane run on one leased pool
project. `grade_test_a.py` grades the run against the locked [`pass-criteria.md`](pass-criteria.md);
its hash is in [`pass-criteria.lock`](pass-criteria.lock).

## Running it

```bash
hack/eval/seeded-regression/run_test_a.sh --dry-run \
  --runner-identity <account> --cache-reader <account>
```

Drop `--dry-run` to run it. The run needs:

- a pod on the Prow build cluster that can reach the in-cluster Boskos server;
- the replay-lane job's Secret mounts and tools;
- this branch checked out clean;
- a start at least 90 minutes before the fetch deadline, 2026-12-10T00:00Z.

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

## Open questions

1. Which identity reads `gs://kube-agents-replay-cache`, and from where? One option is
   `eval-baseline-recorder` from `build-kube-agents`/`test-pods`, which is also the only identity
   that writes the default shadow bucket's `replay-lane/` folder. The other is Hang's VM account.
   `ci-eval-pr.sh` fetches as gcloud's active account, so the script refuses a cache reader that
   is not the runner.
2. Does Talha's lease grant that access?
3. Where should it run? Only the build cluster reaches Boskos and the Secret mounts.
4. The review's pass-rule odds (96%, 81%, 51% and 7%) don't reproduce exactly. Enumerating the rule
   as written gives 94.2%, 76.3%, 52.5% and 5.2%. The Fisher values, the floor and the fail-rule
   power all match. `test_grade_test_a.py` records the computed values.

## The deadline and the fallback

At the normalizer prefix `b730fa2094819d12`, the fetch takes every record in the 30-hour window.
From 2026-12-10T00:00Z, the 12-10 night publishes records from a newer commit at the same prefix,
so the script refuses to run past then. After that, re-cut the branch: cherry-pick the three branch
commits onto the newest recording night's commit. `fetch_cache.py --print-commit` names that
commit. Then update `RECORDING_COMMIT`, `EXPECTED_NORMALIZER_VERSION` and the deadline in
`run_test_a.sh`, and `RECORDING_COMMIT` in `grade_test_a.py`. The criteria file and its hash stay
the same.
