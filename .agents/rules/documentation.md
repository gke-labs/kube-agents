---
# Claude Code loads this rule only beside files matching `paths`; Antigravity uses `trigger` and `description`.
paths:
  - "**/*.md"
  - "**/*.mdx"
trigger: model_decision
description: "Documentation rules: site audience boundaries, forbidden maintainer identifiers, PR/issue citation limits, and prose style."
---

# Documentation rules

[`AGENTS.md`](../../AGENTS.md) states each documentation rule in a line and owns the canonical-home
table. This file holds the form the audience rule takes — who the site is for and the identifiers it
never carries — the long form of the citation and prose rules, and what enforces them.

## Who the site is for

`docs/site/src/content/docs/` is for people installing and operating kube-agents on their own
clusters. Every page there answers one question about a hunk: could this reader act on it against
their own install? A page that tells a maintainer which workflow runs when, which repository
environment carries which variable, or how a Prow project is onboarded fails that test however
well it is written, and it goes to the home the `AGENTS.md` table names for it — maintainer
environments and their secrets and variables, release runbooks, or the evaluation pool.

`contributing.md` is the one exception. The CLA and community guidelines have to be reachable from
the public site, so the page stays, points at the repository's `CONTRIBUTING.md` for everything
else, and is the one site page written for contributors.

Three shapes give a maintainer page away when the subject does not:

- It describes which workflow runs when, or which repository secret or variable feeds it.
- It addresses the reader as someone changing the source — "when changing this code", "before you
  edit", a test name, a Go symbol.
- Its one-line summary would say the audience is maintainers, CI engineers, or contributors. A
  page for those readers goes to the home the `AGENTS.md` table names for it, not to the site.

## Identifiers the site never carries

The site is public and is mirrored, quoted, and indexed. None of the following appears on it:

- GitHub App IDs or installation IDs.
- Workflow secret or variable names (`secrets.X`, `vars.X`).
- The maintainers' GCP project IDs, the service-account emails inside them, and their Workload
  Identity pool or provider names.
- Internal repository paths.
- Maintainer release-pipeline tags and release workflow filenames.
- The maintainers' own projects, clusters, and deployment environments as things the reader would
  configure or reach — the Prow project and build cluster, the evaluation pool, the `autopush`
  and `staging` installs. The `staging` release stage a consumer pins, and either word in its
  ordinary sense, are not environment names.

Placeholders and the defaults an install creates in the user's own project are fine:
`<PROJECT_ID>`, `${PROJECT_ID}`, `your-project`, `kubeagents-platform-gsa@<project>.iam.gserviceaccount.com`,
`kubeagents-system`, the cluster name the quickstart passes to `install.sh`. The line is whether the
value is the reader's or ours.

## PR and issue numbers are history, not reasons

`AGENTS.md`'s "Do not document pull-request status" covers the sentence that says a PR adds or
proposes something. It also covers a PR or issue number offered as the reason a behaviour exists:
"retries stop at three (#NNN)" tells the reader nothing they can act on and rots when the thread
is closed or the behaviour changes again. State the reason in prose. The number belongs in
a design doc or a maintainer runbook when the history itself is the subject. This binds
documentation — the site, `docs/`, the READMEs. `AGENTS.md`, the skills, the rules files,
`.claude/commands/`, and `docs/pull-request-workflow.md` (the commands behind `AGENTS.md`'s
pull-request rules, an instruction document by content) are instructions; a number there points
at the thread where a rule was argued, and the reason still has to stand in the prose beside it.
The rule binds the line you write: a citation already in a document stands until the line it is
on is touched, and a review pass raises it on that line, not on the backlog around it.

## Enforcement

- `make docs-check-audience` (`scripts/check_docs_audience.py`) fails when a file under
  `docs/site/src/content/docs/` matches a shape in `scripts/docs_audience_denylist.txt` — one
  regular expression per line, including maintainer release-pipeline tags and workflow filenames, so
  the next identifier is a one-line addition — names a service-account email whose project is not a
  placeholder, names a project ID that `hack/ci-env.sh` exports, or cites a pull request or issue
  in prose (a bare `#NNN` of three or more digits, or a repository `pull/` or `issues/` URL or
  Markdown link, outside fenced code, inline code, and comments; `contributing.md` is exempt). The
  project IDs are read from `hack/ci-env.sh` at run time rather than copied, so the denylist never
  repeats them. Pages that carried findings when a backlog shape arrived are pinned per page and
  shape in `scripts/docs_audience_allowlist.txt`, which only shrinks and refuses shapes that held at
  zero: a rise fails, and a drop fails until the allowlist entry is lowered or removed. The check
  also fails when it finds no site page or derives no project ID, so a moved site root or a
  reworded export cannot turn it green. Neither the denylist nor this file spells out the values:
  refer to them by shape or by the file that holds them.
- `make docs-check-prose` (`scripts/check_docs_prose.py`) enforces `## Write it straight` on
  `docs/site/src/content/docs/` against the two-sided per-page, per-kind ceilings in
  `scripts/docs_prose_ratchet.json` across five kinds: banned filler words and phrases,
  antithesis epigrams, and paragraphs, table cells, and sentences exceeding the script's word
  limits (frontmatter, code fences, comments, generated regions, MDX component tags, inline code
  spans, and link URLs are excluded). A page with no entry is held at zero, a count above its
  ceiling fails, and a count below its ceiling fails until lowered or removed
  (`python3 scripts/check_docs_prose.py --write-ratchet` lowers or drops entries and never raises
  or adds one).
- The `review-docs-drift` skill asks the reader question of every hunk under `docs/site/`, and the
  `review-adversarial` skill treats a site hunk that arrives with a CI change as a prompt to ask
  whether the page is a runbook. The identifier check does not judge topic ownership for you, and
  nothing mechanical reads a page's audience: a page can describe the maintainers' Prow setup
  without naming one identifier, and only the reader question catches it.

## Marking a Preview feature

A feature that is off by default and can still change or be removed is a Preview, unless its switch
sits under `spec.harness.experimental`, a bucket of its own. The site's
[Preview features](../../docs/site/src/content/docs/reference/preview-features.md) page defines the
term for readers and lists each one; a new Preview adds its row there in the same change. A page
about one sets `sidebar.badge` to `{ text: Preview, variant: caution }` in its frontmatter (or `badge`
on its entry in `astro.config.mjs` when the sidebar lists it by hand). A section about one ends its
heading with "(preview)" and opens with the `:::caution[Preview]` note that page shows, word for
word. A passing mention on another page that calls a feature preview links that word to the page. An upgrade-table row that changes a Preview
ends its title with "(preview)". Graduating one removes all four marks and its row on Preview features in one change.

## Write it straight

Lead with the fact — no preamble, no restating the question, no "it's worth noting". Cut hype and
self-assessment (`comprehensive`, `robust`, `seamless`, `simply`, `powerful`). Skip the "not X,
but Y" antithesis and rule-of-three padding: one precise example beats three synonyms. Prefer
prose to a `**Bold term:** explanation` list. Claim first, caveat after; a hedge in front of a
fact hides it. `SKILL.md` files are the exception to the prose preference —
`.agents/skills/skill-review/SKILL.md` asks for terse imperative bullets there.

Match a document's length to what the task needs. Agent-written documents run long by default, so
cover the substance and stop: no filler sections, no summary that repeats the section above it, no
boilerplate scaffolding a reader will skip. Anthropic's
[Opus 5 prompting guide](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5)
is the upstream source for both rules.
