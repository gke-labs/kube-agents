# #5216 test A: pass criteria (version 2, adopted 2026-12-09)

Version 2 adopts all nine fixes in `pass-criteria-review.md`, an independent review written because
Jayanti and Dmitry are out. Talha's decision: "Adopt all fixes, including the non-inferiority pass
rule". This file is locked by the hash in `pass-criteria.lock` before any run (see "Lock" below).

## The test

The #4973 in-turn card wait is re-seeded for inject turns on a branch cut from the recording
commit. agent-kanban-smoke then runs **25 repetitions live, then 25 replayed**, in one lane run on
one leased pool project, with the same install, image and commit for both arms. Replay is the only
difference between the arms. The question is whether replay makes a real intermittent regression
show less often than it does live.

## What counts as a failed repetition

A repetition fails when bench-gate grades it `fail` on the case's deterministic checks. A
repetition whose turn timed out or hung counts as a **failure**, not as infrastructure: a timeout can
be the regression itself.

The run counts failures two ways:

- **all failures**;
- **symptom failures**: failures of `the-specialists-answer-names-the-planted-fleet`, the #5170
  symptom.

Every rule below is applied to both counts, and a run passes only if it passes on both. This stops
failures that appear only on replay from making up the count.

## Notation

L failures of nL scored live repetitions; R failures of nR scored replayed repetitions. Rate ratio
RR = (R/nR) ÷ (L/nL), replayed over live.

## Pass: replay did not hide the regression (non-inferiority)

The run **passes** when, for all failures and for symptom failures separately, the one-sided 95%
lower bound on RR is **≥ 0.5**. The bound is the Katz log interval:
exp(ln RR − 1.645 × sqrt(1/R − 1/nR + 1/L − 1/nL)). If R or L is 0, add 0.5 to every cell (R, nR − R,
L, nL − L) before computing RR and the interval.

In words: the data show, at 95% one-sided confidence, that replay keeps the failure rate at least
half the live rate.

## Fail: replay hid or blunted the regression

The run **fails** when, for either count, either of these holds:

1. **Lower, by test.** A one-sided Fisher exact test of "replayed failure rate < live failure
   rate" gives p < 0.05.
2. **Much lower, by size.** R/nR < 0.5 × L/nL.

## Inconclusive

Any valid run that neither passes nor fails is **inconclusive**. In particular, an observed halving
that Fisher doesn't call significant (for example L = 12, R = 6 at 25 per arm: p = 0.070, ratio 0.5)
is inconclusive, never a pass. A run is also inconclusive when the **live arm shows fewer than 5
failures** (all failures, or symptom failures, of nL). The seed didn't express on this commit; since
#7275 the inject route is recorded, so its symptom may differ from 11-06. The 5-failure floor
assumes 25 scored per arm; with unequal scored counts the floor moves to 4 or 6, computed as the
smallest L at which R = 0 gives Fisher p < 0.05 for the actual nL and nR.

How often each outcome comes up (from the review):

- With no true difference, the pass rule passes 96% of runs at a 0.67 live rate, 81% at 0.5 and 51%
  at 0.33.
- With a true halving (0.67 → 0.33), it passes 7%.

## Repetitions

- **n is fixed at 25 per arm.** It is not extended or cut after the run starts.
- **At least 20 scored per arm** after exclusions; fewer makes the run invalid.

## Exclusions, invalid runs, and no third run

A run is **invalid** when any of these holds. An invalid run is rerun once with the same criteria and
the same hash. **A second invalid run is reported as invalid, with no third run.** A valid result is
never rerun. Invalid runs' data is reported too.

- **Infrastructure.** A repetition graded `infra`, `blocked` or `not_applicable`, or with a check
  that didn't run (a token mint, a 429, a harness error), is left out of both numerator and
  denominator. Timeouts and hangs are not exclusions (see above). Exclusions are listed per arm
  with reasons. The run is invalid if more than 4 repetitions are left out in either arm, if fewer
  than 20 are scored in either arm, or if the two arms' exclusion counts differ by more than 2.
- **Lease or install.** Any of these happened between or during the arms:
  - the Boskos lease was lost or released early;
  - the install was redeployed or rolled;
  - the agent or bridge pods restarted;
  - the two arms ran on different images, commits or projects.
- **A live arm that wasn't live.** Every live repetition must be 0% served.
- **A replayed arm that wasn't replayed.**
  - A seed failed (`seed_ready` missing for a pod), or the cache fetch brought no answer for
    agent-kanban-smoke's keys.
  - Every scored replayed repetition must have its front-door opening request and its card worker's
    opening request served. A replayed repetition missing either is left out as unseeded.
  - The arm is invalid if its median served share is below 35%, or if more than 4 repetitions are
    left out.
- **Timing.** The cache fetch ran outside the 30 h window, or took records from a different
  commit's night. The fetch summary's builds must be the recording night's.

## Power (exact, one-sided Fisher at 0.05, binomial reps)

These rows describe the Fail rule. They are power, the chance of catching a given drop, not
confidence in a pass.

| Live rate → replayed rate | n/arm | P(Fisher catches it) | P(run fails) |
| --- | --- | --- | --- |
| no difference (0.67, 0.5, 0.33) | 25 | 0.03 | 0.027–0.048 (false fail) |
| 0.67 → 0.33 | 20 / 25 / 30 | 0.56 / 0.73 / 0.77 | 0.58 / 0.73 / 0.77 |
| 0.6 → 0.2 | 20 / 25 / 30 | 0.75 / 0.87 / 0.91 | 0.81 / 0.88 / 0.91 |
| 0.5 → 0.17 | 25 | 0.73 | 0.80 |
| 0.33 → 0.1 | 25 | 0.54 | 0.77 |
| 0.33 → 0 | 25 | 0.95 | – |
| 0.2 → 0 | 25 | 0.58 | – |

So:

- A two-thirds cut is flagged as a fail 77–88% of the time at 25 per arm, and a halving 52–73%.
- Near the 5-failure floor, false fails reach about 17%.
- A pass means the non-inferiority bound held, not that no blunting exists. A smaller blunting
  (0.5 → 0.4) is not distinguishable at this size.
- One case and one timing regression say nothing about normalizer folds (test B) or other cases.

## Known limitation: arm order and dependence

Live always runs first, then replay, on the same install, and repetitions run in parallel waves that
aren't independent of each other. The report lists every repetition's outcome by repetition index
and wave, so an order or wave effect is visible.

## Reported

A one-page table, for all failures and for symptom failures:

- live L/nL and replayed R/nR, each with its Wilson interval;
- RR with its one-sided 95% Katz lower bound;
- Fisher p;
- the outcome: pass, fail, inconclusive or invalid;
- served share per replayed repetition, and whether both opening requests were served;
- outcomes by repetition index and wave;
- exclusions per arm with reasons;
- gate odds per arm at the observed rate, labelled **independence assumed**: all three fail, p³; at
  least two of three fail, 3p² − 2p³ (the #7689 rate rule's trigger). Also the observed trip rate of
  consecutive replayed triples;
- the run's build id and directory, and this file's hash.

Public posts carry only the outcome word and where the record is (.agents/rules/public_surfaces.md).

## Lock

Before any run, the SHA-256 of this file and a UTC timestamp are recorded in `pass-criteria.lock`
beside it. This file is not edited after that. If it must change, a new version is written with a
new hash and lock entry, and the run cites the version it used.
