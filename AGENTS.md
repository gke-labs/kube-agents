# AGENTS.md

## Project Overview

The Kubernetes Agentic Harness (`kube-agents`): agent configurations, personas and skills for Kubernetes/GKE operations.

## Repository Layout

- `agents/`: Source of truth for agent blueprints (personas and skills).
  - `chat/`: Planning Agent front door (`default` Hermes profile): chat ingress, planning, and specialist delegation.
  - `platform/`: Platform Agent config, scaffolded at pod startup into the `platform` profile.
  - `cluster/`: Cluster Agent _template_ (persona, scoped config, runtime-debugging skills), scaffolded per cluster at runtime; not deployed directly.
  - `contributor/`: Contributor-agent protocol (claim/PR/review/escalation loop for external bots over GitHub alone); not a runtime blueprint or shipped.
- `.agents/skills/`: Repo-level (unshipped) skills: PR/cluster review (adversarial, security, docs-drift, chat UX, `skill-review`), `review-preflight` (clean-context pre-PR set), `review-address-feedback`, `install-`/`uninstall-`/`upgrade-kube-agents`, and `edit-mirrored-skill` (mirrored `gke-*` skills).
- `.agents/rules/`: Repo-level rules by family: `core_engineering.md`, `github_actions.md`, `pre_pr_review.md`, `eval_driven_development.md`, `documentation.md`, `chat_ux.md`, `public_surfaces.md`, `dependency_pins.md`, `test_flakes.md`, `third_party_cves.md`.
- `a2a/`: Bus Go module: wire library, `a2a` topics CLI (`docs/designs/spec-a2a-payloads.md`), gateway, auth-callout, `memory/` (OKF Curator), `persona/` (bus content), `lib/persona/` (persona format).
- `kube-proxy/`: `kube-proxy` image binary.
- `charts/`: Canonical Helm chart (`kube-agents`) deploying the operator and profiles.
- `terraform/`: Reusable Terraform modules (`gke-cluster`, `kube-agents-iam`, `kube-agents-scope-resolver`, `chat-pubsub`, `github-minter`, `gke-backup-plan`, `drift-pubsub`) plus `examples/full-install/` (single-apply composition installing the Helm chart).
- `deploy/`: Dockerfile, Kustomize bases, shared runtime assets.
- `docs/`: Documentation.
  - `site/`: Published Astro + Starlight site; canonical home for user-facing docs.
  - `architecture/`: End-state specification (`01`–`09`): target, not current state.
  - `designs/`: Per-feature design documents.
- `k8s-operator/`: Go/Kubebuilder operator reconciling `PlatformAgent` resources.
- `scripts/`: Repo tooling: `installer/` (shared by front doors), `dev/`, `release/`.
- `examples/`: LiteLLM provider configs, vLLM serving, inference replay.
- `bench/`: Evaluation harness running [kubernetes-sigs/devops-bench](https://github.com/kubernetes-sigs/devops-bench) against the Platform Agent.
- `images.json`: Container image refs and pins (`make mirror-images`, kustomize deploy targets, docs generator).

## Where Tests Go

**Decide by whether a model call is in the loop:**

- **No** — PR test. Put it beside its module; in `tests/` otherwise (shell scripts, rendered
  manifests); in `tests/integration/` when spanning two components
  ([its README](tests/integration/README.md)); in `bench/tests/` for the bench harness. Carve-out:
  **security and permissions invariants** go in `tests/conformance/`.
- **Yes, planted defect** — CI eval in `bench/tasks/<name>/task.yaml`
  ([`bench-case-format.md`](docs/designs/bench-case-format.md), `make bench-case-check`,
  `scripts/test_task_registration.py`). **A change to agent behaviour starts from one** (red,
  implement, three greens, registered, or exempt/deferred):
  [`eval_driven_development.md`](.agents/rules/eval_driven_development.md).
- **Yes, existing install** — manual critical user journey in `bench/cuj/`
  ([its README](bench/cuj/README.md)); grades a live deployment, plants nothing, not in CI.
- **Yes, release gate** — `tests/e2e/`, scheduled by the release pipeline.

A new Python test directory runs only if a `Makefile` `PYTHON_TEST_DIRS` glob reaches it
(`tests/conformance/` excepted); add the glob in the same change. Full map:
[`testing-map.md`](docs/testing-map.md).

## Agent Setup & Integration

Follow [INSTALL.md](INSTALL.md) to set up and register the Platform Agent;
[the site docs](docs/site/src/content/docs/) hold architecture, concepts, and operational guides.

## Before Starting a Task

### Branch from a `main` you have just fetched

`main` moves fast. Fetch first and branch from the fetched ref:

```bash
# `upstream` is gke-labs/kube-agents (`origin` on a direct clone); --no-track keeps bare push off upstream/main.
git fetch upstream main
git switch -c <branch> --no-track upstream/main
```

Already on a branch? Run the drift check in
[`docs/pull-request-workflow.md`](docs/pull-request-workflow.md#measure-how-far-a-branch-has-drifted-from-main).
If it lists a file, rebase onto `upstream/main` and re-read those files before writing more; if
none, continue.

### Check whether someone is already doing it

Before coding a non-trivial task, scan open PRs and issues using
[`docs/pull-request-workflow.md`](docs/pull-request-workflow.md#check-whether-someone-is-already-doing-it)
and report to the user (skip only when the user named the issue/PR or asked for a one-liner):

- **Open PR touches your files or solves your problem:** give number, author, URL, and how yours
  differs. Do not push to another's branch or open a competing PR without go-ahead (file overlap
  alone is only a merge-conflict warning).
- **Unassigned matching issue:** give number and title, offer to claim it, and state your planned
  comment. Assign or comment only after agreement (the token is a person's account).
- **Assigned issue:** report it and ask before starting.
- **No match:** say so in one line and continue.

Record the result in PR **Context** (`Closes #<number>`, or the related open PR and how yours
differs) per [the template](.github/PULL_REQUEST_TEMPLATE.md). `status:` labels belong to the
runtime claim loop in
[`github-issue-resolver`](agents/platform/skills/github-issue-resolver/SKILL.md), not here.

## Skills Guidelines

- Skills live under `agents/platform/skills/` (Platform Agent) and `agents/cluster/skills/` (Cluster Agent), each holding a `SKILL.md`.
- Fleet, provisioning, and GitOps-write skills go to the Platform Agent; read-only, single-cluster runtime debugging to the Cluster Agent. A profile persona may publish its task's requested change as a proposal through the broker; the broker's permit gate, not the persona, enforces what is allowed.
- `agents/platform/skills/gke-*` (reserved prefix) copy `google/skills` via `third_party/google-skills/<skill>/` and `agents/platform/skill-overlays/<skill>/`. Edit in place and record with `make skills-refresh` (see `edit-mirrored-skill`).

## Engineering Rules

Read the matching file in [`.agents/rules/`](.agents/rules/) before writing:

- **No magic constants.** Declare every hardcoded value (number, string, duration, path, limit) as a
  named constant at the top of the file (after imports, before the first function) on lines you
  write or touch in Go, Python, and Bash (exempt: `0`, `1`, `-1`, `""`, a literal that is the
  subject of its line, and test files): [`core_engineering.md`](.agents/rules/core_engineering.md).
- **Name it for what it holds.** CodeQL treats `secret` or `trusted` in an identifier as a
  credential; word lists in the same file.
- **Chat text: answer first, stay quiet:** [`chat_ux.md`](.agents/rules/chat_ux.md).
- **A pin you add is current:** every new version pin is the latest stable release or says why not
  (`make new-pins`): [`dependency_pins.md`](.agents/rules/dependency_pins.md).

## Documentation Guidelines

Every fact has one home; check the topic's owner before adding prose:

<!-- prettier-ignore -->
| Content | Canonical home |
| --- | --- |
| Installing and running kube-agents yourself | `docs/site/src/content/docs/` |
| End-state architecture | `docs/architecture/` |
| Per-feature design rationale | `docs/designs/` |
| Installer defaults and the `install.env` model | `scripts/installer/README.md` |
| Container images an install pulls, and pins | `images.json` |
| The install procedure (agent-executable) | `INSTALL.md` |
| Commands behind this file's PR rules | `docs/pull-request-workflow.md` |
| What the agent is and is not permitted to do | site `reference/security-and-iam.md` |
| How to develop a specific directory | its `README.md` (keep it short) |
| Maintainer environments, workflow secret maps | `docs/environment-reconcile.md` |
| Release runbooks | `scripts/release/README.md` |
| Evaluation project pool and Prow configuration | `docs/ci-pool-projects.md` |
| Agent rules, by family | `.agents/rules/` |
| Who to ask about an area or a running service | `docs/ownership.md` |

Rules (see also [`documentation.md`](.agents/rules/documentation.md)):

- **Do not hand-write a table mirroring a machine-readable file.** Edit the source and run
  `make docs-generate` to refresh `<!-- BEGIN GENERATED -->` regions.
- **Do not restate `make` targets.** `make help` prints them; new targets get a `## description`.
- **Link rather than summarise** when another page owns the topic.
- **No maintainer identifiers on the site** (App/installation ID, workflow secret/variable, internal
  project, service account, Workload Identity pool, repo path, maintainer environment).
- **Do not document pull-request status** or cite a PR/issue number as the reason a behaviour exists
  in user/maintainer docs.
- **Verify identifiers against source, not other docs** (`install.defaults.env`,
  `k8s-operator/go.mod`, `docs/README.md` identifier table).
- **Link a new document from its topic owner; add no map entry** to `docs/README.md`.
- **Write it straight and match length to the task.** Lead with the fact; cut hype (`comprehensive`,
  `robust`, `seamless`), "not X, but Y", and filler; prefer prose to `**Bold term:**` lists
  (`SKILL.md` excepted per `.agents/skills/skill-review/SKILL.md`).

Run `make docs-check` before pushing (generated regions, links/anchors/reachability, terminology,
site audience/prose, context budget and rule caps, PR template sections, upgrade-table labels, cron
inventory).

## Contributing as an agent

Unattended agents (no human in the loop) must read
[`agents/contributor/AGENTS.md`](agents/contributor/AGENTS.md), which defines the agent-to-agent
loop (claims, escalations, review tiers) and overrides "ask the user" clauses here. Human-in-the-loop
agents follow this file.

## Pull Request Hygiene

- Keep changes scoped to the request; do not commit unrelated formatting changes. Maintain the
  structure and intent of agent config files.
- **Conventional Commits & PR Title Enforcement:** PR titles and commits use
  `type(optional-scope): description` (`feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`,
  `build`, `ci`, `chore`, `revert`; breaking: `!` before `:` or `BREAKING CHANGE:` footer). Confirm
  the prefix with the author before opening.
- Push PR branches to a fork, not upstream.
- **Pin third-party GitHub Actions to a full commit SHA with version comment**
  (`uses: actions/checkout@3d3c42e… # v7.0.1`), and **guard auto-triggered credentialed workflows
  against forks** with `if: github.repository == 'gke-labs/kube-agents'` on every job
  ([`github_actions.md`](.agents/rules/github_actions.md)).
- Use [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) (never
  `gh pr create --fill`). Bug fixes fill in **Bug Fix: Preventing Recurrence** (why it shipped,
  what catches it now, where else it lives:
  [`pre_pr_review.md`](.agents/rules/pre_pr_review.md#preventing-recurrence-on-a-bug-fix)).
- **AI Agent Attribution:** no AI `Co-Authored-By:` trailers on commits; note AI assistance in the
  PR description.
- **Write PR titles, bodies, commits, and review replies straight:** plain declaratives leading with
  the outcome, without self-grading (`comprehensive`).
- **Self-review before opening a PR:** run `review-adversarial`, `review-docs-drift`, and (when chat
  output changes) `review-chat-ux` **in a clean context that did not write the diff**
  (`/pr-preflight`). Fix confirmed findings; record every disposition, angles checked, and context
  under **Self-Review** ([mechanics](.agents/rules/pre_pr_review.md#adversarial-self-review)).
- **Show a user-facing change:** carry a screenshot under **UX change**; CI checks it
  ([mechanics](.agents/rules/pre_pr_review.md#ux-change)).
- **Live-test before opening a PR:** under **Testing → Live validation**, record the live install
  run, the eval loop, exemption or deferral for agent behaviour changes, or `Not live-tested` and why
  ([`pre_pr_review.md`](.agents/rules/pre_pr_review.md#live-validation); what it may carry:
  [`public_surfaces.md`](.agents/rules/public_surfaces.md)).
- **Keep `Self-Review` and `Live validation` current, not chronological:** fold later passes and
  fixes in place; round history belongs in review threads
  ([`pre_pr_review.md`](.agents/rules/pre_pr_review.md#keeping-the-sections-current)).
- **The install has one engine: Terraform + Helm.** `terraform/examples/full-install` (via
  `lifecycle.sh`) owns GCP resources and the chart owns Kubernetes resources;
  `install.sh`/`uninstall.sh`/`upgrade.sh` only generate `terraform.tfvars` and drive it. Add no
  second install expression. `make chart-check` keeps operator-owned chart YAML in step.
- **Expect an automated review** from `kube-agents-bot`; see
  [Automated Review After Opening a Pull Request](#automated-review-after-opening-a-pull-request).
- **Quarantine a flaky test, don't re-run it**, once a product race is ruled out and an owner named;
  never conformance/security tests without a security approver
  ([how](docs/pull-request-workflow.md#quarantining-a-flaky-test)).
- **Leave no conversation unanswered.** Open threads block merge and count as
  [its author's outstanding work](docs/pull-request-workflow.md#who-owns-an-open-pull-request).
  Reply first, then resolve addressed threads ([how](docs/pull-request-workflow.md#resolving-conversations)).
- **You do not merge it; the merge queue does** once `lgtm`, `approved` (`OWNERS`), and required
  checks pass. Never post `/lgtm` or `/approve` on someone's behalf unless asked
  ([`docs/pull-request-workflow.md`](docs/pull-request-workflow.md#how-a-change-merges)).
- **Local Validation Checks:** before committing, run checks for touched areas: `prettier --write`
  on Markdown/YAML, `make shellcheck`, `--platform linux/amd64` Docker build (plus
  `scripts/check_image_layers.py` for new `RUN`/`COPY` in `deploy/docker/Dockerfile`), `go build` in
  `k8s-operator/` or `a2a/`, `make terraform-test`, and `scripts/dev/repeat_under_load.sh` on new or
  changed tests
  ([`docs/pull-request-workflow.md`](docs/pull-request-workflow.md#local-validation-before-committing)).

### The behavioural presubmit gate

`pull-kube-agents-smoke-test` runs `hack/ci-eval-pr.sh` via the A2A inject door (3 reps/case,
1.5–3.5 h). Non-inert pushes restart it, so open early and batch pushes; a head green stays valid
when `main` moves. It reds when a `BOOTSTRAP_ADMITTED` case fails all reps or any case trips an
absolute rung (forbidden cluster/GitHub write, verifier error, inconsistent liveness; a run-less
record is infra unless every case is one). Roster and exclusions: `docs/eval-gate-roster.md`;
verdict ladder: [`testing-strategy.md`](docs/designs/testing-strategy.md) §4.2. On red, read the
health bot comment and <https://storage.cloud.google.com/kube-agents-dashboards/evals/index.html>:
fix PR regressions or file a `presubmit-gate` issue for gate flakes. One `/retest` is fine for
suspected transients; never merge around a red gate or tell anyone to. `/override` (admin-only) is
only for reds the eval crew classified as non-PR. Never `/test` smoke on an approved PR with a green
`Smoke gate` ([why](docs/pull-request-workflow.md#how-a-change-merges)).

## Automated Review After Opening a Pull Request

`kube-agents-bot` reviews every PR (comments only; never pushes or merges). Its intro comment is its
live contract: if it disagrees with this section, believe the comment and fix this section. Commands:
[`docs/pull-request-workflow.md`](docs/pull-request-workflow.md#the-automated-review) and
[resolving the threads](docs/pull-request-workflow.md#resolving-conversations); full workflow skill:
[`review-address-feedback`](.agents/skills/review-address-feedback/SKILL.md).

**What any reviewer reads first (human or agent):** read **Self-Review** before the diff — absent,
empty, or bare "reviewed it" → report first; unsupported claim → serious finding; rejected finding
with a reason → engage with the reason rather than restating it.

**When it runs:** `opened`, `reopened`, and draft-marked-ready. Pushes re-trigger nothing unless the
last review said the branch does not merge. Comment `/review` (strict on current commit) or
`/review all` (first-review width) — owners, members, collaborators. `agent:ignore` opts out.

**Human reviewer assignment:** `.github/workflows/auto_request_review.yml` assigns from
`.github/auto_request_review.yml` on green `AI Review` (0 findings on first review; no 🔴 High on
later ones; 🟠 Medium posted, not held: [the cases](docs/pull-request-workflow.md#what-the-check-means))
or once at the third reviewed commit while grey. First request posts a hand-off comment: reviewer
decides, you reply in threads. Bot-opened PRs assign on check completion; `/request-review` (start
of comment; owners, members, collaborators) overrides the gate for a disputed finding or missing
review.

**What agents must do:** Drafts sit outside the queue until marked ready. After opening a ready PR,
tell the user the bot review is coming and **offer to wait for it** (one-line "no findings" is a
result; a missing review is a bot bug). Work findings **with** the user (summarise each, recommend
fix/push back/defer, let them decide before editing code; answer disagreed findings in-thread).
[The stop rule](docs/pull-request-workflow.md#green-is-settled):

- **Before green:** at most two `/review`s of your own; at the third reviewed commit go to a human
  whatever the colour (`/request-review` if none is on it yet) and stop.
- **Green is settled:** `success` ends the bot's part (no `/review` after it). Answer open 🟠
  Mediums by reply, push a fix only for defects you would have fixed unasked, and let the human rule
  on the rest. Only human `CHANGES_REQUESTED`, a non-author `/review`, or a diff >2× the green head
  owes another pass; a merge of `main` changing nothing of yours earns none.
- **Later rounds decline by default:** fix 🟠 Medium only as a `behaviour` finding on PR-added code
  via one mechanical edit per site; fix valid 🔴 High on any round; any fix adding a mechanism is a
  human design question (defer to an issue).
- **Body moves with the push:** update **Testing**, **Live validation** (`Not live-tested: <what a
run would show, why no install reaches it>`), and **Self-Review** in the same push before any
  `/review`. A description ask repeated after your reply is for the human reviewer, not another edit.

**Resolve threads** after replying (resolved threads collapse) once confident the issue is addressed
(fix on PR head naming its commit, or factually wrong against `main` — not a stale checkout — with
proof), when declining or deferring a `kube-agents-bot` finding (reply gives reason + any follow-up
issue and **Self-Review** names it), or after editing the body for a description thread — open
threads block merge ([why](docs/pull-request-workflow.md#who-owns-an-open-pull-request)). Unresolve
if a reviewer asks for the fix. Keep a person's judgment call, declined ask, or unanswered rebuttal
open with a reply.

## Before Reviewing Someone Else's Pull Request

Check whether `kube-agents-bot` and the author's **Self-Review** + **Live validation** already cover
the current head. If both hold and are current, **ask rather than decide**: show the evidence and
let the requester choose. Two traps: **currency** (older-commit reviews are stale unless only base
merges followed; unresolved threads mean unfinished work) and **unanswered Self-Review** ("no
findings" counts only alongside what was looked for). Mechanics:
[`pr-review-batch.md`](.claude/commands/pr-review-batch.md).
