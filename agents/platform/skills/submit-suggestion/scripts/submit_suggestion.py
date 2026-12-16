#!/usr/bin/env python3
"""
GKE Platform Agent — GitOps PR Suggestion Submitter

Two commands, because a change proposal takes two turns of the agent's shell
and the agent has to know *where* to work in between:

    prepare  -> bring the repository down, take the branch, print the workspace
    (agent edits files in that workspace)
    submit   -> record the change, send it up, open or refresh the proposal

Everything here is the version-control verbs. `prepare` is `clone` plus
`branch`; `submit` is `commit`, `publish` and one of `proposal-create` /
`proposal-update`. There is no `gh` in this file, no token in this container,
and no directory shared with the process that holds the credential.

Three things that used to be here are gone with it, and each is worth naming
because their absence is what makes the rest simple.

**The lease is gone.** It existed because clones lived on a volume six audit
crons and every kanban worker shared, so "which clone is mine" was a real
question with a wrong answer. `clone` writes one copy per repository *and
branch* under this container's own scratch root -- the root is shared, the name
is not -- and refuses to replace a copy holding work that was never published — which is the same protection, taken from the thing being
protected rather than from a file beside it. `--force` is the way past it.

**Content mode is gone.** It was the other answer to "the agent must not author
a `.git/config` the credential process will read", and it bought that by taking
the checkout away from the agent entirely — no `.git`, so no filter driver, no
alias, no hook path. The verbs get the same result the other way round: the
checkout is here and the credential is not, so a hook in it runs against
nothing worth having. With a real repository on disk again, `list` and `fetch`
have nothing to do; `ls` and `cat` are back.

**`--force-with-lease` is gone**, and nothing replaced it. `publish` is
fast-forward only. A second round on a branch extends it; a branch that
diverged is refused by name rather than overwritten.
"""

import argparse
import contextlib
import json
import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import NamedTuple

# Append global scripts path to allow importing the shared helpers
sys.path.append("/opt/defaults/scripts")
sys.path.append("/opt/data/scripts")
# The same directory in a source checkout, where nothing is staged into /opt.
sys.path.append(str(Path(__file__).resolve().parents[3] / "scripts"))

import credential_shapes
import gitops_workspace
import manifest_attribution
import vcs_client
from github_token_refresh import log


# Branches a suggestion may never target. `main` and `master` are the GitOps
# rollout branches; `production` is the convention some fleets use instead.
#
# Not the only guard, and deliberately the weakest of the three: the broker
# refuses the remote's own default branch whatever this list says, and the
# forge's branch protection refuses whatever the broker lets through. This one
# is here to fail early, in the container the agent can read the message in.
PROTECTED_BRANCHES = {"main", "master", "production"}
PROTECTED_BRANCH_PREFIXES = ("run/",)

# The one directory `--body-file` may name. The same bound `pr_conversation.py`
# and `github-issue-resolver`'s resolver put on their own body paths, for the
# same reason: what the file holds is posted publicly, so a path the model
# supplies is a way to publish any file the agent container can read.
SCRATCH_DIR = "/opt/data/scratch"
DECISION_MEMORY_DIRS = vcs_client.DECISION_MEMORY_DIRS
DECISION_MEMORY_SCRIPT_REL = vcs_client.DECISION_MEMORY_SCRIPT_REL
DECISION_MEMORY_HEADING = vcs_client.DECISION_MEMORY_HEADING
DECISION_MEMORY_VALID_EXIT_CODES = vcs_client.DECISION_MEMORY_VALID_EXIT_CODES
# The message of the revision that records attribution keys alone, when the
# caller had already committed every change of its own (manifest_attribution).
ATTRIBUTION_COMMIT_MESSAGE = "chore: add kube-agents attribution metadata"
# `git diff --name-status` statuses whose base-side file declared objects.
BASE_SIDE_STATUSES = ("M", "D", "T")
# Statuses whose working-copy file this run may stamp.
HEAD_SIDE_STATUSES = ("A", "M", "T")
# With no kustomization file above it, a file belongs to the tree named by its
# first two directories (`clusters/<name>`, `overlays/<env>`).
# One cluster's manifests sit under `clusters/<name>/` (automerge_eligibility,
# CLUSTER_TREE_ROOT), however many kustomization directories it nests.
CLUSTER_TREE_ROOT = "clusters"
CLUSTER_ROOT_DEPTH = 2


class KustomizeLayout(NamedTuple):
    """What the kustomization files of the working copy and the base say."""

    # Every file a kustomization file lists as a patch.
    patches: frozenset
    # Directories holding a kustomization file this cannot read. Such a file
    # may list a patch anywhere (`../patches/web.yaml`), so any file may be one.
    unreadable: frozenset
    # Directories holding a kustomization file.
    roots: frozenset

    def is_patch(self, path: str) -> bool:
        """Whether `path` is, or may be, a patch file."""
        return bool(self.unreadable) or path in self.patches

    def tree_of(self, path: str) -> str:
        """The tree an object in `path` belongs to: `clusters/<name>` inside the
        cluster tree, whatever kustomization files it nests; elsewhere the
        nearest directory above it holding a kustomization file, else its first
        two directories."""
        parts = PurePosixPath(path).parts
        if len(parts) > CLUSTER_ROOT_DEPTH and parts[0] == CLUSTER_TREE_ROOT:
            return "/".join(parts[:CLUSTER_ROOT_DEPTH])
        return self.nearest_root(path)

    def scope_of(self, path: str, identity: tuple) -> str:
        """Where an object of `identity` in `path` can move without becoming
        another object. One that states no namespace takes its kustomization
        file's `namespace:`, so it stays inside that file's directory."""
        return self.tree_of(path) if identity[2] else self.nearest_root(path)

    def nearest_root(self, path: str) -> str:
        """The nearest directory above `path` holding a kustomization file,
        else its first two directories."""
        directory = posixpath.dirname(path)
        while directory:
            if directory in self.roots:
                return directory
            directory = posixpath.dirname(directory)
        if "" in self.roots:
            return ""
        return "/".join(PurePosixPath(path).parent.parts[:CLUSTER_ROOT_DEPTH])


def _kustomize_layout(tree: Path, against: str, base_side: list[str]) -> KustomizeLayout:
    """The patch files and kustomization directories of the working copy and of
    `against`, so a patch file the change deletes is still known as one. Each
    listed path is resolved against the directory of the file that lists it.
    `base_side` names the kustomization files the change modifies or removes:
    every other one reads the same at `against` as in the working copy."""
    patches: set[str] = set()
    unreadable: set[str] = set()
    roots: set[str] = set()

    def read(directory: str, text: str | None, where: str) -> None:
        roots.add(directory)
        listed = None if text is None else manifest_attribution.kustomize_patch_paths(text)
        if listed is None:
            log(f"Attribution keys not added: cannot read the kustomization file in {directory or '.'} {where}")
            unreadable.add(directory)
            return
        patches.update(posixpath.normpath(posixpath.join(directory, patch)) for patch in listed)

    def kustomizations(listing: subprocess.CompletedProcess) -> list[str]:
        names = manifest_attribution.KUSTOMIZATION_FILENAMES
        return [path for path in listing.stdout.split("\0") if path and PurePosixPath(path).name in names]

    working = vcs_client.local_git(tree, "ls-files", "-z", "--cached", "--others", "--exclude-standard", check=False)
    for path in kustomizations(working):
        target = tree / path
        try:
            text = None if target.is_symlink() or not target.is_file() else target.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            text = None
        read(posixpath.dirname(path), text, "in the working copy")
    for path in base_side:
        shown = vcs_client.local_git(tree, "show", f"{against}:{path}", check=False, text=False)
        try:
            text = shown.stdout.decode("utf-8") if shown.returncode == 0 else None
        except UnicodeDecodeError:
            text = None
        read(posixpath.dirname(path), text, f"at {against}")
    if working.returncode != 0:
        log("Attribution keys not added: cannot list the kustomization files")
        unreadable.add("")
    return KustomizeLayout(frozenset(patches), frozenset(unreadable), frozenset(roots))


def _short_branch(branch: str) -> str:
    """The comparable form of a branch name.

    `refs/heads/main` is not the string `main`, but pushing it moves main all
    the same, and a fleet that writes `heads/main` means the same branch again.
    Case-folded because a forge that treats `Main` and `main` as one branch
    would otherwise let a guard be walked past by capitalising it.
    """
    short = (branch or "").strip().lower()
    for prefix in ("refs/heads/", "heads/"):
        if short.startswith(prefix):
            return short[len(prefix):]
    return short


@contextlib.contextmanager
def _nothing_left_behind(repo: str, branch: str):
    """Drop the working copy if what follows refuses. Only then.

    `prepare` has to bring the copy down before some of its refusals can be
    made -- whether a spent branch's last revision is in the way is a question
    about the copy, and nothing else can answer it. What that left was a tree
    and a session record under a branch name the refusal had just told the
    caller not to use, on a volume every card on this pod shares. The next
    `prepare` of that name then found a copy already there and refused a second
    time for an unrelated reason, and the first refusal's advice -- pick a name
    the repository has not used -- never got followed because the obstacle had
    changed.

    Any exception, not only the refusals: a copy kept after a failure nobody
    planned for is the same litter. `discard` is best-effort on the way out,
    because the refusal is the news and a failure to tidy must not replace it.
    """
    try:
        yield
    except BaseException:
        try:
            vcs_client.discard(repo, key=branch)
        except Exception:  # noqa: BLE001 -- see the docstring: tidying never speaks
            pass
        raise


def refuse_branch_on_its_own_base(branch: str, base: str, verb: str) -> None:
    """Refuse a head branch that is its own base.

    `check_branch` refuses the names a fleet protects by convention. This
    refuses the branch this particular run is proposing onto, which is only
    known once the base has been resolved -- and which, on a repository whose
    default branch is neither `main` nor `master`, is the only name that
    matters. The broker refuses it again on publish (`PROTECTED_BRANCH`) and
    that is the authority; this is the early half, before a revision has been
    recorded against a branch that can never carry a proposal.
    """
    if _short_branch(branch) == _short_branch(base):
        raise ValueError(
            f"CRITICAL SECURITY REFUSAL: Cannot {verb} on branch '{branch}': it is "
            f"the same as the base branch '{base}', so there is nothing to propose "
            "this onto. Use a separate feature branch."
        )


def check_branch(branch_name: str, base_branch: str | None = None) -> str:
    branch = (branch_name or "").strip()
    if not branch:
        raise ValueError("--branch is required and must not be empty")

    short = _short_branch(branch)
    protected = set(PROTECTED_BRANCHES)
    if base_branch:
        protected.add(_short_branch(base_branch))
    if short in protected or any(short.startswith(p) for p in PROTECTED_BRANCH_PREFIXES):
        raise ValueError(
            f"CRITICAL SECURITY REFUSAL: Target branch '{branch_name}' is a protected "
            "base or run branch; changes must be submitted on a separate feature branch."
        )
    return branch


def validate_repo(repo: str) -> str:
    """Ensure repo is a repository name and is in the managed repos allowlist if configured."""
    if not repo or not gitops_workspace.is_valid_repo_slug(repo):
        raise ValueError(f"Invalid repository format: {repo!r}. Expected 'owner/name', or '<host>/<path>' for a repository on another forge.")
    managed = gitops_workspace.get_managed_repos()
    repo = gitops_workspace.qualify(repo, managed)
    if managed and repo not in managed:
        raise ValueError(
            f"Repository {repo!r} is not in the managed repositories list: {managed}"
        )
    return gitops_workspace.validate_repo_org(repo)


#: How far back the branch-name history is read. What is wanted is the newest
#: proposal from the name that is no longer open, and `proposal-list` answers
#: newest first, so it is almost always the first entry. The rest are slack for
#: a forge that orders differently, not a page to walk.
PROPOSAL_HISTORY_LIMIT = 5


#: The marking a forge puts on an automation's login, which the provider
#: strips off every author it emits and the credential store keeps. Comparing
#: the two raw makes an install a stranger to its own proposals, so this folds
#: them together -- `vcs_broker._login_key`'s rule, restated here because the
#: broker runs on the other side of the proxy and this side cannot import it.
#:
#: Any bracketed suffix, not `[bot]` alone, because that is what the broker's
#: rule is and the two have to agree: narrower here means this side refuses a
#: proposal the broker would have accepted as ours, and since that refusal is
#: now hard on the description-only route it would take the round away outright.
#: It is the broader rule that carries the broker's recorded trade -- it folds
#: `name[bot]` onto a human spelled `name` -- and duplicating the rule without
#: duplicating its failure mode is not restating it.
_AUTOMATION_MARKING = re.compile(r"\[[^\]]*\]$")


def _login_key(login: str) -> str:
    return _AUTOMATION_MARKING.sub("", (login or "").strip()).casefold()


def this_install(repo: str, *, settled_later: bool = True) -> str:
    """The login this install authenticates as on `repo`'s forge, or "".

    Empty for a credential that cannot introspect itself and for a forge with
    no way to ask. Both are real answers and both mean "do not compare", which
    is the bar `vcs_broker._require_open_proposal` keeps on the same question.

    A lookup that *failed* is empty here too by default, and that is the one
    place this is deliberately weaker than the broker. The broker refuses an
    `advance` whose ownership it could not establish, because by then the
    change is written and the push is the next thing to happen. Called in front
    of that refusal this is the early warning, not a second gate: a transient
    failure costs the warning and leaves the protection where it already was.

    `settled_later=False` is the route where that reasoning does not hold,
    because nothing downstream settles it -- the second round that changes only
    the description, which skips the publish and writes this run's title and
    body straight into the open proposal. There a failed lookup is the whole of
    what stands between this run and a stranger's description, so it refuses
    instead of warning. A forge that answered and named nobody still falls
    through: that is a capability the forge does not have, not a failure, and
    refusing on it would take the route away on every such forge.
    """
    try:
        answer = vcs_client.forge("identity", {}, repository=repo)
    except vcs_client.VcsError as failed:
        if not settled_later:
            raise ValueError(
                f"could not ask {repo}'s forge who this install is ({failed}), "
                "and this round changes only the open proposal's description -- "
                "there is no publish after it to establish that the proposal is "
                "ours. Retry once the forge is answering again."
            ) from failed
        log(
            f"could not ask {repo}'s forge who this install is ({failed}); "
            "whether the open proposal on this branch is ours is unknown here, "
            "and publishing will settle it."
        )
        return ""
    return str((answer.get("identity") or {}).get("login") or "")


def refuse_a_proposal_that_is_not_ours(branch: str, proposal: dict, viewer: str) -> None:
    """Refuse before the copy comes down when the open proposal is a stranger's.

    `prepare` reads "this branch carries an open proposal" as "this run is
    adding to it", and `publish --advance` -- which is what Step 3 sends
    afterwards -- is read by the broker as a claim that the proposal is this
    install's. The broker refuses `CLONED_BRANCH` when it is not. Each half is
    right on its own; together they put the refusal at the end of the turn,
    after the whole change has been written into a copy of somebody else's
    branch, which is the shape this skill removes everywhere else.

    Branch names here are derived from the change
    (`platform-agent/<type>-<target>`, and a fixed name in some callers), so a
    human who opened a pull request from one collides with it. Rare, and total
    when it happens.

    The same bar as the broker's: compared only when the forge named an author
    and the credential could say who it is, and compared on `_login_key` rather
    than raw, for the reason that function gives.
    """
    author = str(proposal.get("author") or "")
    if not author or not viewer or _login_key(author) == _login_key(viewer):
        return
    named = proposal.get("url") or "#%s" % (proposal.get("number"),)
    raise ValueError(
        f"'{branch}' carries an open proposal, {named}, and it is "
        f"{author}'s rather than this install's ({viewer}). Adding to it would "
        "move a branch whose proposal we do not own, and publishing is refused "
        "for exactly that -- so this refuses now, before the change is written. "
        "Use a branch name of your own."
    )


def open_proposal(repo: str, branch: str) -> dict | None:
    """The open change proposal whose source is `branch`, or None.

    Asked of the forge as a filter rather than by listing and matching here:
    see the `source` parameter's own note. Three things this does that the
    `gh pr view <branch>` it replaces did not.

    It does not count a merged or closed proposal. Branch names here are
    derived from the change (`platform-agent/<type>-<target>`), so a name
    recurs after its proposal is done with, and asking for "the proposal on
    this branch" answered with that one. Whether the *branch* can be reused is
    a separate question with a different answer -- see `spent_proposal`.

    It does not read a failed lookup as an empty one. An expired credential and
    "this branch has no proposal" are opposite answers, and collapsing them
    into "" sends the caller down the path that rewrites a description it was
    told to keep. A failure here raises.

    And it does not need a forge's vocabulary. The answer is a proposal with a
    `number`, a `target` and a `url`, whichever forge the repository is on.
    """
    answer = vcs_client.forge(
        "proposal-list",
        {"source": branch, "state": "open", "limit": 1},
        repository=repo,
    )
    proposals = answer.get("proposals") or []
    return proposals[0] if proposals else None


def spent_proposal(repo: str, branch: str) -> dict | None:
    """A closed or merged proposal whose source was `branch`, or None.

    Asked because the branch name outlives the proposal. On a forge that does
    not delete the branch when its proposal is merged -- the default on GitHub,
    and not something this install controls on somebody else's repository --
    the remote still holds the old tip afterwards, and a branch cut afresh from
    the base does not build on it. `publish` is then refused with
    `BRANCH_DIVERGED`, and the refusal arrives after the whole change has been
    written.

    `state: "all"` minus the open ones rather than a `closed` filter: "closed"
    and "merged" are two states on every forge and one word on none of them.
    The newest is the one that matters, and `proposal-list` answers newest
    first.

    Whether the old tip is actually in the way is a second question, which
    `stale_tip` answers. This one is cheap and is asked first, because a branch
    with no history behind it -- every card's ordinary case -- stops here.
    """
    answer = vcs_client.forge(
        "proposal-list",
        {"source": branch, "state": "all", "limit": PROPOSAL_HISTORY_LIMIT},
        repository=repo,
    )
    spent = [
        proposal
        for proposal in (answer.get("proposals") or [])
        if proposal.get("state") != "open"
    ]
    return spent[0] if spent else None


def stale_tip(repo: str, proposal: dict, session: dict) -> str:
    """The spent proposal's last revision, when the fresh copy does not contain it.

    "" when it does, which is the case that is fine and is not rare: a proposal
    merged with a merge commit leaves its tip reachable from the base, so a
    branch cut from the base descends from what the remote holds and `publish`
    fast-forwards it. A squash-merge or a close leaves it unreachable, and that
    is the one `prepare` clears the branch for.

    The tip is the proposal's own `sourceRevision`: where its branch was when
    the proposal was read. For a closed or merged one GitHub reports where it
    was when it closed, and the design requires the same of any other forge. Not the last entry of `proposal-commits`: that
    listing is oldest first and bounded by `limit`, so a proposal with more
    revisions than the page held answered with the oldest handful and the
    "tip" was whichever of them came last -- a revision the base may well
    contain while the real tip is not, which is the wrong answer in the
    direction this check exists to catch.

    Answered against the copy in hand rather than by asking the forge a second
    question, because "is this revision an ancestor of what I am standing on"
    is a question about history and the history is right here. A revision the
    copy has never heard of is reported as in the way -- `merge-base` exits
    non-zero on an unknown revision, and the honest reading of that is that the
    base does not contain it.
    """
    tip = str(proposal.get("sourceRevision") or "")
    if not tip:
        # Nothing to compare. A proposal that does not say where its branch
        # was is not evidence that the branch is in the way, and refusing on
        # it would stop every card on a forge that leaves the field empty.
        return ""
    contained = vcs_client.local(
        session, ["merge-base", "--is-ancestor", tip, "HEAD"], "merge-base"
    )
    return "" if contained.get("exitCode") == 0 else tip


# Delete refusals that say nothing about the name: the call did not finish
# (FORGE_CALL_FAILED, GIT_FAILED), the branch moved since it was read
# (BRANCH_MOVED), or a proposal was opened on it since `prepare` looked
# (OPEN_PROPOSAL). `prepare` run again reads the branch afresh, and on an
# open proposal it takes a copy of that branch and adds to it.
RETRY_THE_DELETE = frozenset(
    {"FORGE_CALL_FAILED", "GIT_FAILED", "BRANCH_MOVED", "OPEN_PROPOSAL"}
)
# The forge throttled or failed one of the delete's own reads. Transient, so
# not a verdict on the name either, but retrying at once meets the same limit.
WAIT_THEN_RETRY_THE_DELETE = frozenset({"FORGE_RATE_LIMITED", "FORGE_UNAVAILABLE"})
# The broker's refusal of a `proposal-create` in draft mode whose proposal the
# forge opened ready for review (`vcs_broker.DRAFT_NOT_MADE_CODE`). That
# proposal is open, so a lookup by branch finds it; it is not a racing run's.
DRAFT_NOT_MADE_CODE = "DRAFT_NOT_MADE"
# The `branch-view` read that comes before the delete failed the same way.
READ_FAILED = frozenset({"FORGE_CALL_FAILED", "GIT_FAILED"})
# The delete's verdicts on the name itself, the only refusals a different name
# answers. Anything else -- a credential the forge turned away on one of the
# delete's own reads, say -- would meet a new name the same way, so it keeps
# its code and the skill's rule for that code applies.
NAME_REFUSED = frozenset(
    {"BRANCH_NOT_OURS", "NOT_SPENT", "DELETE_REFUSED", "PROTECTED_BRANCH", "FORGE_UNSUPPORTED"}
)


def clear_spent_branch(repo: str, branch: str, spent: dict, in_the_way: str, base: str) -> None:
    """Make a spent branch's name usable again, or refuse before the change is written.

    Reached only when `stale_tip` found the spent proposal's last revision
    missing from the base -- a squash-merge or a close. Whether that revision is
    actually in the way depends on whether the remote still holds the branch,
    which is the forge's to answer and is asked here rather than guessed: a
    repository that deletes a branch as it merges it has already freed the name,
    and one that keeps head branches -- GitHub's default -- has not.

    Still there, the branch is deleted, and only the broker decides whether it
    may be: under the install's own prefix, no proposal on it open, and its tip
    exactly what a merged or closed proposal this install opened carried, at
    the revision read a moment ago. The refusal it answers with otherwise is kept whole, because it
    names which of those failed.
    """
    spent_named = (
        f"'{branch}' was the source of "
        f"{spent.get('url') or 'an earlier proposal'}, which is "
        f"{spent.get('state') or 'no longer open'}. That proposal's last "
        f"revision, {in_the_way[:12]}, is not in '{base}', so it was "
        "squash-merged or closed rather than merged whole"
    )
    try:
        held = (vcs_client.forge("branch-view", {"branch": branch}, repository=repo)
                .get("branch") or {})
    except vcs_client.VcsError as unserved:
        if unserved.code in READ_FAILED or not unserved.code:
            # The read did not finish, which says nothing about the name.
            raise ValueError(
                f"{spent_named}. Reading whether the repository still holds the "
                f"branch did not complete ({unserved.code or 'error'}: "
                f"{unserved}). The name is still usable: run prepare again."
            ) from unserved
        if unserved.code in WAIT_THEN_RETRY_THE_DELETE:
            raise ValueError(
                f"{spent_named}. The forge turned away the read of whether the "
                f"repository still holds the branch for now ({unserved.code}: "
                f"{unserved}). The name is still usable: wait a few minutes, then "
                "run prepare again."
            ) from unserved
        if unserved.code != vcs_client.BROKER_ROUTE_UNSUPPORTED:
            raise
        # A broker older than this helper -- the sandbox and the credential
        # proxy are pinned separately, so a rollout can briefly pair them. It
        # cannot say whether the branch is there, so the name is refused
        # rather than risked on a BRANCH_DIVERGED after the change is written.
        raise ValueError(
            f"{spent_named}. This install's broker cannot yet say whether the "
            f"repository still holds the branch ({unserved.code}), so the name "
            "may be in the way. Submit this one under a branch name the "
            "repository has not used, or retry once the credential proxy is "
            "updated."
        ) from unserved
    if not held.get("exists"):
        log(f"{spent_named}. The repository no longer holds the branch, so the name is free.")
        return
    revision = str(held.get("revision") or "")
    try:
        answer = vcs_client.forge(
            "branch-delete", {"branch": branch, "revision": revision}, repository=repo
        )
    except vcs_client.VcsError as refused:
        if refused.code in RETRY_THE_DELETE or not refused.code:
            # Not a verdict on the name. The broker or the remote did not
            # finish (a codeless error is a broker that could not be reached),
            # or something pushed to the branch since it was read. The push may
            # have landed before the failure, so this does not say nothing was
            # deleted; a second `prepare` reads the branch afresh either way.
            raise ValueError(
                f"{spent_named}. The repository held the branch at "
                f"{revision[:12]}, and deleting it did not complete "
                f"({refused.code or 'error'}: {refused}). The name is still "
                "usable: run prepare again, which reads the branch afresh."
            ) from refused
        if refused.code in WAIT_THEN_RETRY_THE_DELETE:
            raise ValueError(
                f"{spent_named}. The repository held the branch at "
                f"{revision[:12]}, and the forge turned the delete away for now "
                f"({refused.code}: {refused}). The name is still usable: wait a "
                "few minutes, then run prepare again, which reads the branch afresh."
            ) from refused
        if refused.code not in NAME_REFUSED:
            raise
        raise ValueError(
            f"{spent_named}. The repository still holds the branch at "
            f"{revision[:12]}, so a change cut fresh from '{base}' does not build "
            "on it and publishing it would be refused as BRANCH_DIVERGED; "
            f"deleting the spent branch was refused ({refused.code or 'error'}: "
            f"{refused}). Submit this one under a branch name the repository has "
            "not used: the derived name is a default, not a requirement."
        ) from refused
    if not (answer.get("branch") or {}).get("deleted"):
        log(f"{spent_named}. The branch went from the repository while this run "
            "was deleting it, so the name is free.")
        return
    log(f"{spent_named}. Deleted the spent branch at {revision[:12]}; the name is free.")


def refuse_an_explain_only_install(repo: str) -> None:
    """Refuse before anything is cloned when the install's write mode is `none`.

    The broker refuses the `publish` either way (`WRITE_MODE_NONE`); asking
    `capabilities` first saves cloning and editing a change that cannot be
    delivered. A broker that does not answer, or is too old to report
    `writeMode`, leaves the decision to that `publish`.
    """
    try:
        answer = vcs_client.forge("capabilities", {}, repository=repo)
    except vcs_client.VcsError:
        return
    if answer.get("writeMode") == "none":
        raise vcs_client.VcsError(
            "this install is explain-only (writeMode: none): it does not push branches or "
            "open pull requests.",
            code="WRITE_MODE_NONE",
            detail=answer.get("writeModeDetail"),
        )


def handle_prepare(args) -> int:
    """Bring the repository down and stand on the branch this change goes on.

    Two shapes, and which one runs is decided by the forge rather than by a
    flag: a branch with an open proposal on it is one this run is *adding to*,
    so the copy is taken of that branch and its revisions come with it. A
    branch with no open proposal is one this run is starting, so the copy is
    taken of the base and the branch is cut from it.

    Getting this wrong destroyed work, which is why it is decided rather than
    assumed. Step 5 of the SKILL runs `prepare --branch <source>` against the
    branch an open proposal is already sitting on. Cutting that branch afresh
    from the base does not amend the proposal — it replaces every reviewed
    revision with one that no longer contains them.
    """
    branch = check_branch(args.branch)
    # `--repo` first, as everything downstream reads it. Ignoring it silently
    # opened the default repository under a flag that named another one, and a
    # fleet whose cards target several GitOps repositories writes every
    # suggestion to whichever one `resolve_repo` happens to answer with.
    repo = args.repo or gitops_workspace.resolve_repo()
    repo = validate_repo(repo)
    refuse_an_explain_only_install(repo)

    proposal = open_proposal(repo, branch)
    if proposal:
        # Before the copy, because the copy is what the change gets written
        # into and the refusal it would otherwise wait for arrives at `publish`.
        refuse_a_proposal_that_is_not_ours(branch, proposal, this_install(repo))
        log(f"'{branch}' already has an open proposal; taking a copy of it.")
        cloned = vcs_client.clone(repo, branch=branch, force=args.force, key=branch)
        with _nothing_left_behind(repo, branch):
            base = proposal["target"]
            refuse_branch_on_its_own_base(branch, base, "prepare")
        started_from = branch
    else:
        # Before the copy comes down, because it is one call and it is the only
        # thing that reads the name's history. What it costs on the ordinary
        # card -- a name nobody has used -- is that one call.
        spent = spent_proposal(repo, branch)
        # `key=branch` although the copy is of the base: the tree belongs to
        # this card's change, and a sibling card preparing another branch of the
        # same repository gets a tree of its own rather than colliding here.
        cloned = vcs_client.clone(repo, force=args.force, key=branch)
        with _nothing_left_behind(repo, branch):
            # The branch the copy came down on: a clone with no branch named
            # comes down on the base the broker pins this repository to when it
            # pins one, else on the remote's default.
            base = cloned["branch"]
            if spent:
                # After the clone, not before it: the question is whether the base
                # this copy is standing on already contains the old tip, and that is
                # answered in the copy.
                in_the_way = stale_tip(repo, spent, vcs_client.resolve_session(repo, key=branch))
                if in_the_way:
                    clear_spent_branch(repo, branch, spent, in_the_way, base)
            # Before the switch below, not after it. The branch the copy came down
            # on is the pinned base or the remote's default, and `check_branch` cannot know its name:
            # a fleet whose trunk is `release-trunk` gets past the list of three.
            refuse_branch_on_its_own_base(branch, base, "prepare")
            # `branch` reports a failed switch rather than raising on one, and the
            # JSON below would otherwise name a branch this run is not standing on.
            # `handle_submit` does catch it -- it refuses when HEAD is somewhere
            # other than `--branch` -- but that is a turn later, after the agent has
            # written the whole change into a copy sitting on the base branch. Fail
            # where the fault is.
            switched = vcs_client.branch(repo, branch, key=branch)
            if switched["exitCode"] != 0:
                raise vcs_client.VcsError(
                    f"could not take the branch '{branch}': "
                    f"{switched['stderr'] or 'git exited ' + str(switched['exitCode'])}"
                )
        started_from = base

    ws = Path(cloned["path"])
    has_dm = any((ws / rel).is_dir() for rel in DECISION_MEMORY_DIRS) or (
        ws / ".kube-agents" / "intent.yaml"
    ).is_file()
    if has_dm:
        log(
            "Decision Memory records exist in knowledge/. Run "
            '`python3 "$HERMES_HOME"/skills/decision-memory/scripts/decision_memory.py '
            f"--repo {ws} why <path>` before modifying governed files."
        )
    out_payload = {
        "workspace": cloned["path"],
        "repo": repo,
        "branch": branch,
        "base": base,
        "started_from": started_from,
        "proposal": (proposal or {}).get("url", ""),
    }
    if has_dm:
        out_payload["decision_memory"] = True
    print(json.dumps(out_payload))
    return 0


def pending_changes(session: dict) -> str:
    """What the working copy holds that its revision does not."""
    return vcs_client.local(session, ["status", "--porcelain"], "status")["stdout"].strip()


def _resolve_decision_memory_base(session: dict, ws: Path, base: str) -> str:
    """Return a revision in `ws` to diff against `HEAD` for Decision Memory checks."""
    return vcs_client._resolve_decision_memory_base(session, ws, base)


def _check_decision_memory(
    session: dict,
    base: str,
    repo: str | None = None,
    copy_key: str | None = None,
    *,
    force: bool = False,
) -> dict | None:
    """Run Decision Memory check on the staged/committed change before publishing."""
    return vcs_client._check_decision_memory(
        session, base, repo=repo, copy_key=copy_key, force=force, log_fn=log
    )


def attribute_changes(session: dict, base: str) -> list[str]:
    """Stamp attribution keys on the objects the change writes; the paths stamped.

    Diffs the working copy against the revision the Decision Memory check
    reads, so a revision the caller committed itself is covered too. That is
    the merge target on a first round; on a follow-up round the copy holds the
    proposal's branch alone, so it is the previous round's head, and an object
    an earlier round created already carries the created-by label. Each object is compared with the base of its own file; one
    the base declared in another changed file and the change removed there is
    a move, compared with its old text, not a creation, when both files sit
    in one scope (`KustomizeLayout.scope_of`). A file a kustomization file, in
    the working copy or the base, lists as a patch gets no key, and none does
    when a kustomization file cannot be read. Off when the install sets `KUBEAGENTS_GITOPS_ATTRIBUTION=false`.
    """
    if not manifest_attribution.enabled():
        return []
    tree = vcs_client.tree_of(session)
    against = vcs_client._resolve_decision_memory_base(session, tree, base)
    listed = vcs_client.local_git(tree, "diff", "--no-renames", "--name-status", "-z", against, "--", check=False)
    if listed.returncode != 0:
        log(f"Attribution keys not added: cannot diff against {against}: {listed.stderr.strip()}")
        return []
    fields = listed.stdout.split("\0")
    changes = [(status[:1], path) for status, path in zip(fields[::2], fields[1::2]) if path]
    manifests = [(status, path) for status, path in changes if manifest_attribution.is_manifest_path(path)]
    # A patch file carries its target's identity, and a key in it lands on the
    # target, which may be an object the base declares in a file this change
    # does not touch: such a file gets no key and moves no object.
    if not manifests:
        return []
    base_side = [
        path
        for status, path in changes
        if status in BASE_SIDE_STATUSES and PurePosixPath(path).name in manifest_attribution.KUSTOMIZATION_FILENAMES
    ]
    layout = _kustomize_layout(tree, against, base_side)
    manifests = [(status, path) for status, path in manifests if not layout.is_patch(path)]
    bases: dict = {}
    heads: dict = {}
    for status, path in manifests:
        try:
            if status in BASE_SIDE_STATUSES:
                # Bytes, both sides: universal newlines would hide a carriage
                # return from yaml_edit, which refuses one, and the write-back
                # would then change every line ending in the file.
                before = vcs_client.local_git(tree, "show", f"{against}:{path}", check=False, text=False)
                if before.returncode != 0:
                    continue
                before_text = before.stdout.decode("utf-8")
                # A base yaml_edit refuses has unknown objects, not none, so
                # the file is left without keys.
                if manifest_attribution.refuses(before_text):
                    continue
                bases[path] = manifest_attribution.objects_in(before_text)
            target = tree / path
            if status in HEAD_SIDE_STATUSES and target.is_file() and not target.is_symlink():
                heads[path] = target.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as unreadable:
            # A file this cannot read is left as it is; submit goes on.
            log(f"Attribution keys not added to {path}: {unreadable}")
            bases.pop(path, None)
    # Objects that left the file the base declared them in, so one that
    # reappears in another file is a move, not a creation. Only those, and only
    # within one tree: the same name in another overlay or cluster's directory
    # is another object.
    # A head yaml_edit refuses still holds its objects as far as anyone knows.
    moved: dict = {}
    for path, objects in bases.items():
        if heads.get(path) and manifest_attribution.refuses(heads[path]):
            continue
        still = manifest_attribution.objects_in(heads.get(path))
        moved.update(
            {(layout.scope_of(path, identity), identity): doc for identity, doc in objects.items() if identity not in still}
        )
    stamped = []
    for status, path in manifests:
        if path not in heads or (status in BASE_SIDE_STATUSES and path not in bases):
            continue
        text = heads[path]
        arrived = {identity: doc for (scope, identity), doc in moved.items() if scope == layout.scope_of(path, identity)}
        existing = {**arrived, **bases.get(path, {})}
        attributed = manifest_attribution.stamp(text, existing, log=lambda line, path=path: log(f"{path}: {line}"))
        if attributed != text:
            (tree / path).write_bytes(attributed.encode("utf-8"))
            stamped.append(path)
    return stamped


def handle_submit(args) -> int:
    body = _submit_body(args)
    if not args.keep_description and not (args.title and body):
        raise ValueError(
            "--title and one of --body / --body-file are required unless "
            "--keep-description is given."
        )
    if args.keep_description and args.evidence_file:
        raise ValueError(
            "--evidence-file was given with --keep-description, which leaves "
            "the open proposal's body as it is, so the evidence would never "
            "reach it. Drop one of the two."
        )
    if not args.keep_description:
        # Before anything is published: a refusal after the publish leaves the
        # revisions on the forge and the proposal without a body.
        body = body.rstrip("\n") + "\n\n" + render_evidence(load_evidence(args.evidence_file))
    branch = check_branch(args.branch)

    # Keyed on the branch: one repository can be cloned twice here, once per
    # card. When nothing is keyed on it, resolve without the key -- the refusal
    # below names the branch the copy is actually standing on, which says more
    # about the mistake than "no local copy" would, and it is the mistake an
    # agent submitting the wrong branch name makes. Which lookup answered is
    # kept, because it decides whether that copy is the caller's to be advised
    # about: see the pair of refusals below.
    named = f" --repo {args.repo}" if args.repo else ""
    keyed = True
    try:
        session = vcs_client.resolve_session(args.repo, key=branch)
    except vcs_client.VcsError:
        keyed = False
        try:
            session = vcs_client.resolve_session(args.repo)
        except vcs_client.VcsError as missing:
            # Re-raised rather than let through. `vcs_client`'s own refusal
            # ends "Run `vcs.py clone <url>` first", which is right for a
            # caller driving the verbs directly and wrong for this one: an
            # agent that obeys it gets a copy of the trunk keyed on the trunk,
            # its next `submit` is refused again for standing on the wrong
            # branch, and there is now a stray copy on the volume. `prepare` is
            # the verb that brings the repository down *and* cuts the branch,
            # and it is what the retired flags above promise this refusal will
            # say.
            raise ValueError(
                f"there is no working copy for '{branch}' here. Take the "
                f"branch first: `submit_suggestion.py prepare{named} --branch "
                f"{branch}`, make the changes inside the `workspace` it "
                f"prints, then submit. ({missing})"
            ) from missing
    # Whichever lookup answered, the rest of this run is about *that* copy.
    # `commit` and `publish` resolve again, and asking them for `branch` would
    # repeat the lookup the fallback already failed -- so a copy cut by hand
    # inside a prepared tree, standing on the right branch under another key,
    # got past the check below and then died on "no local copy".
    copy_key = vcs_client.key_of(session)
    repo = args.repo or session["spec"]
    repo = validate_repo(repo)

    current = vcs_client.current_branch(session)
    if current != branch:
        if keyed:
            # The caller's own copy -- it asked for this key and got it -- so
            # the branch it is standing on is the caller's to submit.
            raise ValueError(
                f"the copy at {session['path']} is on branch '{current}', not "
                f"'{branch}'. Make your changes on '{branch}' before "
                "submitting, or pass the branch you are actually on."
            )
        # The keyless fallback found it, so nothing here is keyed on `branch`
        # and the copy is another card's: one repository is cloned once per
        # card and the scratch root is shared by all of them. "Pass the branch
        # you are actually on" is sound advice inside the caller's own copy and
        # is a way to lose work outside it -- that branch is the other card's,
        # its edits are half-finished, and a caller that takes the advice
        # commits and publishes them under *this* call's title and description.
        # So the branch is named as somebody else's and not offered.
        raise ValueError(
            f"the copy at {session['path']} was taken for '{copy_key}' and is "
            f"on branch '{current}'; nothing here was taken for '{branch}'. It "
            f"is not this card's copy to submit into. Take your own: "
            f"`submit_suggestion.py prepare{named} --branch {branch}`."
        )

    # Before anything is sent. Two of the three refusals below are ones the
    # caller cannot retry out of once the revisions are on the forge: discover
    # after the publish that there is no proposal to keep the description of,
    # and the retry the message asks for finds the work already published and
    # nothing left to commit.
    proposal = open_proposal(repo, branch)
    # A proposal that closed between `prepare` and this call. On a second round
    # the copy was taken *of* the branch, so `session["branch"]` is the branch
    # itself and `base` below falls through to it -- which reaches
    # `refuse_branch_on_its_own_base` and answers an ordinary review-round event
    # with a security refusal about a branch on its own base. It is not a
    # security matter and the advice it gives is wrong, so the state gets its
    # own answer here, ahead of the `--keep-description` refusal that would
    # otherwise send a caller round the loop into it.
    #
    # `--base` is deliberately not an escape from it. That equality is also what
    # sets `advance` on the publish below, and the broker refuses an `advance`
    # publish whose branch carries no open proposal
    # (`vcs_broker._require_open_proposal`, 409 `CLONED_BRANCH`) -- while
    # `advance` unset is refused on this side as a write to the branch the copy
    # was cloned from. Both doors are shut whatever `--base` says, so offering
    # it here would be advice that fails after the change has been written.
    if proposal is None and _short_branch(session["branch"]) == _short_branch(branch):
        raise ValueError(
            f"no proposal is open for '{branch}' on {repo} any more. This copy "
            "was taken of the branch because one was, so it has been merged or "
            "closed since. If it merged, the change has landed and there is "
            "nothing here to submit. If it was closed, this branch is spent: "
            "publishing from a copy taken of it needs the proposal that is "
            "gone, and --base does not get past that. Run `prepare` again for "
            "a branch name the repository has not used, remake the change "
            "there and submit that."
        )
    if args.keep_description:
        if not proposal:
            raise RuntimeError(
                f"--keep-description was given but no proposal is open for "
                f"'{branch}' on {repo}. There is no description to keep. Open "
                "it with a --title and a --body-file first."
            )
        if args.title:
            # Not silently. `--keep-description` keeps the title along with the
            # body, so a title passed here does not reach the proposal, and a
            # caller who passed one believes it landed. It is still the message
            # any uncommitted changes get recorded under below, which is why
            # this says where it does not go rather than that it is ignored.
            log(
                "--title does not reach the proposal under --keep-description: "
                "the title is part of the description being kept. It is still "
                "the commit message for any uncommitted changes."
            )

    # What the change merges into. From the open proposal when there is one,
    # because that is where it already says it is going and moving it is not
    # this script's call; otherwise the base the broker pins this repository
    # to, else the branch the copy came down on. A `--base` other than the
    # pinned one is the broker's to refuse (`TARGET_NOT_BASE`), before the
    # publish lands anything.
    base = (
        args.base
        or (proposal or {}).get("target")
        or session.get("baseBranch")
        or session["branch"]
    )
    if args.base and proposal and args.base != proposal.get("target"):
        # Said for the same reason `--title` above is: the publish honours it
        # and the proposal does not. `proposal-update` carries a title, a body
        # and labels -- no forge in this protocol lets a caller move an open
        # proposal's target -- so the round lands on `--base` while the
        # proposal still says it is going to the branch it was opened onto, and
        # nothing in the answer would have said so.
        log(
            f"--base {args.base} is where this round is published to, but "
            f"{proposal.get('url') or 'the open proposal'} still targets "
            f"{proposal.get('target')}: an open proposal's target cannot be "
            "moved from here. Close it and open another one onto the branch "
            "you meant if that is what you need."
        )
    # `session["branch"]` is deliberately not checked here as well: on the
    # second round of an open proposal the copy was taken of the branch itself,
    # so it equals `branch` by design -- that equality is what `advance` below
    # reads. The branch-is-the-trunk case that check would have caught is
    # refused at `prepare`, and again by the broker on publish.
    refuse_branch_on_its_own_base(branch, base, "submit")

    pending = pending_changes(session)
    if pending:
        if not args.title:
            raise ValueError(
                f"{session['path']} has uncommitted changes and no --title to "
                "record them under. Pass --title, or commit them yourself with "
                "`vcs.py commit --message ...` before submitting."
            )
        log(f"Recording {len(pending.splitlines())} pending change(s)...")
        vcs_client.commit(args.title, spec=repo, key=copy_key)
    # After the caller's changes are a revision and before anything else can
    # refuse: a refusal here would leave the keys on disk, and the retry would
    # read them as the caller's own uncommitted change.
    stamped = attribute_changes(session, base)
    if stamped:
        log(f"Added kube-agents attribution keys to {len(stamped)} file(s): {', '.join(stamped)}")
        vcs_client.commit(ATTRIBUTION_COMMIT_MESSAGE, paths=stamped, spec=repo, key=copy_key)

    if vcs_client.already_published(session, branch):
        # The state a retry has to be able to walk back into: the publish landed
        # and the forge call after it did not — a rate limit, a 5xx, a body the
        # forge rejected. Re-running `submit` would otherwise find nothing new
        # to send and be refused before reaching the step that actually failed,
        # and re-running `prepare` would cut the branch afresh and be refused by
        # the broker as `BRANCH_DIVERGED`. The pair this replaced — `git push
        # --force-with-lease` then `gh pr create` — was idempotent on retry, and
        # this is what keeps that true.
        #
        # Both rounds, not just the first. The second round's failure lands in
        # the same place with a different verb after it — publish, then
        # `proposal-update` — and reading `already_published` only when no
        # proposal was open left that retry with no route at all: `publish`
        # answers "there are no new revisions to publish", and the description
        # update it was retrying for is on the far side of that refusal. It is
        # also what makes SKILL.md's "resubmitting is not an error" true of a
        # re-run that has nothing new to commit.
        landed = "opening the proposal that never landed." if proposal is None else (
            "refreshing the proposal it belongs to."
        )
        log(f"'{branch}' is already on {repo} at this revision; {landed}")
    elif proposal and vcs_client.unpublished_revisions(session, branch) == 0:
        # The second round that changes only the description. Step 5 of the
        # SKILL runs `prepare` afresh -- a new copy *of* the branch, with
        # nothing published from it yet -- and then `submit`, and a reviewer
        # who asked for a corrected title or body gives the copy nothing to
        # commit. `already_published` above cannot see this: it reads what
        # this copy published, and this copy published nothing. `publish`
        # would refuse it as "no new revisions", which is the right answer for
        # a first submission and the wrong one here, where the proposal to
        # refresh is already open and the branch is already where it should
        # be. So the publish is skipped and the update below is reached.
        #
        # And the only route to `proposal-update` with no publish in front of
        # it, so the ownership check `prepare` makes as an early warning is a
        # gate here. Everywhere else the broker settles it: a publish carrying
        # `advance` is refused unless the open proposal is this install's, and
        # `already_published` above means a publish of this copy already was.
        # `proposal-update` is a plain forge verb with no such guard, so
        # without this a stranger's title and body are overwritten by a run
        # that never pushed a commit.
        refuse_a_proposal_that_is_not_ours(
            branch, proposal, this_install(repo, settled_later=False)
        )
        log(f"'{branch}' holds nothing {repo} does not have; refreshing the proposal it belongs to.")
    else:
        log(f"Publishing '{branch}' to {repo}...")
        # `advance` exactly when the copy was taken of this branch rather than
        # of the base — the second round on an open proposal. `publish` refuses
        # to write to the branch a copy came down on otherwise, and that refusal
        # is the one that caught a worker fast-forwarding a branch it had cloned.
        pub_ans = vcs_client.publish(
            repo,
            target=base,
            advance=session["branch"] == branch,
            key=copy_key,
        )
        if isinstance(pub_ans, dict) and pub_ans.get("decisionMemoryMarkdown"):
            md_section = str(pub_ans["decisionMemoryMarkdown"])
            if md_section:
                log(
                    "DECISION MEMORY CONTEXT (include the record IDs, superseding PR #, and superseded incident/PR # in your final summary):\n"
                    f"{md_section}"
                )
                if not args.keep_description and DECISION_MEMORY_HEADING not in body:
                    body = body.rstrip() + "\n\n" + md_section + "\n"

    url = _land_proposal(repo, branch, base, args.title, body, proposal, args.keep_description)
    log(f"PR SUBMITTED SUCCESSFULLY! 🏆 URL: {url}")

    # Print raw URL to stdout for the MCP tool to parse
    print(url)
    return 0


def _land_proposal(
    repo: str,
    branch: str,
    base: str,
    title: str,
    body: str,
    proposal: dict | None,
    keep_description: bool,
) -> str:
    """Open the proposal — or refresh the one that is already open.

    An existing proposal is the success case for a resubmission, not an error.
    Creating one for a branch that already has one fails *after* the revisions
    have landed, which is the worst possible shape: the reviewer sees the new
    work, the skill reports the whole submission as failed, so the agent
    retries, publishes again, and fails again — for as many rounds of feedback
    as the proposal gets.

    It is refreshed rather than merely located. Step 5 of the SKILL hands this
    a title and body written for the revisions it just published; leaving the
    old description in place would describe work the branch no longer contains.

    `keep_description` inverts that, for a caller that is not re-describing the
    change but adding to it — a conflict merge or a CI fix pushed onto a
    proposal that has been under human review. There the description is
    somebody else's work and rewriting it is pure loss, invisible in the
    output: the skill prints a URL and says nothing about the body.
    """
    if proposal and keep_description:
        log(f"Leaving the description of '{branch}' as its author wrote it.")
        return proposal["url"]
    if proposal:
        log(f"A proposal for '{branch}' is already open; updating it in place.")
        answer = vcs_client.forge(
            "proposal-update",
            {"number": proposal["number"], "title": title, "body": body},
            repository=repo,
        )
        return answer["proposal"]["url"]

    log(f"Opening a proposal for '{branch}' onto '{base}'...")
    try:
        answer = vcs_client.forge(
            "proposal-create",
            {"title": title, "body": body, "source": branch, "target": base},
            repository=repo,
        )
    except vcs_client.VcsError as refused:
        # The broker's draft-mode refusal names the proposal this very create
        # opened; adopting it would report the refusal as a success.
        if refused.code == DRAFT_NOT_MADE_CODE:
            raise
        # The race the pre-publish lookup leaves: a retried card, or a sibling
        # run, opened the proposal between that read and this write. Asking
        # again is the difference between reporting a submission that landed as
        # a failure and reporting it as what it is.
        raced = open_proposal(repo, branch)
        if not raced:
            raise
        log(f"A proposal for '{branch}' was opened while this run worked; updating it.")
        return _land_proposal(repo, branch, base, title, body, raced, keep_description)
    return answer["proposal"]["url"]


def _submit_body(args) -> str:
    """The description text, from `--body-file` if one was given.

    A change proposal's body is long, full of backticks, and assembled by a
    model into a shell command. Through argv it is one `$(...)` away from
    executing in the working copy and one stray backtick away from silently
    deleting its own text. A file is the channel the rest of this repository
    already uses for model-written prose — `pr_conversation.py reply` and
    `resolver.py report` both take a path — and the asymmetry was that the
    larger document went the other way.

    The path is confined the way both of those confine theirs, and for the
    reason they give: the file's contents are published, so an unbounded path
    is a way to put `/proc/self/environ` into a public description. Reaching
    for one is not something the agent has to intend — Step 5 of the SKILL has
    it read review comments, which are somebody else's text.

    `--body` stays because callers outside this repository pass it and short
    bodies are fine.
    """
    if not args.body_file:
        return args.body or ""
    return _read_scratch_file("--body-file", args.body_file)


def _read_scratch_file(flag: str, path: str) -> str:
    """The text of a model-named file, confined to SCRATCH_DIR (see `_submit_body`)."""
    # Resolved before the prefix test, so a symlink planted inside scratch
    # cannot reach out of it.
    scratch = os.path.realpath(SCRATCH_DIR)
    real = os.path.realpath(path)
    if not real.startswith(scratch + os.sep):
        raise ValueError(f"{flag} {path} resolves outside {scratch}.")
    if not os.path.isfile(real):
        raise ValueError(f"{flag} {path} does not exist.")
    text = Path(real).read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"{flag} {path} is empty.")
    return text


# The evidence a remediation pull request carries (#4966). A reviewer of a
# one-line body has to redo the investigation to judge the fix, so the body is
# not accepted without what was found, the read-only reads that showed it, what
# the change does, and how to check it after merge. Taken as JSON and rendered
# here, the way fleet-audit renders its own, so every proposal carries the same
# section and a grader can find it by its heading.
EVIDENCE_HEADING = "## Evidence"
EVIDENCE_SHAPE = (
    '{"finding": "<what is wrong, or what was requested>", '
    '"checks": [{"command": "<read-only command you ran>", "output": "<excerpt of what it printed>"}], '
    '"change": "<what merging this changes>", '
    '"verify": [{"command": "<read-only command to run after merge>", "expect": "<what it should show>"}]}'
)
MAX_EVIDENCE_ITEMS = 5
MAX_EVIDENCE_COMMAND_CHARS = 500
MAX_EVIDENCE_OUTPUT_LINES = 40
MAX_EVIDENCE_OUTPUT_CHARS = 3000
MAX_EVIDENCE_TEXT_CHARS = 1500
# `kind: Secret` as YAML or JSON prints it, alone on its line.
SECRET_MANIFEST = re.compile(r'^[ \t]*"?kind"?[ \t]*:[ \t]*"?Secret"?[ \t]*,?[ \t]*$', re.MULTILINE)
KEY_MATERIAL = re.compile(r"client-key-data|-----BEGIN [A-Z ]*PRIVATE KEY-----")
# A read that prints a Secret's values: `kubectl get secret … -o yaml|json|
# jsonpath|go-template`. The plain listing and `describe` print sizes only.
SECRET_READ = re.compile(
    r"\bkubectl\b[^|;&\n]*\bget\b[^|;&\n]*\bsecrets?\b[^|;&\n]*"
    r"(?:-o|--output)[ \t=]*['\"]?(?:yaml|json|jsonpath|go-template|template)",
    re.IGNORECASE,
)
# A `data:` map, YAML or JSON, the excerpt of a manifest the skill asks for.
DATA_KEY = re.compile(r'^([ \t]*)"?data"?[ \t]*:[ \t]*(\{.*)?$')
DATA_ENTRY = re.compile(r'"?[\w.-]+"?[ \t]*:[ \t]*"?([A-Za-z0-9+/]+={0,2})"?[ \t]*,?')


def _base64_value(value: str) -> bool:
    return len(value) >= 8 and len(value) % 4 == 0


def holds_secret_data(text: str) -> bool:
    """Whether text carries a `data:` entry whose value reads as base64.

    The excerpt shape, with or without the `kind: Secret` line above it, and
    the JSON shape `"data": {"key": "…"}`, CRLF line ends included.
    """
    lines = text.replace("\r", "").split("\n")
    for i, line in enumerate(lines):
        key = DATA_KEY.match(line)
        if not key:
            continue
        if key.group(2):  # JSON, or YAML flow style: the map is on this line.
            if any(_base64_value(m.group(1)) for m in DATA_ENTRY.finditer(key.group(2).strip("{} "))):
                return True
            continue
        indent = len(key.group(1))
        for entry in lines[i + 1:]:
            if entry.strip() and len(entry) - len(entry.lstrip()) <= indent:
                break
            m = DATA_ENTRY.fullmatch(entry.strip())
            if m and _base64_value(m.group(1)):
                return True
    return False


def _evidence_refusal(problem: str) -> ValueError:
    return ValueError(
        f"{problem}. Every proposal body carries evidence: write a JSON file "
        f"under {SCRATCH_DIR} shaped {EVIDENCE_SHAPE} and pass it as "
        "--evidence-file. `checks` holds at least one read-only command you ran "
        "with an excerpt of its output; `expect` is optional. For a requested "
        "change with no defect, the finding is the request and the check is "
        "the read that shows the current state."
    )


def load_evidence(path: str | None) -> dict:
    """The evidence file, validated; a refusal names what is missing."""
    if not path:
        raise _evidence_refusal("no --evidence-file was given")
    text = _read_scratch_file("--evidence-file", path)
    try:
        evidence = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _evidence_refusal(f"--evidence-file {path} is not JSON ({exc})") from exc
    if not isinstance(evidence, dict):
        raise _evidence_refusal(f"--evidence-file {path} is not a JSON object")

    def text_field(value, where: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise _evidence_refusal(f"evidence `{where}` is missing or empty")
        # Output keeps its first line's indentation: an excerpt from the
        # middle of a YAML dump is misaligned without it.
        return value.strip("\n").rstrip() if where.endswith(".output") else value.strip()

    def items(key: str, required: tuple, optional: tuple = ()) -> list:
        listed = evidence.get(key)
        if not isinstance(listed, list) or not listed:
            raise _evidence_refusal(f"evidence `{key}` must be a non-empty list")
        if len(listed) > MAX_EVIDENCE_ITEMS:
            raise _evidence_refusal(
                f"evidence `{key}` has {len(listed)} entries; keep the "
                f"{MAX_EVIDENCE_ITEMS} that show it best"
            )
        out = []
        for i, item in enumerate(listed):
            if not isinstance(item, dict):
                raise _evidence_refusal(f"evidence `{key}[{i}]` is not an object")
            entry = {name: text_field(item.get(name), f"{key}[{i}].{name}") for name in required}
            for name in optional:
                # A blank optional field is absent: the template pre-fills
                # the key, and blanking it is how an agent says "nothing".
                value = item.get(name)
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                entry[name] = text_field(value, f"{key}[{i}].{name}")
            out.append(entry)
        return out

    loaded = {
        "finding": text_field(evidence.get("finding"), "finding"),
        "checks": items("checks", ("command", "output")),
        "change": text_field(evidence.get("change"), "change"),
        "verify": items("verify", ("command",), ("expect",)),
    }
    # Redaction knows token shapes, not a Secret's base64 `data:` or a
    # kubeconfig's key, and a read-only `kubectl get secret -o yaml` prints
    # both. The body is published, so these are refused, not passed on, in
    # every field the body renders.
    fields = [("finding", loaded["finding"]), ("change", loaded["change"])]
    for key in ("checks", "verify"):
        for i, item in enumerate(loaded[key]):
            fields += [(f"{key}[{i}].{name}", value) for name, value in item.items()]
    for where, value in fields:
        flat = value.replace("\r", "")
        if (
            SECRET_MANIFEST.search(flat) or KEY_MATERIAL.search(flat) or holds_secret_data(flat)
            or (where.endswith(".command") and SECRET_READ.search(flat))
        ):
            raise ValueError(
                f"evidence `{where}` holds a Secret manifest, Secret data or key "
                "material, or a read that prints them, and the proposal body is "
                "published. Quote the object's name, type and the key names "
                "only, never the values (`kubectl get secret` without `-o`, or "
                "`kubectl describe secret`), and pass --evidence-file again."
            )
    return loaded


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _clip_output(text: str) -> str:
    lines = text.splitlines()
    kept = lines[:MAX_EVIDENCE_OUTPUT_LINES]
    clipped = _clip("\n".join(kept), MAX_EVIDENCE_OUTPUT_CHARS)
    if len(lines) > len(kept):
        clipped += f"\n… ({len(lines) - len(kept)} more lines)"
    return clipped


def _code_block(text: str, lang: str) -> list:
    # A fence longer than any backtick run inside, so command output that
    # carries a fence of its own cannot close this one early.
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return [f"{fence}{lang}", text, fence]


def render_evidence(evidence: dict) -> str:
    """The evidence section, redacted of credential shapes, as Markdown."""
    def clean(text: str, limit: int) -> str:
        return _clip(credential_shapes.redact(text), limit)

    out = [EVIDENCE_HEADING, "", f"**Finding:** {clean(evidence['finding'], MAX_EVIDENCE_TEXT_CHARS)}", ""]
    out.append("**Reproduce with** (read-only):")
    for check in evidence["checks"]:
        out.append("")
        out += _code_block(clean(check["command"], MAX_EVIDENCE_COMMAND_CHARS), "bash")
        out += _code_block(_clip_output(credential_shapes.redact(check["output"])), "text")
    out += ["", f"**What this change does:** {clean(evidence['change'], MAX_EVIDENCE_TEXT_CHARS)}", ""]
    out.append("**Verify after merge:**")
    for step in evidence["verify"]:
        out.append("")
        out += _code_block(clean(step["command"], MAX_EVIDENCE_COMMAND_CHARS), "bash")
        if step.get("expect"):
            out.append(f"Expect: {clean(step['expect'], MAX_EVIDENCE_TEXT_CHARS)}")
    return "\n".join(out) + "\n"


COMMANDS = ("prepare", "submit")

# Flags that named a thing this script no longer has. Accepted and ignored
# rather than removed, for one turn of the agent's shell, and what that is
# worth is precise: a command written against the old shape then fails on what
# is actually wrong with it — no working copy here — instead of on
# "unrecognized arguments", which names none of it. It does not rescue the run.
# A card that prepared before the image rolled has its clone on a volume this
# script no longer reads, so its `submit` is going to refuse either way; the
# point is that the refusal says `prepare` and the argparse error does not.
# Each flag names what took its place in the help text, and they go when the
# SKILL.md that documented them has been through a release.
RETIRED = {
    "--workspace": "the copy's path is in the session, not an argument",
    "--lease": "there is no shared volume to lease a clone on",
    "--handle": "there is no broker-side checkout to hold a handle to",
    # Content mode's two, and the pair that matters most here: the operator
    # rendered CREDENTIAL_PROXY_CONTENT_WORKSPACE=1 unconditionally and offered
    # no field to turn it off, so content mode -- not the leased-clone shape
    # `--workspace` and `--lease` belong to -- is what every card in flight
    # during the rollout is calling.
    "--from": "the change set is the working copy `prepare` printed, not a "
              "directory of files",
    "--delete": "delete the file in the working copy; the deletion is staged "
                "with every other change",
    "--base-sha": "`publish` checks ancestry against what it cloned",
}

# The same, for flags that took no value. Kept apart because a retired flag above
# is declared to take one, and declaring a switch that way would swallow the
# argument after it.
RETIRED_SWITCHES = {
    "--allow-reused-branch": "`prepare` asks the forge whether a spent branch is "
                             "still there, and deletes it when it is",
}

# The read half of content mode, which had its own subcommands. Same bargain as
# RETIRED and the same one turn of the shell: the call cannot be rescued -- the
# broker holds no tree to read -- but "there is no working copy" names the
# problem and argparse's "invalid choice" does not. A `list`/`fetch` pair also
# has somewhere to go, which the flags above do not: the files are on disk.
RETIRED_COMMANDS = {
    "list": "the working copy `prepare` printed is a directory; list it with "
            "the shell",
    "fetch": "the working copy `prepare` printed holds the files; read them "
             "in place",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Secure GitOps PR Suggestion Submitter")
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare = subparsers.add_parser(
        "prepare", help="Bring the repository down and take the branch"
    )
    prepare.add_argument("--branch", required=True, help="Branch to work on")
    prepare.add_argument("--repo", default=None, help="Target repository as owner/name")
    prepare.add_argument(
        "--force",
        action="store_true",
        help="Replace an existing copy even if it holds unpublished work",
    )

    submit = subparsers.add_parser(
        "submit", help="Publish the branch and open or refresh the proposal"
    )
    submit.add_argument("--branch", required=True, help="Active Git branch name")
    # Not `required=True`: `--keep-description` submits without them, and
    # `handle_submit` refuses a call that gives neither. Argparse cannot express
    # "required unless" without a mutually-exclusive group that would also
    # forbid the legitimate `--title` + `--keep-description` combination.
    submit.add_argument("--title", default=None, help="Pull Request title")
    # One group of three, not two of two. `--keep-description` says the
    # description on the proposal is the one to publish, so a body handed over
    # beside it is a body the run would read and throw away.
    description = submit.add_mutually_exclusive_group()
    description.add_argument(
        "--body", default=None, help="Pull Request description body"
    )
    description.add_argument(
        "--body-file",
        default=None,
        help=f"File under {SCRATCH_DIR} holding the description; the safe "
             "channel for a long body",
    )
    description.add_argument(
        "--keep-description",
        action="store_true",
        help="Leave the open proposal's title and body as its author wrote them",
    )
    submit.add_argument(
        "--evidence-file",
        default=None,
        help=f"JSON file under {SCRATCH_DIR} holding the evidence the body "
             "carries; required with --body / --body-file",
    )
    submit.add_argument("--repo", default=None, help="Target repository as owner/name")
    submit.add_argument(
        "--base", default=None,
        help="The branch this merges into (default: the open proposal's, else "
             "the base the broker pins, else the branch the copy was taken of)",
    )
    for command in (prepare, submit):
        for flag in RETIRED:
            command.add_argument(
                flag, dest=f"retired_{flag.lstrip('-').replace('-', '_')}",
                default=None, help=argparse.SUPPRESS,
            )
    for flag in RETIRED_SWITCHES:
        prepare.add_argument(
            flag, dest=f"retired_{flag.lstrip('-').replace('-', '_')}",
            action="store_true", help=argparse.SUPPRESS,
        )
    return parser


def warn_about_retired(args) -> None:
    for flag, replaced_by in {**RETIRED, **RETIRED_SWITCHES}.items():
        if getattr(args, f"retired_{flag.lstrip('-').replace('-', '_')}", None):
            log(f"{flag} is no longer read: {replaced_by}.")


def normalise_argv(argv: list) -> list:
    """Accept the pre-`prepare` call shape, which had no subcommand at all.

    The skill used to invoke this with a bare `--branch/--title/--body`. A
    session already mid-flight when this ships must not die on "invalid choice",
    so an argv that does not name a command is read as `submit` — except a bare
    help request, which has to keep printing the help for the whole script.
    """
    argv = list(argv)
    if not argv or argv[0] in COMMANDS or argv[0] in ("-h", "--help"):
        return argv
    if argv[0] in RETIRED_COMMANDS:
        # Before the `submit` prefix below, which would otherwise turn
        # `list --handle X` into `submit list --handle X` and lose the whole
        # thing behind "unrecognized arguments: list".
        raise ValueError(
            f"`{argv[0]}` is no longer a command: {RETIRED_COMMANDS[argv[0]]}. "
            "If there is no working copy here, take the branch first: "
            "`submit_suggestion.py prepare --branch <name>`."
        )
    return ["submit", *argv]


def dispatch(argv: list) -> int:
    """Parse and run, letting failures out as themselves.

    Separate from `main` so a caller — the tests, mainly — can see the
    exception a refusal raises rather than an exit code.
    """
    args = build_parser().parse_args(normalise_argv(argv))
    warn_about_retired(args)
    return {"prepare": handle_prepare, "submit": handle_submit}[args.command](args)


def main():
    try:
        sys.exit(dispatch(sys.argv[1:]))

    except vcs_client.VcsError as e:
        # The forge's or the broker's refusal, with the code and detail the
        # SKILL's rules key on. Distinct from the generic failure below because
        # it is the one an agent can usually act on without an operator.
        log(f"REFUSED: {e}")
        log(json.dumps(e.as_json()))
        sys.exit(1)
    except PermissionError as e:
        log(f"REFUSED: {e}")
        sys.exit(1)
    except subprocess.CalledProcessError as e:
        log("FATAL ERROR: GitOps subprocess execution failed!")
        log(f"Exit Code: {e.returncode}")
        if e.stderr:
            log(f"Stderr Output:\n{e.stderr.strip()}")
        if e.stdout:
            log(f"Stdout Output:\n{e.stdout.strip()}")
        sys.exit(1)
    except Exception as e:
        log(f"FATAL ERROR: GitOps suggestion submission failed: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
