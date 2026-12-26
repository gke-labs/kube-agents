#!/usr/bin/env python3
"""The validators every forge's verbs run on their arguments.

Shared rather than per-forge because the thing being validated is the caller's
request, not the forge's API. `limit` bounds a page because a listing nobody
reads to the end is a listing that should not have been fetched; `branch`
refuses `HEAD` because pushing a ref by that name breaks every later clone.
Neither fact belongs to any one forge.

Two of these run twice on the same value -- once in the sandbox client, once
here -- and that is deliberate. The client's copy turns a mistake into a
message before a request is spent; this copy is the one that is load-bearing,
because it is the one on the side that holds the credential.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

import repo_ref
from workspace_paths import WorkspaceError

# A branch name git will accept and that cannot be read as an option or as
# revision syntax. Deliberately narrower than `git check-ref-format`: every name
# this has to carry is one a person typed. Here rather than in `repo_ref`
# because a branch is a git fact, not a repository identity -- the sidecar
# validates repositories and never sees a branch.
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
STATUS_CONTEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
COMMIT_STATUS_STATES = frozenset({"success", "pending", "failure"})
MAX_STATUS_DESCRIPTION = 140
# An account a listing is filtered on: a login, an automation's `[bot]`
# spelling, or an `app/<slug>` search form. No space, colon or quote, because a
# forge may read it from inside a search query, where any of them would start
# another qualifier -- and a second repository qualifier widens the search to
# that repository too.
LOGIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\[\]-]{0,99}$")

#: The one spelling of a branch, besides the bare name, that is stripped before
#: it is compared: `refs/heads/x` names the branch `x`. `heads/x` is not read as
#: `x`, because a forge sends a base on as the name it was given, and `heads/x`
#: is a branch anyone may push.
BRANCH_REF_PREFIXES = ("refs/heads/",)

# How many items a listing returns. One page, deliberately: paginating walks
# every page of an issue tracker, which is minutes of API calls and a response
# no caller reads to the end. A truncated listing says that it is truncated.
DEFAULT_PAGE_SIZE = 30
MAX_PAGE_SIZE = 100
# What a listing answer carries when its adapter stopped at its own page cap
# and so cannot say where the listing ends: the most rows the adapter reads.
LIST_CAP_FIELD = "listCap"
# A conversation is the exception: it is one thread, not a tracker, and the
# caller reading it is deciding which requests it has already answered, so its
# markers on a later page have to be seen. Read page by page up to this.
MAX_CONVERSATION_SIZE = 1000


def validate_branch(value: Any, field: str = "branch") -> str:
    if not isinstance(value, str) or not BRANCH_RE.match(value.strip()):
        raise WorkspaceError(f"{field} is not an acceptable branch name")
    value = value.strip()
    if (
        value.startswith("-")
        or ".." in value
        or "@{" in value
        or value.endswith(".lock")
        # `git rev-parse --abbrev-ref HEAD` answers "HEAD" on a detached head,
        # so a client that forwards its answer unchecked asks to publish a
        # branch by that name. It is a legal ref, which is the problem: pushing
        # it creates refs/heads/HEAD and makes `HEAD` ambiguous in every later
        # clone. The sandbox client refuses this too; the broker does not trust
        # it to.
        or value == "HEAD"
    ):
        raise WorkspaceError(f"{field} is not an acceptable branch name")
    return value


def short_branch(name: str) -> str:
    """`refs/heads/x` names the branch `x`; compare it as `x`."""
    short = name.strip()
    for prefix in BRANCH_REF_PREFIXES:
        if short.startswith(prefix):
            return short[len(prefix):]
    return short


def pinned_base(
    pins: Mapping[tuple[str, str], str] | None, host: str, repo: object
) -> str | None:
    """The branch every proposal onto `repo` must target, or None.

    `pins` maps a repository to its base, keyed as
    `credential_proxy.parse_pinned_bases` keys it: the canonical host of the
    repository's forge (its first listed host) and the path that forge's own
    `parse` reads. The operator renders one entry for each repository in the
    PlatformAgent's `spec.integration.repositories` that sets `baseBranch`.
    Every other repository, and every install that configures none, answers
    None, which leaves the remote's own default in charge.

    `host` and `repo` are the same reading of the request: the canonical host
    of the forge it resolved to and that forge's `parse` of it. A pin and a
    request for one repository are then one pair however either was spelled,
    so another spelling of the host or a path of another depth cannot fail to
    match. Both halves are compared casefolded, and the same path on another
    host is another repository.

    The branch is returned as stored. It was put in its one canonical
    spelling at boot, and the callers compare against it exactly, because git
    branch names are case-sensitive.
    """
    if not pins or not isinstance(repo, str) or not isinstance(host, str):
        return None
    wanted = (host.casefold(), repo.casefold())
    for (pinned_host, pinned_path), branch in pins.items():
        if (pinned_host.casefold(), pinned_path.casefold()) == wanted:
            return branch or None
    return None


def validate_revision(value: Any, field: str = "baseRevision") -> str:
    if not isinstance(value, str) or not SHA_RE.match(value.strip()):
        raise WorkspaceError(f"{field} must be a full 40-character revision id")
    return value.strip()


def validate_text(value: Any, field: str, required: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise WorkspaceError(f"{field} must be a string")
    if required and not value.strip():
        raise WorkspaceError(f"{field} must not be empty")
    return value


def validate_number(value: Any, field: str = "number") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise WorkspaceError(f"{field} must be a positive item number")
    return value


def validate_login(value: Any, field: str = "author") -> str:
    if not isinstance(value, str) or not LOGIN_RE.match(value.strip()):
        raise WorkspaceError(f"{field} is not an acceptable account name")
    return value.strip()


def validate_limit(value: Any) -> int:
    if value is None:
        return DEFAULT_PAGE_SIZE
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise WorkspaceError("limit must be a positive number of items")
    return min(value, MAX_PAGE_SIZE)


def validate_comment_limit(value: Any) -> int:
    """`validate_limit` for a conversation read, bounded by the thread size."""
    if value is None:
        return DEFAULT_PAGE_SIZE
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise WorkspaceError("limit must be a positive number of items")
    return min(value, MAX_CONVERSATION_SIZE)


def validate_page(value: Any) -> int:
    """Which page of a listing, counted from 1.

    The listings that take it -- proposals and a proposal's commits -- are the
    two a caller reads to the end: a sweep that misses the proposal past the
    ceiling never answers it, and a claim checked against a commit list that
    stops short of the tip is checked against the wrong list. `truncated: true`
    on one page is the invitation to ask for the next. There is no ceiling on
    the number here; the caller that walks pages decides how far it will go.
    """
    if value is None:
        return 1
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise WorkspaceError("page must be a positive page number, counted from 1")
    return value


def validate_state(value: Any) -> str:
    # Absent means "open"; present and not a string is a mistake and says so.
    # Folding the two -- coercing anything non-string to the default -- answers
    # a caller that sent `{"state": 3}` with the open ones and no indication
    # that the filter it asked for was dropped.
    if value is None:
        return "open"
    if not isinstance(value, str):
        raise WorkspaceError("state must be one of open, closed, all")
    state = value.strip().lower() or "open"
    if state not in {"open", "closed", "all"}:
        raise WorkspaceError("state must be one of open, closed, all")
    return state


def validate_labels(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(
        isinstance(label, str) and label.strip() for label in value
    ):
        raise WorkspaceError("labels must be a list of non-empty strings")
    return [label.strip() for label in value]


def validate_status_state(value: Any) -> str:
    if not isinstance(value, str) or value.strip().lower() not in COMMIT_STATUS_STATES:
        raise WorkspaceError("state must be one of success, pending, failure")
    return value.strip().lower()


def validate_status_context(value: Any) -> str:
    if not isinstance(value, str) or not STATUS_CONTEXT_RE.match(value.strip()):
        raise WorkspaceError("context is not an acceptable status context name")
    return value.strip()


def repo_segments(url: str, hosts: tuple[str, ...]) -> list[str]:
    """Path segments of ``url``, read for a forge whose hosts are ``hosts``.

    ``repo_ref.parse`` is the parser -- the same one the credential sidecar
    runs -- so what a segment may contain is decided once, there, and raises
    ``repo_ref.RepoRefError``. What this adds is the forge's-eye reading of
    the result: a value naming some *other* forge's host is a refusal rather
    than a deeper path, and a schemeless value leading with one of this
    forge's own hosts is the registration shorthand with the host lifted off,
    exactly as ``repo_ref`` already does for the hosts it knows on its own.
    """
    ref = repo_ref.parse(url)
    if ref.host and ref.host not in hosts:
        raise repo_ref.RepoRefError(url)
    parts = list(ref.segments)
    if not ref.host and len(parts) > 1 and parts[0].lower() in hosts:
        parts = parts[1:]
    return parts
