#!/usr/bin/env python3
"""GitHub's JSON, turned into the concepts every forge has under another name.

This is where GitHub's vocabulary stops. A caller that received `head.ref`,
`author_association` and `merged_at` would be a GitHub client wearing a neutral
URL, and the second forge would be a second client rather than a second class.

Kept apart from `forge.py` because the two answer different questions --
`forge.py` says which call to make, this says what came back means -- and
because the recorded responses under `testdata/providers/github/` are tested against
this file alone.
"""

from __future__ import annotations

from typing import Any

from ..base import ProposalStateUnread

#: GitHub's review states, as the neutral ones. `PENDING` is a review its
#: author has not submitted, which nobody else can see; it is no review yet.
REVIEW_STATES = {
    "APPROVED": "approved",
    "CHANGES_REQUESTED": "changes_requested",
    "COMMENTED": "commented",
    "DISMISSED": "dismissed",
}

# -- the strict reads of the proposal rule of an unattended write --------------
#
# The functions `strict_...` below serve `branch_proposals` and
# `proposal_armed_states` of the forge. Each other function of this file reads
# an absent or an odd field as an empty one. A strict function raises
# `ProposalStateUnread` for it: a state that is not read refuses the write,
# and no state has a default.

#: The forge that a strict read names in its refusal: the `name` of the forge class.
FORGE_NAME = "github"
#: Each review state that the strict read knows, and if it is an approval. Its
#: own list, apart from `REVIEW_STATES`: `PENDING` is a known state here, and a
#: state that is not in this list is "not read". A dismissed approval has the
#: state `DISMISSED`, so it is no approval.
STRICT_REVIEW_APPROVES = {
    "APPROVED": True,
    "CHANGES_REQUESTED": False,
    "COMMENTED": False,
    "DISMISSED": False,
    "PENDING": False,
}
#: The two states that GitHub gives a row of the pull request list. A merged
#: pull request has the state `closed` there.
STRICT_STATE_OPEN = "open"
STRICT_STATE_CLOSED = "closed"
#: The state that the strict read gives a merged row. It is no state of GitHub.
STRICT_STATE_MERGED = "merged"
#: The field with the merge time of a pull request: `null` when it is not merged.
MERGED_AT_FIELD = "merged_at"
#: The field with the auto-merge request of a pull request: `null` when it has none.
AUTO_MERGE_FIELD = "auto_merge"
#: What a strict read names in its refusal, in the words of
#: `ProposalStateUnread`: "github cannot read <this>".
UNREAD_BRANCH_PROPOSAL = "a proposal of a branch"
UNREAD_BRANCH_PROPOSAL_NUMBER = "the number of a proposal of a branch"
UNREAD_BRANCH_PROPOSAL_STATE = "the state of a proposal of a branch"
UNREAD_BRANCH_PROPOSAL_HEAD = "the head of a proposal of a branch"
UNREAD_BRANCH_PROPOSAL_MERGED = "the merged state of a proposal of a branch"
UNREAD_LABELS = "the labels of a proposal"
UNREAD_AUTO_MERGE = "the auto-merge state of a proposal"
UNREAD_REVIEW = "a review of a proposal"
UNREAD_REVIEW_STATE = "the state of a review of a proposal"
UNREAD_MERGE_QUEUE = "the merge queue state of a proposal"
#: The keys of the GraphQL answer to the merge-queue query, from the outside
#: in, and the key that a GraphQL answer has when the forge did not run the
#: whole request.
GRAPHQL_DATA_KEY = "data"
GRAPHQL_ERRORS_KEY = "errors"
GRAPHQL_REPOSITORY_KEY = "repository"
GRAPHQL_PULL_REQUEST_KEY = "pullRequest"
GRAPHQL_NUMBER_KEY = "number"
#: The field that says if a pull request is in the merge queue: `Boolean!` in
#: GitHub's GraphQL schema, a boolean that is never `null`.
IN_MERGE_QUEUE_FIELD = "isInMergeQueue"


def _text(value: Any) -> str:
    """`value` when the forge sent a text, else `""`, which is what an absent field gives.

    A `title` goes to callers that print it and match patterns on it. A value
    of another type (a list, an object, however deep) stops here.
    """
    return value if isinstance(value, str) else ""


def _body(value: Any) -> str | None:
    """A `body`: the text, `""` for `null`, and `None` for a value of another type.

    GitHub sends `null` for an empty body, and that is a real empty body. A
    value of another type is no body at all, and the two are different answers
    to a caller: the fleet audit writes over an empty ledger body, and it
    leaves a body that did not arrive alone.
    """
    if value is None:
        return ""
    return value if isinstance(value, str) else None


def _number(value: Any) -> int | None:
    """`value` when the forge sent an integer, else `None`, which is what an absent field gives.

    A boolean is an `int` to Python and is not a proposal's or an issue's number.
    """
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def actor(node: dict[str, Any] | None) -> str:
    """A login, with the App suffix removed.

    `[bot]` comes off here rather than at the caller. GitHub's REST and GraphQL
    APIs disagree about whether an App login carries the suffix, and the cost of
    comparing an unnormalised one is recorded in this repository's history: an
    agent that answers its own comments forever.
    """
    login = ((node or {}).get("login") or "").strip()
    return login.removesuffix("[bot]")


def is_automation(node: dict[str, Any] | None) -> bool:
    """Whether this author is an automation rather than a person.

    Asked here because `actor` above removes the suffix that is the only thing
    a caller could have read it off, and a caller above the boundary has no
    business knowing that GitHub spells it `[bot]` at all. The answer is part of
    a comment rather than derivable from it.

    `type` is what REST says and is the reliable one. The suffix is the
    fallback, for the GraphQL shapes that carry a login and no type.
    """
    node = node or {}
    if str(node.get("type") or "").strip().lower() == "bot":
        return True
    return str(node.get("login") or "").strip().endswith("[bot]")


def proposal(node: dict[str, Any]) -> dict[str, Any]:
    """A pull request as a proposal.

    Three states, not GitHub's two plus a timestamp. Closed and merged are
    different outcomes on every forge, and a caller should not have to know
    that GitHub encodes the difference in a nullable date field.

    `source` is a branch name and says nothing about where that branch lives.
    `sourceRepo` is the repository it lives in, and the two have to be read
    together: a proposal opened from a fork carries the bare branch name, so a
    caller deciding "did I open this, from a branch I wrote" on `source` alone
    accepts any fork's branch of the same name. It is `""` when the fork has
    been deleted, which is the forge saying it no longer knows -- distinct from
    naming this repository, and a caller that treats the two alike will amend a
    branch under a name a stranger chose.

    `sourceRevision` is that branch's tip as of this read, and is deliberately
    a property of the read rather than of the proposal: the question it
    answers -- did anything land here after the request I am replying to -- is
    only sound against a tip re-read at the moment of asking. That holds while
    the proposal is open. Once it is closed or merged GitHub stops following
    the branch and the field is the revision it closed at, however the branch
    moves afterwards -- which is what `branch-delete` relies on to tell a spent
    branch from one that moved on.

    `closed` is when it closed or merged, `""` while it is open: a caller
    weighing a person's later instruction against a close needs a time on both
    sides.

    `mergeCommit` is the merge or squash commit, `None` unless the state is
    `merged`. After a rebase merge it is the target's new tip, which may not
    hold the whole change -- a revert must check. GitHub fills
    `merge_commit_sha` on an open pull request too, with a throwaway test
    merge, so the field is read only once merged.
    """
    if node.get("merged_at"):
        state = "merged"
    else:
        state = "open" if node.get("state") == "open" else "closed"
    head = node.get("head") or {}
    return {
        "number": _number(node.get("number")),
        "title": _text(node.get("title")),
        "state": state,
        "draft": bool(node.get("draft")),
        "author": actor(node.get("user")),
        "labels": [
            item.get("name", "")
            for item in (node.get("labels") or [])
            if isinstance(item, dict)
        ],
        "source": head.get("ref") or "",
        "sourceRepo": ((head.get("repo") or {}).get("full_name")) or "",
        "sourceRevision": head.get("sha") or "",
        "target": ((node.get("base") or {}).get("ref")) or "",
        "url": node.get("html_url") or "",
        "created": node.get("created_at") or "",
        "updated": node.get("updated_at") or "",
        "closed": node.get("closed_at") or "",
        "mergeCommit": (node.get("merge_commit_sha") or None)
        if state == "merged"
        else None,
        "body": _body(node.get("body")),
    }


def issue(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": _number(node.get("number")),
        "title": _text(node.get("title")),
        "state": node.get("state") or "",
        "author": actor(node.get("user")),
        "labels": [
            label.get("name", "")
            for label in (node.get("labels") or [])
            if isinstance(label, dict)
        ],
        "assignees": [actor(person) for person in (node.get("assignees") or [])],
        "url": node.get("html_url") or "",
        "created": node.get("created_at") or "",
        "updated": node.get("updated_at") or "",
        "body": _body(node.get("body")),
    }


def comment(node: dict[str, Any], kind: str = "issue") -> dict[str, Any]:
    """One utterance, from whichever of GitHub's three endpoints produced it.

    `kind` is the caller's, not the node's: GitHub's three comment shapes do
    not say which endpoint they came from, and the endpoint is what decides
    whether a reaction can be left on it (`proposal-acknowledge`) and whether
    `path`/`line` mean anything. A review's timestamp is `submitted_at`.

    `ref` is `id` and `kind` together, and it is what a caller should key
    bookkeeping on. `id` alone is unique only within the endpoint that issued
    it: a conversation comment and a review comment on the same proposal can
    carry the same number, so a marker recording that one had been answered
    would suppress the other. The pair is also exactly the identity
    `proposal-acknowledge` takes, so there is one notion of which comment is
    meant rather than two.
    """
    ident = node.get("id")
    return {
        "id": ident,
        "ref": f"{kind}-{ident}",
        "kind": kind,
        "author": actor(node.get("user")),
        # Beside the author rather than inside it: `author` has the `[bot]`
        # suffix taken off, and the bot-loop gate the sweep runs on this is the
        # one thing that suffix was ever read for.
        "bot": is_automation(node.get("user")),
        "created": node.get("submitted_at") or node.get("created_at") or "",
        "body": _body(node.get("body")),
        "url": node.get("html_url") or "",
        "path": node.get("path") or "",
        "line": node.get("line"),
    }


def commit(node: dict[str, Any]) -> dict[str, Any]:
    """One commit on a proposal's source branch.

    The committer date, not the author date: a rebase or a cherry-pick keeps
    the author date of a commit written weeks ago, and the question a caller
    asks of this list is "did it land after the request", which only the
    committer date answers.

    `email` is the git author email, which is all that says a commit is the
    install's own: its address is one GitHub links to no account, so `author`
    falls back to the git name. `bot` is whether the linked account is an
    automation, False when no account is linked.
    """
    inner = node.get("commit") or {}
    git_author = inner.get("author") or {}
    return {
        "sha": node.get("sha") or "",
        "author": actor(node.get("author")) or (git_author.get("name") or ""),
        "email": git_author.get("email") or "",
        "bot": is_automation(node.get("author")),
        "committed": ((inner.get("committer") or {}).get("date")) or "",
        "message": inner.get("message") or "",
        "url": node.get("html_url") or "",
    }


def authored(node: dict[str, Any]) -> dict[str, Any]:
    """A search hit for a pull request, as one of an author's proposals.

    The search API answers in the issue shape, which carries the merge time
    under `pull_request.merged_at` rather than at the top, so merged is read
    from there: a merged proposal is also `state: closed`.
    """
    user = node.get("user")
    merged = node.get("merged_at") or (node.get("pull_request") or {}).get("merged_at")
    if merged:
        state = "merged"
    else:
        state = "open" if node.get("state") == "open" else "closed"
    return {
        "number": _number(node.get("number")),
        "state": state,
        "author": actor(user),
        "authorBot": is_automation(user),
        "created": node.get("created_at") or "",
        "updated": node.get("updated_at") or "",
        "closed": node.get("closed_at") or "",
    }


def review(node: dict[str, Any]) -> dict[str, Any] | None:
    """A submitted review, body or not; None for one not yet submitted."""
    state = REVIEW_STATES.get(str(node.get("state") or "").upper())
    if state is None:
        return None
    return {
        "id": node.get("id"),
        "state": state,
        "author": actor(node.get("user")),
        "bot": is_automation(node.get("user")),
        "created": node.get("submitted_at") or "",
    }


def closer(node: dict[str, Any] | None) -> dict[str, Any]:
    """Who an issue event names as its actor; "" when nobody."""
    who = (node or {}).get("actor")
    return {"actor": actor(who), "bot": is_automation(who)}


def label(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": node.get("name") or "",
        "color": node.get("color") or "",
        "description": node.get("description") or "",
    }


def strict_branch_proposal(node: Any, branch: str, repo: str) -> dict[str, Any]:
    """A row of the pull request list of `branch`, as `number` and `state`.

    The state is `open`, `closed` or `merged`. GitHub lists a merged pull
    request as closed, and the merge time tells the two apart.

    It raises for a row that is not in the expected form. The number is an
    integer above 0. The state of GitHub is `open` or `closed`. The head must
    name `branch` in `repo`: the list was asked with the owner and the branch
    as a filter, so a row with another head is an answer to another question,
    and it is not dropped. The merge time must be present, as `null` or as a
    text that is not empty: an absent one says nothing. An open row with a
    merge time raises too.
    """
    if not isinstance(node, dict):
        raise ProposalStateUnread(FORGE_NAME, UNREAD_BRANCH_PROPOSAL)
    number = node.get("number")
    # A boolean is an `int` to Python, and no pull request has a number below 1.
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise ProposalStateUnread(FORGE_NAME, UNREAD_BRANCH_PROPOSAL_NUMBER)
    state = node.get("state")
    if not isinstance(state, str) or state not in (STRICT_STATE_OPEN, STRICT_STATE_CLOSED):
        raise ProposalStateUnread(FORGE_NAME, UNREAD_BRANCH_PROPOSAL_STATE)
    head = node.get("head")
    head_repo = head.get("repo") if isinstance(head, dict) else None
    head_repo_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
    # GitHub compares a branch name with its letter case and a repository name
    # without it.
    if (
        not isinstance(head_repo_name, str)
        or head.get("ref") != branch
        or head_repo_name.casefold() != repo.casefold()
    ):
        raise ProposalStateUnread(FORGE_NAME, UNREAD_BRANCH_PROPOSAL_HEAD)
    if MERGED_AT_FIELD not in node:
        raise ProposalStateUnread(FORGE_NAME, UNREAD_BRANCH_PROPOSAL_MERGED)
    merged_at = node[MERGED_AT_FIELD]
    if merged_at is None:
        return {"number": number, "state": state}
    # An empty text is no merge time.
    if not isinstance(merged_at, str) or not merged_at or state == STRICT_STATE_OPEN:
        raise ProposalStateUnread(FORGE_NAME, UNREAD_BRANCH_PROPOSAL_MERGED)
    return {"number": number, "state": STRICT_STATE_MERGED}


def strict_label_names(node: dict[str, Any]) -> list[str]:
    """The names of the labels of a pull request.

    It raises when the labels are absent or no list, and when an item is no
    object with a name that is a text. An empty list says that the pull
    request has no label.
    """
    labels = node.get("labels")
    if not isinstance(labels, list):
        raise ProposalStateUnread(FORGE_NAME, UNREAD_LABELS)
    names = []
    for item in labels:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str):
            raise ProposalStateUnread(FORGE_NAME, UNREAD_LABELS)
        names.append(name)
    return names


def strict_auto_merge(node: dict[str, Any]) -> bool:
    """Whether GitHub's own auto-merge is requested for a pull request.

    GitHub sends `null` for a pull request with no request, and an object for
    one with a request. An absent key and `null` are two answers: it raises
    for an absent key, and for a value that is neither `null` nor an object.
    """
    if AUTO_MERGE_FIELD not in node:
        raise ProposalStateUnread(FORGE_NAME, UNREAD_AUTO_MERGE)
    request = node[AUTO_MERGE_FIELD]
    if request is None:
        return False
    if not isinstance(request, dict):
        raise ProposalStateUnread(FORGE_NAME, UNREAD_AUTO_MERGE)
    return True


def strict_review_approves(node: Any) -> bool:
    """Whether a review of a pull request is an approval.

    It raises for a review that is no object and for a state that is not in
    `STRICT_REVIEW_APPROVES`. A review with an unknown state is not dropped, as
    `review` drops it: it can be an approval under a name that this list does
    not know.
    """
    if not isinstance(node, dict):
        raise ProposalStateUnread(FORGE_NAME, UNREAD_REVIEW)
    state = node.get("state")
    if not isinstance(state, str) or state not in STRICT_REVIEW_APPROVES:
        raise ProposalStateUnread(FORGE_NAME, UNREAD_REVIEW_STATE)
    return STRICT_REVIEW_APPROVES[state]


def strict_merge_queue(answer: Any, number: int) -> bool:
    """Whether pull request `number` is in the merge queue, from the GraphQL answer.

    The answer is the whole body that GitHub returns: `data`, then `repository`,
    then `pullRequest`, with the number that was asked and the field
    `isInMergeQueue`. It raises for each other form: a body or a level that is
    no object, a key `errors` (GitHub did not run the whole request), a pull
    request that is `null`, another number, and a field that is absent or is
    no boolean. A boolean is an `int` to Python, so the number and the field
    are compared by their exact type.
    """
    if not isinstance(answer, dict) or GRAPHQL_ERRORS_KEY in answer:
        raise ProposalStateUnread(FORGE_NAME, UNREAD_MERGE_QUEUE)
    node = answer.get(GRAPHQL_DATA_KEY)
    for key in (GRAPHQL_REPOSITORY_KEY, GRAPHQL_PULL_REQUEST_KEY):
        node = node.get(key) if isinstance(node, dict) else None
    if not isinstance(node, dict):
        raise ProposalStateUnread(FORGE_NAME, UNREAD_MERGE_QUEUE)
    found = node.get(GRAPHQL_NUMBER_KEY)
    if type(found) is not int or found != number:
        raise ProposalStateUnread(FORGE_NAME, UNREAD_MERGE_QUEUE)
    queued = node.get(IN_MERGE_QUEUE_FIELD)
    if type(queued) is not bool:
        raise ProposalStateUnread(FORGE_NAME, UNREAD_MERGE_QUEUE)
    return queued
