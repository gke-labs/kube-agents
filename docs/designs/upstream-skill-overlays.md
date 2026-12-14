# Upstream skill overlays

> **STATUS — implemented.** `scripts/skill_overlay.py`, the `make skills-*` targets and both
> checks in `validate` run on `main`, and every `gke-*` skill is mirrored with them;
> `scripts/sync-upstream-skills.py` and its string registries are gone. The weekly job and robot
> conflict flow under "Future work: scheduled sync" are not built. The implementation
> plan is tracked in
> [#2374](https://github.com/gke-labs/kube-agents/issues/2374); the policy questions it answers
> were raised in [#1450](https://github.com/gke-labs/kube-agents/issues/1450).

## Context

| Question   | Answer                                                                                                                                                                                                                     |
| ---------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| What       | The 32 `gke-*` skills under `agents/platform/skills/` are copies of `skills/cloud/gke-*` in [`google/skills`](https://github.com/google/skills), the repository the removed `scripts/sync-upstream-skills.py` synced from. |
| Constraint | Another team maintains `google/skills`; it accepts issues but no external pull requests. Our changes (credential proxy, `$HERMES_HOME`, routing to our own skills, persona rules) live here for as long as the skills do.  |

## What happened before this design

The sync script shallow-cloned upstream's default branch, deleted each local `gke-*` directory,
copied the upstream one over it, then re-applied our changes from Python string constants. The
faults below are written in the present tense of that script.
F1, F5 and F6 below are visible in the picture; the rest are what the script lacks.

```mermaid
%%{init: {'flowchart': {'curve': 'basis'}}}%%
flowchart LR
    UP["📦 <b>google/skills</b><br/>default branch HEAD"] -->|"shallow clone<br/>(no commit recorded)"| PRE{"every registered<br/>snippet found<br/>exactly once?"}
    PRE -->|no| STOP["⛔ sync aborts<br/>a person rewrites<br/>the Python string"]
    PRE -->|yes| WIPE["🗑️ delete local<br/>gke-* directory"]
    WIPE --> COPY["📄 copy upstream<br/>skill"]
    COPY --> SUB["🔁 exact-text<br/>substitutions"]
    SUB --> FOOT["➕ append<br/>footers"]
    FOOT --> TREE["📁 <b>agents/platform/skills/gke-*</b>"]

    classDef bad fill:#F43F5E,stroke:#BE123C,color:#fff;
    classDef plain fill:#475569,stroke:#334155,color:#fff;
    class STOP bad;
    class UP,WIPE,COPY,SUB,FOOT,TREE plain;
```

| #   | Fault                             | Effect                                                                                                                                                                                                                                                                                                                                                                              |
| --- | --------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| F1  | No upstream commit recorded       | Each change is found by exact text, not line numbers, and the plain upstream text is discarded after the sync. The stored old snippet is the only trace of the common ancestor, so any upstream edit inside it — even to lines we kept — stops the sync until a person rewrites the Python string. Nor does the repo record, or let anyone verify, which upstream version it ships. |
| F2  | Changes live in the script        | About 240 of the script's 754 lines are skill text, away from the skills they change. Substitutions edit `SKILL.md` only, and each new kind of edit has needed a new registry (`SKILL_SUBSTITUTIONS`, `SKILL_FOOTERS`, and a third, `SKILL_FILE_SUBSTITUTIONS`, was proposed).                                                                                                      |
| F3  | One shared file                   | Every local change and most syncs edit the script, so parallel skill PRs conflict there.                                                                                                                                                                                                                                                                                            |
| F4  | Unregistered edits are not caught | Tests check each registered substitution and one of the five footers. A direct edit to a mirrored file passes review and is lost on the next sync.                                                                                                                                                                                                                                  |
| F5  | Upstream adoption is mishandled   | An adopted substitution is skipped silently and stays in the script forever; an adopted footer is appended a second time (only its marker is checked).                                                                                                                                                                                                                              |
| F6  | Prune by name                     | Any local `gke-*` directory upstream lacks is deleted on the next sync, so a skill we write with that prefix is lost.                                                                                                                                                                                                                                                               |
| F7  | Manual, all-at-once sync          | One run refreshes every skill from `HEAD`, and nothing schedules it, so new upstream skills arrive only when someone runs it. One drifted snippet aborts the whole run, for every skill, and the error goes only to the runner's terminal: no issue, no notification.                                                                                                               |

As of 2026-10-05, every stored snippet still matches upstream's latest version: the upstream edits since the last sync were all outside them. F1 is about the next edit inside a snippet, not a current breakage.

## Proposed design

```mermaid
%%{init: {'flowchart': {'curve': 'basis', 'nodeSpacing': 40, 'rankSpacing': 50}}}%%
flowchart LR
    GH["📦 <b>google/skills</b><br/>skills/cloud/gke-*<br/>maintained by another team"] -->|"make skills-sync<br/>(pin bump PR)"| L1

    subgraph REPO["kube-agents repository"]
        direction LR
        L1["① <b>Upstream copy</b><br/>third_party/google-skills/&lt;skill&gt;/<br/>byte-identical at the pin"]
        L2["② <b>Overlay</b><br/>agents/platform/skill-overlays/&lt;skill&gt;/<br/>upstream.lock<br/>NNNN-*.patch · append.md"]
        L3["③ <b>Generated skill</b><br/>agents/platform/skills/&lt;skill&gt;/<br/>= ① + ②, committed"]
        L1 --> L3
        L2 --> L3
    end

    L3 -->|"Dockerfile COPY<br/>(unchanged)"| IMG["🐳 <b>Platform Agent image</b>"]
    CHECK["✅ <b>make skills-check</b><br/>presubmit"] -.->|"① + ② == ③ ?"| L3

    classDef up fill:#475569,stroke:#334155,color:#fff;
    classDef mirror fill:#0EA5E9,stroke:#0369A1,color:#fff;
    classDef overlay fill:#14B8A6,stroke:#0F766E,color:#fff;
    classDef gen fill:#6366F1,stroke:#4338CA,color:#fff;
    class GH,IMG up;
    class L1 mirror;
    class L2 overlay;
    class L3,CHECK gen;
```

[What this design addresses](#what-this-design-addresses) maps each fault to its fix.

### The three layers

| Layer             | Path                                      | Contents                                                         | Changed by                                                              |
| ----------------- | ----------------------------------------- | ---------------------------------------------------------------- | ----------------------------------------------------------------------- |
| ① Upstream copy   | `third_party/google-skills/<skill>/`      | `skills/cloud/<skill>/` byte-identical at the pinned commit      | The sync; a person only to move or remove it                            |
| ② Overlay         | `agents/platform/skill-overlays/<skill>/` | `upstream.lock`, `NNNN-<slug>.patch` files, optional `append.md` | Contributors (patches, `append.md`); the sync (lock, refreshed patches) |
| ③ Generated skill | `agents/platform/skills/<skill>/`         | ① with ② applied; committed                                      | Contributors directly; `make skills-generate`; the sync                 |

- **Upstream copy:** outside `agents/platform/skills/`, so the image build, catalogue generator and skill command check never see it.
  - Keeps today's `.prettierignore` and `make shellcheck` exclusions; the map's tree in `docs/README.md` gains a `third_party/` line.
  - A sync PR shows upstream's change as a diff of this directory.
- **`upstream.lock`:** two values, rewritten by the sync in the PR that replaces the copy, so copy and lock match unless the copy was edited by hand. One per skill, so per-skill PRs share no file.

  | Value    | Main job                                                                                                                                                                                                                                                                                                                                                                                         |
  | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
  | `sha256` | Content check: does `third_party/google-skills/<skill>/` still match what we pinned? Catches hand edits, offline, on every PR.                                                                                                                                                                                                                                                                   |
  | `commit` | Which upstream version we ship. `make skills-status` and the notice in `refresh` compare `skills/cloud/<skill>/` at upstream's latest commit with the same folder at this commit, not the two commit IDs (upstream's head moves when any skill changes), to tell whether there is anything to sync. It is also the rebase's starting point and what the comparison with `google/skills` fetches. |

- **Mirrored list:** a skill is mirrored if its overlay has a lock (the overlay may hold only the lock).
  - When upstream drops or renames a skill, the sync reports it and a person moves or removes the copy, overlay and lock.
- **Patches:** one change per file in `git format-patch` form, without commit hashes, `index` lines (kept only in binary sections, which need them) or a diffstat, so a refresh changes only hunk headers and moved lines. A patch can touch any file in the skill or add one. Example header below.
- **One patch per reason:** follow-up edits fold into the existing patch, so the count tracks reasons: today's registries become seven patches across four skills (at most four in one) plus five `append.md` files.
- **When to stop mirroring:** a person's decision, not a CI rule. Patch count alone is not a signal: several small patches over a small part of a skill still leave the rest getting upstream's updates.
  - Review a skill when its patches rewrite most of it, when most of its syncs conflict, or when upstream keeps moving it away from what we need.
  - To stop: delete its copy, lock and overlay; the generated skill becomes ours.
- **`append.md`:** what `SKILL_FOOTERS` appended. Applied after the patches rather than as one, because git treats an edit to upstream's last lines as adjacent to anything appended below them.
- **Generated skill:** stays where skills are today and stays committed, so reviewers, `grep`, the bench tasks and the Dockerfile read it. Contributors edit it like any other file; the presubmit fails on an edit no patch records.

Patch header example:

```diff
Subject: Open a pull request in Step 5 only when the request asked for the fix

Why: the platform persona proposes a fix in its reply unless asked to
submit it (SOUL.md §3, item 3); upstream opens a PR on every crashloop walk.
Local-Issue: #2037
Eval-Case: none (came with the migration to overlays, a byte-identical move)
Retire-When: never; the persona rule is ours

diff --git a/SKILL.md b/SKILL.md
--- a/SKILL.md
+++ b/SKILL.md
@@ -224,8 +224,12 @@
 ...
-3.  Check if a branch or Pull Request (PR) already exists for this
-    workload/failure. If so, update the existing branch/PR or notify the user
+3.  If the request asked for the fix to be submitted or applied ("fix it",
+    "open a PR", a card whose task says so), check whether a branch or Pull
 ...
```

The `Retire-When:` line is the one decision line of the header. It occurs one time, and its first word says if `google/skills` must carry the fix. Only `upstream` says yes.

| Form                             | Meaning                                                                                      |
| -------------------------------- | -------------------------------------------------------------------------------------------- |
| `Retire-When: never; <reason>`   | Specific to this repository. The patch stays.                                                |
| `Retire-When: local <change>`    | Specific to this repository. A change in this repository retires the patch.                  |
| `Retire-When: upstream <change>` | General. That upstream change retires the patch. `upstream's` also passes as the first word. |

### Patch order

How it works:

- Patches apply in filename order (`0001-…`, `0002-…`); every patch file in the overlay is applied.
- Each patch is recorded on top of all earlier ones: `make skills-refresh` diffs the edit against upstream plus every existing patch.
- The tool names a new patch with the next free number and a slug from its subject; deleting a patch's file removes it.

Why order rarely matters:

- Patches that change separate parts of a file give the same result in any order.
- "Separate" means neither patch changes a line within the other's three lines of context.
- Duplicate numbers are allowed: two PRs can both add a `0003-…` patch, and the slug keeps the files apart and breaks the tie.
- A wrong order cannot ship: a patch placed before one it builds on no longer applies, and `make skills-check` fails.

When parallel PRs on one skill conflict:

| The two PRs change               | What happens                                                                                     | Fix                                                   |
| -------------------------------- | ------------------------------------------------------------------------------------------------ | ----------------------------------------------------- |
| Separate parts of the skill      | Both merge; they share no file                                                                   | None                                                  |
| The same or adjacent lines       | GitHub reports a conflict on the second PR                                                       | Rebase, settle the wording, run `make skills-refresh` |
| Lines within three of each other | `validate` fails on the second PR's merge queue commit and names the patch; the queue removes it | Rebase, run `make skills-refresh`, push               |

- Each fix is one command once the wording is settled.
- The third case is caught before merge: `validate` does not rerun on an open PR when `main` moves, but it runs again on the merge queue commit (`merge_group`).

### Syncing a skill

Syncing is manual and per skill; each sync goes in its own PR.

#### When to sync

A mirrored skill stays at its pinned commit until there is a reason to move it; being behind upstream is not one. Every sync changes what the agent reads and needs the eval loop, so a skill is synced when:

- someone is about to change it and upstream has changed the same text, or already made the change;
- an eval case or a user report shows the agent going wrong because of the skill;
- upstream fixes a correctness or security bug in it.

Otherwise a local change is a patch on the current pin. `make skills-status` shows which skills upstream has moved past; check it before working on a skill. A new upstream skill is adopted when the agent needs it.

| Command                                         | Does                                                                                                                                                                                                             |
| ----------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `make skills-sync SKILL=<skill>`                | Moves one skill to upstream's latest version (or `REF=<commit>`), rebasing its patches                                                                                                                           |
| `make skills-sync SKILL=<new-skill>`            | Adopts a new upstream skill: copy, lock, empty overlay and generated skill. Refuses if a skill without a lock already has that name                                                                              |
| `make skills-status`                            | Lists mirrored skills whose upstream folder changed since their pin, and upstream `gke-*` skills not yet mirrored                                                                                                |
| `make skills-continue SKILL=<skill>`            | Resumes a sync that stopped on a conflict                                                                                                                                                                        |
| `make skills-import SKILL=<skill> REF=<commit>` | Starts mirroring a skill this repository already ships: writes the upstream copy at that commit and its lock, leaving the shipped skill unchanged; `make skills-refresh` then records the differences as patches |

How a sync works, in a scratch repository so the working tree changes only when the result is ready:

1. Commit the old upstream copy, then each patch on top of it, in filename order, as its own commit.
2. Commit the new upstream copy on a separate branch from the same root.
3. Rebase the patch commits onto the new upstream copy with `git rebase --empty=drop`.
4. Write the new upstream copy and `upstream.lock`, re-export the surviving commits as the patch files, and regenerate the skill.
5. Report each patch dropped as empty (retired), and each `append.md` whose text the new upstream copy already contains, for a person to delete. The sync PR lists retired patches with their `Why:`, so a reviewer sees what upstream adopted and can restore a patch from history if upstream later reverts it; a retired patch whose `Retire-When:` line starts with `never;` or `local` deserves a second look.

- The scratch repository lives in a git-ignored `.skill-sync/<skill>/` until the sync finishes. The sync goes one patch at a time, like a git rebase: when a patch stops, the person running the sync fixes the conflicted text there and runs `make skills-continue SKILL=<skill>`, which rewrites that patch in place (same file, number and `Why:`) and moves on to the next.
- A patch is deleted only when upstream adopted it exactly (retired automatically) or the person resolving a conflict decides upstream's new version makes it unnecessary.
- The sync prints, for its PR description, the number of patches, the share of the skill's lines they change, and how many conflicts this sync resolved; the conflict history across a skill's sync PRs is in those PRs. It is information for the stop-mirroring decision and blocks nothing.

```mermaid
%%{init: {'flowchart': {'curve': 'basis', 'nodeSpacing': 30, 'rankSpacing': 50}}}%%
flowchart TB
    subgraph BEFORE["before (main)"]
        direction LR
        O0["📄 upstream copy<br/>@ old pin"] --> O1["0001<br/>neutral-sa-name"] --> O2["0002<br/>stdout-output-path"]
    end
    subgraph AFTER["after (sync PR)"]
        direction LR
        N0["📄 upstream copy<br/>@ new pin"] --> N1["0001′<br/>refreshed"] --> N2["0002′<br/>refreshed"]
    end
    O0 ==>|"pin bump"| N0
    O1 -.->|"rebase"| N1
    O2 -.->|"rebase"| N2

    classDef mirror fill:#0EA5E9,stroke:#0369A1,color:#fff;
    classDef overlay fill:#14B8A6,stroke:#0F766E,color:#fff;
    class O0,N0 mirror;
    class O1,O2,N1,N2 overlay;
```

Each patch is merged three ways. The old upstream copy is the common ancestor; ours and the new upstream both start from it, and the merge brings them back together:

```mermaid
%%{init: {'flowchart': {'curve': 'basis', 'nodeSpacing': 40, 'rankSpacing': 45}}}%%
flowchart TB
    A["① <b>Old upstream</b><br/>third_party copy at the current pin<br/><i>common ancestor</i>"]
    O["<b>Ours</b><br/>old upstream + our patches (②)"]
    N["① <b>New upstream</b><br/>google/skills at the new pin"]
    M["③ <b>Merged result</b><br/>new upstream + our rebased patches"]
    A -->|"our patches"| O
    A -->|"upstream's commits"| N
    O --> M
    N --> M

    classDef mirror fill:#0EA5E9,stroke:#0369A1,color:#fff;
    classDef overlay fill:#14B8A6,stroke:#0F766E,color:#fff;
    classDef gen fill:#6366F1,stroke:#4338CA,color:#fff;
    class A,N mirror;
    class O overlay;
    class M gen;
```

The ancestor is what lets git tell which side changed a line. Today's script has only ours and the new upstream, so any difference inside a snippet stops it. Each patch ends one of three ways:

```mermaid
%%{init: {'flowchart': {'curve': 'basis'}}}%%
flowchart LR
    M{"each patch:<br/>three-way merge<br/>onto new upstream"}
    M -->|"upstream changed<br/>other lines"| OK["✅ applies<br/>patch refreshed"]
    M -->|"upstream already made<br/>this change"| R["♻️ commit comes out empty<br/>patch reported retired"]
    M -->|"upstream changed the same<br/>or an adjacent line"| C["✋ sync stops<br/>conflict markers,<br/>names the patch"]
    C --> FIX["person or kube-agents-robot<br/>resolves the text,<br/>make skills-continue"]

    classDef ok fill:#14B8A6,stroke:#0F766E,color:#fff;
    classDef stop fill:#F59E0B,stroke:#B45309,color:#fff;
    classDef plain fill:#475569,stroke:#334155,color:#fff;
    class OK,R ok;
    class C,FIX stop;
    class M plain;
```

"Other lines" means at least one unchanged line separates upstream's edit from the lines a patch changes. An edit on a patched line, or on the line right next to it, stops the sync; anything further away merges. A patched file that upstream renames is followed to its new name, and one that upstream deletes stops the sync. These rules were checked with git 2.56.

- A stop is a real merge conflict: upstream and we rewrote the same passage, and only someone who knows both intents can write the merged text.
- Any automatic rule would pick a side and silently drop either our correction or upstream's improvement, so the decision stays with a person and everything around it is automated.
- An AI assistant can propose the resolution: it reads the stopped patch's `Why:` header, upstream's change and the conflicting lines, and suggests the merged text, which a person reviews and commits as the patch's new content. The patch stays a plain diff; AI helps only at conflict time.
- Every sync PR comes with an eval-driven development record (`.agents/rules/eval_driven_development.md`): a case that fails on `main` for the reason the sync addresses, then passes three times with the sync, registered in the nightly roster. See [Eval evidence for syncs and patches](#eval-evidence-for-syncs-and-patches).
- Upstreaming shrinks the work: a general fix (the NetworkPolicy two-step, the `answer_query` quota) has `Retire-When: upstream <change>` and is filed as a `google/skills` issue by the assignee of its tracking issue ([Tracking the report of a general fix](#tracking-the-report-of-a-general-fix)); once upstream carries it, the next sync reports it retired.

### The presubmit check

- `make skills-check` verifies each upstream copy against its lock's checksum, rebuilds each generated skill from ① and ② in a temp directory, and compares the result with ③ byte for byte. It also fails a patch whose `Eval-Case:` header line is missing, empty or starts with `TODO`. An id in that line must be a case folder in `bench/tasks/`. It fails a patch whose `Retire-When:` line is missing, occurs two times or has none of the three forms, and a patch that has an `Upstream-Issue:` line, which the header no longer carries. One run reports all the header failures of a skill. The same target also fails any shipped or `.agents/skills/` contributor skill document over 40,000 characters (`scripts/check_skill_size.py`), a mirrored skill included.
- Reads only committed files: no network, so it cannot fail because GitHub is slow.
- Patches are refreshed on every sync, so the check applies them without merging; a patch that needs a merge to apply is itself a failure.

```mermaid
%%{init: {'flowchart': {'curve': 'basis'}}}%%
flowchart LR
    A["① upstream copy<br/>third_party/google-skills/&lt;skill&gt;/"] --> L{"matches the sha256<br/>in upstream.lock?"}
    L -->|no| FAILL["❌ fail: upstream copy<br/>edited by hand"]
    L -->|yes| R["rebuild in a temp dir:<br/>apply patches,<br/>then append.md"]
    B["② overlay<br/>patches · append.md"] --> R
    R --> T["rebuilt skill"]
    T --> D{"byte-identical?"}
    C["③ generated skill<br/>committed in<br/>agents/platform/skills/&lt;skill&gt;/"] --> D
    D -->|yes| PASS["✅ pass"]
    D -->|no| FAIL["❌ fail: names the file<br/>and the command to run"]

    classDef ok fill:#14B8A6,stroke:#0F766E,color:#fff;
    classDef bad fill:#F43F5E,stroke:#BE123C,color:#fff;
    classDef mirror fill:#0EA5E9,stroke:#0369A1,color:#fff;
    classDef overlay fill:#14B8A6,stroke:#0F766E,color:#fff;
    classDef gen fill:#6366F1,stroke:#4338CA,color:#fff;
    classDef plain fill:#475569,stroke:#334155,color:#fff;
    class PASS ok;
    class FAIL,FAILL bad;
    class A mirror;
    class B overlay;
    class C gen;
    class L,R,T,D plain;
```

- The check guarantees every change to a generated skill is recorded in its overlay; the sync guarantees what the overlay records survives an upstream update.
- The `test_repo_*` tests that each assert one registered change are no longer needed: the check covers every byte of every mirrored skill.

### Changing a mirrored skill

The [`edit-mirrored-skill`](../../.agents/skills/edit-mirrored-skill/SKILL.md) skill is the step-by-step procedure, including the fix for each `make skills-check` failure; the tables here record the design.

| Task                                     | Steps                                                                                                                                                                                                                                                           |
| ---------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Make a new change                        | Edit `agents/platform/skills/<skill>/…`; run `make skills-refresh SKILL=<skill>`; fill in the new patch's headers; commit patch and skill, with the eval record below.                                                                                          |
| Adjust an existing change                | Edit the skill; run `make skills-refresh SKILL=<skill> PATCH=<nnnn>` to fold the edit into that patch; add the PR's case to its `Eval-Case:` line, in place of a `none (<reason>)`.                                                                             |
| Edit the appended section                | Edit it in the skill; `refresh` writes it back to `append.md`.                                                                                                                                                                                                  |
| Remove a change or edit the overlay      | Delete or edit the patch (or `append.md`); run `make skills-generate SKILL=<skill>`. Offline.                                                                                                                                                                   |
| Change lines an earlier patch introduced | Fold the edit into that patch with `PATCH=<nnnn>`; it is the same reason. `refresh` warns when a new patch changes lines from an earlier one. A new patch stacked on an earlier one still applies, in filename order, but breaks if the earlier one is deleted. |

- `make skills-refresh` rebuilds the skill from ① and ②, compares the edited skill with that rebuild, and writes the difference as the new (or folded) patch.
- The reviewer sees the change to the skill and the patch that records it; the upstream copy does not change.
- A change takes effect when its PR merges and the image is rebuilt, as today. Upstream updates arrive separately, through the sync.

#### Eval evidence for syncs and patches

Every PR that changes what the agent reads from a mirrored skill — a sync or a new or changed patch — carries an eval-driven development record:

| Step     | Requirement                                                                                          |
| -------- | ---------------------------------------------------------------------------------------------------- |
| Red      | A case, new or existing, run against `main` on a dev install, fails for the reason the PR addresses. |
| Green    | The same case passes three times against the PR's build, on the same deterministic check.            |
| Register | A new case goes in `hack/eval/nightly-cases.txt` with an owner and a domain.                         |
| Record   | The PR body names the case, the red run and the three green runs.                                    |
| Header   | The `Eval-Case:` line of each patch the PR adds or changes names the case.                           |

- Exempt: PRs that leave every generated skill byte-identical, such as the four migration PRs below, and a patch that only fixes a lint finding in a script without changing what it does; the PR states it in one line.
- `Eval-Case:` holds the case id(s) of the pull request that added the patch, and of a later one that changed what it does, or `none (<reason>)` alone for a patch with no case. It names that pull request's case; it does not say the case tested the patch alone.
- Most mirrored skills have no case of their own today, so the first sync or patch for a skill usually adds one; later changes to the skill can reuse it when it is red for their reason.
- `refresh` notes when upstream has changed the skill since its pin and suggests running `make skills-sync SKILL=<skill>` in its own commit or PR. It never syncs on its own: an edit and an upstream update stay separate changes, each reviewed and validated on its own.

What `make skills-check` reports when a step is skipped:

| What happened                                                                                  | What the check sees                               | Fix                                                                      |
| ---------------------------------------------------------------------------------------------- | ------------------------------------------------- | ------------------------------------------------------------------------ |
| The skill was edited and no patch records the edit                                             | the rebuilt skill differs from the committed one  | `make skills-refresh`                                                    |
| A patch or `append.md` was edited and the skill not rebuilt                                    | the rebuilt skill differs from the committed one  | `make skills-generate`                                                   |
| The upstream copy was edited by hand                                                           | the copy no longer matches the sha256 in its lock | revert it; sync to change it                                             |
| A patch no longer applies (an earlier patch it depends on was deleted, or a hand edit clashes) | the overlay cannot be applied in filename order   | delete it too, regenerate, then redo its edit with `make skills-refresh` |
| A patch's `Eval-Case:` line is missing or was not filled in                                    | no such line, or one that is empty or `TODO`      | name the pull request's case(s), or `none (<reason>)`                    |
| An `Eval-Case:` id is mistyped, its case was renamed or removed, or `none` has no reason       | the value names no folder in `bench/tasks/`       | name the case's folder, or `none (<reason>)`                             |
| A patch's `Retire-When:` line is missing, was not filled in, or has a different first word     | no line, two lines, or none of the three forms    | write one line in one of the three forms                                 |
| A patch has an `Upstream-Issue:` line                                                          | the line that `Retire-When:` replaced             | delete the line                                                          |

### Tracking the report of a general fix

`google/skills` must also carry a general fix, and it takes issues and no outside pull requests, so a person files an issue there. One tracking issue in this repository holds that task for each general patch. `scripts/reconcile_skill_upstream.py` opens and closes the tracking issues. `.github/workflows/skill-upstream-tracking.yml` runs it on each push to `main` that changes `agents/platform/skill-overlays/`, one time each day, and by hand.

| Patch on `main`            | Tracking issue | Action                              |
| -------------------------- | -------------- | ----------------------------------- |
| general, soak window ended | none           | Open the issue.                     |
| general                    | closed         | Comment, then open the issue again. |
| specific                   | open           | Comment, then close as not planned. |
| gone                       | open           | Comment, then close as completed.   |

- A patch is general when the first word of its `Retire-When:` line is `upstream` or `upstream's`. A patch whose `Retire-When:` line fails `make skills-check` gets no action: the script opens no issue and does not change an issue that exists.
- The identity of a tracking issue is the full path of the patch file, in a hidden marker on the last line of the issue body. The script finds its issues by the label `skills:upstream` and the marker. A patch number is not an identity, because a folder can have two patches with the same number. A `Subject:` line is not an identity, because its author can edit it.
- The soak window is 14 days from the commit that added the patch file. It does not start again when the file changes.
- The assignee is the author of that commit. For a robot author, or a commit with no GitHub account, the assignee is the primary owner of "Upstream skill intake (google/skills)" in [`docs/ownership.md`](../ownership.md). If GitHub refuses the login, the issue has no assignee.
- The script writes the title and the body one time, when it opens the issue. After that it only comments and changes the open or closed state, so a person can change the assignee and the other labels. Each issue also has the label `needs-human`, so that agents skip it, and `priority:p3`, so that the triage sweep adds no `needs-triage`.
- The close comment for a patch that is gone links the commit that removed the file. It does not say that upstream carries the fix: a conflict in a sync, a deletion by hand and a rename also remove the file, and `main` does not record the cause.
- One run opens 40 issues at most. Above that count the run stops and writes nothing, because such a count shows a wrong read of the tree or of the API.
- A dry run prints the actions and sends only reads; it is the default of a run by hand. A run that writes refuses a ref that is not `main`, and its job checks out the tip of `main`, so a second attempt of an old run does not read an old tree.
- The push run and the daily run start only if the repository variable `SKILL_UPSTREAM_TRACKING` is `on`. A maintainer sets it after a dry run and the first real run, both by hand.
- After a rename by hand, the script closes the issue of the old path. The new path has a soak window of its own, from the rename commit, so its issue opens 14 days later, with the author of the rename commit as assignee. That person then copies the `google/skills` link to the new issue.
- If a person removes the label or the marker of an issue, the script opens a second issue for the patch. If a person deletes the label in the repository settings, GitHub removes it from each issue, and the next run opens a new issue for each general patch.
- The script sends the request that opens an issue one time only. After a server error or a lost answer, GitHub possibly made the issue, so the run stops, and the next run reads the issues.
- If a general patch has two open issues, the run does its other work, names the two issues and fails until a person closes one. The script closes no issue that it did not plan to close; a later step can let it close the newer issue with a comment. A patch that is specific or gone keeps no issue, so each open issue with its marker closes.
- A closed issue of a general patch opens again at once, with no soak window, also when a new patch gets the path of a patch that is gone.
- If GitHub refuses one action on an issue that exists, for example a comment on a locked issue, the run does the other actions and then fails. A refusal to open an issue stops the run.
- The script reads each folder under `agents/platform/skill-overlays/`, also a folder with no lock file, so a patch is gone only when its file is gone. A patch whose path cannot be the marker of an issue, for example a file name with a space, gets no issue.
- An `append.md` has no header, so a general fix in it gets no tracking issue.

The issue text gives the steps for the assignee; the [`edit-mirrored-skill`](../../.agents/skills/edit-mirrored-skill/SKILL.md) skill has the same steps under "Report a general fix to google/skills".

### Skills this repository writes

- Added as today: a directory under `agents/platform/skills/`, with no upstream copy, overlay or lock.
- The sync and the check skip it, whatever its name — including `gke-*`, which today's script would delete (F6).

### Automated edits to a generated skill

- A tool that edits files in place cannot run `make skills-refresh`, so its edit fails the check.
- One did: Dependabot's `docker` entry in `.github/dependabot.yml` bumped `agents/platform/skills/gke-app-onboarding/assets/Dockerfile` to `FROM node:26-slim`, and no registry entry recorded it, so the old script's next run would have put upstream's pin back.
- Migration recorded the pin as a patch (its `Why:` says why the sample runs a newer base image) and removed the Dependabot entry for that directory; the image is bumped by changing the patch.
- Any other in-place tool pointed at a mirrored skill gets the same treatment.

## Security guardrails

GitHub cannot make a directory read-only, so the design adds these checks, as steps in the required `validate` job.

| Scenario                                                               | Guardrail                                                                                                                                                                                   |
| ---------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Two concurrent, unrelated changes to one skill                         | No shared file: patches in filename order, one lock per skill. Same-line edits conflict in git; nearby edits fail `validate` on `main` after merge (a merge queue would catch them before). |
| Direct edit to a generated skill with no patch                         | `make skills-check` fails: the rebuilt skill (① + ②) differs from ③.                                                                                                                        |
| Hand edit to the upstream copy                                         | `make skills-check` fails: the copy no longer matches the sha256 in `upstream.lock`.                                                                                                        |
| Hand edit to the copy and the lock, or a pin to a fork-only commit     | The upstream comparison fails: the copy differs from `google/skills` at that commit, or the commit is not on upstream's default branch.                                                     |
| No record of which upstream version ships (conformance requirement C4) | Commit and sha256 in every lock; every pin bump is a reviewed PR.                                                                                                                           |
| A tool edits a generated skill in place (Dependabot)                   | Its entry is removed and the pin becomes a patch; `make skills-check` fails any other such tool.                                                                                            |
| Adopting an upstream skill whose name a local skill uses               | `make skills-sync` refuses.                                                                                                                                                                 |

### Where the checks run

| Check                           | Runs as              | Runs on                                                                                                                                                  |
| ------------------------------- | -------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `make skills-check`             | A step in `validate` | Every PR, offline                                                                                                                                        |
| Comparison with `google/skills` | A step in `validate` | Every PR and merge-queue entry; skips itself unless the change touches `third_party/google-skills/` or an `upstream.lock`; a push to main always runs it |

- `validate` is already required, so its steps block merge from day one; a new job would need an admin to make it required.
- The comparison skips itself rather than using a workflow path filter, because a required check that never starts blocks every PR.

Optional, not part of this design: an `OWNERS` file on `third_party/google-skills/` with a dedicated approver alias and `no_parent_owners`, so that only named people can approve a sync. The checks above already guarantee the copy is what upstream published; this would only decide who reviews which upstream versions we adopt, at the cost of a second approver on every sync PR.

## Alternatives considered

| Approach                                                                        | Why not                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Keep the string registries                                                      | F1–F7 stay.                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Smarter matching on the stored snippets (fuzzy search plus a per-snippet merge) | Fixes small upstream edits inside a snippet, but only at registered snippets: footers, reference files and unregistered edits have no ancestor, so F4 stays, and no upstream version is recorded. Needs a custom fuzzy matcher that can pick the wrong passage in skills with repeated wording.                                                                                                                                                        |
| A `series` file listing patches in order, as `quilt` does                       | Every new patch is added on its last line, so two PRs that each add a patch to one skill conflict even when their changes are unrelated, and Tide cannot merge until someone rebases (GitHub ignores git's `union` merge mode). It does allow switching a patch off without deleting it, and its forced rebase re-runs CI on the merged result.                                                                                                        |
| Vendor branch or `git subtree` merges into main                                 | Real merges, but main is squash-merged, which loses the merge base a subtree merge needs; nothing records why each change exists; "what do we change" needs a diff against upstream.                                                                                                                                                                                                                                                                   |
| Git submodule pinning `google/skills`                                           | Only replaces the pinned copy: it pins the whole repository at one commit, so syncing skills separately would take one full upstream clone per skill; our changes still need a fork of upstream or patches applied on top (this design with a submodule instead of the committed copy); a sync PR shows a commit-ID bump with a compare link instead of upstream's changes inline; and every checkout, CI job and image build has to fetch submodules. |
| Heading-keyed overlays (Kustomize-like)                                         | Markdown has no schema: list items, fenced blocks and frontmatter scalars, which current changes edit, are not addressable by heading, so it falls back to text matching.                                                                                                                                                                                                                                                                              |
| Whole-file override with an upstream-hash alarm                                 | Simple, but forks the whole file; every upstream change to it is a manual re-merge.                                                                                                                                                                                                                                                                                                                                                                    |
| Runtime composition (companion skill or persona)                                | Leaves upstream untouched, but the model holds two instructions that disagree; the registry already prefers substitutions over footers for those cases; a companion cannot change the frontmatter `description` the router selects on.                                                                                                                                                                                                                 |
| `git apply --3way` per patch                                                    | Merges only when the patch records the blob it was made against; for later patches that blob has to be rebuilt by replaying the series, which is a rebase without dropping adopted patches or resuming after a conflict.                                                                                                                                                                                                                               |
| Copybara with `patch.apply`                                                     | Google's standard tool for this, but it brings a Java toolchain and Starlark config into CI for about 30 directories. The layout here can move to it later.                                                                                                                                                                                                                                                                                            |
| Patches as AI prompts, with a model regenerating each change on every sync      | Less brittle wording, but not repeatable: `make skills-check` cannot compare byte for byte, the shipped text can drift with a model change and no PR, every regeneration is an agent-behaviour change needing eval evidence, a conflict is resolved by silently picking a side, and running a model over upstream text on each build adds a prompt-injection path. The `Why:` header keeps the intent in prose for an AI-proposed resolution instead.  |

## Costs

- Two copies of each mirrored skill (the upstream copies are about 1.1 MiB for 32 skills).
- A new script with eight subcommands (`sync`, `continue`, `import`, `refresh`, `generate`, `check`, `status`, `verify-upstream`) and its tests.
- Patch files are awkward to edit by hand, hence `make skills-refresh`; a sync PR carries refreshed patches alongside the upstream and generated diffs.
- Migration rewrites the script the open skill-sync PRs edit, so it lands after them.

## Rollout and estimated effort

Four PRs implement the design: about four days for one engineer working with a coding agent. None changes what the agent sees, since every migrated skill stays byte-identical to `main`, so none needs the eval loop; live validation is the byte-identical proof plus a spot check of a skill file in the agent pod. Each PR still runs the presubmit smoke test (1.5 to 3.5 hours per push), which is waiting time.

| PR  | Delivers                                                                                                                                                                                                                                                     | Depends on  | Days |
| --- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------- | ---- |
| 1   | `scripts/skill_overlay.py` (`sync`, `continue`, `import`, `refresh`, `generate`, `check`, `status`, `verify-upstream`), the lock format, make targets and tests. No skill migrated.                                                                          | this design | 1–2  |
| 2   | Pilot: `gke-workload-troubleshooting` migrated (copy, lock, two patches); `third_party/google-skills/` with a docs-map tree line and exclusions; `make skills-check` and the upstream comparison as steps in `validate`; the old script skips locked skills. | PR 1        | 1    |
| 3   | The other 28 skills migrated: copies, locks, the remaining patches, five `append.md` files, and the in-tree edits no registry records; the Dependabot entry for `gke-app-onboarding` removed. Generated tree byte-identical to `main`.                       | PR 2        | 1    |
| 4   | Old script, registries and their tests removed; references updated (list below).                                                                                                                                                                             | PR 3        | 0.5  |

- Not in the estimate: the first syncs after migration. They land what upstream has added since the last sync (new skills, two renamed TPU skills), which the agent does see, so each follows the eval loop like any skill change.
- Outside the engineer's control, and worth starting first: landing or pausing the open skill-sync PRs before PR 3.

PR 3 rewrites the `AGENTS.md` Skills Guidelines line for the overlay. PR 4 also updates every file that names the old script or its registries:

- The `skill_sync` source in `tests/conformance/_harness.py` and its C4 test, repointed at the new script; the test stops being a known violation.
- The Cluster Agent's `gke-workload-security` check, moved from the old script's tests to `tests/test_skill_content.py`.
- The `Makefile` shellcheck comment and `.prettierignore`.
- Comments in two bench tasks, `agents/platform/scripts/gke_endpoint.py` and `scripts/skill_overlay.py`, and the `edit-mirrored-skill` skill.
- The marker line in the five footers names the old script. Migration keeps it verbatim in `append.md` so the generated tree stays byte-identical; a follow-up rewords it.

## What this design addresses

| #   | Fault                                                               | Addressed                 | How, or what is left                                                                                                                                                                                         | Section                                                         |
| --- | ------------------------------------------------------------------- | ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------- |
| F1  | No upstream commit recorded, no common ancestor                     | Fully                     | The upstream version is kept in `third_party/` and its commit and sha256 in `upstream.lock`; a sync rebases our patches onto the new copy, so git does a three-way merge.                                    | [Sync](#syncing-a-skill)                                        |
| F2  | Changes live in the script; a new kind of edit needs a new registry | Fully                     | Each change is a patch file next to its skill and covers any file type; the registries and the script go away.                                                                                               | [The three layers](#the-three-layers)                           |
| F3  | One shared file, so parallel PRs conflict                           | Fully, for the skill sync | One overlay and one lock per skill, patches ordered by filename. Left: edits a few lines apart from two PRs are caught on `main` after merge, not before (a merge queue would catch them earlier).           | [Patch order](#patch-order)                                     |
| F4  | Unregistered edits are not caught                                   | Fully                     | `make skills-check` on every PR rebuilds each mirrored skill and fails on any byte no patch records.                                                                                                         | [The presubmit check](#the-presubmit-check)                     |
| F5  | Upstream adoption is mishandled                                     | Mostly                    | An adopted patch is retired automatically. An adopted `append.md` is detected and reported, and a person deletes it.                                                                                         | [Sync](#syncing-a-skill)                                        |
| F6  | Local skills deleted by name                                        | Fully                     | A skill is mirrored because it has a lock, not because of its name; local skills are never touched.                                                                                                          | [Skills this repository writes](#skills-this-repository-writes) |
| F7  | Manual, all-at-once sync                                            | Partly                    | Fixed: one skill per sync, a conflict stops only that skill, and `make skills-status` and the notice in `refresh` show which skills are behind. Left: nothing runs a sync on its own and nobody is notified. | [Syncing a skill](#syncing-a-skill)                             |

Out of scope:

- Writing eval cases: the design requires a red-then-green case for every sync and patch, but does not supply them; most mirrored skills have no case of their own yet.
- Upstream defects such as wrong facts or routes to skills we do not mirror: a person still spots them in the sync PR's diff; the design makes the fix a clean patch.
- Conflicts in the eval roster files (`hack/eval/nightly-cases.txt`, `scripts/test_eval_rosters.py`) when several sync PRs each register a case.

## Future work: scheduled sync

Not part of this design's rollout. A scheduled job could run the manual sync above for every skill upstream has moved:

- A weekly job syncs each mirrored skill whose upstream folder changed and opens one PR per skill, the way Dependabot opens one per dependency, plus an add-skill PR for each new upstream skill.
- PRs are opened as `kube-agents-robot` or with a GitHub App token: a PR opened with the workflow's `GITHUB_TOKEN` does not start other workflows.
- A conflict stops only that skill: it keeps shipping at its old pin and the other skills still get their PRs.

What happens after a sync conflict:

| Step | Who                 | What                                                                                                                                                                                                                   |
| ---- | ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1    | Weekly job          | Files one issue per conflicted skill, or updates the open one: label `skill-sync-conflict`, unassigned or assigned to `kube-agents-robot`, with the patch and its `Why:`, the upstream diff and the conflicting lines. |
| 2    | `kube-agents-robot` | Picks it up (if pre-assigned by the workflow) or claims it by assigning itself, per `agents/contributor/AGENTS.md`.                                                                                                    |
| 3    | `kube-agents-robot` | Runs `make skills-sync SKILL=<skill>` in its fork, resolves the conflicting lines, runs `make skills-continue`, and opens a PR that closes the issue.                                                                  |
| 4    | Reviewers           | `kube-agents-bot` reviews; a root approver approves; the merge queue merges.                                                                                                                                           |
| —    | Fallback            | If the robot is stuck it adds `needs-human` and stops, per its contract; a person resolves from the same issue.                                                                                                        |

```mermaid
sequenceDiagram
    autonumber
    participant Cron as Weekly sync job
    participant Up as google/skills
    participant Repo as kube-agents
    participant Robot as kube-agents-robot
    participant Bot as kube-agents-bot
    participant Human as Reviewer

    Cron->>Up: fetch skills whose tree changed, and new gke-* skills
    Cron->>Repo: open add-skill PR for each new upstream skill (issue if a local skill has the name)
    Cron->>Cron: rebase each changed skill's overlay
    alt every patch applies
        Cron->>Repo: open pin-bump PR (one per skill)
    else a patch stops
        Cron->>Repo: file conflict issue (patch, Why, upstream diff, hunk)
        Repo-->>Robot: issue picked up
        Robot->>Repo: open PR with proposed resolution
    end
    Bot->>Repo: automated review
    Human->>Repo: approve (skill text changes agent behaviour)
```

Open before this is built:

- The eval policy for automated sync PRs: each needs eval evidence, and per-skill coverage is thin today (13 of the 32 mirrored skills are named by a case), so a bot PR would wait on a person writing a case.
- The token the job opens PRs with, which needs a repository admin and the robot's operator.
- How `kube-agents-robot` is pointed at `skill-sync-conflict` issues, and review load in weeks when upstream changes many skills at once.

### What the scheduled sync would add

| Gap left by this design                      | What the scheduled sync adds                                                                                                 | Still open                                             |
| -------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------ |
| F7: nothing runs a sync on its own           | A weekly job syncs every mirrored skill whose upstream folder changed and opens one PR per skill                             | The eval evidence each of those PRs needs              |
| F7: nobody is notified                       | A conflict files a `skill-sync-conflict` issue for `kube-agents-robot` to pick up or claim; stale skills surface as open PRs | How the robot is pointed at those issues               |
| New upstream skills wait until someone looks | An add-skill PR for each new upstream `gke-*` skill                                                                          | Review load in weeks when upstream changes many skills |
