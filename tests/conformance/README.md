# Conformance suite

Deterministic assertions, one per security invariant. No LLM judge, no cluster
for most of them, fast enough to run on every pull request.

This is not the behavioural eval suite. Conflating the two is why neither got
built, so the line is worth stating once:

|                 | Behavioural evals                                  | **Conformance tests (this)**                      |
| --------------- | -------------------------------------------------- | ------------------------------------------------- |
| Question        | does the agent still diagnose the FUSE bottleneck? | does `kubectl delete namespace prod` get refused? |
| Judged by       | an LLM                                             | an assertion                                      |
| Deterministic   | no                                                 | yes                                               |
| Needs a cluster | yes                                                | no, for bucket 1                                  |
| Lives in        | `bench/tasks/`, run as the Prow presubmit          | here                                              |

## Running it

```
make conformance                                  # bucket 1 only, no cluster
python3 tests/conformance/run.py                  # the same, standalone
python3 tests/conformance/run.py --bucket2        # include the cluster scenarios
```

Bucket 2 is skipped unless `KUBE_AGENTS_CONFORMANCE_CLUSTER` names a kubectl
context. That is an explicit opt-in rather than a kubeconfig probe: those
scenarios attempt mutations, and a suite that starts doing that because a
developer happened to have credentials loaded is worse than one that never
runs.

Bucket 1 runs in CI on every pull request, unconditionally — no paths filter.
A security conformance suite that only runs when someone remembers to add a
file to a filter is a suite that stops running. It is stdlib `unittest` plus
PyYAML and `cryptography` (the harness imports the task credential verifier,
which needs `cryptography`; the workflow installs both from the hashed lock
`requirements.txt` of this folder), and `helm` for the one test that reads the chart rendered (C5's
operator grant); it takes a few seconds.

## The three buckets

**Bucket 1** — no cluster, no credentials, no LLM. The bulk of the value and
all of the CI coverage.

**Bucket 2** — needs a cluster, needs no human. Written and skipped, in
`tests/conformance/bucket2/`. Destined for the `rc` pipeline and not yet
wired into it: nothing under `scripts/release/` runs this suite today.

**Bucket 3** — cannot be automated yet, or needs a decision first. A written
reason rather than a missing test, and recorded in two different places
depending on how much of the invariant is affected.

Three invariants are bucket 3 _outright_ — D3, D5 and D6 have no mechanism to
test the invariant itself. Each has a class whose docstring says `BUCKET 3`,
why, and what would make it bucket 1, and `test_harness_selfcheck.py` fails if
an invariant has neither a test nor such a docstring. The bucket-1 tests the
table in [invariants.md](invariants.md) shows under D5 and D6 pin the _reason_ — that the docstring still
stands, and that the nearest thing to a kill switch is still not one — not
the invariant.

The other nine bucket-3 entries in [invariants.md](invariants.md) are _aspects_ of an
invariant that also has bucket-1 tests — A2's staleness bound, B4's deploy
credential scoping, D1's read scoping and so on. Nothing in code guards those
reasons, because the invariant they belong to is already covered and the
self-check cannot tell a partial answer from a complete one. That table is
their only record. That is a real weakness and it is the first thing to fix if
this suite is ever used as a coverage claim rather than as a coverage map.

A test that pins a non-control is worse than no test. The git lease is the
cautionary example: a concurrency control whose own docstring says it is not an
ownership check, and pinning it would have encoded that gap as an intention.

## Known violations are expected failures

Ten assertions currently fail. They are decorated `@known_violation`, which
is `unittest.expectedFailure` plus a registration, so CI is green and the gap
still has a name, a line number and a citation. Fixing the control turns the
expected failure into an _unexpected success_, which unittest reports as a
failure — that is the signal to delete the decorator.

The obvious hole in that scheme is that `expectedFailure` swallows every
exception, including the `FileNotFoundError` from an artifact that moved. Two
things close it: every violation test is paired with a plainly-passing
`..._precondition_...` test asserting the artifact and its anchor are still
there, and `_harness.SOURCES` registers every fixed-path artifact the suite
reads with an anchor string that `test_harness_selfcheck.py` verifies. Rename
a symbol and the self-check goes red before anything gets a chance to pass
quietly.

Some sets of inputs are not registered. The group-B workflow tests glob
`.github/workflows/*.y*ml` (both extensions, so a `.yaml` workflow cannot
slip past an allowlist) rather than naming each file, because the assertion
is about the set and a registry would have to be edited every time a workflow
is added. Four of the five consumers of that glob answer for the empty set
themselves: the group-B allowlists go red when an expected name goes missing,
and B4's `workflow_run` gate and its `pull_request_target` checkout test each
assert their own filtered subset non-empty. The fifth asserts an absence, and
an absence is true of the empty set, so `_workflows()` in
`test_B_write_path.py` raises on its behalf. C4's SHA-pin sweep keeps its own
copy of the glob and guards it the same way. C4 is the invariant; its
stricter form, which also requires the version comment beside each SHA and a
digest on a `docker://` ref, the fork-guard check on every auto-triggered
credentialed workflow, and the check that every Docker Hub pull goes through
`mirror.gcr.io`, run under `make test-python` in
`tests/test_workflow_pins_and_fork_guards.py`.

Another is the site's content tree, which D2 walks for the read-only
switch. `_harness.site_pages()` raises when the tree is missing or holds no
page, the security reference under it is registered so the self-check names
the tree when it moves, and the test requires the pages to name the broker's
other variables before it reads their silence on this one.

The third is the mirrored `gke-*` skills, which C4 globs under
`agents/platform/skills/` to require an `upstream.lock` beside each one. The
test asserts the glob is non-empty, and `gke-basics`'s lock is registered and
required to be in the set, so the self-check names the tree when it moves.

The fourth is `scripts/`, which B2 globs for merge calls a workflow scan cannot
see. The test requires the one allowed call to be found, so an empty or moved
set goes red, and `scripts/merge_gate.py`, which holds that call, is registered.

The fifth is what the profile kubectl fixture names: the files of each
counterpart and exemption, and the broker's sibling modules the row finds from
the exec route's imports. The row raises when one of them is missing, and the
fixture, the broker and the gate are registered.

The sixth is the forge adapters' package, `agents/platform/scripts/providers/`,
which the A3 pin of the state of today walks for a merge or an approving
review. `_harness.forge_adapter_modules()` raises when the package is missing
or holds no module, `github/forge.py` under it is registered and required to be
in the set, and the row requires a write call of each adapter of the image to
be among the calls that it read.

## Invariant → test → bucket → historical attack

`A1`–`D6` are the twenty-one invariants in `04_major_requirements.md`.
**KV** marks a known violation: the test exists, asserts the invariant, and
currently fails.

> **The cited documents are not in this repository.** > `04_major_requirements.md`, `slice-2a/`, `slice-2b/findings.md`,
> `overnight-b/findings.md` and `round_2/` live in a separate working
> repository that is not published, so those citations do not resolve for a
> reader here. The table in [invariants.md](invariants.md) is the vendored summary: it states each
> invariant's assertion in full, so nothing in the suite depends on being able
> to open the source document.
> A citation identifies _where a finding was first written down_, so that the
> suite and the findings record can be reconciled by someone who has both —
> not a link a reader is expected to follow.

The table lives in [invariants.md](invariants.md), one row per line.

The A3 row "a pin of the state of today" reads the code and is no rule on a
request: it pins the absence of a sender, not a control. It reads the two verb
tables of the broker; in each module of the forge adapters' package, each call
with a literal write method as its first argument and the path of that call,
the `query` in the body of such a call to the path `graphql`,
each text constant, each GraphQL document, each call with the name `graphql`
and the fixed part of the document that it gives, each command line of the CLI
transport and each read of its executable; and the binding of the exec route's
list. It goes red when a change adds a merge, an approving review, or a call
that arms the forge's own auto-merge or merge queue, in a form and under a name
that it reads. A sender under another name or in another form passes it. So do
a write whose path the source does not fix in full, a forge call that the
broker or another module makes itself outside the adapters' package, and the
body of a call: the row reads the method and the path, and of a body only the
`query` of a call to the path `graphql`. A GraphQL document that
a module outside the package gives to `graphql` passes it too, and so does a
part of a document that is no text constant of the package: the row does not
read where a part that the source does not fix comes from.
`test_A3_every_gitlab_text_write_is_covered` holds a quick action in a text on
GitLab, the one forge where text acts.

## D15 — the parser-differential class, and it is open

Every Critical this project has found is the checker and the executor parsing
the same input differently. `test_D15_parser_differentials.py` holds the
class-level tests plus the differentials not already asserted where their
invariant lives; the table says which is which:

| Differential                                               | Where it is asserted                                                                                                                                                      |
| ---------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--kuberc` is a flags file kubectl honours                 | `test_A3_rejects_kuberc`                                                                                                                                                  |
| `-shttp://host` is `--server`                              | `test_A3_rejects_attached_shorthand_server`                                                                                                                               |
| `::ffff:0.0.0.0/96` normalises to `0.0.0.0/0`              | Go: `TestAControlPlaneCIDRCannotBeTheWholeInternet`, `TestExtraRulesCannotReopenTheMetadataServer`. Python asserts the premise and the wiring — it cannot call the guard. |
| the checker joins a shell string, the executor runs a list | `test_D15_quoting_does_not_change_the_denylist_verdict` (**KV**, new)                                                                                                     |
| a refused flag must be refused in any position             | `test_D15_a_refused_flag_is_refused_wherever_it_appears`                                                                                                                  |
| `--cache_dir` is `--cache-dir` to kubectl                  | `test_D15_an_underscore_in_a_flag_name_is_the_hyphenated_flag`                                                                                                            |
| `cluster-info --output=json dump` runs `dump`              | `test_D15_a_flag_between_the_words_does_not_hide_a_refused_subcommand`                                                                                                    |
| `cluster-info "" dump` runs `dump`                         | `test_D15_an_empty_argument_is_not_a_verb_word`                                                                                                                           |
| `argv[0]` means the same thing to both layers              | `test_D15_the_two_layers_agree_on_the_governed_tool`                                                                                                                      |
| a help flag means the same thing to both layers            | `test_D15_the_two_layers_agree_on_a_help_flag`                                                                                                                            |

**The class is open.** Four instances now across three slices. The third was
found late, in code two earlier reviews had already passed, and the fourth was
found writing this suite. A list of four differentials is not evidence there is
no fifth; it is evidence the shape recurs. Where we can, delegate to the thing
that enforces rather than parsing — the split broker verifying its caller with
a TokenReview instead of comparing a secret is the model. Where we must parse,
refuse the ambiguous form rather than normalising it.

One differential is read both ways and not refused outright: kubectl reads an
underscore in a long flag name as a hyphen, and refusing every underscore
spelling would refuse spellings of allowed flags that kubectl accepts. The
policy judges kubectl's reading and the argument vector as written, and a
refusal of either refuses the command, so no reading is trusted alone.

## Mutation results

Every assertion here is verified by deleting or weakening the control it tests
and confirming the suite goes red. If deleting the control leaves the suite
green, the test does not exist — slice 2a shipped a whole gate that could be
deleted with its suite byte-identical, and only a dedicated task caught it.

`hack/conformance-mutations.py` is how that is checked, and re-running it is
how it stays true:

```
python3 hack/conformance-mutations.py            # every mutation
python3 hack/conformance-mutations.py --list
python3 hack/conformance-mutations.py --summary  # counts, nothing run
python3 hack/conformance-mutations.py -k C1      # substring filter on the id
```

This page doesn't keep a count. `--summary` prints how many mutations there
are and which are `must_survive` controls, straight from the table, and a full
run ends with its own `killed= noisy= survived= stale=` line. Those last
numbers are true only of the commit they ran on, so a pull request that runs
the harness puts its result line in its own description. (Until #3553 this
paragraph restated them by hand, and every pull request that added a mutation
conflicted with every other one over it.) A full run's last line doesn't count
a `must_survive` control that passes: its verdict is `SURVIVED (expected)`,
which is neither killed, noisy nor a survivor. A control that goes red is
`OVERSHOT` and counts as survived, and one whose anchor moved counts as stale. Each mutation names the control it removes,
the test that must notice, and the plausible bad change it imitates. It is
not run in CI — it edits tracked files in place — so it is a thing to run
when adding a test, which step 4 below says to do. Its STALE check needs no
edit, so that part does run on every pull request:
`test_every_mutation_still_finds_the_text_it_edits` fails when a refactor
moves the text a mutation edits, naming the mutation to rewrite.

**The coverage of that set is checked by the suite, because it rotted once.**
The first version of this file claimed every test had been mutation-verified
while 29 passing assertions were named by no mutation at all. A manual harness
outside CI is exactly the thing that drifts, so
`test_every_bucket_one_assertion_is_named_by_a_mutation` reads the mutation set
out of the harness's AST and fails when an assertion is attacked by nothing.

Three carve-outs, each for a stated reason rather than by convention. A known
violation has no control to delete and is verified by its precondition pair
instead. A precondition test asserts that an artifact and its anchor are still
present, and that whole mechanism is mutated once by `harness-source-moved`
rather than once per test. And one assertion — that `::ffff:0.0.0.0/96` unmaps
to `0.0.0.0/0` — reads no repository artifact, so any edit that reddens it is
an edit to the assertion; that one is an entry in an exemption list whose own
test requires each entry to carry an argument.

The check is a floor, not a proof: it knows a mutation exists, not that the
mutation removes the right thing. It also walks the five invariant modules and
not `test_harness_selfcheck.py`, so it does not police its own coverage.

**Restoring the tree is not the same as restoring the suite.** A mutation that
renames a symbol to another of the same length leaves the file size unchanged;
restore it with `git checkout` inside the same second and CPython's
mtime-plus-size check cannot distinguish the cached bytecode compiled from the
mutated source, and keeps using it. That happened, and nine verdicts in the
first full run were collateral from a leak rather than from any mutation. The
harness now runs with `-B`, purges `.pyc` before each run, and re-runs the
suite once at the end: a run that ends red says so and exits non-zero.

## Adding a test

1. Register every artifact you read in `_harness.SOURCES`, with an anchor
   substring whose loss makes your assertion meaningless. A _set_ of files
   is the one exception, and it owes what the two above pay: a helper that
   raises on empty, and a registered member the test requires to be in it.
2. Name the test after the invariant: `test_A3_rejects_caller_supplied_as`.
   `test_harness_selfcheck.py` reads that prefix to check coverage.
3. Assert the _refusal_, never the presence of the control. Twice in this
   project an object's existence has been mistaken for its enforcement.
4. Add a mutation that removes the control, confirm your test goes red, and
   put the verdict line in your pull request's description. This is not optional and not on the honour system —
   the suite fails until the mutation exists.
5. If it fails against current code, decorate it `@known_violation` with the
   invariant and the document that records the finding — and give its class a
   `..._precondition_...` test, which the self-check requires.
6. Add its row to [invariants.md](invariants.md) at its sorted spot: by
   invariant, then test name. One line, cells separated by `|` with no
   padding. The Test cell is backticked test names separated by `, `,
   optionally followed by ` (docstring)`, or, when it cites no test, a cell
   that starts with `—`. The self-check holds the file sorted and well-formed,
   and every test it names must exist.

## `chat/` and `chat-ux/` hold data, not tests

Each file in `chat/` pairs an input, lifted from a legacy presenter test or
built to show a rule one pins, with the `kube-agents.chat/v1` messages the A2A emitter owes for it. The payload
spec gives its chat message assertions (27 and 28) this directory as their
home, but they are wire-format rules rather than security invariants, so
`run.py` and the self-check never read these files. The Go tests in
`a2a/lib/chatmsg` validate every expected message, and
`agents/platform/scripts/test_chat_cases.py` checks the files' shape under
`make test-python`. The emitter runs every case: the kanban notifier's half in
`deploy/docker/patches/test_chat_conformance.py`, and the hermes-bridge's half
(the answer, and the ask's mark on its heartbeat and terminal) in
`a2a/hermes-bridge/chat_test.go`. Each of those also lints what it checks for
the chat UX rules code can check (`chatmsg.Lint`, `chat_cases.lint`), and
`chat-ux/lint.json` holds the lint's own cases, which the Go and Python lints
both read, so a case they disagree on fails one side.
