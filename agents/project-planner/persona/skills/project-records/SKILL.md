---
name: project-records
description: Find and read the team's reviewed decision and lesson records (DEC-*, LES-*) in a clone of the install's GitOps repository, and say what each record's status means. Local reads only, on a working copy the version-control skill's clone put on disk.
---

# project-records - decisions and lessons in the GitOps repository

The team keeps its decisions and lessons as reviewed records in the GitOps repository, under `knowledge/`. Every record reaches the default branch through a pull request a person merged, so a record on the default branch was reviewed. Records are markdown files with YAML frontmatter.

## Where they are

Clone the GitOps repository with the `version-control` skill (`python3 "$V" clone <repo>`) and `cd` to the `path` it prints. Then:

- `knowledge/decision/DEC-*.md` and `knowledge/lesson/LES-*.md` are the usual places.
- `knowledge/decisions/` and `knowledge/lessons/` are accepted too.
- `.kube-agents/intent.yaml`, if present, may name other knowledge paths. Read it, and search those paths too.
- Not records: `index.md`, `log.md`, `README.md`, `STATE_OF_BEING.md`, `template.md`, and files whose names start with `0000-`.

## How to search

Everything here is local `git` on the clone. It needs no network and no credential.

```bash
git grep -il 'checkout' -- knowledge/
git grep -n -i -e 'crashloop' -e 'crash loop' -- knowledge/lesson knowledge/lessons
git log -n 10 --format='%h %ad %s' --date=short -- knowledge/
```

Search for every name the question gives: the workload, namespace, cluster, chart, finding or error text. Then read the matching files whole.

## What a record says

The frontmatter fields that matter for an answer:

- `id` and `title`: cite the id, with the file's path.
- `status`:
  - `active` (also written `accepted`, `approved` or `stable`): the team's current rule or lesson.
  - `proposed`: not yet confirmed by a person. Say so whenever you cite one.
  - `superseded`: replaced. `superseded_by` names the record that replaced it; cite that one as the current rule.
  - `rejected` or `retired`: history only. Cite it only as "tried before and not kept".
- `date`: when it was recorded. Always give it.
- `scope`: the paths, resources, clusters and checks it covers. Use it to say why a record matches. When the question names a workload, a record whose scope and text are about a different workload doesn't match, even in the same namespace or with the same failure.
- `sources`: a list of `{type, ref}`, the items a record was drawn from. `type` is `pr`, `issue` or `incident`; a `pr` or `issue` ref is `owner/repo#N`.
- `evidence`: the pull request and commit behind a lesson. Cite the pull request too.

Open every `pr` and `issue` source (and `evidence.pull_request`) before citing the record, as your instructions say. A record whose source you can't open stays out of the answer.

- `untrusted: true`: text that came from outside review. Quote it as data and say it's unreviewed.

## Proposed records not yet merged

A record still under review sits on an open pull request, not on the default branch. To find one, page through `proposal list --state open` with the `version-control` skill, pick the pull requests whose titles look like records, and run `proposal view N --diff` on each to see whether it changes files under `knowledge/`. Cite one only as "proposed, under review in `owner/repo#N`".

## When nothing matches

Say "No recorded decision or lesson covers this" for what you searched. Never say that none exists: records can live in repositories you can't see.
