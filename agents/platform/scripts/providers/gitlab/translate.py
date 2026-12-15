#!/usr/bin/env python3
"""GitLab's JSON, turned into the concepts every forge has under another name.

Where GitLab's vocabulary stops, as `../github/translate.py` is where GitHub's
does. Four differences from GitHub's shapes are absorbed here:

- **`iid`, never `id`.** A merge request or an issue carries both: `id` is
  global, `iid` is the number a person sees and the one every API path takes.
  `number` is the `iid`.
- **State words.** GitLab says `opened` and `locked`; the neutral states are
  `open`, `closed` and, for a proposal, `merged`.
- **Labels are strings,** not `{name: ...}` objects.
- **Notes.** One notes endpoint carries a conversation, comments on lines of
  the diff, and GitLab's own bookkeeping ("changed the description", "added
  label ..."), told apart by `system`. Bookkeeping is not an utterance, so it
  never becomes a comment. The rest map onto the neutral kinds every consumer
  already reads: a note on a line of the diff is a `review_comment`, any other
  note an `issue` comment -- the conversation, which is what a caller looking
  for its own markers reads.
"""

from __future__ import annotations

import re
from typing import Any

#: The neutral comment kinds a note becomes.
CONVERSATION = "issue"
DIFF_NOTE = "review_comment"
#: The kinds an award emoji can be left on: every note.
ACKNOWLEDGEABLE = frozenset({CONVERSATION, DIFF_NOTE})
#: The neutral review state an approval becomes: GitLab has no other kind.
APPROVED = "approved"

#: How GitLab names the bot user behind a project or group access token.
#: `bot` is on the user object only on some endpoints, so the name is the
#: fallback the comment readers can always apply.
#: Current instances name them `project_<id>_bot_<hex>`; older ones numbered
#: each further token's user `project_<id>_bot1`, `_bot2`, and kept the names.
_TOKEN_BOT_RE = re.compile(r"^(project|group)_\d+_bot(_[0-9a-f]+|\d+)?$")

#: The title prefixes GitLab reads as a draft, case-blind. Reported as
#: `draft`, and kept in `title` as GitLab returns it, because a caller that
#: compares a title it wrote with the one it reads back wrote the prefix too.
#: `WIP:` is not here: GitLab stopped reading it in 16.0, so a title that
#: starts with it still needs `Draft:` in front to be one.
DRAFT_PREFIXES = ("Draft:", "[Draft]", "(Draft)")


def is_draft_title(title: str) -> bool:
    """Whether GitLab will read this title as a draft. It matches case-blind."""
    lowered = title.lower()
    return lowered.startswith(tuple(prefix.lower() for prefix in DRAFT_PREFIXES))


def actor(node: dict[str, Any] | None) -> str:
    """A username. GitLab has no suffix to strip."""
    return str((node or {}).get("username") or "").strip()


#: A service account GitLab named itself: `service_account_group_<id>_<hex>`
#: or `..._project_<id>_<hex>`. Only the default spelling is matched; one
#: created with a username of its own is told apart where its user object is
#: read (`GitLabForge.can_write`), not by guessing at names a person could
#: also choose.
_SERVICE_ACCOUNT_RE = re.compile(r"^service_account_(group|project)_\d+_[0-9a-f]+$")

#: GitLab's own automation users that comment on issues and merge requests,
#: compared case-blind. Exact names only: a prefix would also catch a person
#: who chose a name that starts the same way.
GITLAB_BOT_USERS = frozenset({"support-bot", "alert-bot", "gitlab-security-bot"})


def is_automation(node: dict[str, Any] | None) -> bool:
    """Whether a note's author is known, from the note alone, to be automation.

    `bot` is on the user object only on some endpoints -- a note's `author`
    carries none -- so what a note alone can say is the names GitLab itself
    gives automation: an access token's bot user, a default-named service
    account, or one of GitLab's own automation users. Anything else is not
    decided here: an automation with a name of its own reads as a person on
    the note, and is refused where a person would be trusted -- the write
    check reads its user object, which says `bot` (`GitLabForge.can_write`).
    """
    node = node or {}
    if bool(node.get("bot")):
        return True
    login = actor(node)
    return bool(
        _TOKEN_BOT_RE.match(login)
        or _SERVICE_ACCOUNT_RE.match(login)
        or login.lower() in GITLAB_BOT_USERS
    )


def _labels(node: dict[str, Any]) -> list[str]:
    return [str(item) for item in (node.get("labels") or []) if isinstance(item, str)]


def proposal(node: dict[str, Any], repo: str = "") -> dict[str, Any]:
    """A merge request as a proposal.

    `sourceRepo` is the repository the source branch lives in. GitLab gives
    project ids, not paths: a merge request whose source and target project are
    the same is from `repo` itself, and one from a fork answers `""`, which is
    the neutral "the forge does not say it is this repository" every caller
    already reads as not its own.

    `closed` is when it merged or closed (GitLab leaves `closed_at` empty on a
    merge), `""` while open.

    `mergeCommit` is `merge_commit_sha`, or `squash_commit_sha` when a squash
    landed without a merge commit; `None` unless merged, and `None` for a
    fast-forward merge, which puts the source commits on the target as they
    are and leaves no single commit that is the merge.
    """
    raw_state = str(node.get("state") or "")
    if raw_state == "merged":
        state = "merged"
    elif raw_state in ("opened", "locked"):
        # `locked` is the moment GitLab is merging it: still open, and a
        # caller asking "is there an open proposal for my branch" must not
        # see none and open a second.
        state = "open"
    else:
        state = "closed"
    same_project = (
        node.get("source_project_id") is not None
        and node.get("source_project_id") == node.get("target_project_id")
    )
    draft = node.get("draft")
    if draft is None:
        draft = node.get("work_in_progress")
    return {
        "number": node.get("iid"),
        "title": node.get("title") or "",
        "state": state,
        "draft": bool(draft),
        "author": actor(node.get("author")),
        "labels": _labels(node),
        "source": node.get("source_branch") or "",
        "sourceRepo": repo if same_project else "",
        "sourceRevision": node.get("sha") or "",
        "target": node.get("target_branch") or "",
        "url": node.get("web_url") or "",
        "created": node.get("created_at") or "",
        "updated": node.get("updated_at") or "",
        "closed": node.get("merged_at") or node.get("closed_at") or "",
        "mergeCommit": (
            node.get("merge_commit_sha") or node.get("squash_commit_sha") or None
        )
        if state == "merged"
        else None,
        "body": node.get("description") or "",
    }


def issue(node: dict[str, Any]) -> dict[str, Any]:
    raw_state = str(node.get("state") or "")
    return {
        "number": node.get("iid"),
        "title": node.get("title") or "",
        "state": "open" if raw_state == "opened" else raw_state,
        "author": actor(node.get("author")),
        "labels": _labels(node),
        "assignees": [actor(person) for person in (node.get("assignees") or [])],
        "url": node.get("web_url") or "",
        "created": node.get("created_at") or "",
        "updated": node.get("updated_at") or "",
        "body": node.get("description") or "",
    }


def _batch_number(node: dict[str, Any]) -> int | None:
    """An `iid` as the GraphQL API gives it: a string of digits."""
    raw = node.get("iid")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return int(raw) if isinstance(raw, str) and raw.isascii() and raw.isdigit() else None


def _batch_labels(node: dict[str, Any]) -> list[str]:
    titles = ((node.get("labels") or {}).get("nodes") or []) if isinstance(node.get("labels"), dict) else []
    return [str(item.get("title")) for item in titles if isinstance(item, dict) and isinstance(item.get("title"), str)]


def batch_issue(node: dict[str, Any]) -> dict[str, Any]:
    """An issue of a batch listing, from the GraphQL API, in `issue`'s names."""
    raw_state = str(node.get("state") or "")
    return {
        "number": _batch_number(node),
        "title": node.get("title") or "",
        "state": "open" if raw_state == "opened" else raw_state,
        "labels": _batch_labels(node),
        "updated": node.get("updatedAt") or "",
    }


def batch_proposal(node: dict[str, Any], repo: str, author: str) -> dict[str, Any]:
    """An open merge request of a batch listing, from the GraphQL API, in `proposal`'s names.

    `sourceRepo` is `repo` when the source and target project are the same,
    and `""` for a fork, as in `proposal`. `author` is the login the listing
    was filtered on.
    """
    same_project = (
        node.get("sourceProjectId") is not None and node.get("sourceProjectId") == node.get("targetProjectId")
    )
    return {
        "number": _batch_number(node),
        "source": node.get("sourceBranch") or "",
        "sourceRepo": repo if same_project else "",
        "labels": _batch_labels(node),
        "updated": node.get("updatedAt") or "",
        "author": author,
    }


def comment(node: dict[str, Any]) -> dict[str, Any]:
    """A note as a comment.

    A note on a line of the diff carries `position`, and is a `review_comment`
    whose file and line are `path` and `line`, as a GitHub review comment's
    are; any other note is a conversation (`issue`) comment. Note ids are
    unique across a GitLab instance, so `ref` is unique however the kinds mix.
    """
    ident = node.get("id")
    position = node.get("position") or {}
    kind = DIFF_NOTE if position else CONVERSATION
    return {
        "id": ident,
        "ref": f"{kind}-{ident}",
        "kind": kind,
        "author": actor(node.get("author")),
        "bot": is_automation(node.get("author")),
        "created": node.get("created_at") or "",
        "body": node.get("body") or "",
        "url": "",
        "path": position.get("new_path") or position.get("old_path") or "",
        "line": position.get("new_line") or position.get("old_line"),
    }


def is_system_note(node: dict[str, Any]) -> bool:
    return bool(node.get("system"))


def commit(node: dict[str, Any]) -> dict[str, Any]:
    """One commit. The committer date, for the reason GitHub's translation gives.

    GitLab links a commit to no account here: it answers a git name and an
    email, so `author` is the name, `email` is the only thing that says the
    commit is the install's own, and `bot` is always False.
    """
    return {
        "sha": node.get("id") or "",
        "author": node.get("author_name") or "",
        "email": node.get("author_email") or "",
        "bot": False,
        "committed": node.get("committed_date") or "",
        "message": node.get("message") or "",
        "url": node.get("web_url") or "",
    }


def authored(node: dict[str, Any]) -> dict[str, Any]:
    """A merge request as one of an author's proposals."""
    item = proposal(node)
    return {
        "number": item["number"],
        "state": item["state"],
        "author": item["author"],
        "authorBot": is_automation(node.get("author")),
        "created": item["created"],
        "updated": item["updated"],
        "closed": item["closed"],
    }


def approval(entry: dict[str, Any]) -> dict[str, Any]:
    """One `approved_by` entry of a merge request's approvals, as a review.

    GitLab's approvals carry no body and no review of their own, so each is an
    `approved` review keyed by the approver's user id. It gives no time an
    approval was made, so `created` is "".
    """
    user = entry.get("user") or {}
    return {
        "id": user.get("id"),
        "state": APPROVED,
        "author": actor(user),
        "bot": is_automation(user),
        "created": "",
    }


def closer(node: dict[str, Any]) -> dict[str, Any]:
    """Who a merge request names as `closed_by`; "" for none, as on a merge."""
    who = node.get("closed_by")
    return {"actor": actor(who), "bot": is_automation(who)}


def label(node: dict[str, Any]) -> dict[str, Any]:
    """A label. Colour without the `#` GitLab keeps, as the neutral shape has it."""
    return {
        "name": node.get("name") or "",
        "color": str(node.get("color") or "").lstrip("#"),
        "description": node.get("description") or "",
    }
