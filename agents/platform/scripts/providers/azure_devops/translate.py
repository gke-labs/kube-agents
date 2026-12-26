#!/usr/bin/env python3
"""Azure DevOps Repos JSON, turned into the concepts every forge has.

The differences from the neutral shapes, absorbed here:

- **Three states.** Azure DevOps names pull request statuses `active`,
  `completed`, and `abandoned`; these map to `open`, `merged`, and `closed`.
- **Refs.** `sourceRefName` and `targetRefName` carry `refs/heads/` prefixes,
  which are stripped for the neutral branch names.
- **No labels.** Pull requests have no broker-managed labels here, so `labels`
  is always empty.
- **Threads and comments.** Comments live inside threads; a thread with
  `threadContext.filePath` produces `review_comment` comments, otherwise
  `issue` comments. Deleted and system comments are omitted.
- **Reviews.** Azure DevOps represents reviews as reviewer `vote` integers:
  `10` (approved) and `5` (approved with suggestions) map to `approved`;
  `-5` (waiting for author) and `-10` (rejected) map to `changes_requested`;
  `0` (no vote) is omitted.
"""

from __future__ import annotations

from typing import Any

#: Prefix Azure DevOps attaches to branch ref names.
REFS_HEADS_PREFIX = "refs/heads/"

#: Neutral comment kinds.
CONVERSATION = "issue"
DIFF_NOTE = "review_comment"

#: Azure DevOps comment types that are system bookkeeping rather than user text.
SYSTEM_COMMENT_TYPES = frozenset({"system", "codeChange", 2, 3})

#: Azure DevOps pull request statuses as neutral states.
STATES = {
    "active": "open",
    "completed": "merged",
    "abandoned": "closed",
}

#: Azure DevOps reviewer votes mapped to neutral review states.
REVIEW_VOTES = {
    10: "approved",
    5: "approved",
    -5: "changes_requested",
    -10: "changes_requested",
}

#: Neutral proposal state constants.
STATE_OPEN = "open"
STATE_MERGED = "merged"
STATE_CLOSED = "closed"


def strip_branch_prefix(ref_name: Any) -> str:
    """Drop `refs/heads/` from a branch ref name."""
    text = str(ref_name or "")
    if text.startswith(REFS_HEADS_PREFIX):
        return text[len(REFS_HEADS_PREFIX) :]
    return text


def actor(node: dict[str, Any] | None, *, identity_guid: str = "") -> str:
    """An Azure DevOps identity as its login: `uniqueName`, falling back to `id`.

    When the install's own `whoami()` resolved to a GUID (either a configured
    GUID `identity` or `connectionData` without `properties.Account.$value`),
    emit that GUID whenever `node["id"]` matches it so ownership checks against
    `whoami()` agree even when the API also populates `uniqueName`.
    """
    if not isinstance(node, dict):
        return ""
    node_id = str(node.get("id") or "").strip()
    if identity_guid and node_id and node_id.casefold() == identity_guid.casefold():
        return identity_guid
    return str(node.get("uniqueName") or node_id).strip()


def is_automation(node: dict[str, Any] | None) -> bool:
    """Whether an Azure DevOps identity is a container/service account."""
    if not isinstance(node, dict):
        return False
    return bool(node.get("isContainer"))


def _web_url(node: dict[str, Any], web_base: str) -> str:
    """Pull request web URL, preferring `_links.web.href` when present."""
    links = node.get("_links")
    if isinstance(links, dict):
        web = links.get("web")
        if isinstance(web, dict) and web.get("href"):
            return str(web["href"])
    number = node.get("pullRequestId")
    if web_base and number is not None:
        return f"{web_base}/pullrequest/{number}"
    return ""


def _commit_id(node: dict[str, Any], key: str) -> str:
    commit_obj = node.get(key)
    if isinstance(commit_obj, dict):
        return str(commit_obj.get("commitId") or "")
    return ""


def _source_repo(node: dict[str, Any], repo: str) -> str:
    """The repository the source branch lives in.

    Azure DevOps pull requests within the same repository carry
    `forkSource: null`. A fork PR populates `forkSource.repository.name`,
    which differs from `repo` and is returned as the fork's name so callers
    can distinguish it from this repository.
    """
    fork = node.get("forkSource")
    if isinstance(fork, dict):
        fork_repo = fork.get("repository")
        if isinstance(fork_repo, dict) and fork_repo.get("name"):
            return str(fork_repo["name"])
        return ""
    return repo


def proposal(
    node: dict[str, Any], repo: str = "", web_base: str = "", *, identity_guid: str = ""
) -> dict[str, Any]:
    """An Azure DevOps pull request as a neutral proposal."""
    raw_status = str(node.get("status") or "").lower()
    state = STATES.get(raw_status, STATE_CLOSED)
    created = str(node.get("creationDate") or "")
    closed = "" if state == STATE_OPEN else str(node.get("closedDate") or "")
    last_source = node.get("lastMergeSourceCommit")
    source_date = last_source.get("date") if isinstance(last_source, dict) else ""
    updated = str(source_date or closed or created)
    merge_commit = _commit_id(node, "lastMergeCommit") if state == STATE_MERGED else None
    return {
        "number": node.get("pullRequestId"),
        "title": str(node.get("title") or ""),
        "state": state,
        "draft": bool(node.get("isDraft")),
        "author": actor(node.get("createdBy"), identity_guid=identity_guid),
        "labels": [],
        "source": strip_branch_prefix(node.get("sourceRefName")),
        "sourceRepo": _source_repo(node, repo),
        "sourceRevision": _commit_id(node, "lastMergeSourceCommit"),
        "target": strip_branch_prefix(node.get("targetRefName")),
        "url": _web_url(node, web_base),
        "created": created,
        "updated": updated,
        "closed": closed,
        "mergeCommit": merge_commit or None,
        "body": str(node.get("description") or ""),
    }


def is_ignored_comment(node: dict[str, Any]) -> bool:
    """Whether a thread comment is deleted or a system event."""
    if node.get("isDeleted"):
        return True
    if node.get("commentType") in SYSTEM_COMMENT_TYPES:
        return True
    return False


def comment(
    node: dict[str, Any],
    *,
    thread: dict[str, Any] | None = None,
    web_base: str = "",
    pr_number: int | None = None,
    identity_guid: str = "",
) -> dict[str, Any]:
    """One comment from an Azure DevOps pull request thread."""
    thread_obj = thread if isinstance(thread, dict) else {}
    context = thread_obj.get("threadContext")
    file_path = ""
    line = None
    if isinstance(context, dict) and context.get("filePath"):
        file_path = str(context["filePath"]).lstrip("/")
        right_start = context.get("rightFileStart")
        left_start = context.get("leftFileStart")
        if isinstance(right_start, dict) and right_start.get("line") is not None:
            line = right_start.get("line")
        elif isinstance(left_start, dict) and left_start.get("line") is not None:
            line = left_start.get("line")
    kind = DIFF_NOTE if file_path else CONVERSATION
    thread_id = thread_obj.get("id")
    comment_id = node.get("id")
    ident = f"{thread_id}-{comment_id}" if thread_id is not None else comment_id
    url = ""
    links = node.get("_links")
    if isinstance(links, dict) and isinstance(links.get("self"), dict):
        url = str(links["self"].get("href") or "")
    if not url and web_base and pr_number is not None:
        url = f"{web_base}/pullrequest/{pr_number}"
    author_obj = node.get("author")
    return {
        "id": comment_id,
        "ref": f"{kind}-{ident}",
        "kind": kind,
        "author": actor(author_obj, identity_guid=identity_guid),
        "bot": is_automation(author_obj),
        "created": str(node.get("publishedDate") or ""),
        "body": str(node.get("content") or ""),
        "url": url,
        "path": file_path,
        "line": line,
    }


def commit(node: dict[str, Any], web_base: str = "") -> dict[str, Any]:
    """One commit from an Azure DevOps pull request commit listing."""
    author_obj = node.get("author") if isinstance(node.get("author"), dict) else {}
    committer_obj = node.get("committer") if isinstance(node.get("committer"), dict) else {}
    sha = str(node.get("commitId") or "")
    url = str(node.get("remoteUrl") or "")
    if not url and web_base and sha:
        url = f"{web_base}/commit/{sha}"
    return {
        "sha": sha,
        "author": str(author_obj.get("name") or ""),
        "email": str(author_obj.get("email") or ""),
        "bot": False,
        "committed": str(committer_obj.get("date") or author_obj.get("date") or ""),
        "message": str(node.get("comment") or ""),
        "url": url,
    }


def authored(
    node: dict[str, Any], repo: str = "", web_base: str = "", *, identity_guid: str = ""
) -> dict[str, Any]:
    """A pull request as one of an author's proposals."""
    item = proposal(node, repo, web_base, identity_guid=identity_guid)
    return {
        "number": item["number"],
        "state": item["state"],
        "author": item["author"],
        "authorBot": is_automation(node.get("createdBy")),
        "created": item["created"],
        "updated": item["updated"],
        "closed": item["closed"],
    }


def review(
    node: dict[str, Any], pr_number: int | None = None, *, identity_guid: str = ""
) -> dict[str, Any] | None:
    """An Azure DevOps reviewer with a non-zero vote as a neutral review."""
    vote = node.get("vote")
    if isinstance(vote, bool) or not isinstance(vote, int):
        return None
    state = REVIEW_VOTES.get(vote)
    if state is None:
        return None
    who = actor(node, identity_guid=identity_guid)
    ident = str(node.get("id") or who)
    prefix = f"{pr_number}:" if pr_number is not None else ""
    return {
        "id": f"{prefix}{ident}:{vote}",
        "state": state,
        "author": who,
        "bot": is_automation(node),
        "created": "",
    }


def closer(node: dict[str, Any], *, identity_guid: str = "") -> dict[str, Any]:
    """Who closed or completed a pull request, or empty actor when unknown."""
    who = node.get("closedBy")
    if not isinstance(who, dict):
        who = node.get("autoCompleteSetBy")
    who_dict = who if isinstance(who, dict) else None
    return {"actor": actor(who_dict, identity_guid=identity_guid), "bot": is_automation(who_dict)}
