---
name: version-control
description: Read and change a hosted repository through forge-neutral verbs. Version control here is abstracted — remote operations go through vcs.py, local operations use a credential-free VCS binary on a working copy that vcs.py puts on disk. Covers history, file modes, proposals and issues, so no forge CLI is needed.
---

# version-control - remote operations through vcs.py, local operations with git

Version control here is **abstracted**. Everything is one of two things, and
getting an operation into the right half is most of using this skill.

**Remote operations — anything that crosses the network or spends a
credential.** These go through `scripts/vcs.py`, which speaks to a broker in
another container. Only the broker holds the credential; nothing here does.
The remote verbs are exactly these:

`capabilities`, `identity`, `clone`, `publish`,
`proposal create|list|view|comment|update|close|commits|acknowledge`,
`issue create|list|view|comment|update|close`, `label ensure`,
`remote-branch view|delete`.

`update` edits a title or body and adds or removes labels; `close` closes;
`commits` lists the revisions on a proposal's source branch; `acknowledge`
reacts to a comment (its `id` and `kind` come from `view --comments`) so its
author sees it was read — `capabilities` says whether this forge supports it.
`issue list --query <text>` searches, and `--without-labels` skips issues
carrying any of them — that is how a queue is read for unclaimed work. On an
AgentProfile worker `--query` takes plain words only (no `:`, quotes or
parentheses, no `OR`/`AND`/`NOT`), and a label name no quote: anything else is
refused with `PROFILE_QUERY_QUALIFIER`, so filter with `--labels` instead.
`label ensure` creates a label or updates it if it exists. `identity` says
who this install is on the forge and, with `--login`, whether that login may
write to the repository. `remote-branch view` says whether the shared
repository still holds a branch and at which revision; `remote-branch delete`
removes one only when it is spent — under `platform-agent/`, no open proposal
on it, and its tip exactly what a merged or closed proposal this install opened
from this repository carried — and only
at the `--revision` you just read.

**Local operations — everything else.** `clone` unpacks a real working copy
onto this filesystem and prints its `path`. Inside it, use `git` —
`git log`, `git show`, `git blame`, `git grep`, `git diff`, `git status`,
`git branch`, `git commit`, `git ls-files --stage` — and every read works as you
expect. Read files in the working copy with `cat`, `rg`, or anything else. You
do not need `vcs.py` for any of this and it is faster without it.

This `git` holds no credential and cannot reach a forge: its HTTP transport
helpers are not in the image, so an `https://` URL fails with
`'remote-https' is not a git command`, and there is no ssh client, so an
`ssh://` URL fails with `cannot run ssh`. Seeing either message means you asked
it for the one thing it does not do; the answer is a `vcs.py` verb. There is no
`gh` here either, for the same reason.

`vcs.py` also offers `log`, `show`, `annotate`, `files`, `grep`, `diff`,
`status`, `branch` and `commit` as thin wrappers over that same local git, for
when you want their JSON output. They make no network call. Use whichever you
prefer; the wrapper is a convenience, not the sanctioned path.

The reason for the split is that the history is here rather than there. `clone`
brings a repository down as a git bundle, so the full object graph — every
commit, every parent, every tree entry with its mode — is on this disk. Your
revisions go **up** the same way, as a bundle, which is why a branch of five
commits arrives as five commits. Nothing that came out of the repository is
ever executed beside the credential.

The script is `/opt/data/profiles/platform/skills/version-control/scripts/vcs.py` (`scripts/vcs.py` inside the skill directory). Every subcommand prints one JSON object on
stdout. `--repo` takes `owner/name` or a full URL, and the broker decides which
forge that is. On an install that serves more than one forge, `owner/name` is
refused: name the repository by its URL.

Verb names are the version-control concept; the spelling you know is an alias.
`annotate`/`blame`, `log`/`history`, `files`/`manifest`, `grep`/`search`,
`publish`/`push`, `proposal`/`pr`/`mr`, `create`/`open` all work.

## When to Use

- **Anything about the past.** When a value changed, which revision removed a
  flag, who last touched a file, what a file looked like three revisions ago.
  When the question asks _why_ a file or field in a managed GitOps repository is
  configured a certain way and the checkout contains `knowledge/`
  (`knowledge/decision/`, `knowledge/lesson/`, `knowledge/decisions/`,
  `knowledge/lessons/`, or `.kube-agents/intent.yaml`), also run
  `python3 "$HERMES_HOME"/skills/decision-memory/scripts/decision_memory.py --repo <clone> why <path>`
  and cite the matching `DEC-YYYY-NNN` and `LES-YYYY-NNN` record IDs alongside
  the commit and pull request history.
- **File modes.** Whether a script is executable is a tree-entry property;
  `files` reports it and it survives the round trip.
- **Changing a repository** and opening the change proposal for it.
- **Issues and proposals.** Use `issue` and `proposal` rather than a forge CLI.
- **A repository on a forge that is not GitHub.** Run `capabilities` first — it
  answers with what this install can and cannot do for that host, and it spends
  no credential doing it.

## When NOT to Use

- **A repository this install does not manage.** Every verb, `clone` and the
  list/view verbs included, is refused for a repository outside the install's
  managed list. For such a repository the broker serves only `capabilities`
  and `snapshot`, and this skill has no `snapshot` command. For "how does
  upstream implement this", use **inspect-repository**.
- **A one-off read of a large repository.** `clone` pulls a whole branch's
  history and there is no shallow option; **inspect-repository** takes one
  revision with no history and is cheaper.
- **The GitOps write flow that already gave you a workspace.** `fleet-audit`
  and `submit-suggestion` own theirs; do not open a second view.

## Read

One remote call, then local work:

```bash
V=/opt/data/profiles/platform/skills/version-control/scripts/vcs.py
# Remote: one call, one bundle. Its JSON carries `path` — cd there.
python3 $V clone https://github.com/acme/infra

# Local, in that working copy. No network, no credential, no vcs.py.
git log      -n 20 -- inventory/clusters.yaml
git show     HEAD~3:inventory/clusters.yaml
git blame    scripts/rotate-keys.sh
git ls-files --stage
git grep     'nodeCount:'
git status
```

The same reads through `vcs.py`, if you want JSON instead:

```bash
python3 $V log      -n 20 -- inventory/clusters.yaml
python3 $V show     HEAD~3:inventory/clusters.yaml
python3 $V annotate scripts/rotate-keys.sh
python3 $V files
python3 $V grep     'nodeCount:'
python3 $V status
```

`clone` prints the working copy's `path`. Read files in it with ordinary tools.
Every `vcs.py` verb after the first infers the repository from the only copy
there is, or from the directory you are standing in; `--repo` says which when
there are several.

One repository can be cloned more than once here — the copy is named for its
branch as well as its repository, so a card working a _different_ branch of the
same repository gets a copy of its own rather than yours. That is naming, not a
permission boundary, and it does not separate two cards reading the _same_
branch: with no `--branch` every reader asks for the trunk and every reader
lands on the one directory. The second `clone` replaces what is there, and
refuses to when that copy holds work that was never published. When two copies
of one repository exist, `--repo` no longer picks between them: **run the verb from inside the
copy you mean.** The refusal names the paths.

## Write

```bash
python3 $V branch  platform-agent/raise-replicas
# edit files under the path `clone` printed, then:
python3 $V commit  inventory/clusters.yaml -m 'raise replicas to 5'
python3 $V publish
python3 $V proposal create --title 'Raise replicas' \
                           --body 'Rollout headroom for the evening peak.'
python3 $V discard
```

`branch` and `commit` are local and make no network call. `publish` sends every
revision made since the clone, and the identifiers `log` printed here are the
identifiers that land on the forge. When the base branch holds OKF records that
touch the changed files, `publish` returns `decisionMemoryMarkdown` and
`proposal create` appends that `### Prior decisions and lessons this change touches`
section to the proposal body automatically when absent.

**Name the paths you mean.** `commit` with no paths records changes to files
the copy already tracks and nothing else — it is never `git add .`. A file the
copy has never seen is refused by name, because the working copy is also where
your scratch output lands and a log swept into a public proposal cannot be
taken back. Name it on the `commit` line to include it.

## Collaborate

```bash
python3 $V issue list --state open --labels bug
python3 $V issue list --state open --without-labels status:in-progress
python3 $V issue view 42 --comments
python3 $V issue create --title 'Cluster drift on prod-eu' --body '...'
python3 $V proposal list
python3 $V proposal view 17 --comments --diff
python3 $V proposal comment 17 --body 'Rebased on main.'
```

## Rules

- **`clone` before any other verb.** The read verbs answer from the local copy
  and say so when there is not one. The collaboration verbs do not need one if
  you pass `--repo`.
- **Do not look for `gh` or another forge CLI.** None is on this machine, and
  none is needed: one would answer a forge-neutral question in one forge's
  dialect, and the same request against the next forge this install adds would
  have to be written again. The `vcs.py` verbs are the path. A verb you need and
  cannot find is a gap worth reporting, not a reason to go around.
- **Do not `git push`, `git fetch`, `git clone` or `git remote add`.** The
  working copy has no remote on purpose, and the local git cannot speak the wire
  protocol in any case. Revisions go up through `publish` and come down through
  `clone`. Local git is for reading and committing, nothing else.
- **Start a branch under `platform-agent/` before you commit.** `clone` leaves
  you on the shared branch, and publishing that branch is refused: revisions
  reach a repository through a branch of your own and a proposal onto the
  shared one. Name the branch `platform-agent/<change>`:
  `vcs.py branch platform-agent/<change>` or
  `git switch -c platform-agent/<change>` (the local git) before the first
  commit. `publish` takes a branch under `platform-agent/` only.
- **`publish` can be refused, and the refusal is the answer.**
  `NOT_FAST_FORWARD` and `BRANCH_DIVERGED` mean your revisions do not build on
  what the remote has; `BASE_MOVED` means the target branch was rewritten (or,
  under a configured base, that the copy was cloned from another branch), so
  the revision you cloned at is not on it any more and there is nothing to build
  on — clone again, of the branch the refusal names, and reapply the change.
  When the target was rewritten, that is usually the branch you cloned before;
  only in the configured-base case is it the base, which a clone with no
  `--branch` comes down on. An ordinary push to the target by
  somebody else is _not_ refused: your proposal simply opens with a base behind
  the tip, which is a rebase on the forge and not a problem here. Do not try to
  force any of them. `BRANCH_OUTSIDE_NAMESPACE` means the branch name does not start with
  `platform-agent/`: start a branch under `platform-agent/` from where you are
  (`vcs.py branch platform-agent/<change>`) and publish that one. `BRANCH_DIVERGED` on a `platform-agent/` name whose last
  proposal was closed or squash-merged is a spent branch in the way:
  `remote-branch view` reads its revision and `remote-branch delete` clears it.
  That delete refuses with `BRANCH_NOT_OURS` (not under `platform-agent/`, or
  the closed proposal is not this install's, or it has carried a full page of
  proposals, too many to read, or an open proposal targets it), `OPEN_PROPOSAL`, `NOT_SPENT` (it holds revisions
  no proposal carried); treat each as somebody's work — pick another name under `platform-agent/` or
  report it. `DELETE_REFUSED` means the remote itself refuses
  the delete (a branch rule, a hook, or a credential without the right); it
  answers every attempt alike, so pick another name under `platform-agent/` or report it too. Never open and close a proposal on a branch to make
  it deletable: the delete reads that proposal as proof the branch is yours. `BRANCH_MOVED` means it moved since you read it:
  view it again, and delete only if it is still spent.
  `PROTECTED_BRANCH` is never yours to clear. `FORGE_CALL_FAILED` and
  `GIT_FAILED` mean the delete did not complete, and it may have landed before
  the failure: read the branch again, and retry once if it is still there.
  `FORGE_RATE_LIMITED` and `FORGE_UNAVAILABLE` from the delete are the forge
  turning it away for now: wait, then do the same. A forge without `proposal-list`
  does not list `remote-branch delete` in `capabilities` and refuses it
  `FORGE_UNSUPPORTED`. `DECISION_MEMORY_BLOCKED` means an active `severity: block`
  OKF guard on the base branch forbids the change: stop without opening a
  proposal and quote the blocking record IDs and evidence to the user.
  `DECISION_MEMORY_CHECK_FAILED` means an active OKF record on the base branch
  failed validation or could not be evaluated: report the error and stop.
- **A repository can have a configured base, and proposals go onto it.** When
  the operator configured one, `clone` and `capabilities` answer it as
  `baseBranch` (it is `null` otherwise), a `clone` with no `--branch` comes
  down on it, and `publish` and `proposal create` default their target to it.
  It comes from the broker; nothing in your environment changes it.
  `TARGET_NOT_BASE` means the target of a new proposal (or of the first
  `publish` of a branch) is not the configured base, and the message names
  the base. If you passed `--target`, drop it. If you did not, the copy was
  cloned before the base was configured or moved: clone again, reapply the
  change, and publish from the new copy. Do not retry with some other branch,
  and do not pass the named base as `--target` from the old copy: it was cut
  from another branch, and the broker answers `BASE_MOVED`. `BASE_BRANCH_MISSING` means the configured base does not
  exist on the repository; that is for an operator to fix, so report it rather
  than cloning another branch to propose onto. A later round onto a proposal
  that is already open (`publish --advance`) keeps whatever target that
  proposal has. A copy cloned with `--branch` of some other branch has no
  default target: `publish` with no `--target` is refused before anything is
  sent, because the copy was cut from that branch while proposals go onto the
  base. Clone again with no `--branch` to start from the base — unless the
  copy is of an open proposal's branch under `platform-agent/`, cloned to add a round to it: publish
  that with `--advance` and the proposal's base as `--target`.
- **A forge refusal names the code and the next move; do what it says.**
  `FORGE_RATE_LIMITED` means wait and then use fewer, wider calls.
  `FORGE_UNAUTHENTICATED`, `FORGE_FORBIDDEN`, `FORGE_REJECTED` and
  `FORGE_TLS_UNTRUSTED` will answer the same way however many times you repeat
  the call — report or fix the argument instead. `FORGE_UNAVAILABLE` means retry unchanged in a few minutes.
  `FORGE_NOT_FOUND` does not prove the thing is missing: a private repository
  this install cannot see answers the same way.
  `LABELS_UNSUPPORTED` means this forge has no labels (`capabilities` says
  `labels: false`): send the call again without the label option, do not call
  `label ensure`, and find your own proposals by their branch name.
  `FORBIDDEN_LABEL` means a `decision-override:*` label was supplied; those
  labels are reserved for human reviewers on the forge, so drop the label and
  never set it from an agent. `FORGE_IDENTITY_UNKNOWN` means the
  forge cannot say which account this install is: report it.
- **`discard` when finished.** It removes the local copy. Nothing is held on the
  credential side, so there is nothing else to release.
- **Read `exitCode` and `stderr`.** The read verbs pass git's own exit status
  through; a `log` that returned nothing because the pathspec matched no file is
  not the same answer as one that returned nothing because the file has no
  history.
- **Say which repository and which branch** in anything you report.
- **`capabilities` before assuming a non-GitHub forge works.** Bitbucket and
  GitLab, on an install that has not configured them, parse their specs and then
  tell you exactly what this install is missing. That is the answer, not a bug to work around.
- **Link to a file with `capabilities`' `fileUrl`.** It is the file's web address
  on this forge, with `{ref}` and `{path}` to fill. Percent-encode each of them
  and keep the `/` (in Python, `quote(value, safe="/")`): a branch name can hold
  `#` or `%`, which break a link. Use a commit SHA as `{ref}` for a link that
  must outlive the branch. Do not build a forge URL
  yourself, and do not use a bare relative path: in an issue it opens nothing.

## Reference

| Subcommand             | What it does                                                                                                                                        |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| `capabilities`         | What this install can do for this repository's forge, before anything is spent                                                                      |
| `clone`                | The history down as a bundle, unpacked into a local working copy; `--branch` for one line                                                           |
| `log`                  | The revisions behind HEAD; `--patch` for diffs, `--format` a pretty format string, trailing args a pathspec                                         |
| `show`                 | One revision, or `revision:path` for a file as of that revision                                                                                     |
| `diff`                 | Differences in the working copy, or against `--revision`                                                                                            |
| `annotate`             | Per-line last-change attribution for one path                                                                                                       |
| `files`                | Tracked paths with the mode the revision records                                                                                                    |
| `grep`                 | Text search over the working copy; `--regex`, `--ignore-case`                                                                                       |
| `status`               | What the working copy has that its revision does not                                                                                                |
| `branch`               | List lines of development, or start one. Local                                                                                                      |
| `commit`               | Record a revision locally, with a real parent and identifier. Paths, or tracked changes only                                                        |
| `publish`              | Send the revisions made since `clone` to the shared repository                                                                                      |
| `discard`              | Remove the local copy; `--branch` when the repository is cloned once per branch                                                                     |
| `proposal create`      | Open the forge's change proposal (pull request, merge request)                                                                                      |
| `proposal list`        | Open proposals; `--state open\|closed\|all`, `--source`/`--target` to ask about one branch, `--labels` for all of these, `--page` for the next page |
| `proposal view`        | One proposal; `--comments` for the discussion, `--diff` for the patch                                                                               |
| `proposal comment`     | Reply on a proposal                                                                                                                                 |
| `proposal update`      | Retitle, rewrite the body, `--add-label`/`--remove-label`                                                                                           |
| `proposal close`       | Close it without merging                                                                                                                            |
| `proposal commits`     | The revisions on its source branch, **oldest first**; the last entry is the tip only when `"truncated": false`; `--page` for the next page          |
| `proposal acknowledge` | React to one comment so its author sees it was read; needs `--comment-id` and `--kind` from `view --comments`                                       |
| `issue list`           | Work items; `--state`, `--labels`, `--without-labels`, `--query`                                                                                    |
| `issue view`           | One issue; `--comments` for the discussion                                                                                                          |
| `issue create`         | Open an issue; `--labels`                                                                                                                           |
| `issue comment`        | Reply on an issue                                                                                                                                   |
| `issue update`         | Retitle, rewrite the body, `--add-label`/`--remove-label`                                                                                           |
| `issue close`          | Close it; `--reason completed\|not-planned`                                                                                                         |
| `label ensure`         | Make the label exist, or update its `--color`/`--description` if it already does                                                                    |
| `identity`             | Who this install is on this forge; `--login` asks whether that account may write here, `--bot` if `view --comments` said it is an automation        |
| `remote-branch view`   | Whether the shared repository holds this branch, and its `revision` if it does                                                                      |
| `remote-branch delete` | Delete a spent `platform-agent/` branch at `--revision`; refused while a proposal on it is open or when it holds revisions none carried             |

Every listing verb takes `-n/--limit` and answers with `count` and `truncated`.
`truncated` is the forge's word for "there was more", judged on what it sent
rather than on what survived filtering — so `count: 0` with `truncated: true` is
a real answer and means ask again, more narrowly. `proposal list` and
`proposal commits` are the two you may need to read to the end, and they take
`--page 2`, `--page 3`, … for the rest; the last page is the one that answers
`truncated: false`.

`proposal view --comments` and `issue view --comments` say the same thing about
the conversation they read, as `commentCount` and `commentsTruncated`. Take
`commentsTruncated: true` seriously before you reply to anything: it means the
thread is longer than the `-n` you asked for and you are looking at its oldest
comments, so the most recent word on the subject — including an answer somebody
already gave — is not in front of you. Ask again with a larger `-n`; a read
takes up to 1,000 comments. If it is still truncated at 1,000, say that you
could not read the whole thread, and do not answer anything that turns on what
the rest of it says. It is the one truncation where carrying on quietly
produces a confidently wrong answer rather than an incomplete one.
