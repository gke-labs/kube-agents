# project-planner persona

The persona of the `project-planner` AgentProfile: a read-only profile that a chat session consults for the install's own history. It answers "is anyone already working on X?", "what happened last time with Y?", who owns a thing and what the team decided, from the managed repositories' issues and pull requests and the decision and lesson records in the GitOps repository's `knowledge/`. On a project repository the broker admits only `clone` and `snapshot`, so the planner reads its `knowledge/` records from a clone and none of its issues or pull requests. Asked for a record or a plan, it drafts the file for a person to commit to the project repository. [`instructions.md`](instructions.md) is the answer it gives and the rules it keeps.

It's published as the `persona-project-planner` image (`a2a/Dockerfile.persona-project-planner`): this directory under `/files`, on the base image that `images.json` pins for the persona images, as `persona-cluster`, `persona-tse` and `persona-fleet-audit` are. The chart renders the profile when `profiles.projectPlanner.enabled` is set (`charts/kube-agents/README.md`).

`persona.yaml` declares the answer's opening lines (`answer.opensWith`): the lines `instructions.md` tells the model to start with, which are a question's three verdict lines, the weekly review's digest header, `[SILENT]` and its failure line, and a record or plan proposal's two openings (a plan reply reuses the record proposal's). The worker withholds a reply that opens any other way, so working written ahead of the answer never reaches the asker (see `answer.opensWith` in the [persona format](../../../a2a/lib/persona/README.md)). `project_planner_persona_test.go` keeps the list and those lines the same. A harness image older than the field refuses the persona at load, so move the persona and harness images together.

`skills_manifest.sha256` is this directory's content manifest, which the profile worker checks the image's files against at start ([Content manifest](../../../a2a/lib/persona/README.md#content-manifest)). After changing any file here, run `make persona-manifests` (or `make docs-generate`, which runs it) from the repository root; `a2a/cmd/persona`'s tests fail until the manifest matches.

## The skills

- [`skills/version-control/`](skills/version-control/SKILL.md) is a copy of the cluster persona's skill, `SKILL.md` and `scripts/vcs.py`, byte for byte. `a2a/lib/persona/coreagent/project_planner_persona_test.go` holds the copy to its source. The instructions forbid its write verbs. The broker refuses them unless the task's credential carries the change permit.
- [`skills/project-records/`](skills/project-records/SKILL.md) is the persona's own: where the GitOps repository keeps decision and lesson records and how to read their status.
- [`skills/project-review/`](skills/project-review/SKILL.md) is the weekly review a built-in schedule runs: what to look for, the digest's shape, and `scripts/planner_state.py`, which keeps the review's state in the audit-report store between runs and holds the digest's caps. Its `plans` command reads each active plan's open phase and gate from one revision of the project repository clone, through `skills/version-control/scripts/vcs.py` for pull request and issue states; a `record-active` or `quiet-for` item reads as unknown for now. A plan file outside the shape `plan` writes, roots `intent.yaml` leaves uncertain, or a tree that may not fit one broker snapshot means no plan is read, and each plan keeps its last result. `save` reads them again and records each plan's result, and refuses a silent run when a result changed. The digest's plan lines are `save`'s own: it puts the changed plans' lines after the header and prints the digest the run answers with, and it refuses a digest with a line that reads as a plan line in any spelling. Its tests are in `agents/project-planner/scripts/`, outside the image.
- [`skills/record-proposal/`](skills/record-proposal/SKILL.md) answers a person who asks for a record: the ready-to-commit file, its path and a GitHub new-file link on the project repository, from `planner_state.py proposal`. The person opens the pull request; the persona writes nothing.
- [`skills/project-plans/`](skills/project-plans/SKILL.md) answers a person who asks for a plan: the drafted `knowledge/plan/` file (first phase approved, the rest not), its path and a new-file link, from `planner_state.py plan-proposal`. The person opens the pull request; the persona writes nothing.

## Plans

A person can ask the planner to plan a change rolled out in phases: "plan rolling this fix to staging, then prod". A plan is a project record at `knowledge/plan/PLN-YYYY-NNN.md` on the project repository: an intent, the sources it rests on, and one to six phases, each with a gate that says when the phase is done. [`docs/designs/memory.md`](../../../docs/designs/memory.md) has the record's fields and the gate kinds.

1. The planner opens the sources the person names, or the ones the change rests on, and drafts the phases and their gates. Its instructions have it cite only pull requests and issues it opened or the person named, and records it read in the project repository; the script checks each reference's shape, not that it was read.
2. It replies with three things: the plan file, its path and a GitHub new-file link on the project repository. The file reads `status: active`, with its first phase approved and the rest not. `planner_state.py plan-proposal` builds the file and refuses a plan whose frontmatter the curator would reject. Choosing an id no other plan holds is left to the planner: of two plans with one id, the curator keeps the first by path.
3. The person opens the pull request from the link. While it's open the plan is only proposed, and merging it approves the plan and its first phase. Whoever the install lets merge on the project repository approves; the planner checks no approver of its own.

The planner never commits, pushes, publishes or branches, and never opens, comments on or updates a pull request or an issue, whatever the request says. Asked to, it says it can't and gives the three things above.

## What it needs before it runs

Every version-control verb needs a task credential from the dispatcher, and a consult names no cluster. The profile's `spec.repositoryReads: true` (the chart's default for this profile) has the dispatcher mint its read-tier tasks a repository-read credential: the broker admits it to the version-control read verbs alone, and never to a write. Without the opt-in, every read is refused and the persona says it can't read.

## What it reads, and what it doesn't

It reads only what the install's managed and project repositories hold, through the credential broker's version-control verbs. It reads no cluster, no context repository, and no Hindsight memory. Its answers are bounded by the profile's tier and the install's scope, not by what the asking person may see.
