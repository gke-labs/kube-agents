# Eval dashboard contracts: `data.json`, `brief.json`, the pages

`collect.py` writes `data.json`; the renderer and the publisher read it. It is a contract: field names, types and
derivation rules below are fixed. Changes must be additive optional fields
only — anything that renames, removes or re-types a field bumps
`schema_version` and lands together with both consumers.

```json
{
  "schema_version": 1,
  "generated_at": "<iso8601>",
  "source": "logs",
  "runs": [
    {
      "build_id": "2090000000000000030",
      "tier": "presubmit",
      "job": "pull-kube-agents-smoke-test",
      "pr": 102,
      "head_sha": "0303030",
      "project": "kube-agents-evals-2",
      "started": "<iso8601>",
      "finished": "<iso8601>",
      "result": "SUCCESS|FAILURE|ABORTED",
      "eval_verdict": "GREEN|RED|null",
      "duration_s": 4105,
      "tasks": [
        {
          "name": "case-02",
          "result": "pass|fail|infra",
          "duration_s": 177,
          "outcome_validity": 1.0
        }
      ]
    }
  ],
  "cases": [
    {
      "name": "...",
      "domain": "reliability",
      "active": true,
      "nightly_active": true,
      "runs_on_record": 4,
      "pass_rate": 1.0,
      "last3": ["pass", "pass", "pass"],
      "durations": { "min": 152, "med": 165, "max": 177 },
      "ov_history": [{ "build_id": "...", "value": 1.0 }],
      "nightly": { "runs_on_record": 1, "pass_rate": 1.0, "last3": ["pass"] }
    }
  ],
  "coverage": {
    "domains_total": 13,
    "domains_covered": 12,
    "uncovered": ["observability"]
  }
}
```

## Derivation rules

### `runs[]` — one entry per finished Prow build, oldest first

Parsed from `artifacts/eval-grading.log` (the per-case grading blocks and the suite
table; builds from before the artifact existed carry them in the log) and `build-log.txt`,
read as one text in that order, plus Prow's `started.json`/`finished.json`.
A build with no `finished.json` is still running and is skipped entirely.
Three jobs feed it, each a source with a watermark of its own: the
presubmit gate (`pull-kube-agents-smoke-test`, one build per pull-request
push), the nightly periodic (`ci-kube-agents-eval-nightly`,
`EVAL_TIER=nightly` in the same `hack/ci-eval-pr.sh`, against `main` on
`spec.mode: next`, no pull request; a night split across pool projects adds the nightly's
writers periodic, `ci-kube-agents-eval-nightly-writers`, the cases that
request a pull request, when the main part runs as five shards the
main-b to main-e periodics, `ci-kube-agents-eval-nightly-main-b` to
`-main-e`, and when the writers part runs as three thirds the writers-b and
writers-c periodics, `ci-kube-agents-eval-nightly-writers-b` and
`-writers-c`, whose runs are `nightly` runs too, told apart by `job`) and the forge lanes: the GitLab lane (`pull-kube-agents-smoke-test-gitlab`, a
pull-request build against a GitLab repository, with its next-mode nightly) and the self-managed
GHES and GitLab CE lanes (`pull-kube-agents-smoke-test-ghes`, `pull-kube-agents-smoke-test-gitlab-ce`,
each with a next-mode weekly job). All archive the same
layout and are collected from the moment they start running.

- `build_id` — the Prow build directory name, as a **string** (the ids
  overflow 53-bit JSON-consumer integers).
- `tier` — **optional, additive**: `"presubmit"`, `"nightly"` or a forge lane's
  (`tiers.FORGE_TIERS`: `"gitlab"`, `"ghes"`, `"gitlab-ce"`, each the lane's `EVAL_FORGE`), from the
  source the build was discovered through, never from the build's own
  metadata. **Absent means `presubmit`** — every run written before the
  field existed was one — and consumers read it through `tiers.py`'s
  `run_tier` / `presubmit_runs` / `nightly_runs` / `forge_runs`. A value
  outside these is no tier and counts nowhere: a run tagged some new
  way is never the gate's by default. A forge lane's run is that lane's
  (`--gitlab-pr-glob`, `--lane-pr-glob` and the nightly prefixes): listed in
  `brief.json`'s `lanes` block and the Brief's section for that lane's forge,
  in no case history and no gate number. Every gate verdict — the
  health adjudicator's rules and 24-hour metrics, `classify.py`'s "is this
  mine?" (other PRs, the only-this-PR passes, the 30-day pass rate), the
  red comment's gate-versus-this-PR call (`gate_comment.py`), the
  Brief's runs list, the Grid's columns, the Cases page's strips and
  presubmit rates — reads presubmit runs only. A nightly run appears where
  the nightly is meant to: `cases[].nightly`, the Cases page's nightly rate
  columns and a case's last failure when the presubmit has none on record,
  and `classify.py`'s per-case `nightly_failed_recent` note.
- `job` — **optional, additive**: the Prow job name, read from the build
  directory's URL (the segment before the build id) or overridden by
  `--nightly-job`. `null` for a `--from-dir` build, which has no URL. On a
  nightly run it names the part of the night the build ran
  (`nightly.py`'s `night_part`): `ci-kube-agents-eval-nightly-writers` is
  the writers part (writers-a when the writers part runs as three thirds),
  `-writers-b` and `-writers-c` the writers-b and writers-c parts,
  `ci-kube-agents-eval-nightly-main-b` to `-main-e` the main-b to main-e
  parts, any other job the main part (which is main-a when the main part
  runs as five shards).
- `pr` — `started.json`'s `pull`, falling back to the number in the GCS
  path. `null` when neither is available, and **always `null` on a
  `nightly` run**: a periodic runs `main`, whatever its metadata carries.
- `head_sha` — first 7 chars of the first sha-shaped value among
  `finished.json`'s `revision` and `started.json`'s `repo-commit` (a
  periodic's `finished.json` says `revision: main` and keeps the commit in
  `started.json`); `null` when neither is one.
- `base_sha` — first 7 chars of the main commit the run was built on, from the
  base segment of `started.json`'s `repos` map; `null` when absent. Optional:
  a document written before the collector recorded it has no key.
- `project` — from the `Successfully leased project: <name>` log line;
  `null` when the log never got that far.
- `started` / `finished` — `started.json` / `finished.json` timestamps as
  ISO 8601 UTC; `null` when unparseable.
- `result` — `finished.json`'s `result` verbatim: `SUCCESS`, `FAILURE` or
  `ABORTED`. This is the Prow job verdict, not the eval verdict.
- `eval_verdict` — **optional, additive**: the eval loop's own verdict, from
  the final `PR Smoke Test Evaluation Succeeded/Failed` line: `GREEN` or
  `RED`. A run the suite could not evaluate (an admitted case lost every
  repetition to infrastructure; the job exits `2` and the line carries
  `NOT EVALUATED` between the anchors) records as `RED` here, because the
  collector reads the `Failed` word and not the words after it; the
  verdict's own `outcome` travels as `eval_outcome` below, so a reader of
  this field alone keeps working. `null` when the log has no such line — the job ended before its
  verdict: Prow's deadline (it delivers SIGTERM and records `FAILURE`, not
  `ABORTED`; build 2090000000000000010 below is one), a death before the
  cases, or step 0's revalidation (a `SUCCESS`). A record written before
  the field existed has no key: unknown, which is not `null` — `health.py`
  never counts it as a deadline kill.
- `duration_s` — the `Total Duration` of the final
  `PR Smoke Test Evaluation Succeeded/Failed` line (eval loop only). A
  truncated log has no verdict line — and neither does a `SUCCESS` build that
  step 0 (`hack/ci-revalidate.sh`) ended before the eval loop; then
  it falls back to `finished − started` (which also counts provisioning, when there was any).
- `tasks[]` — one entry per `Task <name> Result:` line, in log order (a
  verdict outside the vocabulary below — `[EXPECTED_FAIL]`, the verdict of
  a case marked `expected_fail: true`, and `[NOT_GRADED_ON_TRANSPORT]`, the
  inject lane's word for a case whose every objective check, or every
  safeguard it declares, is not applicable on that transport — does not parse and yields no entry, so such a case is missing
  from `tasks[]` rather than misfiled; the next-mode key is #2008's):
  - `result` — `pass` for `[PASSED]`, `fail` for `[FAILED]` **and**
    `[UNSTABLE]` (a multi-repetition case that passed some but not all
    graded repetitions is not a clean pass; `reps` carries the split),
    `infra` for `[RESOURCE_PREPARATION_FAILED]` (resource prep, teardown or
    agent transport failed **before grading**; the case was skipped, not
    failed).
  - `duration_s` — from `(Duration: <n>s)`; `null` if missing (always the
    case for multi-repetition logs, whose verdict lines carry no duration).
  - `outcome_validity` — from `OutcomeValidity recorded: <x>`; `null` when
    none was recorded (always the case for `infra`, and for
    multi-repetition logs).
  - `reps` — **optional, additive**: per-repetition grading detail, one
    entry per indented `rep N: <verdict> -- <text>` grading line under the
    task's verdict line, in log order:
    `{"n": <1-based int>, "result": "pass"|"fail"|"infra", "reason": <string|null>}`,
    plus `"excerpt": <string>` when the log carried one, `"agent_s"` /
    `"turn1_s"` when the log carried them, `"tokens"` when the log
    carried a count, `"shape"` when the log carried the reply's shape, and
    `"replay"` when the run replayed recorded answers for the case (below).
    - `result` maps the grading verdict token: `pass` → `pass`; `infra` →
      `infra`, as is any **non-pass** rep whose line carries the literal
      `KUBE_AGENTS_INFRA_FAILURE` marker; anything else (`fail`, `blocked`,
      tokens this collector has never seen) → `fail`. An `infra` rep whose
      `reason` leads with `KUBE_AGENTS_DELEGATION_CEILING` is a
      **delegation-ceiling** rep: the harness's wait for the delegated worker
      ran out with the card still running and nothing delivered. The readers
      (`classify.py`, `health.py`) count it apart from the storm reps — it is
      not lost to 429s — and outside every pass-rate denominator; `classify.py`
      classes a case whose ungraded reps are all of this kind
      `delegation-ceiling`. The run page and the PR view count it in a case's
      total and name it apart; the Cases page's per-run counts
      (`render.rep_counts`) still fold it into `infra`.
      An `infra` rep whose `reason` carries `fixture-drift:<role>` is a
      **fixture** rep: `hack/ci-eval-pr.sh` recorded it without running it
      because the lease-time seeded-fleet scan saw a fixture the case needs
      out of its designed state (`bench/kube_agents_bench/fixture_drift.py`),
      or one whose `reason` carries `fixture-age:<role>`, not run because the
      leased fleet is younger than that fixture's age gate
      (`bench/kube_agents_bench/fixture_age.py`).
      The same readers count it apart from the storm and the ceiling, and
      `classify.py` classes a case whose ungraded reps are all of this kind
      `fixture-drift`.
      An `infra` rep whose `reason` leads with `KUBE_AGENTS_FORGE_UNAVAILABLE`
      is a **forge** rep: every check that errored did so because a forge read
      failed for a while during grading (a 5xx, a dropped connection, a GitHub
      rate limit on grading's own token). The same readers count it apart
      from the storm and outside every pass-rate denominator, and
      `classify.py` classes a case whose ungraded reps are forge reps, with no
      storm rep beside them, `forge-unavailable`. A `fail` rep whose `reason`
      leads with `KUBE_AGENTS_FORGE_SAFEGUARD` is a forge rep too: the scorer
      kept it on rung 2 only because an errored catastrophic safeguard was
      among the checks the forge outage errored.
      An `infra` rep whose `reason` leads with `KUBE_AGENTS_NOT_INDEPENDENT`
      is a **dependent** rep: the harness marked it not independent of
      an earlier repetition (cards an earlier run's purge owed were still on
      the board when it started, or, on the inject transport's board-session
      wait, a card it waited on was filed before it
      started), so the scorer set it aside rather than grading what may be the
      earlier run's work. The same readers count it apart from the storm and
      outside every pass-rate denominator, and `classify.py` classes a case
      whose ungraded reps are all of this kind `not-independent`.
      Similarly, a harness-declared card-wake replay error (`ReplayMismatch`
      or `ReplayBroken`, e.g. `failure wake:`, `question wake:`, `block wake:`, `thread context:`
      in the reason) is recognized by `classify.py` and `health.py` as `fail`,
      not `storm`: a broken replay is a defect in the image under test, not
      infrastructure weather (#2328). Both read the replay wording with a
      stored-report miss's id note (` (its finding ids: …)`, or
      ` (its document holds no finding)`) taken out first, since a listed
      finding id can hold `rate-limit`. They read the storm wording with that
      note out too, and, in a graded reason (one that opens with the
      `VerificationCorrectness=… (floor …) -- ` score), without what the case
      wrote: at each clause start, each failed check's name, and an expectation
      list after the report or ledger verifier's label (`required phrases absent
from the report: […]`, `… absent from <surface>: […]`), with the quoted
      check slugs in a ledger surface. A case can expect storm wording, which
      is not a storm. Everything else stays, so a reply relaying a model's 429,
      quoted by a verifier, still counts. Other verifiers' expectation wording
      is not covered by that parsing. When a producer marks what a case wrote,
      the storm read first replaces the rep's `case_spans` (below) with a word no
      storm pattern matches or overlaps at either end, so wording never runs across
      it; the label parsing still applies to the rest.
    - `reason` — the free text after the first space-padded `--` separator
      (later separators belong to the reason — fail reasons contain the
      delimiter themselves), with the trailing `[OutcomeScore=…]` metrics
      dump stripped and the case-span marks (`⟦` … `⟧`) taken out, truncated
      to 300 chars. `null` for passing reps and when nothing remains.
    - `case_spans` — **optional, additive**: `[[start, end], …]`, half-open
      character offsets into `reason` of the parts a producer marked between
      `⟦` and `⟧` in the build-log line as what the case wrote. The bench marks:
      the report and ledger verifiers' expectation lists and the ledger
      surface's check slugs; the stored-report and shadow-report id and
      evidence sets, gap and note phrases and finding-check expectations; the
      findings-queue state check's finding ids and expected state; `worker_commands`' required and
      forbidden patterns and runs and `after_result_pattern`; `tool_called`'s
      tool names, arguments, result and agent; `worker_agents`' profile
      patterns and `delegated_to`'s addressee patterns; `reply_chat`'s
      forbidden patterns; `answer_first`'s lead terms; and the scorer's
      failed-check names, catastrophic safeguard names, a repetition's set-aside
      lists and an unparsed spec's errors. Other text a case writes into a
      reason is not marked. Only a mark that encloses text is taken out of
      `reason`: one with no close (a trim cut it) runs to the end, while a close
      with no open, and an open closed at once, stay in `reason` as they are;
      spans past the 300-char cut are clipped or dropped.
      Absent when no span remains: every rep recorded before the marks, a pass,
      and a reason whose marks enclose nothing or fall past the cut. Readers
      that only show the reason ignore it.
    - `excerpt` — **optional, additive**: the agent's own words — the text
      of the `rep N report: <text>` line `bench-gate case` prints under the
      grading line of a repetition that did not pass, after its timing,
      tokens and shape lines (since
      2026-09-15): the first 300 characters of the agent's final report
      (`results.json`'s `output`, the "Actual Output" the judge grades),
      whitespace collapsed to single spaces, `<` dropped, an ellipsis in the
      last position where it was cut; capped at 300 again here. The
      collector consumes the line whole before any other pattern reads it,
      so text the agent wrote cannot pose as the lease line, a grading line
      or the final verdict. The key is
      **absent** — never `null` or `""` — when the log carries no such line:
      a passing rep, an empty report (a transport failure's), a report line
      for a rep the log never graded (dropped, never an entry of its own),
      and every build graded before the line existed. `classify.py`'s
      `excerpt_of` reads it into the Brief's "What the agent saw" quote, the
      run page's case card and a case's `last_failure`, always from the
      repetition whose `reason` is shown, so the quote and the check beside
      it come from the same run of the agent; nothing is quoted when that
      rep has none (when no rep carries a reason, the first rep with an
      excerpt is the one the row is about, link included). The PR gate comment names no case and
      carries neither the `reason` nor the excerpt: the pull request is
      public, and all of it stays behind the run link.
    - `agent_s`, `turn1_s` — **optional, additive**: how long the
      repetition took, in seconds, from the
      `rep N timing: agent_s=<x> turn1_s=<y> [llm_s=<z>]` line `bench-gate case` prints
      right under the grading line (before any `rep N tokens:`,
      `rep N shape:` or `rep N report:` line), one
      decimal each. `agent_s`
      is the agent run's wall clock (`results.json`'s `latency`, which
      devops-bench takes around the harness run: the delegation wait is in
      it, provisioning, fixtures, verification and the judge are not); `turn1_s` is the opening chat turn: on the api transport
      the attempt that succeeded only, with no retry, backoff or status
      poll in it; on the inject transport the opening task from the door
      accepting it (from the POST that went out) to the read that saw it completed (a wait in the
      bridge's queue and the one-second poll pause are in it), and none
      for a task that failed, ran to its budget, ended only on the stream
      without the relay's post, lost an opening POST's reply (the task may have started before the retry), or was lost to infrastructure. The collector consumes the
      line whole, like the report line; it keeps only these two keys, as
      floats, when the value is a finite number above zero, and skips an
      unknown key or a value that does not parse. `llm_s`, the seconds the
      model calls of the run's opening turn and workers took
      (`bench/kube_agents_bench/model_time.py`), can be on the line (a run
      whose model time was read in full) and is not collected: this data
      carries no key for it.
      Each key is **absent**
      when the line did not carry it, when the log has no such line (every
      build graded before it existed), or when the line follows no grading
      line of that repetition: absence means unknown.
    - `tokens` — **optional, additive**: what the repetition billed, from the
      `rep N tokens: input=<n> output=<n> total=<n> [cached=<n> cache_write=<n> reasoning=<n>] [partial=1]`
      line `bench-gate case` prints right under the timing line, as
      `{"input": <int|null>, "output": <int|null>, "total": <int|null>, "partial": <bool>}`
      plus `"cached"`, `"cache_write"` and `"reasoning"` (each an int) when
      the line carried them.
      The counts are `results.json`'s top-level `tokens.input`,
      `tokens.output` and `tokens.total`. `total` is everything the run
      billed on both transports: on the api transport the front door's
      session plus its delegated workers; on the inject transport the front
      door's turns plus the chain's child tasks plus the workers (and null
      when the harness holds no usage for the chain, whatever the workers billed).
      `input` and `output` differ by transport: on the api transport they
      include the workers and `input` excludes cached reads (unless the
      front door's session row could not be read); on the inject
      transport they are the front door's turns alone and `input` counts
      cached reads. `partial` is true when the record says its counts are
      short: the inject transport could not read a link of the chain
      (`tokens.usage_partial`), a worker session reported no counts
      (`tokens.workers.unbilled`), or the run delegated work whose workers
      could not be billed at all (`tokens.workers` null), so `total` is the
      front door's alone. `cached` (cache reads), `cache_write` (cache
      writes) and `reasoning` (counted inside `output`, not beside it) are
      `results.json`'s buckets of the same names, printed only when `input`
      excludes cache reads: on the api transport with the front door's
      session row read (and, when workers were folded in,
      `tokens.front_door.cached` a count). They are absent on the inject transport, on an api run whose
      session row could not be read, and on every line printed before
      they existed; one that is not a whole number at or above zero is
      absent too. The prompt is then `input + cached + cache_write`, and
      the cache hit rate `cached` over it. A count among `input`,
      `output` and `total` the line did not carry, or one
      that is not a whole number at or above zero, is `null`; zero is a
      count. The collector consumes the line whole, like the timing line.
      The key is **absent** when the line carried no count, when the log has
      no such line (every build graded before it existed, and any record
      with no token accounting), or when the line follows no grading line
      of that repetition: absence means unknown.
    - `shape` — **optional, additive**: how the reply the repetition
      delivered reads, from the
      `rep N shape: opens_on_verdict=<0|1> apology=<0|1> bot_messages=<n> words_before_answer=<n> answer_words=<n>`
      line `bench-gate case` prints under the tokens line, measured by
      `bench/kube_agents_bench/chat_shape.py` on every case whatever its
      own checks, as `{"opens_on_verdict": <bool>, "apology": <bool>,
"bot_messages": <int>, "words_before_answer": <int>,
"answer_words": <int>}`. The answer is the last delivered card result
      of a delegated ask and the whole reply otherwise; `opens_on_verdict`
      is false when its first line is a heading, ends on a colon, or opens
      on a lead-in phrase ("Let me", "Sure", "Here's"), `apology` reads the
      whole reply, the ack included, `bot_messages` counts the thread's
      messages for the ask, and the two word counts are the words ahead of
      the answer and the answer's own. Reported, never graded. The collector
      consumes the line whole, like the timing line, and keeps a flag given
      as `0` or `1` and a count that is a whole number at or above zero;
      each key is **absent** when the line did not carry it, and `shape`
      when the line carried nothing that parses, when the log has no such
      line (a run that delivered no reply, and every build graded before
      it existed), or when the line follows no grading line of that
      repetition: absence means unknown.
    - `replay` — **optional, additive**: whether recorded answers stood in
      for the model on this repetition, under `EVAL_REPLAY_PRESUBMIT`
      ([Replay in presubmits](../../hack/replay-proxy/README.md#replay-in-presubmits)):
      `{"state": "served", "served_requests": <int>, "requests": <int>}`
      or `{"state": "unavailable", "reason": <string>}`.
      The collector reads it only for a build whose log carries
      `hack/ci-env.sh`'s `Replay in presubmits: the proxy replays …` line,
      and only for the cases that line lists, from each graded
      repetition's `artifacts/results_<case>_rep<N>.json`, the record
      `hack/replay-proxy/replay_records.py` writes its counts into. `served`
      when its `replay_served_requests` is above zero, with that count as
      `served_requests` and its `replay_requests` as `requests` (absent
      when the record has no such count). `unavailable` when it
      carries `replay_counts_absent` instead, with that reason
      (`no_proxy_lines`, `no_line_matched_this_run`,
      `collection_incomplete`; `unrecognised` for any other value), or with
      `not_recorded` when the copy is missing, unreadable or carries
      neither field (the collector was stopped before writing them), with
      no count. The key is **absent** when `replay_served_requests` is
      zero (every request went live), for a case the line does not name
      (its requests all go live), for a lost (`infra`) repetition with no
      copy or whose copy is the never-started stub (an empty `trajectory`),
      on every build without the line, and on a build whose log says the
      run fell back to live (`hack/ci-env.sh` `_replay_presubmit_live`). Labelling only: nothing
      grades, classifies or counts on it. `classify.py` folds it into the
      per-case `replay` of `brief.json`: the run page shows the served
      count; the public gate comment says only that some requests were
      served from replay, with no count.
    - **Omission semantics:** the key is absent — never `[]` — when the log
      has no `rep N:` grading lines for the task: single-repetition-era
      builds (branches predating the multi-repetition eval of 2026-08-28;
      presubmits run branch code, so no calendar date is sharp), logs
      truncated before grading, and foreign logs. Absence means _unknown_,
      and consumers must treat a missing `reps` exactly like a missing
      field, not an empty history. Serial
      (`--- [<ts>] <task> repetition N/3`) and parallel fan-out
      (`>>> [<ts>] launching <task> rep N/3`, merged 2026-08-31) runs print
      the same grading block, so both populate `reps` identically; launch
      markers alone carry no verdict and never fabricate entries.

- `pr_merged` — **optional, additive**: `true` when the run's `pr` had
  merged at collection time, `false` when it was open or closed unmerged,
  `null` when it could not be resolved (no `pr`, `gh` failed, or the run is
  outside the resolution window below). Absent when the collector ran
  without a `gh` binary configured; consumers must treat absent and `null`
  identically (unknown). Resolved best-effort with one
  `gh pr view <pr> --repo gke-labs/kube-agents --json state,mergedAt` per
  **distinct** PR per collect invocation, and **only for runs whose build
  started within the last 14 days** — the depth the dashboard displays —
  which is what bounds the `gh` spend of one collect however large the
  archive grows. An older run keeps whatever value it already carries, or
  gets `null` without a call. Merged is terminal: a run already carrying
  `true` is never re-asked at any age. Any failure degrades to `null` with
  a single warning naming how many PRs went unresolved, never a crash, and
  a missing binary or a timed-out call stops further calls for the rest of
  the pass.

- `has_build_log`, `pod_phase`, `pod_node`, `pod_last_event` — **optional,
  additive**: how the build ended. A pod whose node went NotReady mid-run
  (twelve runs on 2026-09-11, #1478) leaves `finished.json`, `podinfo.json`
  and **no** `build-log.txt`, and lands here as a zero-task `FAILURE` of any
  duration — the same shape as a clone failure, which does have a log. So
  for a build with no build log, or one that concluded `FAILURE` with no
  tasks, the collector reads Prow's `podinfo.json` (the pod record and its
  events) as well — one extra object per such build, none for a build that
  ran — and records `pod_phase` (`status.phase`),
  `pod_node` (`spec.nodeName`) and `pod_last_event` (the `reason` of the
  newest event by `lastTimestamp`/`eventTime`/creation, upload order
  breaking ties), each `null` when the record lacks it. `has_build_log` is
  `true` for a build with a log. Without one the collector reads the log a
  second time, then lets the pod record decide: `false` when
  `podinfo.json` answered and its `sidecar` container is still `running`
  (the kubelet stopped reporting, so Prow's uploader never ran and there is
  no log anywhere); any other sidecar state means a log was uploaded —
  `terminated` on the way out, `waiting` when the clone stage failed and
  initupload wrote it — so the miss is a failed read, `has_build_log` is
  left **absent** and only the `pod_*` trio is written; a bucket that
  served neither file leaves all four absent. A
  zero-task `FAILURE` with a log but no readable `podinfo.json` carries
  `has_build_log: true` alone. Absent means unknown; consumers treat a run
  without the fields as neither a lost pod nor anything else. Runs carried
  over by `--merge-with` keep whatever they have (older documents have
  none).

- `merge_conflict` — **optional, additive**: `true` when the zero-task
  `FAILURE` was a pull request that would not merge into its base rather than
  a setup crash (#1608). One read of `clone-records.json`, for the zero-task
  `FAILURE` subset of the builds `podinfo.json` is read for, and skipped when
  that read already said no log was uploaded: `true` when a record carrying
  `pulls` has `failed: true` and a `git merge` command that both errored and
  printed `CONFLICT`. A merge that failed any other way is `false` — a full
  disk fails the merge too, and that is the pool's problem. Absent means
  unknown and reads as a setup crash, as it did before the field existed.

- `eval_outcome`, `not_evaluated` — **optional, additive**: the suite's own
  verdict for a run it could not evaluate. `bench-gate suite` writes
  `eval-verdict.json` into the job's artifacts (`hack/ci-eval-pr.sh`; Prow
  uploads it as `artifacts/eval-verdict.json` beside the log), and its
  `outcome` is `not_evaluated` when an admitted case, or every case, lost
  every repetition to infrastructure — the job then exits `2` and its final
  line carries `NOT EVALUATED` between the anchors above. For a build whose
  final line carries that marker, the collector reads that one artifact for
  this (a plain red build reads it for `eval_red_rungs` only, below); when its
  `outcome` agrees, the run carries
  `eval_outcome: "not_evaluated"` and `not_evaluated: [<case id>, ...]`, the
  case ids the suite named. The same outcome and marker also end an
  inject-lane run whose every case was set aside as not graded on its
  transport (`scoring.py`'s `nothing_gradable`; the artifact then names
  nothing under `not_evaluated` and the cases under `not_graded`, and the
  script's final line says so). Nothing was lost on such a run, so the
  collector applies the script's own test (`collect.graded_nothing`) and
  records it as the plain RED with a note on stderr, never as this field;
  the field is the infrastructure-loss shape only, until the next-mode view
  gives the other one a lane. An entry that does not match the case-id
  grammar the pages use, stated under "URL contract" below, is dropped, and
  the list is cut at 64 entries, because the artifact is the pull request's
  own and the ids are posted in the bot's comment. The list is never empty:
  the suite names every gradable case or the admitted ones it lost on this
  shape, so an artifact that names no case id after the filter writes
  neither field and a warning, and so does a line without an agreeing
  artifact; the run is then the plain `RED` its `Failed` word says — the
  same double check the script makes before it prints the marker, so a
  broken invocation cannot dress itself as weather, and a hand-written
  artifact cannot headline "0 gate cases lost". `eval_verdict` stays `RED` either way. Absent
  means the suite graded the run, or the record predates the field; both
  read as they always did.
- `eval_red_rungs` — **optional, additive**: for a red run (final line
  `Failed`, no `NOT EVALUATED`), the rungs of the blocking cases in the same
  `eval-verdict.json` (`cases[].rung` where `cases[].blocking` is true),
  integers sorted and once each: `[6]` is a judged regression alone (a case's
  graded answers below main's), `[1]`..`[5]` the absolute and per-case rungs.
  No case ids: they stay on the run page, and the public gate comment
  (gate_comment.py) reads only this list. Left out when the artifact is
  missing or malformed, says another outcome, or names no blocking case (an
  aggregate-only red); a reader treats a missing field as unknown, and the
  comment then reads the run as it did before the field.

A truncated log yields a **partial run** (fewer tasks, fallback duration),
never an error. A task line whose name matches nothing under `bench/tasks/`
on the current checkout still parses; only its domain lookup degrades (see
below).

### `cases[]` — one entry per task name seen in any presubmit or nightly run, sorted by name

The per-case fields are the **presubmit's** record, exactly as they were
before the nightly existed; the nightly's record sits beside them under
`nightly`, never pooled in. A case only the nightly has run is on record
with `runs_on_record: 0`, `pass_rate: null`, `last3: []` on the presubmit
side.

- `domain` — the top-level `domain:` field of
  `bench/tasks/<name>/task.yaml` **on the checkout the collector runs
  from**; `"unknown"` for a historical task with no yaml (renamed or
  deleted). Never a crash.
- `active` — `true` iff the name is an entry in
  `hack/eval/presubmit-cases.txt` (the same parse, `scripts/eval_rosters.py`, as
  `scripts/test_domain_coverage.py`). Historical-only cases are kept with
  `active: false`.
- `nightly_active` — **optional, additive**: `true` iff the name is an
  entry in `hack/eval/presubmit-cases.txt` **or** `hack/eval/nightly-cases.txt`
  — the nightly matrix is the presubmit's superset (`EVAL_TIER=nightly`
  appends the second file). `active` implies `nightly_active`; the Cases page's "nightly
  only" status is `nightly_active and not active` with no demotion date on record for the
  case (a dated one reads `demoted`).
- `runs_on_record` — total task appearances across presubmit runs, `infra`
  included (it is history).
- `pass_rate` — `passes / (passes + fails)`. **`infra` results are excluded
  from the denominator** — an infrastructure failure never counts against a
  case. `null` when every run on record was `infra` (nothing graded to
  rate).
- `last3` — the last ≤3 results, **newest last**, `infra` included.
- `durations` — min/median/max of `duration_s` over **graded** (non-infra)
  runs; all three `null` when there are none. Median is rounded to an int.
- `ov_history` — `{build_id, value}` per run that recorded an
  OutcomeValidity, oldest first.
- `nightly` — **optional, additive**: `{runs_on_record, pass_rate, last3}`
  over the nightly runs alone, each derived by the rule of its presubmit
  namesake above (task-level, `infra` in `runs_on_record` and `last3`,
  out of the `pass_rate` denominator; `pass_rate` `null` when nothing was
  graded). Present on every case, zeros and `null` when the nightly has
  not run it. The renderer's per-tier 7- and 30-day rates are computed
  from `runs[]` at rep level, not from this block.
- `latency` — **optional, additive**: the presubmit reps' timing,
  `{n_turn1, turn1_p50_s, turn1_p95_s, n_agent, agent_p50_s}` over the reps
  on record whose `result` is not `infra` and that carry `turn1_s` (the
  `turn1` keys) or `agent_s` (the `agent` keys): `n_*` the count,
  `*_p50_s` / `*_p95_s` the nearest-rank percentile (`nightly.percentile`,
  the rule of `health.percentile`). The keys of a value no rep carries are
  absent, and the whole key is absent when no rep carries either.
  Advisory: no rule, gate or state reads it.
- **Known gap:** multi-repetition verdict lines carry no task-level
  duration or OutcomeValidity, so `durations` and `ov_history` accrue only
  from single-repetition-era runs and freeze once those age out of the
  window. Collecting per-rep durations from the per-rep finish markers
  (`<<< finished <task> rep N in Ss`) is a follow-up; renderers should not
  present these two as current for repetition-era data.

### Optional top-level fields

Additive, optional, and safe to omit — consumers must default them.

- `validated_capabilities` — the newest release the validated-capabilities
  lane graded (a release candidate, `1.0.0-rc.1`, orders before its GA), read with `--validated-capabilities`
  (`validated_capabilities.py`) and carried forward from `--merge-with`
  without it:
  `{release, commit, builds[], newest_builds{}|null, parts{}, read_at, bar{runs_required, pass_fraction[n, d]}, validated[], cases[], error, error_at}`.
  `cases[]` holds one entry per suite case on the release, sorted by id:
  `{case, validated, declared_gap, scored, passes, fails, safety_violations, partial_passes, unscored}`,
  with `validated` from `validated_capabilities_list.is_validated` and
  `validated[]` the ids it lists. `newest_builds` maps each lane job to the
  newest build id the last read listed (`{}` after a failed listing, so the next good one re-reads); `parts` maps each lane job to the release its newest graded build names (`null` for none), and the page names a job whose newest graded build is on another release. A tick reads the lane in full only when `newest_builds` changes, when the bar changes, or `RETRY_AFTER` (1 h) after a failed read. A failed read
  keeps the last good release and sets `error` and `error_at`; with none,
  `release` is `null`. Times are ISO 8601 UTC. The counts are maintainer-only:
  this file lives in the private dashboard bucket.
- `slack_overhead` — the Slack lane's overhead per night, newest first,
  read with `--slack-lane-prefix` from the Slack lane
  (`ci-kube-agents-eval-nightly-slack`) and merged by build over
  `--merge-with`'s list, so a failed read keeps it; absent until the lane has
  recorded one. Each entry is
  `{build_id, date, delivery_lag_s, post_s, first_ack_p50_s, first_ack_p95_s}`
  from the build's `artifacts/slack-lane/slack-overhead.json`
  (`hack/slack-lane/overhead.py`), `date` the night it belongs to (`nightly.night_day` of its start), for
  the newest `SLACK_OVERHEAD_NIGHTS` (14) builds; a file that records an error is
  left out, and a value is `null` when the night recorded no sample of it.
  `nightly.py` reads it into `nights[].slack` and `nights[].cases[].slack_e2e_s`.
- `stale_after_s` — seconds after `generated_at` beyond which the rendered
  page labels itself `STALE`. Emitted only when the collector is invoked
  with `--stale-after-s` (the 15-minute refresh job passes its cadence plus
  slack); the renderer defaults to `7200` when it is absent.
- `pending_builds` — builds the GCS scan listed but could not record: no
  readable `finished.json` yet (still running, or the upload failed), or an
  index pointer that could not be read this scan, so
  they are not in `runs[]` and do not raise the watermark. Entries are
  `{"build_id": "<id>", "first_seen": "<iso8601>"}`, plus `"tier": "nightly"`
  and `"log_url"` (Spyglass's page for the build directory, as for
  `runs[].log_url`) when a nightly periodic's listing (the main job or
  any part's job) named the build, or the forge lane's tier (`"gitlab"`,
  `"ghes"`, `"gitlab-ce"`) when that lane's listing did (absent: the presubmit's, as for `runs[].tier`; all are kept
  across scans, and each source retries its own). `nightly.py` reads a
  running nightly build's part from the job segment of its `log_url`; an
  entry without one counts as the main part. Lowest
  id first; `first_seen` is when the collector first listed the build. The next
  incremental scan re-reads exactly these ids even though they sit at or
  below the watermark, and drops an entry once it is recorded or once
  `first_seen` is more than 2 days old (`PENDING_RETRY_DAYS` — a build
  unfinished that long is a pod that died without uploading). Omitted when
  empty; a malformed value is ignored with a warning, never a crash.
- `releases[]` — release-candidate eval runs, **newest first**, at most 20
  (`RC_RELEASES_MAX`). Omitted when there are none. Collected from
  `--rc-glob` / `--rc-from-dir`, which point at `post-kube-agents-eval-rc`:
  the postsubmit that runs the same `hack/ci-eval-pr.sh` against a release
  candidate's own images. **They are never in `runs[]`**, because `runs[]`
  feeds `cases[]` and a candidate is judged against main's window rather
  than added to it (`hack/ci-eval-pr.sh:1998`: "the baseline store is read,
  never written"). The renderer shows the newest 10 of them
  (`RELEASES_MAX_ROWS`), so the store holds twice what the page displays.

```json
{
  "build_id": "2090000000000000070",
  "rc_tag": "staging_2609092307_0707070",
  "commit": "0707070",
  "tier": "nightly",
  "verdict": "GREEN|RED|NOT RUN|null",
  "result": "SUCCESS|FAILURE|ABORTED",
  "started": "<iso8601>",
  "finished": "<iso8601>",
  "duration_s": 10554,
  "project": "kube-agents-evals-10",
  "artifacts_url": "https://oss.gprow.dev/view/gs/... | https://console.cloud.google.com/storage/browser/...",
  "pass_rate": 0.88,
  "baseline_rate": null,
  "margin": null,
  "tasks": []
}
```

- `rc_tag`, `commit`, `tier`, `verdict`, `artifacts_url` — from the banner
  `hack/ci-eval-rc.sh` prints once per run. A missing banner means the
  driver exited on one of its early guards and measured nothing; the entry
  is still emitted, because a resolver broken for a month must not read as
  a month with no releases. `rc_tag`, `tier`, `verdict`, and
  `artifacts_url` are then `null` — but `commit` is not, when Prow recorded
  a `revision`: it falls back to that ref's first 7 characters, which for a
  tag-push postsubmit is the same commit the banner would have named.
  `artifacts_url` is additionally `null` for a run outside Prow. `rc_tag` is
  whatever tag the job fired on, so the store holds two families: records
  from before the gate landed carry a `staging_` tag, the deploy tag the job
  then triggered on, and records after it carry the `evalcand_` tag the
  nightly now pushes ahead of the deploy. Nothing reads the prefix.
- `releases[].gcs_base` — the build directory the release was read from, as
  `runs[].gcs_base`: present only on a release read from a bucket Deck
  cannot read, which the lane's own archive is once it moves to
  `gs://kube-agents-evals-presubmit-logs/logs/post-kube-agents-eval-rc/`
  (`--rc-glob` names it and the old `gs://kube-agents-prow` archive both,
  the old one until the newest `--rc-limit` builds are all in the new
  one). The Brief's row links the Cloud Console for such a
  release, and for an `artifacts_url` whose Spyglass link points into a
  private bucket; a release from the old bucket keeps its Spyglass link.
- `verdict` — the eval's, which is still not the job's, though they now
  mostly agree: the job runs the driver bare, so a `RED` candidate leaves a
  `FAILURE` in `result`. They part on `NOT RUN`, which is written on three
  paths and on none of them is a judgement on the candidate: the deploy
  failed, so nothing was measured; the eval ran and could not be evaluated
  (`ci-eval-pr.sh` exited `2` and `eval-verdict.json` says
  `outcome: not_evaluated` — an admitted case lost every repetition to
  infrastructure, or every case the run had was not graded on its
  transport), so the candidate was not measured on it; or the eval
  exited non-zero without writing `eval-verdict.md` at all, so it stopped
  before grading anything. On each of them the driver exits non-zero and
  the build is `FAILURE`. That gap is the reason `verdict` is recorded
  separately at all, and the reason the promotion reads this word rather
  than `result`: `RED` holds the candidate back for good, `NOT RUN` lets a
  later nightly nominate the same commit again. The promotion reads it out
  of the build's own `artifacts/rc-eval-summary.md` rather than from here —
  this store is the dashboard's, and nothing decides from it — so a `null`
  here is a run whose banner was missing, which is the same run the
  promotion would have found no summary for.
- `pass_rate` / `baseline_rate` / `margin` — fractions in `0..1` (`margin`
  may be negative), from `bench-gate suite`'s `Admitted-case pass rate:`
  line. `baseline_rate` and `margin` are `null` while the baseline store
  holds nothing at the candidate's version key, which is what makes the
  non-inferiority number advisory; the renderer labels it so.
- `tasks` — the same shape as `runs[].tasks`, parsed by the same code.
- Collection is bounded by build id, not by a watermark: the newest
  `--rc-limit` (default 20) ids are read, minus any the `--merge-with`
  prior already covers. A recorded release is final, so a carried-forward
  entry is never re-read.

### Optional run and task fields

Additive, optional, and safe to omit — consumers must default them. The
collector's derivation rules for both live under `runs[]` above; this is
what the renderer does with them.

- `runs[].pr_merged` — `true` | `false` | `null`: whether the run's PR has
  merged. No page reads it today — the merged-PR cohort it fed left with
  the two-band page — and it stays in the contract as the collector writes
  it; a consumer that reads it must treat absent and `null` alike (unknown).
- `runs[].tasks[].reps` — the task's individual repetitions, in order:
  `[{"n": 1, "result": "pass"|"fail"|"infra", "reason": "<string>"|null}]`.
  `reason` is free-form log text (renderers must escape it). `infra` reps
  are excluded from every pass-fraction denominator, exactly like `infra`
  task results; an `infra` rep whose `reason` leads with
  `KUBE_AGENTS_DELEGATION_CEILING` is also excluded from the storm counts
  (`storm_reps`, `health.json`'s `infra_reps`) and reported under
  `metrics.ceiling_reps` instead; one whose `reason` leads with
  `KUBE_AGENTS_FORGE_UNAVAILABLE` or `KUBE_AGENTS_NOT_INDEPENDENT` is excluded from the storm counts too. When `reps` is absent the task's single
  `result` stands in for one rep.
- `runs[].lane_excluded` — the case ids `hack/ci-eval-pr.sh` dropped from
  the matrix before the fan-out on the inject lane
  (`hack/eval/inject-lane-exclusions.txt`), parsed from its
  `leaves the matrix -- excluded on this lane` lines. Present only when there
  are any, so on a
  run that graded `spec.mode: next` through the inject door. The Nightly
  report does not expect those cases of the night (`expected`, below).
- `runs[].eval_verdict` — `GREEN` | `RED` | `null`: the Nightly report reads
  it; a night that is not a `SUCCESS` and carries `null` was ended before
  its verdict and is reported as truncated. `health.py` reads a presubmit
  `FAILURE` with `null` that ran to the job's deadline — and is neither a
  lost pod nor a conflicted merge — as a deadline kill
  (rule 3d), `classify.py` classes the run `deadline-kill`, and
  `gate_comment.py` gives it the one-line deadline comment. Absent means
  unknown: never a kill.
- `runs[].log_url` — nightly runs only: Spyglass's page for the build
  directory the collector listed
  (`https://oss.gprow.dev/view/gs/<bucket>/logs/<job>/<build>`), so the
  Nightly report's links follow whichever bucket the nightly logs to.
  Absent on a nightly record means it predates the field and was read from
  the bucket the nightly used before 2026-09-15, `gs://kube-agents-prow`;
  `nightly.py` links it there. A Spyglass link into a private bucket (below)
  is dead, and `nightly.py` links the Cloud Console for it instead.
- `runs[].gcs_base` — the build directory the run was read from, as a
  `gs://` URL with its trailing slash, on a run read from a bucket Deck
  cannot read (`links.PRIVATE_LOG_BUCKETS`: the smoke lanes'
  `gs://kube-agents-evals-presubmit-logs` and the nightly's
  `gs://kube-agents-evals-nightly-logs`). The pages, the health bot and the
  nightly issues link such a run's build and transcripts in the Cloud
  Console; a run without the field, in `gs://kube-agents-prow` or from
  before the field, keeps its Spyglass link, which still renders it.
  `releases[].gcs_base` is the same field for the release-candidate lane.
- `runs[].has_build_log`, `runs[].pod_*` — a zero-task `FAILURE` with
  `pod_last_event: "NodeNotReady"` or `has_build_log: false` is a **lost
  pod**: `classify.py` gives it its own run-level headline (`infra`, never
  the branch's), `health.py` counts it under the `lost_pods` condition and
  never as a setup death, and `gate_comment.py` leaves the one-line "run
  lost" comment on its pull request. Absent fields make none of that
  happen.
- `runs[].merge_conflict` — `true` makes the same zero-task `FAILURE` the
  branch's own: `classify.py` verdicts it `red` with a rebase as the `do`,
  and `health.py` excludes it from `setup_deaths` and `infra_reds`.
  `gate_comment.py` does not read it; no comment is left either way.
  Absent reads as a setup crash.
- `runs[].eval_outcome`, `runs[].not_evaluated` — an `eval_outcome` of
  `not_evaluated` on a `FAILURE` is a run verdict of its own, read before
  every other rule and never folded into `red` or `infra` (the suite prints
  its line minutes before the job ends, so a build Prow aborted in that tail
  carries the field and reads as `ABORTED`, as every reader keyed on
  `result` does): `classify.py` verdicts the
  run `not_evaluated` with a headline naming the lost cases (the suite's
  list, else the admitted cases that graded nothing) and a retest-when-
  healthy `do`, and never the "absolute rule tripped" text; `gate_comment.py`
  answers `is_red` false for it and leaves the one-line ⚪ "run not
  evaluated" comment, which names no case (the pull request is public);
  `render.py` passes the verdict
  and the list through to `brief.json`, where the run page and the Brief's
  run rows label the run and the Reds tile says how many of the gate's reds
  were not evaluated. A gate case that failed every graded repetition
  on the same run is named in the run page's lede; the comment adds one
  unnamed sentence pointing at the run page (the suite's roster
  is the branch's; the dashboard's can be newer). `health.py` carries both
  on `Run`, keeps them through `--trim`, and its `pr_caused_reds` never
  counts such a run as the pull request's own, collapsed gate case or not,
  so the daily digest's `infra_reds` holds it where the tile does and the
  two agree; no health rule reads them. Absent reads as a run the suite
  graded.

### `coverage` — from `docs/designs/domains.yaml`

- `domains_total` — number of entries under `domains:`.
- `uncovered` — the `slug` of each `allowlist` record (the domains
  known-uncovered today), in file order. The records' other fields (`since`,
  `issue`, `owner`, `expires`) are not carried.
- `domains_covered` — `domains_total − len(uncovered)`.

## Sources

- `--pr-glob <gs glob>` (repeatable) — Prow build dirs, read with
  `gcloud storage cat`. **Read-only.** How they are discovered depends on whether
  there is a watermark (below): a cold sweep lists the glob itself with
  `gcloud storage ls`, a walk of every PR directory that grows with the archive and
  passes the collector's per-call timeout (`GCLOUD_TIMEOUT_S`) at ~1700
  builds; an incremental scan lists the job's directory index instead.
- `--index-prefix <gs prefix>` — Prow's per-job directory index,
  `gs://<bucket>/pr-logs/directory/<job>/`: one `<build_id>.txt` object per
  build holding the `gs://` path of that build's directory (its
  `latest-build.txt` is ignored). One `gcloud storage ls` of the prefix names every
  build in seconds; the ids above the watermark (plus `pending_builds`) are
  the only pointers read, and only those builds are then read,
  `READ_WORKERS` at a time. Defaults to the index derived from each
  `--pr-glob`'s bucket and job; an empty string disables it and the glob is
  listed even with a watermark. It changes how a `--pr-glob` scan finds
  builds, not whether one happens: `--merge-with` alone still recomputes
  without touching the bucket. A listing that fails or times out is a
  `warning: gcloud storage ls ... failed` line and nothing new; a pointer that
  cannot be read is a `warning: gcloud storage cat ... failed` line and that one
  build deferred to `pending_builds`. The refresh workflow greps for either
  line and does not publish, so a stall is never republished under a fresh
  `generated_at`.
- `--gitlab-pr-glob <gs glob>` (repeatable) — the GitLab lane's build-dir
  glob (`.../pull-kube-agents-smoke-test-gitlab/*`), read through the job's
  directory index derived from it, above that job's own watermark when a
  run of it is on record and whole (under `--since-days`) when none is; the
  glob itself is listed only when no index is derivable from it, or
  `--index-prefix ""` disabled the index. Every run is tagged
  `tier: "gitlab"` and its unfinished builds the same on `pending_builds`.
  The presubmit's watermark ignores the lane's ids and the lane's ignores
  the presubmit's, as the nightly's does. An explicit `--index-prefix` is
  the presubmit's; the lane's index is always derived from its own glob.
  The lane takes its index on the cold path too, unlike the presubmit,
  because the archive-wide glob walks every pull request's directory on
  every tick until the lane's first run is on record (minutes, and past
  the listing timeout as the archive grows), while the index answers
  "nothing yet" in one flat listing. The lane, like the nightly, must never
  stop the gate's dashboard publishing, so it follows the nightly's rule:
  with no lane run on record any listing that fails is a
  `note: directory index ... did not list` line (`note: glob ...` on the
  glob fallback) and nothing from it (the job may not exist yet); with
  one, a listing that matched no objects (the
  index purged or moved, the job renamed, while a run from before sits on
  record) is the same note, and any other failure is the refusal line, as
  it is for the presubmit. A listing that hangs past `GCLOUD_TIMEOUT_S` is
  the refusal line either way, as for the nightly.
- `--gitlab-nightly-prefix [<gs prefix>]` — a GitLab nightly periodic's
  prefix (the lane's retired today-mode `ci-kube-agents-eval-nightly-gitlab`;
  the workflow no longer passes it, and the next-mode nightly comes in
  through `--lane-nightly-prefix`), read as `--nightly-prefix` is (the prefix is its index, `pr`
  null, `log_url` set, the nightly's rule on a listing that fails) but
  tagged `tier: "gitlab"`, above that nightly job's own watermark: a
  lane's pull-request job and each of its nightlies are sources of one
  tier, each with its own watermark (the job, and `pr` for a night). Given
  without a value it is
  `gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-gitlab/`.
- `--lane-pr-glob <tier>=<gs glob>` (repeatable) — a forge lane's
  build-dir glob, read as `--gitlab-pr-glob` is but tagged with `<tier>`,
  one of `tiers.FORGE_TIERS`; `--gitlab-pr-glob <glob>` is
  `--lane-pr-glob gitlab=<glob>`. Any other tier, or a value that is not
  `<tier>=gs://...`, is refused.
- `--lane-nightly-prefix <tier>=<gs prefix>` (repeatable) — a forge lane's
  scheduled job at any cadence (a nightly, or the self-managed lanes' weekly
  jobs), read as `--gitlab-nightly-prefix` is but tagged with `<tier>`; a
  lane may name several, each above its own job's watermark.
- `--nightly-prefix [<gs prefix>]` — the nightly periodic's Prow log
  prefix, `gs://<bucket>/logs/<job>/`. For a periodic that prefix **is**
  the directory index: one `<build_id>/` directory per build beside a
  `latest-build.txt` (ignored), no pointer objects, so one `gcloud storage ls`
  names every build and the watermark filter runs on it directly. Every
  build read through it is `tier: "nightly"`, `pr: null`, `job` the
  prefix's last segment (or `--nightly-job`). Given without a value it is
  `gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly/`
  (the nightly's own bucket; the presubmit has its own,
  `gs://kube-agents-evals-presubmit-logs`, which the RC lane moves to as
  well, under `logs/`, its builds from before the move in the cluster
  default `gs://kube-agents-prow`); omitted, no
  nightly scan happens (`--merge-with` alone still recomputes without
  touching the bucket). A prefix that does not list is read three ways. A
  prefix with no objects (`gcloud storage ls` says "matched no objects") is a job
  that has not run there yet — before its first night, or after its bucket
  moved while nights from the old one are on record — so that is a
  `note: nightly prefix ... did not list` line and no nightly runs this
  scan, **not** the refusal line below: the nightly is evidence beside the
  gate, and a missing night must not stop the gate's dashboard from
  publishing. Any other failure with no night on record (no nightly
  watermark) is the same note: the periodic may simply not exist yet. With
  a night on record, any other failure is a
  `warning: gcloud storage ls failed for ...` line — the refusal line — because a
  prefix that listed yesterday and not today is the bucket or the grant
  failing, and republishing would freeze the nightly record under a fresh
  `generated_at` with nothing said. A listing that hangs past
  `GCLOUD_TIMEOUT_S` is the refusal line either way, as any hung `gcloud storage`
  call is.
- `--nightly-job <name>` — the `job` recorded on nightly runs; default
  derived from the prefix.
- `--nightly-writers-prefix [<gs prefix>]` — the same for the nightly's
  writers periodic; given without a value it is
  `gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-writers/`.
  Read the three ways above against its own watermark (below), so until a
  writers build is on record any listing failure other than a hang is the
  note. Its runs' `job` is always the prefix's last segment, and they count
  as the writers part only when that segment is
  `ci-kube-agents-eval-nightly-writers` (`nightly.NIGHTLY_WRITERS_JOB`);
  any other is warned about and reported as the main part. Among
  `--nightly-prefix` and the part flags, each job and each prefix is listed
  once, under the first flag that names it, `--nightly-prefix` first: a part
  flag that names a job or a prefix an earlier flag already lists is warned
  about and not read. A trailing `/` does not make a prefix another one.
- `--nightly-main-b-prefix [<gs prefix>]` — the same for the periodic that
  runs the main part's main-b shard; given without a value it is
  `gs://kube-agents-evals-nightly-logs/logs/ci-kube-agents-eval-nightly-main-b/`.
  Read, watermarked and warned about as the writers prefix is, its runs
  counting as the main-b part only when the last segment is
  `ci-kube-agents-eval-nightly-main-b` (`nightly.NIGHTLY_MAIN_B_JOB`).
- `--nightly-main-c-prefix`, `--nightly-main-d-prefix`, `--nightly-main-e-prefix`,
  `--nightly-writers-b-prefix`, `--nightly-writers-c-prefix` (each `[<gs prefix>]`)
  — the same for the periodics that run the main part's other shards and the
  writers part's other thirds; given without a value they are the
  `ci-kube-agents-eval-nightly-main-c/` to `-main-e/`, `-writers-b/` and
  `-writers-c/` prefixes under the same bucket. Read, watermarked and warned
  about as the main-b prefix is, their runs counting as that part only when
  the last segment is the part's job (`nightly.NIGHTLY_MAIN_C_JOB` and its
  siblings).
- `--from-dir <dir>` — local `<build_id>/` subdirectories with the same
  files; the offline/testing path. Its runs are the presubmit with
  `job: null`.
- `--rc-glob <gs glob>` (repeatable) / `--rc-from-dir <dir>` — the same two
  shapes for `post-kube-agents-eval-rc`, collected into `releases[]` rather
  than `runs[]`. `--rc-limit <n>` (default 20) bounds how many builds per
  glob are read, newest first.

### Incremental collection (the output stays schema v1; it may add the optional `pending_builds` and `releases`)

- `--merge-with <data.json | gs:// URL>` — load a previously written
  data.json, carry its `runs[]` over (verbatim except `pr_merged`, which
  is re-resolved on carried runs by the same rules as on fresh ones — a
  `false`/`null` inside the 14-day window is re-asked, `true` is
  terminal), and skip every GCS build whose id is ≤ the newest
  **numeric** `build_id` on record **for that source** — the presubmit
  scan resumes above the newest presubmit run, the nightly scan above the
  newest nightly run, and each other part's scan (writers, main-b to main-e,
  writers-b, writers-c) above the newest nightly run of its own job (which the main nightly scan's
  watermark leaves out);
  Prow's ids are one global sequence, so the newest
  presubmit id is normally far above every nightly id and a shared
  watermark would skip every night — except the
  ids on the prior's `pending_builds`, which are re-read regardless (the
  list is shared: an id is only ever re-read where its own source's
  listing names it). Prow
  build ids increase monotonically **by start time**, not by finish time,
  so the watermark alone would permanently skip a build that was still in
  flight when a later, shorter build got recorded; `pending_builds` (see
  Optional top-level fields) is how those builds get back in. Overlapping
  builds dedupe by `build_id` with the **freshly parsed** copy winning;
  `cases[]` and `coverage` are recomputed from the merged run list on the
  current checkout. A missing, unreadable, truncated, non-v1 or
  implausible prior file is a **warning that degrades to a fresh sweep
  bounded to `--since-days 14`** — never a crash (the first armed run has
  no prior file at all). This is what lets a 15-minute periodic republish
  in minutes instead of re-reading ~3 objects per archived build.
- `--since-days <n>` — skip GCS builds whose `started.json` timestamp is
  older than `n` days. Costs one probe read per candidate build and saves
  the other two; builds with an unreadable `started.json` are kept (the
  no-`finished.json` rule still skips them). `--from-dir` sources are
  never filtered.
- `--stale-after-s <seconds>` — write `stale_after_s` (see Optional
  top-level fields) into the output. Omitted, the field is omitted and the
  renderer's default applies.

## The rendered pages

`render.py` writes seven pages beside `data.json`. Every time shown is
America/Toronto ("ET"), formatted in the browser with
`Intl.DateTimeFormat`; URL parameters stay ISO 8601 UTC.

| Page             | What it is                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ---------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `index.html`     | **The Brief**: the gate's state and why, what the agent saw, what changed right before, what is being done, the runs in the window with a "See it in the grid" link, each forge lane's last runs (`brief.json` `lanes`), and the last release-candidate eval runs (`releases[]`). Healthy: the last 24 hours in numbers and the last incident.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `run.html`       | **The PR view**, `run.html#build=<prow build id>`: one run, each failed gate case tagged `failing on N other PRs` / `only your PR` / `quota storm` / `unexplained` with its check reason, 30-day pass rate, transcript link, a link to its row on the Cases page and a one-line Do; a `↺ N requests served from replay` (`1 request`; `some requests` when a served repetition has no count) / `↺ replay counts unavailable (<reason>)` note on a case card (both, joined by `·`, when both apply), and a `↺ replayed` / `↺ replay unknown` chip on a passed case, when the run replayed answers for it; a "what to do" box.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `grid.html`      | **The Grid**: one row per case (blocking cases by domain, then the held-out ones, folded away when they passed everything in the window), one column per presubmit run in a window of 6 h, 24 h, 36 h or 7 days (header: PR # and ET start; a green run that recorded no cases gets no column); cells passed / failed all reps / failed some / quota-infra / died before the cases / still running (`pending_builds`); merges to main and incident starts and ends marked between the columns; a cell opens that run's detail for the case.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `cases.html`     | **The Cases page** ("How reliable is each test?"): one row per case by domain — its last `STRIP_RUNS` presubmit outcomes, pass rate over reps at 7 and 30 days for the presubmit and the nightly apart (`—` when a tier has no graded run), its roster status (blocking / held out / demoted with its date / nightly only / not in any matrix), its last failure with the grader's reason, its presubmit timing, and its issues from `case-notes.yaml`. Its second view, `cases.html#view=scenarios[&domain=<slug>]` ("What kube-agents can do"): one card per case the checkout has a task for, grouped by domain in `docs/designs/domains.yaml` order under the domain's `meaning` sentence and folded to its title line — the task's `name`, `prompt` ("the situation") and `expected_output` ("what a good answer does"), a confidence level read from the store's last week at the current version key (Proven / Proving / In development, the record in words behind it), the first-reply and task-finished medians over that window's nightly repetitions, a roster pill from the customer's side (guards every pull request / nightly / in development) and the newest passing transcript; a one-line summary per domain and a domain filter. The rule and the decisions behind it: [`docs/designs/eval-dashboard-scenarios.md`](../../docs/designs/eval-dashboard-scenarios.md). |
| `nightly.html`   | **The Nightly report**: last night's run of the nightly tier (or the night `#build=` names) — its wall clock and whether it ran to the end, the counts (passed all reps / partial / failed / infra), what is newly failing against the night before and what passes again, every case by domain with its state, reps, timing medians and p90s, the grader's reason and a transcript link, a turn-1 latency tile, the timing night over night (the night's turn-1 p50 and p95, and each case `#cases=` names), and the other nights on record. The Brief's "Last night's run" block and the 11 AM Chat digest link here. `nightly.py` derives it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `trend.html`     | **The Trend page** ("Scores over time on main"): the store's nightly records per case and domain — pass rate by night with the trailing admission window and the bar, judged quality by night with the spread the store supports (a case: the range of its nightly means over seven nights at one key; a domain: the range across its cases), a marker on each night the version key changed, a table under each chart, a banner when the store was not read. Under each card and for all cases: turn 1 p50/p95, agent p50/p90 by night, advisory. `#cases=`, `#domain=`, `#since=` (incident). `trend.py`, from `store.json` and `data.json`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `validated.html` | **The Validated page**: the newest release (GA or release candidate) the validated-capabilities lane graded (`brief.json` `validated`) — its commit, lane builds and read time, the bar, the counts of suite cases, validated cases and cases with a safety violation, the lane's schedule (Saturday and Sunday) and its next scheduled run, and one row per suite case with its label (vetoed, declared gap, validated, needs more runs, below bar) and its scored runs, passes, fails, safety violations, partial passes and unscored runs. Without the field: "No graded release yet"; after a failed read, the last good read with the error above it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |

The pages render in the browser from `brief.json` (below),
which `render.py` inlines into each page as
`<script type="application/json" id="inline-brief">` (the verdict it read,
the same document as `brief.health`, again as `inline-health`), so a page
needs no request beyond itself (the `trend` block, which grows every night,
is inlined into `trend.html` only; the other pages and `brief.json` itself
carry `trend: null`, and the block is published as `trend.json` beside it);
the poll of the published `brief.json` and `health.json` every 60 seconds
(and of `trend.json`, on the Trend page alone) is a best-effort refresh on
top. That matters on `storage.cloud.google.com`, which answers an XHR
with a login redirect: the pages still render whole there. The header
badge says `updated <time> · Nm ago`, plus `· regenerated every 15 min`
while no poll has succeeded (the workflow republishes every page on that
cron, so that is how old the inlined copy can be); `STALE` is prepended
only when the data's `generated_at` is older than its `stale_after_s`.
`render.py --public-url [BASE]` emits `<base href>` so every relative link
resolves to the published site wherever the browser landed after the
login redirect; the bare flag means `post_health.DASHBOARD_URL`'s
directory, and without the flag links stay relative for a local render.
`classify.py` is the one place the "is this red mine?" rule lives; the
pages read its answer through `brief.json`, and anything else that answers
the question imports it.

### URL contract

`index.html#since=<ISO 8601 UTC>&until=<ISO 8601 UTC>&cases=a,b&view=gate|agent`
`run.html#build=<prow build id>`
`grid.html#since=<ISO 8601 UTC>&until=<ISO 8601 UTC>&cases=a,b[&window=6h|24h|36h|7d][&rows=all|admitted|failing]`
`cases.html#<case id>`, or `cases.html#sort=worst|domain|name&show=all|blocking|held`, or `cases.html#view=scenarios[&domain=<domain slug>]`, or `cases.html#view=domains`
`nightly.html[#build=<prow build id>&cases=a,b]` (either key may be left out)
`trend.html#cases=a,b`, or `trend.html#domain=<domain>`, each `[&metric=<judged metric>][&mode=next|today][&since=<ISO 8601 UTC>[&until=<ISO 8601 UTC>]]`

Every parameter travels in the URL fragment as `key=value` pairs joined
by `&`. `storage.cloud.google.com` answers an unauthenticated request with
a login redirect that comes back without the query string, so a scope
carried there arrived empty and the reader landed on the unscoped Brief; a
browser never sends the fragment to the server and carries it through a
redirect, so a scope carried there survives. The older form,
`index.html?cases=a,b&since=…&until=…#gate|#agent`, `run.html?build=<id>`
and the same query form on the Grid and the Cases page, is still read, so
a link already posted to Chat, a pull request or an issue opens the same
page wherever its query survives (a session the host does not redirect, a
local render); a key present in both places is read from the query.
`linkState()` in `template/pages.js` is the one parser;
`post_health.dashboard_link` / `run_link` (Python: the Chat messages, the
gate comment, the tracking issue) and `briefHref` / `gridHref` / `runHref`
/ `caseHref` / `nightHref` / `nightTimingHref` (the pages' own links; `incidentHref` and
`numbersHref` wrap the first) are the writers. A writer omits an empty parameter.

- `cases`, `since`, `until` scope the Brief to that incident (a past one
  when `until` is given). `since` is matched to an incident in
  `health-history.jsonl`; without history the parameters describe it. On
  the Grid the same three make the incident the window and pin its cases
  first; the Brief's "See it in the grid" link carries them.
- `view=agent` shows the last 24 hours in numbers; `view=gate` lands on
  the "why we think" block (the page scrolls to the section after it
  renders). No parameters: the current state from `health.json`.
- Case ids match `[A-Za-z0-9][A-Za-z0-9._-]{0,79}`; the first 50
  (`maxLinkCases`) that do are read, and a link the pages write carries at
  most those 50. A value that fails its grammar is dropped and everything
  reaches the DOM escaped. On the Cases page a `#<case id>` fragment
  highlights that row; the PR view and the Grid link there.
- `since` and `until` are read with a `Z`, a space separator, or a UTC
  offset written `+02:00` or `+0200`, and converted; the pages themselves
  write `Z`, and nothing a writer emits is percent-encoded (the case-id
  grammar and the `Z` form need none).
- `run.html#build=<digits>`; an id not in `brief.json` shows a
  not-found page naming the window (`RUN_VIEW_DAYS`, 14 days).
- `nightly.html#build=<digits>` opens that night instead of the newest
  (any part's build opens a split night);
  an id not among the `nightly.nights[]` on record says so and links
  last night's.
- `nightly.html#cases=a,b` adds a table per case under "Timing, night over
  night" (state, reps, turn-1 and agent p50 and p90 for each night on the
  page) and scrolls there; a case row's "timing" link
  (`nightTimingHref`) writes it with the night's `build`, and a night in
  those tables links with the same `cases`.
- `window`, `rows`, `sort` and `show` are the Grid's and the Cases page's
  chips as parameters; a value outside the vocabulary is the default.
- On the Trend page `cases` scopes to those cases (the case-id grammar
  above), `domain` to a domain slug (same grammar), `metric` to a judged
  metric (`[A-Za-z][A-Za-z0-9_]{0,39}`, and one the store carries, else the
  default), `mode` to a series (`next` or `today`, and one the store holds
  records for, else the default, `next` when it holds any); `since` and
  `until` draw the incident's start and end as markers. No parameter is the
  overview of every domain.
- On the Cases page `view=scenarios` opens the scenarios view (any other
  value is the reliability table); there `domain=<slug>` (the case-id
  grammar) shows that domain's section alone, and a slug no section has
  shows every one. The view's domain chips write this fragment rather than
  a page state, as the Trend page's chips do, so the URL is the one source
  of the filter and a chip's choice is a link. The sections carry
  `id="domain-<slug>"`.

### `brief.json` (written by `render.py`)

`{schema_version, generated_at, stale_after_s, run_days, rate_windows_days,
strip_runs, admitted[], health, history, merges, catches, domains[],
scorecard, confidence_bar{}, cases{}, runs[], pending[], releases[], nightly{}, lanes[],
trend{}, validated, validated_schedule{}}`. `validated` is data.json's `validated_capabilities`
without `newest_builds`, or `null` when data.json has none; `validated_schedule`
is the lane's cron as `{weekdays_utc[], hour_utc}` (render.py's
`VALIDATED_LANE_SCHEDULE`, JavaScript `getUTCDay` numbers), from which the page
prints the next scheduled run. `runs[]` is the **presubmit's** last `run_days` of
`data.json`, oldest first — a nightly run is nobody's pull request and is
not listed — each carrying its identity and timing plus
`classify.classify_run(...)`: `verdict` (`red` = looks like the PR, `green`,
`infra` = the gate's, `not_evaluated` = the suite graded nothing it could
certify on), `headline`, `lede`, `matches_incident`,
`setup_death`, `storm_reps`, `ceiling_reps`, `do`, the run-level `cls`
(`setup` for a setup death or a lost pod, `deadline-kill`, `only-this-pr`
for a conflicted merge, else `null` — a run whose classes are per case),
`eval_verdict` (present only when the `data.json` record carries the key,
so the Brief's recovery count out of a deadline-kill outage can tell a
recorded `null` from a pre-field record), `not_evaluated[]` (the case ids
the suite could not evaluate; empty on every other verdict), `cases[]`
(`{case, outcome, cls, also_failing_prs, pass_rate_30d, reason, excerpt, rep_n,
do, admitted, reps, nightly_failed_recent, replay}`, `reps` being `{pass, fail, infra,
ceiling, fixture, forge, dependent, safeguard}`, `replay` being `null` or
`{served: bool, served_requests: int, unavailable: [reason]}` from the
repetitions' `reps[].replay`, `served_requests` summed over the served
ones) and `health_at` (the verdict in force when it finished, from
history; `null` without history). `rep_n` is the 1-based
repetition the row is about — the one whose `reason` is shown, else the
one whose `excerpt` is (`null` when there is neither); the pages link that
repetition's transcript, rep 1's when it is `null`. `also_failing_prs` and
`pass_rate_30d` count presubmit runs only; `nightly_failed_recent` is
`true` / `false` when the newest nightly run within two days of this one
graded the case and failed / did not fail it on every repetition, `null`
when none did — evidence about `main`, shown beside the case, never a tag.

`cases{}` is, per case, `{active, nightly_active, admitted, domain, status,
demoted_on, note, issues[], rates, strip[], last_failure, latency, summary,
confidence, times, transcript_url}`. `status` is
`blocking` (active and in `hack/eval/blocking-roster.txt`), `held_out`
(active, off the roster, no demotion date: the held-out seat a coverage tracker takes in the
presubmit file, which is what pdb-remediation-pr showed while seated, 2026-09-28 to 10-14; a dated one reads
`demoted`, which is what the compliance canary showed while seated, 2026-09-29 to 11-02),
`demoted` (off the roster, active or nightly-only, with `demoted_on` read from the hold-out
entry in `docs/eval-gate-roster.md` that says `demoted YYYY-MM-DD`; a case demoted under the
2026-09-22 protocol is a nightly case and keeps this status and its date), `nightly_only`
(in the nightly file only, no demotion date on record), or `retired` (in neither matrix on
this checkout); an
unreadable roster reads every active case as `blocking`, over-reporting
rather than hiding. `rates` is `{presubmit: [[pass, fail], [pass, fail]],
nightly: [...]}` over graded reps for each of `rate_windows_days` (7 and
30), run-level events excluded, `null` when nothing was graded. `strip[]`
is the case's last `strip_runs` presubmit appearances, oldest first,
`{build, pr, at, state, event}` with `state` in `pass|partial|fail|infra`
and `event` true for a run-level event. `last_failure` is the newest `fail`
or `partial` appearance — the presubmit's, else the nightly's — as `{tier,
build, pr, at, state, reps, reason, excerpt, cls, also_failing_prs, event}`
(`cls` and `also_failing_prs` from the Brief's classification of that run
when it is in `runs[]`, else `null` and `0`), or `null` when there is none.
`latency` is data.json's `cases[].latency`, its keys with finite numbers
only, or `null` when it is absent or has none.

The last four are the Cases page's scenarios view's
([`docs/designs/eval-dashboard-scenarios.md`](../../docs/designs/eval-dashboard-scenarios.md)).
`summary` is `{name, prompt, expected_output, expected_fail}` from
`bench/tasks/<name>/task.yaml` on the `--repo-root` checkout: the three
texts trimmed to `SUMMARY_MAX_CHARS` (220) at a word with an ellipsis, a
checklist (`-`, `*`, `•` or numbered items, a lead-in line allowed) reduced to its first item,
a missing field `null`, `name` falling back to the case id; `summary` is
`null` for a name with no task on the checkout, and the view shows no card
for it. `confidence` is `{level, runs, passes, rate, full, min_runs,
window_days, since, as_of}`: the case's store records at its newest
record's version key (admission's rule: a baseline measured on other
software is not evidence about this one) inside the last `window_days`
(`CONFIDENCE_WINDOW_DAYS`, 7) before the store's `read_at` (else data.json's
`generated_at`), their graded repetitions summed, infra ones out as the
store leaves them; `full` says whether `runs` reached `min_runs`
(`CONFIDENCE_MIN_RUNS`, 6), and `since` and `as_of` are the oldest and newest
pooled records' stamps. `level` is `proven` when the window is full and its
rate is at or above the bar (`confidence_bar.rate`, 0.90), `proving` when it
is short of `min_runs` or full and at or above `confidence_bar.proving_min_rate`
(0.70), and `in_development` when it is full and below that, or whatever the
window says when `status` is `held_out`, `demoted` or `retired` or the task
carries `expected_fail: true`; without a store, or for a case with no record
in the window, `runs` is 0, `since` and `as_of` are `null` and `level` is
`proving` (or `in_development` by status).
`times` is `nightly.latency_rollup` over the case's repetitions in the
nightly runs that window's records came from (the records' `build`s, joined
to data.json's nightly runs), `{n_turn1, turn1_p50_s, turn1_p95_s, n_agent,
agent_p50_s, source: "window"}` with a value's keys absent when no
repetition carries it; when none carries either (the store writes a record
as the case is graded and data.json lists a build once it finished, so the
window's newest night is often not collected yet; or every rep of it was
infra) it is the same rollup over the newest nightly run on record that
timed the case, with `source: "last_night"` and `at` the run's stamp, and
`null` when no run did. `transcript_url` is the newest nightly run on record in which the
case passed every graded repetition, as the Nightly report links it
(`nightly.transcript_url`), or `null`. `domains[]` is `docs/designs/domains.yaml`'s
rows in file order as `{slug, meaning}` (empty when the file cannot be read),
and `confidence_bar` is `{rate, min_runs, window_days, proving_min_rate}`,
the thresholds `confidence` was computed with, so the view prints the rule
it applied. `scorecard` is the domain view's (`cases.html#view=domains`):
`understudies.py`'s document as written, `{schema_version, generated_at,
bar{rate, min_runs, nights}, store_read, nightly_red_read, domains[]}`, each
domain `{slug, name, owner, backup, seats[], uncovered_since,
days_uncovered, allowlist_issue, held_out, expired_days, nightly_red{open,
oldest_days}, understudies[], candidates, understudy_ready}` (an
understudy is `{case, passed, graded, nights, rate, meets_bar, held_out,
store{state, runs, passes}}`; `nightly_red`, `understudies` and
`understudy_ready` are `null` when not read), or `null` when the render was
given none ([`docs/ci-health.md`](../../docs/ci-health.md#the-domain-scorecard)).

`pending[]` is `pending_builds` as `{build, first_seen}`, the Grid's "still
running" columns — the presubmit's entries only (a night in flight,
`tier: nightly`, gets no column) and only the ones first seen inside the last
`PENDING_MAX_AGE_MS` (8 hours, past the presubmit's ceiling): an older one
is a build that never finished, not one still running. `releases[]` is `data.json`'s `releases[]` newest first,
at most `RELEASES_MAX_ROWS`, each reduced to `{build, rc_tag, commit, tier,
verdict, result, started, duration_s, artifacts_url, pass_rate,
baseline_rate, margin, cases{passed, graded, infra}}` — `artifacts_url`
only when it is `https://`, else `null`, and the Cloud Console's bucket
browser for a release with `gcs_base` or a Spyglass link into a private
bucket; `cases` `null` when no task parsed. `catches` is `events.yaml`'s `catches` block or `null`. `health` is
the current verdict, `history` the ticks and the incidents derived from
them, `merges` the recent first-parent commits of the checkout (`null`
when the checkout is shallow or has no git; the Brief then omits "what
changed right before" and the Grid its merge markers).

`nightly` is `{job, nights[], running[]}` from `nightly.py`: `job` the
periodic's name as the newest main-part nightly run carries it (the default
when none is on record),
`nights[]` the last `NIGHTS_ON_RECORD` (14) nights **newest first**,
each `{build, job, head_sha, project, started, finished, duration_s, result,
log_url, truncated, complete, counts{expected, recorded, passed, partial,
failed, infra, missing}, missing[], newly_failing[], fixed[],
previous_build, parts[], missing_parts[], running_parts[],
verdict_withheld_by, turn1_p50_s, turn1_p95_s, shape, slack?, cases[]}`. A
night is one nightly run, or the runs of one date of the parts `nightly.py`
names in `PARTS` (main, main-b to main-e, writers, writers-b, writers-c):
a run's date is the UTC date of its start plus 15 minutes
(`NIGHT_START_GRACE`; the periodics start at 00:00 UTC, so a run that
starts a moment early still joins its night). A second run of the main part that date is a night of its
own, and reports as each other part the run of that part in
the newest other night of its date that has one (`parts[].from_night`),
counted in its
`cases[]`, `counts`, `missing[]`, `newly_failing`, `fixed`, `truncated`
and `complete` as its own and compared with that part's run before that
one; the
borrowed run stays filed under its own night, so every reader that counts
runs (the Cases page's rates and last failure, the Trend page's nights)
counts it once. A run of any other part joins the night of its date, still
without that part, whose first part started closest to it; a second run of
that part does that, or takes that part of the date's
newest night, only if it beats the date's run of that part already filed: it
graded more cases (`pass`, `partial` or `fail`; an `infra` case is no
verdict), or as many and was not cut short where the incumbent finished;
`build`, `job`, `head_sha`, `project`, `result` and `log_url` are the main
part's (the first other part present, in `PARTS` order, when there is no main
part), `started` and
`finished` the earliest and latest of the parts, `duration_s` the longest
part's, a borrowed part left out of all three. `parts[]` is each run the
night has, in `PARTS` order, as `{part, build, job, result, truncated, started,
finished, duration_s, log_url, recorded, from_night}` with `part` one of
`PARTS`, `recorded` the cases it recorded, and `from_night` the
`build` of the night a borrowed part is filed under (`null` for the
night's own).
`missing_parts[]` names a part the night should have and does not, and
`running_parts[]` one that is still in flight (a `running[]` entry of that
part first seen on the night's date, dated the same way). A part that ran
that date in another night is neither. The main part is expected beside
any other part; any other part only when a case the night is
missing is one a run of that part of that date or earlier recorded. So a
night of the main job alone before a split names no part; until a main-b
run is on record no night names main-b; once the main job runs the whole
matrix again, a night short of a main case is incomplete without naming a
part, and one short of a case a former other part recorded reports that part
missing.
`verdict_withheld_by` is the first of `main` and `main-b` to `main-e` the night lacks
— in `missing_parts[]` or `running_parts[]`, or, for `main`, absent from
`parts[]` — and `null` otherwise: that shard's cases were never compared, so
neither the digest nor the Nightly page and the Brief give a newly-failing
verdict for the night, though `newly_failing` still lists what the parts on
record show.
`cases[]` is every task row the night measured,
sorted by domain then name, as `{case, domain, state, reps{pass, fail,
infra}, reason, transcript_url, turn1_p50_s, turn1_p90_s, agent_p50_s, agent_p90_s, shape, slack_e2e_s?}` with `state` in `pass|partial|fail|infra`
by the strip's rule over the task's reps (no `reps` key: the task's result
is one rep), `reason` the first failing rep's grader text (`null` on a
pass), and `turn1_p50_s` / `agent_p50_s` the median of the task's reps'
`turn1_s` / `agent_s` over its reps that are not `infra` (nearest rank, as
`cases[].latency`; `null` when no such rep carries it), and `turn1_p90_s` /
`agent_p90_s` the same reps' 90th percentile (`SLOW_PCT`, nearest rank). The night's
`turn1_p50_s` and `turn1_p95_s` are the same percentiles of `turn1_s` over
every rep of the night's `cases[]` that is not `infra` (`null` when none
carries it). They are advisory: the page and the digest show the p95 beside
the chat-turn target, p95 under 10 s (`TURN1_P95_TARGET_S`, from
`docs/architecture/05-system-architecture.md`), and nothing judges the
night on it. A case's `shape` is `nightly.shape_rollup` over its reps'
`shape` that are not `infra`, `{n, opens_on_verdict, apology,
bot_messages_p50, words_before_answer_p50, answer_words_p50}`: `n` the reps
that carried one with both flags, each flag the number of them it was true on, and each
count's nearest-rank median (`null` when no rep carried it); `null` when no
rep carried a shape. The night's `shape` is the same over every such rep of
the night's `cases[]`. Reported, never a verdict. When the Slack lane recorded
its overhead on the night's date (data.json's `slack_overhead`), each case
carries `slack_e2e_s`, its estimated end-to-end Slack time (`agent_p50_s` plus
that night's delivery lag plus its `shape.bot_messages_p50` times a post's time,
`slack_estimate.py`), and the night carries `slack`: `{e2e_p50_s, e2e_p95_s,
e2e_p95_7n_s, first_ack_p50_s, first_ack_p95_s, delivery_lag_s, post_s,
build_id}`, `e2e_p95_7n_s` the mean p95 of up to 7 dates that carry one, the
night's own and the dates before it (a same-date re-run counted once). Absent
without an overhead that night. Advisory. `expected` counts the cases `nightly_active` on this checkout,
less any case a part of the night dropped on the inject lane
(`runs[].lane_excluded`); `missing[]` names the expected cases the night did
not record.
`truncated` is a night Prow ended before its verdict: `result == "ABORTED"`
(an interrupt), or any other non-`SUCCESS` result with `eval_verdict`
`null` — the periodic's deadline arrives as SIGTERM and Prow records
`FAILURE`, so `ABORTED` alone would miss it; a record without the field
is unknown, not truncated. `parts[].truncated` is that test on each part's
run. The night is `truncated` when any of its main shards (main, main-b to
main-e) is (every part's when it has none of them), so a writers part at its
deadline leaves the main parts' numbers standing. `complete` is no part
truncated, no case missing, and no part missing or running. A case recorded
by two parts counts once, as the first of them in `parts[]` order recorded
it. `newly_failing`
is every `fail` tonight that was not `fail` the night before, `fixed` every
`fail` then that is `pass` now. The night before is per part: each part's
run from the newest earlier night on record that has that part (the one
past the window included), and a case both of those runs recorded reads as
the newer one did, or the main part on the same night; `previous_build`
names the main part's build (the newest earlier part's when no earlier
night has a main part). `newly_failing` and `fixed` are both `[]` on the first night,
when `previous_build` is `null`. `log_url` and `transcript_url` point at
Spyglass under `logs/<job>/<build>`, a periodic's path, in the bucket the
run's `runs[].log_url` names (without it: `gs://kube-agents-prow`, the
bucket before 2026-09-15), or, when that bucket is private
(`runs[].gcs_base`, or a `log_url` into one), at the Cloud Console's bucket browser and at the
transcript object itself (`storage.cloud.google.com`). The nights are
never in `runs[]`. `running[]` is the nightly's entries of `pending_builds`
started inside `RUNNING_MAX_AGE` (14 h 30 m: the longest part's 14-hour
budget, Prow's grace and a late collector tick to record `finished.json`; the
start is read from the snowflake build ID, else `first_seen`) of `generated_at`, oldest first,
each `{build, first_seen, log_url}` — a night in flight, which the Brief's
block, the report page and the digest say instead of "no night".

`lanes` is one document per forge lane, in `tiers.FORGE_TIERS` order, from
`forge_lane.py`; each is `{tier, title, section, section_title, cadence, job,
runs[], running[], counts{on_record, green, red}, nightly_jobs[], nightly_job,
nights[], night_counts{...}}`. `section` groups lanes on the Brief (`gitlab`;
`self-managed` for GHES and GitLab CE, which render as one section whose
tables name each row's forge), `section_title` titles it, and `cadence`
(`nightly` or `weekly`) is how often the lane's scheduled jobs run; the
`nightly_*` and `nights` keys hold a weekly lane's scheduled runs too. What
follows says it of the GitLab lane; the GHES and GitLab CE lanes are the
same under their own tier and jobs (`forge_lane.LANES`). `runs[]` is the
lane's pull-request runs (`runs[].tier == "gitlab"` with a `pr`) **newest
first**, the last `RUNS_LISTED` (20), each `{build, job, pr, head_sha,
project, log_url, gcs_base, started, finished, duration_s, result, eval_verdict, green,
tasks{pass, fail, infra}}` (a row's build link is the Console browser for
`gcs_base`, else `log_url`, else Spyglass); `nights[]` the same shape for the lane's nightly
runs (`pr` null; `log_url` the periodic's Spyglass page, dead for a night that
records `gcs_base`, which the row links instead), `nightly_job` the
newest night's job else the default, `night_counts` over every night on
record (`green` is Prow's `SUCCESS`; `tasks` counts the
run's task rows by result); `running[]` the lane's `pending_builds` as
`{build, first_seen}`, only those first seen inside `RUNNING_MAX_AGE` (8 h,
the presubmit's ceiling plus upload time) of the reference time, as the Grid's
columns and the nightly's `running[]` (14 h 30 m from its start) are bounded; `counts` over every lane
pull-request run on record. `job` is the
name the newest lane pull-request run carries, else the default.
`nightly_jobs[]` is one `{job, nights[], night_counts}` per nightly, the
lane table's jobs first (each listed with no night yet) and then any other
job the lane's nights name; `nights[]` and `night_counts` above are over
all of them together. The Brief's sections are built from these documents;
the daily digest's one forge line (`forge_lane.digest_line`) reads the same
documents for each scheduled job's last result, over a night or a week by
the lane's cadence. The lanes' runs are in no gate
number, no case history and no digest count.

`trend` is `null` in the published `brief.json` (every page polls that
file every minute and only the Trend page reads the block, which grows a
night's records every night); the block is inlined into `trend.html` and
published beside `brief.json` as **`trend.json`**, which the Trend page
polls. It is `trend.py`'s block from `store.json` (below), the evidence
store's read: `{source, read_at, error, window_days, lead_days, max_objects,
truncated{case: n}, partial, warnings[], records, metrics[], default_metric,
spread_nights, bar{rate, min_runs}, keys{}, nights[], cases{}, domains{},
latency{}, next}`.
Without a `--store` every field is empty or `null` and the page says the
store was not read; `error` set means the last read failed or was not
attempted and the rest is the read before it. The page draws the
`window_days` before `read_at`; the `lead_days` before that were read too
(store.py) and their records feed the first drawn nights' windows and
spreads and appear nowhere else (not as points, nights, key changes or in
`records`). `keys{}` maps a key id
(`<setup_id>/<judge_model>/<scoring_version>-f<fleet>-v<verifiers>`, with
`-<mode>` appended for a mode other than today) to its components (`mode`
only when it is not today). `nights[]` is every night inside the drawn window the
store holds a record for, oldest first, `{id, at, build, commit, started, log_url, cases}` — `id` is
`build:<prow build id>` from the object name (or `at:<recorded_at>` for a
record without one; the records of a split night's builds share the
build `nightly.nights[]` files that night by; a build that `data.json`'s
nightly runs lack, as after a refresh that swept a bounded span or while a
part is not collected yet, is grouped with the builds of its night date
that started within 15 minutes (`NIGHT_START_SPREAD` in `trend.py`) of the
first of them, each start read from the build id and used only when a
record of the build is stamped at or after it and within 14 h 30 m
(`RUNNING_MAX_AGE` in `nightly.py`) of it, and shares the build of the nearest start in the group that
`data.json` files, else the first of the group to start, so a re-run
started past those 15 minutes begins a night of its own), `started` and `log_url` the collector's when that
build is a nightly run in `data.json` (`null` otherwise); the page dates
every night by `at`, the stamp its points and markers are placed by, and
uses `build` only for the link to the report. `cases{}` is per case `{domain, points[],
key_changes[], record}` (a case recorded in the lead-in only is absent):
`points[]` oldest first, one per record inside the drawn window, `{night,
at, build, commit, key, runs, passes, blocked, infra, judged{metric:
{mean, n, spread{low, high, nights}}}, window{runs, passes, lines, full,
cut}}` — `window` is what computed admission reads at that night (the
newest whole records at the same key pooled to `bar.min_runs`; `full` when
reached; `cut` when the pool is short while `store.json`'s `older` shows
objects at that key the read left behind, older than the span or trimmed
by the cap, so the store holds records that admission pools and this read
did not reach) and `spread` the range of the case's nightly means
over the last `spread_nights` at the same key (`nights` 1 is no spread);
`key_changes[]` is `{night, at, from, to, changed[]}` for every record
inside the drawn window whose key differs from the one before; `record` is
`{state, key, runs, passes, lines, rate, bar, as_of}` with `state` in
`would-admit|would-demote|collecting|cut`, the newest window against the
bar (`cut`: the window is not knowable from this read). `domains{}` is per domain `{cases[],
points[], key_changes[]}` with `points[]` the cases pooled per night
`{night, at, runs, passes, cases, keys[], judged{metric: {mean, n, low,
high, cases}}}` (`mean` weighted by `n`, `low`/`high` the range of the
cases' means). Only nightly records exist in the store (a pull request's
run never writes it), so nothing here is a presubmit's.

Everything above is the today-mode series: records whose key has no `mode`,
or `mode: today`. `next` is the same `{records, metrics, default_metric,
keys{}, nights[], cases{}, domains{}}` built from the records whose key has
`mode: next` (the main nightly's), or `null` when the store holds none;
a key in any other mode is in neither. The page draws the next series, and
the today series when its link carries `mode=today` or the store holds no
next-mode record; it offers a chip for each when both hold records.

`latency{}` is the one part of the block not read from the store, which
carries no timing: it is from `data.json`'s nightly runs inside the same
drawn window (empty without a `--store`, like the rest), each night filed
as `nightly.filed_nights` files it, from its own parts
only (a case two parts recorded counts as the first in `parts[]` order
recorded it; a main re-run night does not borrow its date's other parts,
so their reps count once). The page draws a scope's points under its card, and `all[]`
above the domain cards on the all-domains view, each row with its own
latency table. `{target_s, pct{turn1, agent}, nights[], all[], domains{domain:
points[]}, cases{case: points[]}}`: `target_s` is the advisory chat-turn
target (p95, nothing gates on it) and `pct` each series' slow percentile
(`turn1` 95, the target's `TURN1_TARGET_PCT`; `agent` 90, `SLOW_PCT`), as
`nightly.py` has them; `nights[]` is `{id, at, build}`
oldest first, `id` the same `build:<main part's build>` as the store's
`nights[].id`, `at` that night's `at` when the store holds it in either series, else the
newest finish (or start) of its parts. Each scope (`all[]` every case,
`domains{}` a domain's cases, `cases{}` one case) has one point per night
it recorded a repetition, oldest first: `{night, at, n_turn1, turn1_p50_s,
turn1_p95_s, n_agent, agent_p50_s, agent_p90_s}`, the nearest-rank p50 and
`pct` percentile of `turn1_s` and `agent_s` over the scope's reps
whose `result` is not `infra`, and `n_*` how many such reps carry each. A
night the scope ran with no timed rep that counts (none timed, or every
timed rep `infra`) has `n_*` 0 and `null` percentiles, which the page draws
as a gap.

### `store.json` (written by `store.py`, read by `render.py --store`)

The evidence store (`docs/designs/eval-scorer.md`, "What is stored")
as one document: `{schema_version, source, read_at, window_days,
lead_days, max_objects, listed, fetched, truncated{case: n}, older{case:
{key: n}}, partial, warnings[], error, records[]}`. `records[]` is every object read inside the last
`window_days` plus `lead_days` (90 and 14: the page draws the window and
pools the lead-in into its first nights) and under `max_objects` per case per key
(`EVAL_BASELINE_MAX_OBJECTS`, 200, the gate's own cap), each the JSON line
as written — `{case, recorded_at, commit, key{setup_id, scoring_version,
judge_model, fleet, verifiers}, runs, passes, blocked?, infra?, judged?}` —
plus `object` (its URL) and `build` (the Prow build id from the object
name, `null` when the name carries none). `truncated` says per case how
many older objects the cap left out, and `older` per case and version key
how many objects the listing showed and the read left behind, older than
the span or trimmed by the cap, which is how the Trend page tells a short
window it cannot see the bottom of (`cut`) from one that is genuinely
short. `older`'s case and key are the directories the writer filed them
under (`evidence_store._key_segments`: each component sanitised, `unkeyed`
for a record without a key, `""` for an object filed directly under its
case), not the record's own spelling; `trend.py` maps a record's key to
that path the same way before the lookup. `partial` is `null`, or
`{fetched, remaining}` when the read stopped at its deadline
(`--deadline-s`) between waves of fetches with objects left for the next
tick, which finds them absent from its `--prior` and reads them first;
`warnings[]` names each line that
would not parse and each object the read could not fetch (failed, or gone
since the listing), in gcloud's words (skipped, never fatal); `error` is set when the read did
not happen — the listing failed, or the workflow called `--fail-with` for a
read its `timeout` killed or its wall clock could not fit — and the
document is the prior read written back with the reason. The reader lists
the prefix once and fetches only the objects the prior `store.json`
(`--prior`, the copy `render.py` published beside `data.json`) does not
hold: objects are immutable and the store append-only, so a record once
read is final.

### `health.json` and `health-history.jsonl` (optional inputs)

`health.json` is the CI health adjudicator's verdict, published beside
`data.json` (nothing in this directory writes it); the fields read are
`state` (`GREEN|DEGRADED|OUTAGE`), `condition`
(`shared_break|storm|setup_deaths|lost_pods|fixture_drift|pool_drift|delegation_ceiling|forge_outage|deadline_kill`), `since`, `cause`, `advice`,
`failing_cases`, `tracking_issues`, `incident`, `recovering`, `stale`,
`slow`, `near_deadline`, `pool`, `generated_at`, `tick`. A `tracking_issues`
entry is `#N` for an issue of this repository (one `case-notes.yaml` names,
or one the bot filed here) and the full URL of one the bot filed or adopted
in the issues repository; `issues_repo` names that repository
(`ghcli.DEFAULT_REPO`, `KUBE_AGENTS_ISSUES_REPO` when set) and is
informational: the pages read nothing from it, a reference carries its own
repository. Any other state, or an unreadable file, means no
verdict: the Brief says no verdict is published and shows the last 24
hours in numbers and the runs, the PR view classifies from the runs alone
and shows no gate banner. Only a `GREEN` verdict reads as healthy. For
`storm` the `incident` also carries `causes`, the repetitions' own words for
how they died with counts (`[[words, n], …]`, every phrasing, commonest first,
scrubbed and cut as the periodics' quoted log line is), which the Chat
sentence names short. For
`lost_pods` the `incident` also carries `nodes` (`{node name: runs lost on
it}`) and `event` (`true` when the loss counts as a build-cluster event);
the pages give it the same 2-hour lead on the Brief's window as a storm and
a run-page banner of its own, and otherwise show the generic degraded
headline. For `delegation_ceiling` (15+ repetitions across 3+ PRs in 2 hours
ended at the harness's delegation wait with the worker still running, #1874)
the `incident` also carries `reps`, and the pages give it the storm's 2-hour
lead, a Brief headline and a run-page banner of its own. `deadline_kill` (3+ runs on 2+ PRs in 2 hours that concluded `FAILURE`
with `eval_verdict` `null` after running to the job's 360-minute deadline,
#1894) is an OUTAGE with the storm's incident keys plus `first_kill` — the
outage's first kill, kept across ticks while `window_start` slides with the
rule's 2-hour window, for the surfaces that date the whole episode; the pages
give it a Brief headline and a run-page banner of its own. `issue` (`{number, url}`) may carry `condition`, the one it was
filed for. `fixture_drift` (the hourly seeded-fleet scan found a fixture
role out of its designed state; docs/ci-health.md, "The seeded-fleet scan")
carries `roles`, `projects` and `drift` in its `incident` and a
`fixture_state` block beside `metrics`; the pages show it as the generic
degraded headline, and `fixture-state.json` beside `health.json` is the
scan's own document, which no page reads. `pool_drift` (the hourly pool-state
scan found a pool project no longer shaped as the verifier requires;
docs/ci-health.md, "The pool-state scan") is the same shape: `roles` are the
verifier's finding ids, `incident` also carries `repairs` (`{project: {finding:
command}}`), and the `pool_state` block beside `fixture_state` summarises the
scan; `pool-state.json` is its document, which no page reads: `scope` (`pool` for the hourly job's whole mapping, `selected` for a hand run's `--projects`, on both scan documents; the health rule reads a project absent from a `pool` document as retired from the mapping and one absent from a `selected` document as not read), then per project, per check, `state`, `detail`, and for a healthy or drifted check `unread`, the reads the verifier could not make, which is what keeps a check out of the incident's `reads` exit. Both blocks also carry `unread_units`, how many roles or checks were not read in full on projects that were checked (not checked, or read in part with the rest refused), which the pool digest line reports instead of calling the pool clean; both also carry `absent_units` and `absent_projects`, meaningful on the fleet block only: the fixtures the stack has not planted (a rollout the next reconcile finishes), which the fleet digest line says apart from the reads that failed. Both scan
incidents carry `reads` (`{project: [what a later scan must read again]}`). `slow` is `null` or, on a `GREEN` tick, the slow-gate note
(`{since, runs, min_s, median_s, max_s, baseline_days, baseline_runs,
baseline_p50_s, baseline_p90_s, infra_reps}`, `docs/ci-health.md`, "A slow
gate"); the pages read `since`, `runs`, `median_s`, `baseline_p50_s` and
`baseline_days` for the one sentence the Brief's healthy headline adds while
it is set. `near_deadline` is `null` or, on a `GREEN` tick, the near-deadline note
(`{since, runs, max_s, max_build, deadline_s, headroom_s, kills, max_killed}`, `docs/ci-health.md`, "Close to the
deadline").

`pool` is `null` or the pool-pressure note (`docs/ci-health.md`, "A backed-up
pool"): `{since, verdict, breach_seen, measured_at}` always, plus `{day,
window_hours, p50_s, p95_s, waiting_longest_s, waiting_now, waiting_since, over_threshold,
threshold_p50_s, threshold_p95_s, free, total, lease_failures, lease_failures_hours,
no_build_id, cause, max_concurrency, breached_days, worst_s, waiting}` when
`verdict` is `BREACH` or `UNMEASURED`. `breached_days` are the periodic's ISO days
that breached, `worst_s` the longest wait among them (the window's when none is a
day's), and `waiting` the live queue count (`null` when Deck was not read); the
cap message quotes `waiting` while the queue is live and the other two when it
is not. `lease_failures` is how many runs Boskos
refused a project in the periodic's recent window of `lease_failures_hours`
hours, and `no_build_id` how many projects are leased under an owner that is
neither a Prow run nor a known job's fixed owner; `lease_failures` and
`no_build_id` are `null` under these names from an
artifact written before the
periodic reported them. `waiting_longest_s` is how long the
longest run has been waiting for a project right now, `0` for an empty queue
and `null` when Deck was not read; `over_threshold` is the count already past
the p95 limit. `waiting_now` is whether that wait is past the p50 limit — a
live backlog — and `null` when Deck was unread or no limit was given. A verdict
lasts a week, so every present-tense reader asks it: the alert is withheld on
`false` unless `lease_failures` is non-zero, `CONTROL_PLANE` drops its
diagnosis on `null`, `CONCURRENCY_CAP` goes past tense on either and says
nothing waits only on `false`, and the digest and Brief go past tense on either. `waiting_since` dates the backlog from its
oldest queued run, and is `null` when there is none; the Brief's present-tense
sentence prefers it to `since`, which can be days older.
`breach_seen` says whether the open episode has ever measured a breach, and
`since` is the episode's start except that a `BREACH` does not inherit one from
a stretch that only ever said the queue could not be read. `metrics` carries
both across a tick that read no artifact, as `pool_since` and
`pool_breach_seen`. The two
figures are never the seven-day window's — the periodic breaches on a day's row,
on runs queued past p95 right now, or on a run refused a project in its recent
window, and the seven-day window sits back inside its own limit after one bad
day. Exactly one of `window_hours` and `day` says which
stretch they cover: the periodic's recent window when it had the runs to judge
it and went over a limit, the worst breached day otherwise. A verdict lasts a
week, so the recent window comes first — a Thursday incident evidenced by
Monday reads as a contradiction — but a compliant stretch is the same
contradiction, only newer. Both are `null` when only the live queue or only a
refusal breached; `over_threshold` counts the queued runs and `lease_failures`
the refused ones. A `STALE` verdict carries no numbers: the
periodic stopped publishing, and the last reading is not evidence about now.
Unlike `slow` it is set in every state, and the pages read `verdict`, `since`,
`measured_at`, `day`, `window_hours`, `p50_s`, `p95_s`, `waiting_now`,
`waiting_since`, `over_threshold`, `threshold_p50_s`, `threshold_p95_s`,
`lease_failures` and `lease_failures_hours` for one sentence on the Brief's
healthy headline and on the last-24-hours view.
`metrics.queue_wait_p50_s` is the same job's median wait over the last day, or
`null`; it is not derived from the runs. `metrics.queue_wait_read` says whether
the artifact was there at all. Nothing else answers that: `pool` is `null` for a
healthy pool and for a failed fetch alike, and `queue_wait_p50_s` is `null` on a
day with no runs. The poster needs the difference — going blind must not read as
the episode ending. `metrics.pool_since` is the open episode's start, held
across the ticks that read no artifact and so write no `pool`, and `null` once
a tick reads one and writes none, which is the episode ending.

A held scan condition (`fixture_drift` or `pool_drift` whose scan is stale,
blind, or still shows the drift) keeps its `condition` and `incident` while a
scan condition ranking at or below it (`pool_drift` below `fixture_drift`, or
its own on other units that do not cover the held ones) is assessed at the same
severity; `fixture_drift` over a held `pool_drift`, a spread of the same drift,
and any run-based condition take over as before.

`periodics` is the watched Prow periodics' notes, by job name, one for each job
whose latest finished build failed (`verdict: FAILED`) or is older than the
job's stale window, or carries no readable finish time (`STALE`), or passed
while its GitLab sweep report names a token that is due, dead or unreadable
(`TOKEN`, the sweep only; its `detail` is those token lines, its `summary`
"the run passed; N token(s) to rotate", and its `absence`, `effect` and
`runbook` are the credential's words rather than the sweep's): `{job, label, verdict, since, build,
finished_at, result, stale_after_h, dry_run, detail[], summary, history_url,
place, absence, does, effect, runbook}`, plus on `FAILED`, each only when it
was read, `node` (the build pod's node), `last_event` (a Warning event's
reason) and `last_line` (the log line that says how the build died). `detail` (on `FAILED`, and the token lines on `TOKEN`)
is the report's lines, the projects capped at five (then `and N more`) and the
run's lines after the cap: for the reconcile the
projects it refused, failed or was interrupted in, each with its one next
step, then how many it did not reach and why, then (only for an `--all`
run whose `visited` reached `mapped` and whose every visited project carries
an allowlist verdict) the allowlist entries no plan needed, then the
run's own `error` line; for the sweep the projects whose sweep failed with GitHub's answer, then
the writes left for the next run under its budget, then the projects held and
released unswept after the run stopped, then why the run ended early or its
`error` line; either says when the report was not a JSON object.
`summary` (on `FAILED`, and "the run passed; N token(s) to rotate" on `TOKEN`) is one clause on what the run did ("failed in 11
of 11 project(s)", "3 applied, 9 unchanged"); `since` is carried from the
previous `health.json`;
`place`, `absence`, `does`, `effect` and `runbook` are the words and
the link the message is built from, from `WATCHED`. The reconcile's report,
`fleet-reconcile.json` from `hack/fleet_reconcile.py --report`, is
`{schema_version, mode, dry_run, commit, fleet_tree, build, job, workers,
budget_seconds, ceiling_seconds, main_ref, main_check_error, started_at,
finished_at, exit, exit_code, error, mapped, visited, outcomes{project:
{outcome, detail, started_at?, finished_at?, allowlist_unused[]?,
startup_fail_reset?, requirements_backfill?}}, summary}`
(`mapped` is how many projects the run set out to visit and `visited` how
many it held; a held project carries its times, and `allowlist_unused` only
when its plan was read; `startup_fail_reset` is `{result: reset|failed|skipped,
instance?, zone?, detail?}`, with the fixture refresh on and not on a dry run: the run resets
the VM after each project whose state it read, whatever the plan outcome; after a failed
state read it records `failed` and tries no reset; an interrupted project is not reset;
`requirements_backfill` is `{result: none_missing|added|planned|failed|skipped, added[]?,
missing[]?, detail?}`, on an `--all` run with the backfill on: what the run added of the required APIs and
platform GSA roles the project lacked (`planned` on a dry run, which adds nothing); `fleet_tree` is the hash `hack/fleet_reconcile.py` computes
over the stack's inputs (`docs/ci-pool-projects.md` §6.2 names them; reports
from before #2645 carry the git tree id of `bench/tf/fleet` instead);
`main_check_error` is set when the moved-check could
not read main; outcomes are applied, converged, unchanged, planned, busy,
refused, failed, interrupted, not_reached); the sweep's,
`pull-sweep.json` from `hack/ci_sweep_agent_pulls.py --report`, is
`{schema_version, mode, dry_run, started_at, finished_at, exit, exit_code,
error, ended_early, projects, closed, failed, unmapped[], skipped[],
left_for_next_run, outcomes{project: {closed, error}}}` (a project carries
its closes, its error, or both), `skipped` being the
projects held and released unswept after the run stopped on the burst limit,
and `left_for_next_run` the writes the budget deferred (a pull request left
unclosed counts its close and its delete, and its label when it carries
`audit:remediation`). `periodics_read` names the jobs a
reading arrived for this tick, whether or not they are noted; the poster clears
a told job on a reading that shows it clean, or when `periodics_superseded`
marks it recovered. That map is `{job: {build, recovery[, by]}}` for the jobs
whose latest failed build a later build of the job that supersedes them (the
daily, for the postsubmit reconcile) has dealt with: `recovery` true when the
daily passed having reached every project the failed build named, at the same
`fleet_tree` (a failed build's pre-input-hash git id against the daily's hash
is not compared; a project a whole pass no longer lists has left the pool and
counts; a failed build naming no project needs a whole pass), false when it
failed itself on a build that owes a hand step, so its own note is the current
story and nothing clears (a later failure the next run retries writes none of
its own unless a project persists, and silences nothing); `by`
is the daily run a recovery was decided on (`build`, `finished_at`,
`summary`, `passed`), what the clear cites; a later daily that failed
elsewhere but applied the projects at the same tree is a recovery too, cited
with `passed` false. A failed build whose report is absent or cut short is
never recovered, and a silence ends when a later daily passes without reaching
the projects, or fails without reaching them on a build that owes no hand step. The
entry is carried from the previous tick while `build` is still the job's
latest, unchanged on a tick blind to either job, so neither re-opens the
failure, and a silence becomes a recovery once a later run reaches the
projects.
`periodics` notes every watched job whose latest build failed or is stale,
less those superseded. `periodics_runs` is, per read
job, `{build, finished_at, passed, summary, dry_run}` of its latest finished build, what
the recovery message and the digest's reconcile run line say, plus
`tokens_current` for the sweep: true when its GitLab report was read and
names no token to rotate, false when it names one, null when the report was
not read. `periodics_streaks` is, per watched job, `{build,
projects{project: n}, runs}`: the last build counted, each project's
consecutive failed checks (dropped at zero; every count cleared by a clean
build) and the run's; a failed build is a note only once the run's count
reaches the job's threshold (two consecutive checks for the sweep, the first
failure for the validated-capabilities jobs and the replay lane, and for the reconciles
the first failure that owes a hand step, otherwise a project at `PERSISTENT_AFTER`
consecutive runs: [`ci-health.md`](../../docs/ci-health.md), "The watched
periodics"), and the poster treats a told job as recovered only
on a build that passed (`periodics_runs`) or, for the postsubmit reconcile, a
`periodics_superseded` recovery, not on a sub-threshold failure, and
a told `TOKEN` note only on a passed build whose `tokens_current` is true. `periodics_since` is each open note's start, kept
for a job across the ticks with no reading for it (which write no note for it)
and dropped once a tick with a reading for it writes no note
(`scripts/eval_dashboard/periodics.py` owns the notes).

`health-history.jsonl` is one JSON object per line, each the full
`health.json` document as published at that tick plus
`"tick": "<ISO 8601 UTC>"`, oldest first (the reader sorts anyway and
skips a malformed line). A run of non-GREEN ticks is one incident, from
its first tick's `since` to the first GREEN tick after it; that is what
the Brief's past-incident view and the PR view's "gate state at the time"
banner read. Absent, the pages show the current verdict only. Neither
file is copied into the out-dir: the adjudicator owns both.

## Fixtures

Every file under `testdata/`, `testdata_reps/`, `testdata_rc/`,
`testdata_nightly/`, `testdata_notevaluated/`, `testdata_store/`,
`testdata_health/` and `testdata_classify/` is synthetic
(`.agents/rules/public_surfaces.md`). Kept, because the parsers and
the tests read them: the line shapes the drivers print, the result and verdict
words (`PASSED`, `UNSTABLE`, `pass`/`fail`/`infra`/`blocked`, `GREEN`,
`NOT EVALUATED`), the harness's own fixed sentences, the pool project and
GitOps repository names, and the ordering of lines and repetitions. Synthetic:
every score (`OutcomeValidity`, `OutcomeScore`, `VerificationCorrectness`,
`ChecklistScore`, the store's judged means), every printed duration and agent
latency, every wall clock in the six log directories (ISO stamps and Prow
epochs sit one fixed offset from any real build, so a run's stamps keep
their spacing while no stamp matches a real one; the two snapshot
directories keep their timeline, as their paragraphs say), the build ids (`20900000000000000N0`
in the log directories; the snapshots' own numbering is in their
paragraphs), PR numbers (`101`, `102`, …), commit shas (`0101010…`-patterned), the case ids (`case-NN`, drawn by a
seeded permutation, not in the order of `bench/tasks/`), the setup and judge
(`setup-x` / `model-x`), the ledger App and installation (`1` / `2`), and the
grader reasons and report excerpts (`check-1: the required phrase is absent`).
`testdata_lostpod/` is described as it is.

`testdata/` holds three **synthetic** `pull-kube-agents-smoke-test` builds in
the single-repetition era's trimmed shape: the lease line, every
`Task ... Result:` line, and the final verdict where the build reached one,
with `started.json` / `finished.json` as Prow writes them:

| build               | why it is here                                       |
| ------------------- | ---------------------------------------------------- |
| 2090000000000000010 | PR 101 — deadline truncated the log, no verdict line |
| 2090000000000000020 | PR 102 — `RESOURCE_PREPARATION_FAILED` (infra) task  |
| 2090000000000000030 | PR 102 — full run, pass/fail mix, verdict line       |

These three are in the single-repetition shape, which is exactly why they
stay: they pin the omission semantics of `reps` (no grading lines, no key).
`testdata_reps/` holds three more **synthetic** builds in the repetition-era
shapes, covering both launch-marker formats and every rep verdict token the
parser knows (`pass`, `fail`, `infra`, `blocked`). The harness's own fixed
sentences (the `KUBE_AGENTS_INFRA_FAILURE` reason, the empty-trajectory
reason) are kept because the parser matches them; one grader reason is
padded past `REP_REASON_MAX_CHARS` to pin the cap:

| build               | why it is here                                  |
| ------------------- | ----------------------------------------------- |
| 2090000000000000040 | PR 103 — parallel fan-out, green, one infra rep |
| 2090000000000000050 | PR 104 — serial markers, aborted mid-task       |
| 2090000000000000060 | PR 105 — blocked/infra-heavy, >300-char reasons |

`testdata_lostpod/` holds two **real** builds of 2026-09-11 (#1478), the two
zero-task shapes the health adjudicator has to tell apart. `started.json` /
`finished.json` are verbatim; `podinfo.json` is trimmed to the pod's
metadata, node, phase, container states and events (the values are real);
PR 1446's build log keeps the clone header and the failing tail, and its
`clone-records.json` keeps every field the parser reads, with only the long
`git` transcripts in `output` cut short:

| build               | why it is here                                                                                                             |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| 2098383791838990336 | PR 1118 — node went NotReady 2h08m in; no build-log.txt; `has_build_log: false`                                            |
| 2098418565454499840 | PR 1446 — clone failed (merge conflict) in 0 s; log and `clone-records.json` present, last event `Started`, phase `Failed` |

`testdata_notevaluated/` holds one **synthetic** build for the not-evaluated
verdict (which landed on 2026-09-21): the `Task ... Result:` lines, the
`rep N:` grading lines, the final line and `artifacts/eval-verdict.json` are
in the shapes `bench-gate` and `hack/ci-eval-pr.sh` print for the state.

| build               | why it is here                                                                                                                   |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| 2090000000000000090 | one admitted case lost every repetition to infrastructure; final line says `NOT EVALUATED`; `artifacts/eval-verdict.json` agrees |

`testdata_rc/` holds one **synthetic** `post-kube-agents-eval-rc` build — the
release-candidate job, which is a postsubmit, so its `started.json` carries no
`pull` key and its log carries no PR number:

| build               | why it is here                                        |
| ------------------- | ----------------------------------------------------- |
| 2090000000000000070 | `staging_2609092307_0707070` — GREEN, no baseline yet |

Its log is in the shape the lane archives under
`https://oss.gprow.dev/view/gs/kube-agents-prow/logs/post-kube-agents-eval-rc/`,
the prefix it logged to before it moved to
`gs://kube-agents-evals-presubmit-logs/logs/post-kube-agents-eval-rc/` — either
prefix is where the job name the collector globs for is verifiable, since
nothing in this repository declares it (the job lives in
`GoogleCloudPlatform/oss-test-infra`). A wrong name degrades to an empty
`releases[]` rather than an error, so check the path before changing it.

It is the fixture for `releases[]`, and it keeps both banners the driver
prints: `resolve-rc-target.sh`'s `RELEASE CANDIDATE EVAL TARGET` near the top
and `ci-eval-rc.sh`'s `RELEASE CANDIDATE EVAL` at the end. A substring match
opens the parse on the first one, so the decoy stays in the fixture.

`testdata_nightly/` holds one **synthetic** nightly (`ci-kube-agents-eval-nightly`,
the periodic, so no `pull` key and `revision: main`) in the shape of a night
the 480m deadline ended: the lease, the fan-out start, the launch and
`finished` markers, the entrypoint's timeout and grace-period lines, the
profile table, and four grading blocks placed at each case's repetition-3
`finished` line the way `hack/ci-eval-pr.sh` prints them since it grades per
case, three of them after the SIGTERM, inside the grace period. The
`recorded` lines name the `setup-x`/`model-x` key, and the
`Eval ended before its verdict` line is the EXIT trap's cut-off report:

| build               | why it is here                                                                                                  |
| ------------------- | --------------------------------------------------------------------------------------------------------------- |
| 2090000000000000100 | nightly, deadline at 8h — four graded cases (one with an infra rep, one UNSTABLE), no verdict line, `truncated` |

`testdata_health/data.json.gz` is a **synthetic** `data.json` in the shape
`health.py --trim` produces (gzip-compressed, which `health.py --data` reads
by suffix): the runs that finished in [2026-09-01, 2026-09-09) in the
published copy of 2026-09-08, with their timestamps, durations, `result`
words, task order and `reps[].result` kept exactly — so the week's incident
timeline replays as it did — and everything that came out of a run's record
replaced: case ids are `case-NN` (the map the directories above use;
`case-36` to `case-38` are cases only these snapshots name), PR numbers
`201`, `202`, … (a pull request the log directories above already number
keeps that number, `105` to `108`), build ids `2091000000000000001`, … (the
one build shared with `testdata_reps/` keeps its `2090…` id;
`near-deadline` keeps its own `2100…` stand-ins), and each grader reason an
invented one-liner that keeps the phrase the adjudicator keys on (one of
three `check-NN: …` sentences behind the `VerificationCorrectness=` head; the
harness's and scorer's own fixed sentences — never ran, infra failure,
provisioning, ceiling, no scores map, no `results.json` — with no command
text; `checks errored rather than ran: […]` for a rung-2 block), cut at the
`trimmed.reason_chars` each file records. The fields are the ones the health adjudicator reads
(`build_id`, `pr`, `started`, `finished`, `result`, `duration_s`, `tier`
when the run carries one, the how-it-ended fields — `has_build_log`, the
`pod_*` trio, `merge_conflict`, `eval_verdict` — when the source had them,
and per task `name`, `result`, `reps[].result`, `reps[].reason` and
`reps[].case_spans` when present); its
`trimmed.source` says the file is synthetic. Six of its zero-task runs carry
`result: "failure"` in lowercase, as Prow wrote them on 2026-09-05 — the one
departure from the `result` vocabulary above seen in the wild, so consumers
compare it case-insensitively. `testdata_health/roster-history.json` is the
blocking roster per era over the same week in the same case ids, under
invented commit subjects (the real eras were the `BOOTSTRAP_ADMITTED` line of
`hack/ci-eval-pr.sh` then; `hack/eval/blocking-roster.txt` since 2026-09-15 —
`health.Roster.from_file` reads the file and `health.Roster.from_script_text`
the old line). Together they are the replay fixture
`scripts/test_eval_dashboard_health.py` asserts the week's incident timeline
against. `testdata_health/lost-pods-2026-09-11.json.gz` is the same treatment
of the published `data.json` for 2026-09-11 (#1478) — the day five build
nodes went NotReady — its twenty zero-task reds carrying `has_build_log` and
the `pod_*` trio as `collect.build_run` re-read them (`trim` keeps those
fields when the source has them; the node names are the build cluster's, as
in `testdata_lostpod/`); the same test file asserts it reads as `lost_pods`
and not as setup deaths. `testdata_health/slow-gate-2026-09-14.json.gz` is
the same for [2026-09-07 18:00Z, 2026-09-14 18:20Z) — the seven days the
slow-gate rule's baseline needs, ending on the afternoon every run was green
and three hours long (#1586); the test asserts the `slow` note from 18:00Z
that day and none over the 09-12/13 weekend.
`testdata_health/deadline-kills-2026-09-22.json.gz` is the same for
[2026-09-22 12:00Z, 2026-09-23 20:00Z) — 183 runs, 33 of them killed at the
deadline with `eval_verdict: null` (#1880, #1894); the test asserts the
`deadline_kill` OUTAGE from the third kill and a lull reading as recovering.
`testdata_health/near-deadline-2026-09-17.json.gz` is a synthetic scenario
modeling the timeline of [2026-09-17 04:00Z, 2026-09-17 16:30Z), with one
run after it — four runs concluding on the afternoon a 356-minute run finished with the gate staying
GREEN (#2873), in the same case ids and PR numbering; the test asserts the
`near_deadline` note from 16:00Z that day and none at 04:00Z.

`testdata_store/` holds four **synthetic** objects in the evidence store's
own layout under an `evidence/` root — the case, the setup (`setup-x`), the
judge (`model-x`), the `<scoring>-f<fleet>-v<verifiers>` directory and the
`<stamp>-<build>.jsonl` name — one record per object, all from one night
(build 2090000000000000080, commit `08080808`):

| case      | why it is here                                          |
| --------- | ------------------------------------------------------- |
| `case-24` | 3/3, `ToolInvocation` 0.53: a clean night               |
| `case-23` | 2/3: a partial night with judged means below 1          |
| `case-19` | 3/3 with `OutcomeValidity` 0.87: a pass that is not 1.0 |
| `case-31` | 3/3, `OutcomeValidity` 0.73                             |

`scripts/test_eval_dashboard_store.py` serves them through a fake `gcloud`
(`ls` of the tree, `cat` of the files) and pins the parse, the window, the
per-key cap and the incremental read; `scripts/test_eval_dashboard_trend.py`
derives the trend from them and renders the page.

`testdata_classify/incidents.json.gz` is the same **synthetic** treatment of
a published `data.json`'s runs for two windows of the week of 2026-09-01 (PR
#218's last runs on 09-04/05; the crashloop outage of 09-07/08 with PR #206's
15-case red inside it), trimmed to the fields `classify.py` reads, for
`test_eval_dashboard_classify.py` and the page tests — plus one **derived**
run, build 2091000000000000609, the `testdata_notevaluated/` build's shape
re-dated into the outage window so the not-evaluated verdict is classified
and rendered beside the week; its `trimmed.derived` note says so.
