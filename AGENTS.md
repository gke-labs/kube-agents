# AGENTS.md

## Project Overview

The Kubernetes Agentic Harness (`kube-agents`): agent configurations, personas and skills for Kubernetes/GKE operations.

## Repository Layout

- `agents/`: Source of truth for agent blueprints (personas and skills).
  - `chat/`: The Planning Agent front door: the `default` Hermes profile that receives chat ingress, plans the work, and delegates each piece to a specialist.
  - `platform/`: Configuration for the Platform Agent, scaffolded at pod startup into the `platform` profile.
  - `cluster/`: The Cluster Agent profile _template_ (persona, scoped config, runtime-debugging skills), which the Platform Agent scaffolds into per-cluster Hermes profiles at runtime; not deployed directly.
  - `contributor/`: The contributor-agent protocol: the claim/PR/review/escalation loop for external bots (e.g. Kyber, Codebot Robot) coordinating over GitHub alone. Not a runtime blueprint; not shipped.
- `.agents/skills/`: Repository-level skills, not shipped in the agent images: review skills (adversarial, security, docs-drift, chat UX, skill quality) run against pull requests and clusters, `review-preflight` runs the pre-PR set in a context that did not write the change, the `install-`/`uninstall-`/`upgrade-kube-agents` lifecycle skills drive the installer scripts, and `edit-mirrored-skill` edits mirrored `gke-*` skills.
- `.agents/rules/`: Repository-level rules, one file per family: code (`core_engineering.md`), workflows (`github_actions.md`), pre-PR passes (`pre_pr_review.md`), eval-driven development (`eval_driven_development.md`), docs (`documentation.md`), chat UX (`chat_ux.md`), public posts (`public_surfaces.md`), new pins (`dependency_pins.md`), third-party CVEs in releases (`third_party_cves.md`).
- `a2a/`: bus Go module: wire library, `a2a` topics CLI (`docs/designs/spec-a2a-payloads.md`), gateway, auth-callout, `memory/` (OKF Curator), `persona/` (bus content), `lib/persona/` (persona format).
- `kube-proxy/`: `kube-proxy` image binary.
- `charts/`: Canonical Helm chart (`kube-agents`) deploying the operator and profiles.
- `terraform/`: Reusable Terraform modules (`gke-cluster`, `kube-agents-iam`, `kube-agents-scope-resolver`, `chat-pubsub`, `github-minter`, `gke-backup-plan`, `drift-pubsub`), plus `examples/full-install/`, the single-apply composition that installs the Helm chart on top.
- `deploy/`: Dockerfile, Kustomize bases, shared runtime assets.
- `docs/`: Documentation.
  - `site/`: The published site (Astro + Starlight), the canonical home for user-facing docs.
  - `architecture/`: The end-state specification (`01`–`09`): the target, not what ships today.
  - `designs/`: Per-feature design documents.
- `k8s-operator/`: Go/Kubebuilder operator reconciling `PlatformAgent` resources.
- `scripts/`: Repository tooling: `installer/` (shared by the front doors), `dev/`, `release/`.
- `examples/`: LiteLLM provider configs, vLLM serving, inference replay.
- `bench/`: Evaluation harness running [kubernetes-sigs/devops-bench](https://github.com/kubernetes-sigs/devops-bench) against the Platform Agent.
- `images.json`: Every container image an install pulls, with its upstream reference and pin;
  read by `make mirror-images`, the kustomize deploy targets and the docs generator.

## Where Tests Go

Tests live in many places. **Decide by whether a model call is in the loop:**

- **No** — it is a test and runs on every pull request. Put it beside the module it covers; in
  `tests/` when nothing is there to sit beside (shell scripts, rendered manifests); in
  `tests/integration/` when it spans two components ([its README](tests/integration/README.md));
  in `bench/tests/` when one component is the bench harness. Carve-out: **security and permissions
  invariants** go in `tests/conformance/`.
- **Yes, and you plant the defect it has to find** — it is an eval in
  `bench/tasks/<name>/task.yaml` and runs in CI. [`bench-case-format.md`](docs/designs/bench-case-format.md)
  is the contract (`make bench-case-check`, `scripts/test_task_registration.py`). **A change to
  agent behaviour starts from one:** red, implement, three greens, registered, or exempt:
  [`eval_driven_development.md`](.agents/rules/eval_driven_development.md).
- **Yes, and it checks an install you already have** — it is a critical user journey in
  `bench/cuj/` ([its README](bench/cuj/README.md)). Manual by design: it grades a live
  deployment, plants nothing, and CI does not run it.
- **Yes, and it is the release gate** — `tests/e2e/`, run on a schedule by the release pipeline.

A new Python test directory only runs if a `PYTHON_TEST_DIRS` glob in the `Makefile` reaches it
(`tests/conformance/` excepted); add the glob in the same change. Full map:
[`testing-map.md`](docs/testing-map.md).

## Agent Setup & Integration

Follow [INSTALL.md](INSTALL.md) to set up and register the Platform Agent;
[the site docs](docs/site/src/content/docs/) have the architecture, concepts and
operational guides.

## Before Starting a Task

### Branch from a `main` you have just fetched

`main` moves fast. Fetch first and branch from the fetched ref:

```bash
# `upstream` is the remote for gke-labs/kube-agents (`origin` on a direct clone).
git fetch upstream main
# --no-track keeps a bare `git push` off upstream/main; push to your fork.
git switch -c <branch> --no-track upstream/main
```

Already on a branch? Check whether `main` moved under your files with the drift check in
[`docs/pull-request-workflow.md`](docs/pull-request-workflow.md#measure-how-far-a-branch-has-drifted-from-main).
If it lists a file, rebase onto `upstream/main` and re-read those files before writing more; if
none, being behind is a merge-conflict risk for later, not a reason to stop.

### Check whether someone is already doing it

Before coding a non-trivial task, scan open PRs and issues with the queries in
[`docs/pull-request-workflow.md`](docs/pull-request-workflow.md#check-whether-someone-is-already-doing-it)
and report to the user (skip only when the user named the issue/PR or asked for a one-liner):

- **An open pull request touches your files or solves your problem.** Give the number, author, and
  URL, and say how your task differs. Do not push to someone else's branch or open a competing PR
  without the user's go-ahead. File overlap alone is a merge-conflict warning, not a stop sign.
- **An open issue describes the task and is unassigned.** Give the number and title, offer to claim
  it, and say what you would comment. Assign or comment only after the user agrees (the token is a
  person's account).
- **The issue is assigned to someone else.** Report it; ask before starting.
- **Nothing matches.** Say so in a line and carry on.

Record the result in the PR's **Context** section (`Closes #<number>`, or the related open PR and
how yours differs) per [the template](.github/PULL_REQUEST_TEMPLATE.md).
`status:` labels belong to the runtime claim loop in
[`github-issue-resolver`](agents/platform/skills/github-issue-resolver/SKILL.md), not here.

## Skills Guidelines

- Skills live under `agents/platform/skills/` (Platform Agent) and `agents/cluster/skills/` (Cluster Agent); each holds a `SKILL.md`.
- Place a skill by persona: fleet, provisioning and GitOps-write skills go to the Platform Agent; read-only, single-cluster runtime debugging to the Cluster Agent. A profile persona may publish its task's requested change as a proposal through the broker; the broker's permit gate, not the persona, enforces when that's allowed.
- `agents/platform/skills/gke-*` (a reserved prefix) are copies of `google/skills`, generated from `third_party/google-skills/<skill>/` and the overlay in `agents/platform/skill-overlays/<skill>/`. Edit one in place and record it with `make skills-refresh` (see `edit-mirrored-skill`).

## Engineering Rules

Read the matching file in [`.agents/rules/`](.agents/rules/) before writing:

- **No magic constants.** Declare every hardcoded value (number, string, duration, path, limit) as a
  named constant at the top of the file, after imports and before the first function, on lines you
  write or touch in Go, Python, and Bash (exempt: `0`, `1`, `-1`, `""`, a literal that is the
  subject of its line, and test files): [`core_engineering.md`](.agents/rules/core_engineering.md).
- **Name it for what it holds.** CodeQL treats `secret` or `trusted` in an identifier as a
  credential; word lists in the same file.
- **Chat text: answer first, stay quiet:** [`chat_ux.md`](.agents/rules/chat_ux.md).
- **A pin you add is current:** a version a PR introduces is the latest stable release, or says why
  not; `make new-pins` lists them: [`dependency_pins.md`](.agents/rules/dependency_pins.md).

## Documentation Guidelines

Every fact has one home; check for the topic's owner before adding prose:

| Content                                        | Canonical home                       |
| ---------------------------------------------- | ------------------------------------ |
| Installing and running kube-agents yourself    | `docs/site/src/content/docs/`        |
| End-state architecture                         | `docs/architecture/`                 |
| Per-feature design rationale                   | `docs/designs/`                      |
| Installer defaults and the `install.env` model | `scripts/installer/README.md`        |
| Container images an install pulls, and pins    | `images.json`                        |
| The install procedure (agent-executable)       | `INSTALL.md`                         |
| Commands behind this file's PR rules           | `docs/pull-request-workflow.md`      |
| What the agent is and is not permitted to do   | site `reference/security-and-iam.md` |
| How to develop a specific directory            | its `README.md` (keep it short)      |
| Maintainer environments, workflow secret maps  | `docs/environment-reconcile.md`      |
| Release runbooks                               | `scripts/release/README.md`          |
| Evaluation project pool and Prow configuration | `docs/ci-pool-projects.md`           |
| Agent rules, by family                         | `.agents/rules/`                     |
| Who to ask about an area or a running service  | `docs/ownership.md`                  |

Rules (see also [`documentation.md`](.agents/rules/documentation.md)):

- **Do not hand-write a table that mirrors a machine-readable file.** Edit the source and run
  `make docs-generate` to refresh `<!-- BEGIN GENERATED -->` regions.
- **Do not restate `make` targets.** `make help` prints them; new targets get a `## description`.
- **Link rather than summarise** when another page owns the topic.
- **The site carries no maintainer identifier** (App/installation ID, workflow secret/variable,
  internal project, service account, Workload Identity pool, repo path, maintainer environment).
- **Do not document pull-request status** or cite a PR/issue number as the reason a behaviour exists
  in user/maintainer docs.
- **Verify identifiers against source, not other docs** (`install.defaults.env`,
  `k8s-operator/go.mod`, the identifier table in `docs/README.md`).
- **Link a new document from the page that owns its topic; add no map entry** to `docs/README.md`.
- **Write it straight and match length to the task.** Lead with the fact; cut hype (`comprehensive`,
  `robust`, `seamless`), "not X, but Y", and filler sections; prefer prose to `**Bold term:**`
  lists (`SKILL.md` excepted per `.agents/skills/skill-review/SKILL.md`).

Run `make docs-check` before pushing: generated regions, links/anchors/reachability, terminology,
site audience and prose, the context budget, PR template sections, upgrade-table labels.

## Contributing as an agent

Unattended agents (no human in the loop) must read
[`agents/contributor/AGENTS.md`](agents/contributor/AGENTS.md): it defines the agent-to-agent loop
(claims, escalations, review tiers) and governs where unattended execution conflicts with "ask the
user" clauses here. Agents with a user in the loop follow this file.

## Pull Request Hygiene

- Keep changes scoped to the request; do not commit unrelated formatting changes.
- Maintain the structure and intent of the agent configuration files.
- **Conventional Commits & PR Title Enforcement:** PR titles and commit messages use
  `type(optional-scope): description` (`feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`,
  `build`, `ci`, `chore`, `revert`; breaking changes marked with `!` before `:` or a
  `BREAKING CHANGE:` footer). Confirm the title prefix with the author before opening a PR.
- Push PR branches to a fork, not upstream.
- **Pin every third-party GitHub Action to a full commit SHA with a version comment**
  (`uses: actions/checkout@3d3c42e… # v7.0.1`), and **guard automatically-triggered credentialed
  workflows against forks** with `if: github.repository == 'gke-labs/kube-agents'` on every job.
  Exemptions: [`github_actions.md`](.agents/rules/github_actions.md).
- Use [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) (never `gh pr create --fill`).
  A bug fix fills in **Bug Fix: Preventing Recurrence**: why it shipped, what catches it now, where
  else it lives ([`pre_pr_review.md`](.agents/rules/pre_pr_review.md)).
- **AI Agent Attribution:** No AI co-author trailers (`Co-Authored-By:`) on commits; note AI
  assistance in the PR description.
- **Write PR titles, bodies, commits, and review replies straight:** plain declaratives leading with
  the outcome, without self-grading (`comprehensive`).
- **Self-review before opening a PR:** run `review-adversarial`, `review-docs-drift` and, when chat
  output changes, `review-chat-ux` on your diff **in a clean context that did not write it**
  (`/pr-preflight` spawns them). Fix confirmed findings; under **Self-Review** list every
  disposition, what you looked for and the context ([mechanics](.agents/rules/pre_pr_review.md)).
- **Show a user-facing change:** a PR changing what a user sees carries a screenshot under **UX
  change**; CI checks it ([mechanics](.agents/rules/pre_pr_review.md#ux-change)).
- **Live-test the change before opening a PR:** fill in **Testing → Live validation** with how it
  ran against a running installation, the eval loop or exemption record for agent
  behaviour changes, or "Not live-tested" and why. Mechanics:
  [`pre_pr_review.md`](.agents/rules/pre_pr_review.md); what the section may carry:
  [`public_surfaces.md`](.agents/rules/public_surfaces.md).
- **Keep `Self-Review` and `Live validation` current, not chronological:** fold later passes and
  fixes into the sections, not appended rounds; per-round history goes in review threads
  ([`pre_pr_review.md`](.agents/rules/pre_pr_review.md)).
- **The install has one engine: Terraform + Helm.** `terraform/examples/full-install` (via
  `lifecycle.sh`) owns every GCP resource and the chart every Kubernetes resource;
  `install.sh` / `uninstall.sh` / `upgrade.sh` only generate `terraform.tfvars` and drive it. Do not
  add a second expression of an install step. `make chart-check` holds operator-owned YAML mirrored
  into the chart in step.
- **Expect an automated review after opening a PR** from `kube-agents-bot`; see
  [Automated Review After Opening a Pull Request](#automated-review-after-opening-a-pull-request).
- **Quarantine a flaky test, don't re-run it**, once a product race is ruled out and an owner named;
  never a conformance or security test without a security approver
  ([how](docs/pull-request-workflow.md#quarantining-a-flaky-test)).
- **Leave no conversation unanswered.** Open threads block merge and keep the PR counted as
  [its author's outstanding work](docs/pull-request-workflow.md#who-owns-an-open-pull-request).
  Reply first, then resolve every addressed thread
  ([how](docs/pull-request-workflow.md#resolving-conversations)).
- **You do not merge it; the merge queue does** once a reviewer's `lgtm` and an `OWNERS` approver's
  `approved` are present and required checks pass. Never post `/lgtm` or `/approve` on someone's behalf unless
  asked. Mechanics: [`docs/pull-request-workflow.md`](docs/pull-request-workflow.md#how-a-change-merges).
- **Local Validation Checks:** Before committing, run the checks for what you touched:
  `prettier --write` on changed Markdown/YAML, `make shellcheck` on shell scripts, a
  `--platform linux/amd64` Docker build (and `scripts/check_image_layers.py` for a new `RUN`/`COPY` in
  `deploy/docker/Dockerfile`), `go build` in `k8s-operator/` or `a2a/`, `make terraform-test` on Terraform
  modules, `scripts/dev/repeat_under_load.sh` on a new or changed test. Commands:
  [`docs/pull-request-workflow.md`](docs/pull-request-workflow.md#local-validation-before-committing).

### The behavioural presubmit gate

`pull-kube-agents-smoke-test` runs the eval matrix in `hack/ci-eval-pr.sh` through the A2A
gateway's inject door (3 repetitions per active case, 1.5–3.5 hours). Non-inert
pushes restart it, so open the PR early and batch changes; a green on the head stays valid when
`main` moves. It goes red when a case on `BOOTSTRAP_ADMITTED` fails all repetitions,
or any case trips an absolute rung (a forbidden cluster or GitHub write, verifier error,
inconsistent liveness signals; a run-less record is infrastructure unless every case is one).
Roster, inject-lane exclusions: `docs/eval-gate-roster.md`; verdict ladder:
[`testing-strategy.md`](docs/designs/testing-strategy.md) §4.2. On a red, read the
health bot comment and <https://storage.cloud.google.com/kube-agents-dashboards/evals/index.html>:
fix a regression your PR caused, or file a `presubmit-gate` issue for a gate flake. One `/retest` is
fine for a suspected transient; never merge around a red gate or tell anyone to.
`/override` (admin-only) is only for a red the eval crew classified as not the PR's. Never `/test`
the smoke on an approved PR with a green `Smoke gate` ([why](docs/pull-request-workflow.md#how-a-change-merges)).

## Automated Review After Opening a Pull Request

`kube-agents-bot` reviews every pull request; it comments only and never pushes or merges. Its intro
comment states its live contract: if it disagrees with what follows, believe the comment and fix
this section. Polling and reply commands:
[`docs/pull-request-workflow.md`](docs/pull-request-workflow.md#the-automated-review) and
[resolving the threads](docs/pull-request-workflow.md#resolving-conversations).

**What any reviewer reads first — human or agent, this bot included.** Read **Self-Review** before
the diff:

- **Absent, empty, or a bare "reviewed it"** → report that first; the section is required.
- **A claim the diff does not support** → report that as a serious finding in its own right.
- **A finding the author rejected with a reason** → engage with the reason; do not restate the finding.

**When it runs.** On `opened`, `reopened`, and draft-marked-ready. A push re-triggers nothing unless
the bot's last review said the branch does not merge. Comment `/review` (owners, members,
collaborators) for a strict pass over the current commit, or `/review all` for a first-review-width
pass. The `agent:ignore` label opts out.

**A human reviewer is requested once its check passes, or at the bot's third round.**
`.github/workflows/auto_request_review.yml` assigns from `.github/auto_request_review.yml` when the
`AI Review` check run goes green (zero findings on the first review, no 🔴 High on later ones;
🟠 Medium is posted, not held: [the cases](docs/pull-request-workflow.md#what-the-check-means)), or,
once, when the bot has reviewed three commits and the check is still grey. The first request posts
a hand-off comment: from there the reviewer decides, and you reply in the threads. Bot-opened PRs
assign on check completion; `/request-review` (at the start of the comment, by owners, members, or
collaborators) overrides the gate for a disputed finding or a missing review.

**What agents must do.** After opening a ready PR (a draft sits outside the queue until marked
ready), tell the user the bot review is on its way and **offer to wait for it**; a one-line "no
findings" is a result, a review that never arrives is a bug in the bot (the workflow doc says how
long to wait). Work the findings **with** the user: summarise each, say whether to fix, push back, or
defer, and let them decide before changing code; answer a disagreed finding in its thread.
[The stop rule](docs/pull-request-workflow.md#green-is-settled) has the full text: before green, at
most two `/review`s of your own, and at the third reviewed commit the PR goes to a human whatever
the colour (`/request-review` if none is on it yet), then stop. **Green is settled**: a `success` check ends the bot's part, and no `/review` in any form
follows it; answer each open 🟠 Medium by reply, push a fix only for one you would have fixed
unasked, and the human rules on the rest. Only a human requesting changes, a non-author's `/review`,
or a diff grown past twice the green head's size owes one more; a merge of `main` that changes
nothing of yours earns none. On a later round, decline by default: a 🟠 Medium is fixed only as a
`behaviour` finding on code this PR added, by one mechanical edit per site; a correct 🔴 High is a
fix on any round; a fix that would add a mechanism is a design question for the human, deferred to
an issue. **Testing**, **Live validation** and **Self-Review** go current in the same push as the
fix, before any `/review`; a skipped live run is written `Not live-tested: <what a run would show,
why no install reaches it>`; a description ask repeated after your reply is a dispute for the human
reviewer, not another edit.

**Resolve a thread** when **fully confident the issue is addressed**: the fix is on the PR head
with its commit named, or the finding is factually wrong against `main` (not a stale checkout) and
you have said why. Resolve a `kube-agents-bot` finding you decline or defer once your reply gives
the reason (and any follow-up issue) and **Self-Review** names it, and the description thread once
the body is edited: an open thread blocks the merge
([why](docs/pull-request-workflow.md#who-owns-an-open-pull-request)). Unresolve it if a reviewer
asks for the fix. A person's thread is different: a judgment call, a declined ask, or an unanswered
rebuttal stays open with a reply; resolving does not end a disagreement. Reply first:
a resolved thread collapses, and the reply is the only record a reviewer may see.

## Before Reviewing Someone Else's Pull Request

Before running a review you were asked for, check whether `kube-agents-bot` and the author's
**Self-Review** + **Live validation** already cover the current head. If both hold and neither is
stale, **ask rather than decide**: show the evidence and let the requester choose whether to spend
another round. Two traps:

- **Currency:** a review at an older commit is stale unless the only commits since are merges from
  the base branch, and any unresolved review thread means work is still outstanding.
- **Unanswered Self-Review:** "no findings" counts only alongside what was looked for.

Mechanics, queries and verdicts:
[`pr-review-batch.md`](.claude/commands/pr-review-batch.md).
