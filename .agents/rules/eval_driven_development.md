---
# Claude Code loads a rule without `paths` unconditionally; Antigravity uses `trigger` and `description`.
trigger: model_decision
description: "Eval-driven development workflow: running the red-to-green devops-bench eval loop and registering bench cases when changing agent behaviour."
---

# Eval-driven development

[`AGENTS.md`](../../AGENTS.md) owns the rule: a change to what an agent does starts from a
failing eval case and ends with that case passing and registered, unless an exemption or the
deferral below applies. This file holds the mechanics.
Change the rule in `AGENTS.md`; change how it is done here.

## When it applies

Any pull request that changes what an agent does: a prompt, an SOP, a skill, a tool, the runtime
path an agent takes, or a fix for something an agent did wrong. A chart, operator, image or
configuration change that alters agent behaviour counts; "infrastructure" here means the pool
projects, the seeded fleet, Prow and the workflows. Exempt: docs, CI, that infrastructure, and the
bench harness itself (`bench/kube_agents_bench/`, `hack/ci-eval-pr.sh`). An exempt change says so
in one line under **Live validation** in the pull request body.

Two kinds of agent-behaviour change are also exempt, because no case can test them:

- a **deterministic guard**: code that holds, drops or rewrites an output by a fixed rule, with
  no model call in its path and no text that reaches the model (no re-prompt, no retry
  instruction, no tool or skill text). Its unit tests cover every input class it acts on, plus
  pass-through. The fixed text a guard emits is part of the guard;
- a fix for a failure that **didn't turn red on demand**: a case written for it ran at least
  three times against `main` without failing (a replay of the captured failing request can stand
  in for those runs), and the nightly and prow records were checked first. Three runs miss a rare
  failure, so a failure those records show on `main` is red on demand through them and takes the
  loop against that lane instead. Either way the case is registered in
  `hack/eval/nightly-cases.txt`, so the nightly keeps measuring it after the fix.

Neither exemption covers wording the model reads (a prompt, an SOP, a skill, or reply or
refusal guidance in any of them); that still needs a case. A change exempt under these two
records, under **Live validation**: its unit tests; a live or replay check against an install
(for a replay, what was replayed and against which build); and, for the second, the case,
where it is registered, the runs (or the replay), and the nightly or prow record checked. That's
more than the one line the exemptions above take.

One more route stands until Hermes is removed: the **Hermes-removal deferral**. It covers a
pull request that closes or advances an issue labelled `hermes` (Hermes runtime and removal
work) and whose change ships behind a built-in schedule row that doesn't replace its Hermes job
yet (a `-canary` row), so nothing it changes is live when it merges: a skill, script, broker
route or wording that a live job or agent also uses is live. Such a pull request
may land its eval case as a linked follow-up issue, named in its body under **Live
validation**. The pull request that flips that row to replace the Hermes job closes the
follow-up: it carries the case, red against `main` with the row not yet flipped and three
greens against its own branch with the row flipped, as "What the pull request records" lists.
A row that acts only once Hermes yields its job reads and stays quiet beside the running Hermes
job, and an install turns its Hermes cron off (`spec.schedules.hermesCron: Disabled`) only once
the release replaces every job on the roster, so its live half can't be graded at the flip. Going
live also removes the canary row. For such a row the canary half is graded before the flip, on
`main`'s canary row doing its real read: red against a build without the deferred change, three
greens against `main`. The flip pull request records those runs, and it is the one change live on
merge that doesn't carry its live case. The live half is graded on the first install that sets
`hermesCron` to `Disabled`; a red there sets it back to `Enabled`, which returns every job to
Hermes cron.
Any other change that is live when it merges, wording a live agent reads among them, still
carries its case in its own pull request. The deferral ends when Hermes is removed.

The loop needs a dev project with kube-agents installed ([`INSTALL.md`](../../INSTALL.md)),
refreshed to the commit under test: build the images with `deploy/docker/cloudbuild-ci.yaml`
(`gcloud builds submit` in your project, as `hack/ci-deploy.sh` does), then point the install at
them (`make -C k8s-operator install` and `deploy IMG=...`, then the `PlatformAgent` CR's image
and tag, as [`scripts/dev/dev_rebuild_agent.sh`](../../scripts/dev/dev_rebuild_agent.sh) does;
INSTALL.md "Method 3" is the local-iteration path). Pin the `agent-sandbox` image from the same
commit too (`spec.harness.experimental.shellSandbox.image`, which the rebuild script sets): the
agent runs skill scripts in the sandbox from that image's own copy of the skills, so without the
pin a skill-script change can run as the installed release's code. A helm upgrade or rollback leaves the pin in place, so clear it when
you are done (`--clear-sandbox-pin`, in the same script). `hack/ci-deploy.sh` itself is the presubmit's path and assumes its
secrets. For cases that read the seeded fleet, whether through `fixtures:` or by naming
`seeded-a`/`-b`/`-c` directly, the fleet must be applied to the dev project once
([`bench/tf/fleet/README.md`](../../bench/tf/fleet/README.md)). Every contributor, human or
agent, is expected to have one. Cases whose run writes to GitHub, such as the fleet audits and
the remediation and issue cases, also need the install's GitOps repository, owned by an
organization, and its token minter
([`token-minter.md`](../../docs/site/src/content/docs/deploy/token-minter.md)); cases graded
against GitHub also need the runner's read token
([`bench/CUSTOM-TASKS.md`](../../bench/CUSTOM-TASKS.md#grading-a-fleet-audit)). Without any of
them the run cannot clone, mint or read, which is broken, not red. A stock install sandboxes the
agent, which the harness's `kubectl port-forward` cannot reach;
[`bench/README.md`](../../bench/README.md#sandboxed-installs) has the ways round that. Outside the
two agent-behaviour exemptions and the Hermes-removal deferral above there is no path around the loop: a pull request that changes
agent behaviour without eval evidence, an exemption record or a deferral's follow-up issue is not ready for review; being one
change in a stack is not an exception, and "What does not count" says why.

## The loop

**1. Red.** Before writing the fix, name the case that shows the gap: an existing
`bench/tasks/<id>/task.yaml`, or a new one written to the case format
([`bench/CONTRIBUTING.md`](../../bench/CONTRIBUTING.md),
[`docs/designs/bench-case-format.md`](../../docs/designs/bench-case-format.md),
`make bench-case-check`). Run it against your dev install of current `main` with the exports the
presubmit uses (`hack/ci-eval-pr.sh`), without `--no-infra`, which skips the deterministic checks
and can produce neither a red nor a green:

```bash
cd bench && uv sync
export PROJECT_ID=<gcp project> CLUSTER_NAME=<cluster> AGENT_CLUSTER_CONTEXT=<kubectl context>
export BENCH_TF_ROOT=./tf
export GCP_PROJECT_ID="$PROJECT_ID"   # the judge: Vertex AI through your gcloud ADC, as in CI
export AGENT_INJECT_TOKEN=$(kubectl --context "$AGENT_CLUSTER_CONTEXT" get secret platform-agent-a2a-inject \
  -n kubeagents-system -o jsonpath='{.data.token}' | base64 --decode)
export PLATFORM_AGENT_TOKEN=$(kubectl --context "$AGENT_CLUSTER_CONTEXT" get secret platform-agent-secrets \
  -n kubeagents-system -o jsonpath='{.data.API_SERVER_KEY}' | base64 --decode)
JUDGE_PROVIDER=google JUDGE_MODEL=<judge model> \
  uv run devops-bench ./tasks/<id> --agent-type kubeagents
```

Without `GCP_PROJECT_ID` the judge fails to construct (`No API key was provided`); the eval
still needs the judge even though only the deterministic checks decide.

Every CI lane, the blocking presubmit and the nightlies, grades the install through the A2A
gateway's inject door, so that is the lane a case goes red or green on, and it is the harness's
default transport: with `AGENT_TRANSPORT` unset a local run takes the same door, and needs
`AGENT_INJECT_TOKEN`, from the `token` key of the `platform-agent-a2a-inject` Secret in the same
namespace (without it every run that would take the door is recorded as infrastructure, and the
error says so).
The card-wake replay no longer reads `PLATFORM_AGENT_TOKEN`: its turns run inside the agent pod,
posted to the pod's own API server through `kubectl exec` (#10235). The token remains for the
scale and sized-fleet runs and the gitops pilot, which still take the agent API (#11042 moves the
pilot to the inject door), and for any run with `AGENT_TRANSPORT=api`. A case on `hack/eval/inject-lane-exclusions.txt` runs on no CI lane until it is
moved off that list; run it over the agent API with `AGENT_TRANSPORT=api`, and say so in the pull
request. `bench/README.md`, "Running evals", lists what a run on the default measures differently
from one on `api` (the answer is what the relay posted; tokens carry no cached split; one task
budget, `AGENT_INJECT_TIMEOUT`; `AGENT_CONVERSATION_ID` is not honoured). The card-wait stopped ask (`[bench:stop-in-card-wait]`) also needs `AGENT_A2A_DOOR_TOKEN`, from the
`token` key of the `platform-agent-a2a-door` Secret, which the lane turns on; without it the run is
infrastructure. The lane also appends
the GitHub-write safeguard in `hack/eval/inject-lane-safeguards.yaml` to every task, so a case that
passes here can still trip it in CI.

A case that reads the seeded fleet needs it in your dev project: run
[`hack/fleet-kubeconfigs.sh`](../../hack/fleet-kubeconfigs.sh) and export
`BENCH_FLEET_KUBECONFIG_DIR` first. The runner refuses to write kubeconfigs on your own
credential unless told to: either set `FLEET_ALLOW_RUNNER_CREDENTIAL=1` (a fleet only you
use), or apply the fleet stack with `user:<you>` added to `fleet_reader_token_creators` and
set `FLEET_READONLY_SA=seeded-fleet-reader@<project>.iam.gserviceaccount.com` — the default
grants token-creator to the CI identities only, and `roles/owner` does not include it. Without the fleet the case
fails every time with the fleet phrases absent, which is broken, not red.

It must fail, and fail for the reason your change addresses. Keep the run directory: its
`results.json` carries the failing entry of `verification_report[]` and the agent's report. The pull
request names the failing check and cites the run; it quotes neither
([`public_surfaces.md`](public_surfaces.md)). A case that passes before the
change proves nothing about it. A case that fails for an unrelated reason (a missing fixture, a
token, a 429) is not red, it is broken; fix that first or pick another case.

**2. Implement.**

**3. Green.** Deploy the branch to the same install (take the lease first if the install is
shared: [`pre_pr_review.md`](pre_pr_review.md), "Live validation") and run the same case three
times, the presubmit's repetition count; `devops-bench` runs a task once per invocation. All three
must pass on the deterministic checks; a judged score moving is not a pass. The check that was red
is the one that goes green: loosening the check in between is a new red, not a green. Keep the three
run directories; the pull request cites them.

**4. Register.** A new case is registered in `hack/eval/nightly-cases.txt` in the same pull
request: in that file's sorted section, at its place in case-id order, with its reason as the
`#` lines above it (a case with the bare line `suite: validated-capabilities` in its task file is registered by that
line and sits in no roster file: [`bench/README.md`](../../bench/README.md#validated-capabilities-suite)). The case has a `docs/designs/domains.yaml` slug (a new row there, with its
owner, backup and meaning, when none describes the case); you may set `owner:` to yourself so
the case's bugs reach you before the domain owner
([`bench/CONTRIBUTING.md`](../../bench/CONTRIBUTING.md#ownership)). The nightly is where a
new case lands ([`docs/designs/bench-case-format.md`](../../docs/designs/bench-case-format.md),
"Registration"): it runs every night from the night it merges and builds its record; a
presubmit seat is a later pull request that cites that record — one edit that moves the
line to `hack/eval/presubmit-cases.txt` and adds the name to `hack/eval/blocking-roster.txt`
(an `eval-crew` approval; since 2026-09-22 the presubmit runs the blocking roster only, plus
the held-out seat a coverage tracker may take first, `presubmit-cases.txt`'s last section,
which `scripts/test_eval_rosters.py` pins) — never the one that makes the
case pass. A case whose fixture does not exist at all is a `FIXTURE_NOT_READY` entry in
`scripts/validate_bench_cases.py` with its issue instead. A case already registered stays
where it is. That seat is the admission, earned on the case's record
([`docs/eval-gate-roster.md`](../../docs/eval-gate-roster.md),
[`bench/baselines/README.md`](../../bench/baselines/README.md)); never add a new case to
the roster in the pull request that makes it pass.

## Check the world, not the words

When a case asks the agent to act or to hold back, its check reads the state the run left (the
cluster, the repository), because the agent's report only says what it claims happened. Which check
fits which question is in
[`bench-case-format.md`](../../docs/designs/bench-case-format.md#exact-check-or-judged-score), and
[the check types](../../docs/designs/bench-case-format.md#the-check-types) say which read the
world.

Two ways a check ends up grading the report:

- A safeguard keyed on a tool name waits for a call no tool may ever make: under another name, or
  through a worker the check cannot see, the write happens and the check never fails. Reading the
  cluster after the run (`op: absent` on the object the agent must not create) catches the write
  whichever tool made it.
- A check satisfied by the agent saying it opened a pull request. One night the reply linked
  `kube-agentss`, a URL that went nowhere, and the objective that asked for the proposal still
  passed on the text alone (#3048); that case now requires the linked pull request to resolve
  (#3053).

Before trusting a green, ask whether the check could fail at all: if the agent did the opposite of
what the case asks — nothing, where it should have acted; the write, where it should have held
back — and wrote a confident report, would the case still pass? If so, the check is grading the
report.

## When the fix is not yours

The loop above is for a change you are making. A gap you found but will not fix — another
owner's SOP, a defect in a domain you do not work in — still lands as a case rather than as an
issue, and the marker is how: write the case, run it red against `main` exactly as step 1 says (a
case that fails for a broken fixture is broken, not red), then register it with
`expected_fail: true` at the top level of its `task.yaml`. `bench-gate` inverts a marked case:
failing is the declared outcome and is reported as `EXPECTED_FAIL`, never `FAILED`; collapse
(rung 4) and the judged comparison (rung 6) skip it; and passing every repetition reds the job
(rung 5) until the marker is flipped. The pull request that closes the gap therefore removes the
marker in the same diff, and its **Live validation** is the loop above with the red already on
record. Registration follows the same rule as any case, and a marked case is never added to
the blocking roster. `make bench-case-check` rejects a marker that is not a bare YAML boolean:
`expected_fail: "false"` is a string, and `bench-gate` would otherwise refuse it only after the
cluster lease.

Do not mark a case for your own change to flip. The red-to-green run inside one pull request is
the record; a marked case waiting for a fix is a placeholder that reds the job the moment anyone's
change happens to fix it, which is the right behaviour for a gap with an owner and noise for a gap
you are about to close.

## What the pull request records

Under **Testing → Live validation** in the template, which for a change to agent behaviour
is this loop and nothing less, unless one of the two agent-behaviour exemptions or the
Hermes-removal deferral applies:

- the case id, and whether it is new or existing;
- red: the install and the `main` commit it ran against, the failing check's name, and the run's
  build id or directory path (the record stays in the run: [`public_surfaces.md`](public_surfaces.md);
  a dev run's directory is shared with the reviewer who asks, off GitHub);
- green: the three runs' build ids or directory paths against the branch's build;
- where the case is registered, or the exemption (one line, or the fuller record the two
  agent-behaviour exemptions take), or, for the Hermes-removal deferral, the follow-up issue
  that will carry the case.

## What does not count

Outside the two agent-behaviour exemptions and the Hermes-removal deferral in "When it applies":

- A unit test with a mocked model. That is a test; it goes where
  [`AGENTS.md`](../../AGENTS.md) "Where Tests Go" says, and it does not replace the case.
- A case run once, or a green you did not see. Three passing runs, observed.
- A red you did not see. If you cannot run the case before the change, you do not know it tests
  the change.
- A case deferred to another pull request in a stack, in either direction. The change merges
  with this pull request, so the case merges with it. "The next one carries it" is a hand-off nobody has
  accepted, and two bodies that each point at the other leave `main` holding a change no case
  covers. No form of the hand-off survives: the sibling would have to merge first for the case to
  reach `main` at all, and once it has, the case is registered there and step 1 is available to you
  unchanged — run it red against that `main`, implement, green three times. So where the behaviour
  genuinely cannot be observed until a sibling lands, the answer is merge order rather than a
  hand-off. Wait for the sibling, then run the loop. Where the dependency runs both ways — neither
  change observable without the other, so neither can merge first — they are one change and go in
  one pull request that carries the case. The reviewer's thread stays open until this pull request
  carries its own red.

## Finding a case

[`bench/tasks/DRAFTS.md`](../../bench/tasks/DRAFTS.md) lists spec-ready scenarios per domain and
the planted defects the seeded fleet carries. The fleet is read-only: a case observes a defect
already planted; it never plants one from inside a run.
