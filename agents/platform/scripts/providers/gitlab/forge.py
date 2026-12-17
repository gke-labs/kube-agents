#!/usr/bin/env python3
"""GitLab: which calls to make, and nothing about how they are made.

One class serves gitlab.com and every self-managed instance: the registry
builds one instance per configured host, and the host is the only thing that
differs between them. The transport is the broker's in-process HTTP client;
the credential is a token an administrator stored in a Secret -- a group or
project access token, or, on gitlab.com's Free tier where those do not exist,
a personal access token of an account that exists for this install. The
mechanism is the same for all three; what differs is how far the token
reaches, which is why `allowed_paths` is enforced here before a credential is
spent and the broker's managed list is enforced before that. A second,
read-only token in the same Secret, when there is one, is what a context
repository clones with (`read_credential`).

What GitLab's API does differently from the shapes every caller expects, and
where it is absorbed:

- a project is addressed as one URL-encoded segment, `quote(path, safe="")`.
  The default `quote` leaves `/` alone, which GitLab reads as a different
  route, and the 404 that answers it reads like a permissions problem;
- every number is an `iid`, never an `id` (see `translate.py`);
- states are `opened`/`closed`/`merged` on the way in as well as out;
- a draft is a title prefix, because the `draft` field is ignored when a merge
  request is created;
- notes carry GitLab's own bookkeeping, which is not a conversation;
- `raw_diffs` answers 5xx until GitLab has computed the diff, so a diff falls
  back to the JSON `diffs` endpoint and is assembled from it.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import quote

import repo_ref

from ..base import (
    BATCH_HEAD_REVISION,
    BATCH_ISSUES_LABELLED,
    BATCH_EXCLUDE_LABELS_FIELD,
    BATCH_FILTER_UNSUPPORTED_CODE,
    BATCH_FILTER_UNSUPPORTED_STATUS,
    BATCH_ISSUES_UNLABELLED,
    BATCH_ISSUES_UPDATED,
    BATCH_MISSING,
    BATCH_PROPOSALS_OPEN,
    COLLABORATION_VERBS,
    TALLY_TOTAL,
    Forge,
    QuotaReading,
    WorkspaceError,
    batch_answer,
    listing,
    quota_reading,
    tally_with_open,
    STATUS_FAILURE,
    STATUS_PENDING,
    STATUS_SUCCESS,
    commit_status_answer,
    commit_status_unread,
)
from ..credentials import Credential, NoCredential, StaticFileCredential
from ..validate import (
    MAX_CONVERSATION_SIZE,
    MAX_PAGE_SIZE,
    MAX_STATUS_DESCRIPTION,
    repo_segments,
    validate_branch,
    validate_comment_limit,
    validate_labels,
    validate_limit,
    validate_login,
    validate_number,
    validate_page,
    validate_revision,
    validate_state,
    validate_status_context,
    validate_status_state,
    validate_text,
)
from . import translate
from .errors import ERROR_OVERRIDES

#: GitLab's access level for Developer, the lowest that may push and open a
#: merge request. Maintainer (40) and Owner (50) are above it.
DEVELOPER_ACCESS = 30

#: The username git is given beside the token. GitLab reads the token and
#: accepts any non-empty username for an access token over HTTPS.
GIT_USERNAME = "oauth2"

#: The header GitLab's API reads an access token from.
TOKEN_HEADER = "PRIVATE-TOKEN"

#: The colour a label is created with when the caller names none. GitLab
#: requires one; GitHub picks one itself.
DEFAULT_LABEL_COLOR = "#6699cc"

#: GitLab's commit-status states as the broker's. A status still to run, or
#: running, is `pending`; one that ended any way but `success` is not green.
STATUS_STATES = {
    "success": STATUS_SUCCESS,
    "created": STATUS_PENDING,
    "waiting_for_resource": STATUS_PENDING,
    "preparing": STATUS_PENDING,
    "pending": STATUS_PENDING,
    "running": STATUS_PENDING,
    "scheduled": STATUS_PENDING,
    "manual": STATUS_PENDING,
    "failed": STATUS_FAILURE,
    "canceled": STATUS_FAILURE,
    "skipped": STATUS_FAILURE,
}

#: A line that starts with `/` in a note or a description: GitLab reads it as
#: a quick action and runs it under the credential that posted it. The line
#: starts the text or follows a `\n`. GitLab deletes `\r` before it reads the
#: text, so a `\r` on its own is no line break there; it is treated as one here
#: anyway, which costs a space and closes the case if that ever changes.
QUICK_ACTION_LINE = re.compile(r"(\A|[\r\n])/")

#: What goes in front of such a line so GitLab no longer reads it as a quick
#: action. Markdown ignores up to three spaces before a paragraph line, so a
#: reader sees the line as written; inside a code block the space shows.
QUICK_ACTION_GUARD = " "


def plain_text(text: str) -> str:
    """`text` with every line that starts with `/` moved one space in, so
    GitLab posts it as text rather than running it."""
    return QUICK_ACTION_LINE.sub(lambda m: m.group(1) + QUICK_ACTION_GUARD + "/", text)


#: The emoji `proposal-acknowledge` awards: the same "seen" GitHub's reaction
#: says.
ACKNOWLEDGE_EMOJI = "eyes"

#: The guidance code for a forge's own 5xx, as opposed to a refusal the
#: transport made for it.
FORGE_UNAVAILABLE = "FORGE_UNAVAILABLE"

#: The label filter values GitLab reads as keywords, case-blind: `None` lists
#: what has no label, `Any` what has one. There is no way to escape them.
RESERVED_LABEL_FILTERS = frozenset({"none", "any"})

#: The validation message GitLab sends, as a 404, for an emoji already awarded.
ALREADY_AWARDED = "has already been taken"

#: The header GitLab counts a listing's rows in. It leaves it off a listing
#: past ten thousand rows, which is then no count.
TOTAL_HEADER = "x-total"

#: The headers GitLab reports the credential's request quota in, where the
#: instance has rate limits on (`reset` in epoch seconds). An instance with
#: none sends none, and the quota is unknown.
RATE_LIMIT_HEADER = "ratelimit-limit"
RATE_REMAINING_HEADER = "ratelimit-remaining"
RATE_RESET_HEADER = "ratelimit-reset"

#: The seconds GitLab counts its request limit over. The headers above report
#: the limit of the current minute.
QUOTA_WINDOW_SECONDS = 60.0

#: GitLab's GraphQL endpoint, beside the REST root and not under it.
GRAPHQL_PATH = "/api/graphql"

#: What a batch listing asks of each project in a combined request, by shape,
#: and the variables each uses with their GraphQL types. The issue shapes ask
#: the same fields. Fewer fields than the REST listings return, because GitLab
#: scores a request by its fields and refuses one that scores over its limit.
_BATCH_ISSUE_FIELDS = "nodes { iid title state updatedAt labels { nodes { title } } }"
BATCH_SELECTIONS = {
    BATCH_ISSUES_UPDATED: f"issues(updatedAfter: $since, sort: UPDATED_DESC, first: $rows) {{ {_BATCH_ISSUE_FIELDS} }}",
    BATCH_ISSUES_LABELLED: (
        f"issues(state: opened, labelName: $label, sort: UPDATED_DESC, first: $rows) {{ {_BATCH_ISSUE_FIELDS} }}"
    ),
    BATCH_ISSUES_UNLABELLED: (
        f"issues(state: opened, not: {{labelName: $labels}}, sort: UPDATED_DESC, first: $rows) {{ {_BATCH_ISSUE_FIELDS} }}"
    ),
    BATCH_PROPOSALS_OPEN: (
        "mergeRequests(state: opened, authorUsername: $author, sort: UPDATED_DESC, first: $rows) "
        "{ nodes { iid updatedAt sourceBranch sourceProjectId targetProjectId labels { nodes { title } } } }"
    ),
    BATCH_HEAD_REVISION: "repository { tree { lastCommit { sha } } }",
}
BATCH_VARIABLES = {
    BATCH_ISSUES_UPDATED: {"since": "Time", "rows": "Int"},
    BATCH_ISSUES_LABELLED: {"label": "[String]", "rows": "Int"},
    # The negated filter takes `[String!]`; GitLab refuses `[String]` there.
    BATCH_ISSUES_UNLABELLED: {"labels": "[String!]", "rows": "Int"},
    BATCH_PROPOSALS_OPEN: {"author": "String", "rows": "Int"},
    BATCH_HEAD_REVISION: {},
}
#: Projects in one combined request, by shape. gitlab.com refuses a request
#: that scores over 250 (200 without a token). At `BATCH_ROWS_MAX` rows a
#: request scores 3, plus for each project 16 for an issue shape, 19 for open
#: merge requests and 15 for the head revision (measured on gitlab.com). These
#: sizes keep a request near 210. The negated label filter of
#: `issues-unlabelled` scores as the other issue shapes do, with 1 to 10 labels.
BATCH_SIZES = {
    BATCH_ISSUES_UPDATED: 13,
    BATCH_ISSUES_LABELLED: 13,
    BATCH_ISSUES_UNLABELLED: 13,
    BATCH_PROPOSALS_OPEN: 11,
    BATCH_HEAD_REVISION: 14,
}
#: The alias a project is asked under in a combined request, by its position.
BATCH_ALIAS = "r{index}"
#: What GitLab's GraphQL validation says of a request whose argument, input
#: field or variable type this instance does not have, matched in the
#: transport's refusal. An instance from before the negated label filter
#: answers the `issues-unlabelled` request with one of them.
BATCH_FILTER_REFUSED_CODE = "FORGE_CALL_FAILED"
BATCH_FILTER_REFUSED_MARKERS = ("doesn't accept argument", "mismatch on variable $labels")
BATCH_FILTER_UNSUPPORTED_TEXT = (
    "This GitLab does not take the label filter of the {shape} shape in a combined request, "
    "so `batch-list` cannot ask it that shape. Nothing is wrong with the credential or the "
    "rate limit, and a retry gets the same answer. List each repository's issues with "
    "`issue-list` and its `excludeLabels`."
)
#: The fault when a combined answer holds nothing, or no project, under an alias.
BATCH_UNANSWERED_TEXT = "GitLab's answer to a combined request left out a project the request named"
BATCH_UNANSWERED_STATUS = 502
BATCH_UNANSWERED_CODE = "FORGE_CALL_FAILED"

#: How an author's merge requests are asked for: every state, newest activity
#: first, as GitHub's search is asked.
AUTHORED_STATE = "all"
AUTHORED_ORDER_BY = "updated_at"
AUTHORED_SORT = "desc"

#: GitLab's state filter for each count a tally makes: the two terminal
#: outcomes and `all`, every state together, from which `open` is the remainder
#: (the three counts are separate requests, not one snapshot).
TALLY_STATES = {"merged": "merged", "closed": "closed", TALLY_TOTAL: "all"}


def _states(neutral: str) -> str:
    """The neutral state as GitLab's `state` parameter."""
    return {"open": "opened", "closed": "closed", "all": "all"}[neutral]



def _total(headers: Mapping[str, str]) -> int | None:
    """The row count GitLab sent in `X-Total`, or None when it sent none."""
    try:
        return int(headers.get(TOTAL_HEADER, ""))
    except ValueError:
        return None


def _filter_labels(raw: Any) -> list[str]:
    """`validate_labels`, refusing the names GitLab's filter reads as keywords.

    A label titled `None` or `Any` exists happily on GitLab, but filtering on
    it lists items with no label or with any label -- the wrong set, with no
    error -- so the filter refuses it rather than answering for another one.
    """
    labels = validate_labels(raw)
    reserved = [label for label in labels if label.casefold() in RESERVED_LABEL_FILTERS]
    if reserved:
        raise WorkspaceError(
            f"GitLab reads {reserved[0]!r} in a label filter as a keyword, not a "
            "label name, and offers no way to escape it; filter on another label"
        )
    return labels

class GitLabForge(Forge):
    name = "gitlab"
    proposal_noun = "merge request"
    verbs = COLLABORATION_VERBS
    transport = "http"
    error_overrides = ERROR_OVERRIDES
    acknowledges = True
    labels = True
    commit_statuses = True
    # GitLab uses the first of these files that it finds; the broker's
    # CODEOWNERS rule reads each.
    # https://docs.gitlab.com/user/project/codeowners/
    codeowners_paths = ("CODEOWNERS", "docs/CODEOWNERS", ".gitlab/CODEOWNERS")
    # A `/label ~x` line in a note or a description is a quick action GitLab
    # runs under the credential that posted it. Text this forge posts has such
    # lines moved in (`plain_text`); the flag still says what GitLab does with
    # text written any other way.
    text_sets_labels = True
    # `/ready` and `/draft` lines are quick actions too, and set what their
    # names say on the merge request the text is posted to. `/title` sets the
    # title, and the draft marker is the title's prefix.
    draft_quick_actions = ("ready", "draft", "title")
    whoami_route = ("user", "username")
    quota_window_seconds = QUOTA_WINDOW_SECONDS
    batch_sizes = BATCH_SIZES
    # What an install that has not configured GitLab answers for gitlab.com: a
    # named gap rather than "not a forge this install serves".
    default_hosts = ("gitlab.com",)
    unconfigured = (
        "no credential is configured for gitlab.com: declare a gitlab forge in "
        "the PlatformAgent's spec.integration.forges, with a credentialsRef "
        "naming a Secret that holds the access token under the key `token`",
    )

    @staticmethod
    def quota_from_headers(headers: Mapping[str, Any]) -> QuotaReading | None:
        return quota_reading(headers, RATE_LIMIT_HEADER, RATE_REMAINING_HEADER, RATE_RESET_HEADER)

    def __init__(
        self,
        host: str,
        token_path: str,
        allowed_paths: Iterable[str] = (),
        ca_file: str = "",
        ca_source: str = "",
        read_token_path: str = "",
    ) -> None:
        super().__init__()
        # gitlab.com presents a certificate the public CAs sign, and a private
        # CA must never vouch for it: the operator refuses caBundleRef there,
        # and a configuration written another way is refused here too.
        if ca_file and host in self.default_hosts + ("www.gitlab.com",):
            raise ValueError(f"the {self.name} forge at {host} names a caFile; only a self-managed host may")
        self.ca_file = ca_file
        self.ca_source = ca_source
        # gitlab.com answers on `www.` too, and the operator folds that
        # spelling onto gitlab.com, so a URL written with it resolves here.
        # The canonical host stays first: clone URLs and managed-list keys
        # are built from it.
        self.hosts = (host, "www.gitlab.com") if host == "gitlab.com" else (host,)
        self.api_url = f"https://{host}/api/v4"
        self.graphql_url = f"https://{host}{GRAPHQL_PATH}"
        self.credential = self._stored(token_path)
        self.read_token_path = read_token_path
        if read_token_path:
            # Built once here, so a path git may not be handed stops the build
            # as a bad tokenPath does, and not the first context clone.
            self._stored(read_token_path)
        prefixes = []
        for path in allowed_paths:
            trimmed = path.strip("/")
            # An entry that names no namespace -- `""`, `"/"`, a template value
            # that rendered empty -- is refused rather than dropped: dropped,
            # it could leave the list empty, and empty is the whole host.
            if not trimmed:
                raise ValueError(
                    f"an allowedPaths entry for {host} names no namespace ({path!r}); "
                    "write the namespace, or [] on its own for the whole host"
                )
            prefixes.append(self._prefix(host, path, trimmed))
        self.allowed_paths = tuple(prefixes)

    def _stored(self, token_path: str) -> StaticFileCredential:
        """A token file on this host, as git and the API are handed it."""
        return StaticFileCredential(
            token_path, self.hosts[0], header=TOKEN_HEADER, username=GIT_USERNAME
        )

    @staticmethod
    def _prefix(host: str, path: str, trimmed: str) -> tuple[str, ...]:
        """An `allowedPaths` entry as the segments `parse` would compare it to.

        Read by the parser `parse` uses, so the two cannot disagree: a trailing
        `.git` comes off and a leading host is lifted, exactly as they do for a
        repository, and a segment the parser refuses -- empty from a doubled
        slash, `.`, `..`, `.git`, led by a dash -- refuses the entry. An entry
        `parse` could never match would refuse every repository on the host
        one request at a time. Whitespace anywhere is refused rather than
        stripped: it is a typo, and stripping it would be a second, quieter
        rule beside the parser's.
        """
        if any(character.isspace() for character in path):
            raise ValueError(
                f"allowedPaths entry {path!r} for {host} contains whitespace"
            )
        try:
            segments = repo_segments(trimmed, (host,))
        except repo_ref.RepoRefError as error:
            raise ValueError(
                f"allowedPaths entry {trimmed!r} for {host} is not a namespace "
                "path a repository can have"
            ) from error
        if not segments:
            raise ValueError(
                f"an allowedPaths entry for {host} names no namespace ({path!r})"
            )
        # Checked on the normalised prefix, not the input: a parsed repository
        # never starts with its own host, so a prefix that does matches
        # nothing. The bare host is the spelling someone meaning "the whole
        # host" writes; `[]` is that.
        if segments[0].casefold() == host.casefold():
            raise ValueError(
                f"allowedPaths entry {path!r} names the host {host}, not a namespace "
                "on it; list namespaces, or [] for the whole host"
            )
        return tuple(segment.casefold() for segment in segments)

    @classmethod
    def for_config(cls, config: Mapping[str, Any]) -> Iterable[Forge]:
        """One instance per configured GitLab host; none when none is configured.

        gitlab.com and a self-managed instance are the same class with
        different hosts. Without a configuration nothing is built, and a
        gitlab.com URL then resolves to the named gap in the registry rather
        than to a forge with no credential.
        """
        built = []
        for entry in config.get("forges") or ():
            if entry.get("provider") != cls.name:
                continue
            if entry.get("port") not in (None, "", 0):
                raise ValueError(
                    f"port is not supported for {cls.name}: the broker reaches "
                    f"{entry.get('host')} on its standard HTTPS port only"
                )
            if entry.get("scheme") not in (None, "", "https"):
                raise ValueError(
                    f"scheme {entry.get('scheme')!r} is not supported for {cls.name}"
                )
            token_path = str(entry.get("token_path") or "")
            if not token_path:
                raise ValueError(f"the {cls.name} forge at {entry.get('host')} names no tokenPath")
            allowed = entry.get("allowed_paths")
            if allowed is None:
                # A GitLab token reaches whatever its account or group does,
                # and these prefixes are what narrows it before it is spent.
                # The whole host is allowed only when asked for.
                raise ValueError(
                    f"the {cls.name} forge at {entry.get('host')} names no allowedPaths: "
                    "list the namespaces it may reach, or [] for the whole host"
                )
            built.append(
                cls(
                    entry["host"],
                    token_path,
                    allowed,
                    str(entry.get("ca_file") or ""),
                    str(entry.get("ca_source") or ""),
                    str(entry.get("read_token_path") or ""),
                )
            )
        return tuple(built)

    def read_credential(self, repo: str) -> Credential:
        """The read-only token stored beside the write one, for one clone.

        The optional key `read-token` in the forge's credentials Secret, which
        the operator projects next to `token`. The file is checked on each
        call: a Secret without the key mounts no file, and a key added later
        appears with no restart. With no file, an empty one, or one that
        does not hold a token, there is nothing to present, and a context repository clones with no
        credential, as it did before the key existed. Never the write token:
        `credential` is a different file.
        """
        if not self.read_token_path:
            return NoCredential()
        credential = self._stored(self.read_token_path)
        # The credential's own rule, the one the git helper applies: a token
        # with a space, a byte-order mark or a second line is no token.
        if not credential.holds_token():
            return NoCredential()
        return credential

    #: How many pages of the token account's projects `reach` reads: enough
    #: for an account that belongs to a thousand projects, which is already the
    #: finding.
    REACH_PAGES = 10

    #: How many of a merge request's commits `proposal_commits` reads -- the
    #: same ceiling GitHub serves for a pull request, so the verb answers the
    #: same depth on both.
    COMMIT_CAP = 250

    #: How many pages of per-file diffs the `diffs` fallback reads before it
    #: says the diff is cut short.
    DIFF_PAGES = 10

    #: Roughly how much of the assembled fallback diff is kept before it says
    #: it stopped: each page is under the transport's ceiling, but ten of them
    #: together need not be. The broker's default response ceiling.
    DIFF_FALLBACK_CHARS = 4 * 1024 * 1024

    def reach(self, api: Callable) -> tuple[list[str], bool]:
        """Every project the token's account is a member of.

        A group or project access token reaches its group or project; a
        personal access token reaches everything its account belongs to, which
        is why an install on gitlab.com's Free tier wants to see this list.
        """
        paths: list[str] = []
        for page in range(1, self.REACH_PAGES + 1):
            batch = api(
                "GET",
                "projects",
                params={"membership": "true", "simple": "true", "per_page": MAX_PAGE_SIZE, "page": page},
            ) or []
            paths += [str(item.get("path_with_namespace") or "") for item in batch]
            if len(batch) < MAX_PAGE_SIZE:
                return [path for path in paths if path], False
        return [path for path in paths if path], True

    # -- identity -----------------------------------------------------------

    def parse(self, url: str) -> str:
        """`group/subgroup/project`, nested as deep as GitLab nests.

        Refused when it falls outside `allowed_paths`, compared segment by
        segment: `acme/infra-secret` starts with the string `acme/infra` and is
        a different project.
        """
        try:
            parts = repo_segments(url, self.hosts)
        except repo_ref.RepoRefError as error:
            raise WorkspaceError(
                f"{url!r} is not a repository on {self.hosts[0]}; expected group/project"
            ) from error
        if len(parts) < 2:
            raise WorkspaceError(
                f"{url!r} is not a repository on {self.hosts[0]}; expected group/project"
            )
        folded = tuple(part.casefold() for part in parts)
        if self.allowed_paths and not any(
            folded[: len(prefix)] == prefix for prefix in self.allowed_paths
        ):
            raise WorkspaceError(
                f"{'/'.join(parts)} is outside the paths this install's {self.name} "
                f"forge at {self.hosts[0]} is allowed to act on",
                status=403,
                code="REPOSITORY_NOT_ALLOWED",
            )
        return "/".join(parts)

    def clone_url(self, repo: str) -> str:
        return f"https://{self.hosts[0]}/{repo}.git"

    def file_url(self, repo: str) -> str:
        # `/-/` separates the project path from the page: a nested group path
        # has any number of segments, so GitLab cannot tell them apart without it.
        return f"https://{self.hosts[0]}/{repo}/-/blob/{{ref}}/{{path}}"

    @staticmethod
    def _project(repo: str) -> str:
        return f"projects/{quote(repo, safe='')}"

    # -- shared by several verbs ------------------------------------------

    @staticmethod
    def _notes(api: Callable, path: str, limit: int) -> tuple[list, bool]:
        """Up to `limit` notes from a notes endpoint, oldest first, as comments,
        and whether it held more.

        `limit` counts comments, as it does on GitHub, where a row of the
        conversation endpoint is one. Here most rows of a long merge request
        are GitLab's own bookkeeping -- "added 1 commit", a label change, an
        approval -- so this reads on past them until it has `limit` comments or
        GitLab runs out, within `MAX_CONVERSATION_SIZE` rows, the shape
        `GitHubForge._issue_pages` uses for GitHub's own leak of proposals into
        issues. Counting rows instead would report a twelve-comment
        conversation truncated, and the sweep refuses a truncated one.

        A page is still judged full on the rows GitLab sent -- that is what
        says GitLab may hold more -- but a full page whose slots went to
        bookkeeping is a reason to read the next one, not to stop. Truncated
        when the last page read was full or more than `limit` comments
        survived.
        """
        per_page = min(limit, MAX_PAGE_SIZE)
        kept: list = []
        full = False
        for page in range(1, -(-MAX_CONVERSATION_SIZE // per_page) + 1):
            params: dict[str, Any] = {"sort": "asc", "order_by": "created_at", "per_page": per_page}
            if page > 1:
                params["page"] = page
            batch = api("GET", path, params=params) or []
            kept += [translate.comment(n) for n in batch if not translate.is_system_note(n)]
            full = len(batch) >= per_page
            if len(kept) >= limit or not full:
                break
        return kept[:limit], full or len(kept) > limit

    @staticmethod
    def _label_params(payload: dict) -> dict[str, str]:
        # Validated before any call, so a bad label leaves nothing half-applied.
        # One update call carries both halves on GitLab, so there is no ordering
        # between a label write and the text write to get wrong.
        add = validate_labels(payload.get("labelsAdd"))
        remove = validate_labels(payload.get("labelsRemove"))
        params: dict[str, str] = {}
        if add:
            params["add_labels"] = ",".join(add)
        if remove:
            params["remove_labels"] = ",".join(remove)
        return params

    def _text_fields(self, payload: dict) -> dict[str, str]:
        body: dict[str, str] = {}
        if payload.get("title") is not None:
            body["title"] = validate_text(payload.get("title"), "title").strip()
        if payload.get("body") is not None:
            body["description"] = plain_text(validate_text(payload.get("body"), "body", required=False))
        return body

    def can_write(
        self, api: Callable, repo: str, login: str, bot: bool = False
    ) -> bool | None:
        """Whether `login` may push to `repo`: a Developer or above.

        GitLab keys membership on a user id, so the login is looked up first.
        A login nobody holds, or a member below Developer, is a definitive no;
        a lookup that failed is not an answer and says so.

        An automation is a no whatever its role. A comment's author carries no
        `bot` field, so a service account with a name of its own reads as a
        person until here, where the user object is read: the username search
        may leave `bot` out for a token that is not an administrator's, so the
        user itself is asked when it does. Answering yes for one would make
        another automation's comment a request the agent acts on.
        """
        if not login:
            return False
        if bot:
            # The caller already knows: the comment's author was read as an
            # automation (this forge's own `is_automation`). No lookup can
            # turn that into a writer, so none is spent.
            return False
        try:
            users = api("GET", "users", params={"username": login}) or []
        except WorkspaceError:
            return None
        if not users:
            return False
        user_id = users[0].get("id")
        bot = users[0].get("bot")
        if bot is None:
            try:
                bot = (api("GET", f"users/{user_id}") or {}).get("bot")
            except WorkspaceError:
                return None
        if bot:
            return False
        try:
            member = api("GET", f"{self._project(repo)}/members/all/{user_id}")
        except WorkspaceError as exc:
            return False if exc.status == 404 else None
        return int((member or {}).get("access_level") or 0) >= DEVELOPER_ACCESS

    # -- proposals ----------------------------------------------------------

    def proposal_create(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        title = validate_text(payload.get("title"), "title").strip()
        if payload.get("draft") and not translate.is_draft_title(title):
            # The `draft` field is accepted and ignored on create; the prefix is
            # what GitLab reads.
            title = f"Draft: {title}"
        body = {
            "title": title,
            "description": plain_text(validate_text(payload.get("body"), "body", required=False)),
            "source_branch": validate_branch(payload.get("source"), "source"),
            "target_branch": validate_branch(payload.get("target"), "target"),
        }
        node = api("POST", f"{self._project(repo)}/merge_requests", body=body)
        return {"proposal": translate.proposal(node, repo)}

    def proposal_list(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        limit = validate_limit(payload.get("limit"))
        neutral = validate_state(payload.get("state"))
        # The neutral `closed` is every proposal that is no longer open, merged
        # ones included, as GitHub's is. GitLab's `closed` excludes merged, so
        # that one is asked as `all` and filtered here -- which makes a closed
        # page a page of `all` with the open ones taken out: it can be short,
        # or empty, while closed ones exist further on, and `truncated` is
        # judged on what GitLab sent so it says so.
        params: dict[str, Any] = {
            "state": "all" if neutral == "closed" else _states(neutral),
            "per_page": limit,
            "order_by": "created_at",
            "sort": "desc",
        }
        page = validate_page(payload.get("page"))
        if page > 1:
            params["page"] = page
        source = payload.get("source")
        if source is not None:
            params["source_branch"] = validate_branch(source, "source")
        target = payload.get("target")
        if target is not None:
            params["target_branch"] = validate_branch(target, "target")
        labels = _filter_labels(payload.get("labels"))
        if labels:
            # GitLab's `labels` filter matches proposals carrying every one.
            params["labels"] = ",".join(labels)
        if source is not None:
            return self._own_branch_proposals(api, repo, params, neutral, limit, page)
        nodes = api("GET", f"{self._project(repo)}/merge_requests", params=params) or []
        proposals = [translate.proposal(node, repo) for node in nodes]
        if neutral == "closed":
            proposals = [item for item in proposals if item["state"] != "open"]
        # Judged on what GitLab sent: a full page filtered down is still a page.
        return listing(proposals, limit, "proposals", returned=len(nodes))

    def _own_branch_proposals(
        self, api: Callable, repo: str, params: dict, neutral: str, limit: int, page: int
    ) -> dict[str, Any]:
        """A source-filtered listing, paged over this repository's own proposals.

        A branch of the same name on a fork is not this repository's branch,
        and must not answer "is there an open proposal for the branch I just
        published" -- but forks are only told apart after a page arrives, so
        GitLab's own pages of `limit` could be filled by forks and hide this
        repository's. The rows are read in pages of the most GitLab serves,
        filtered, and paged here, so page 2 continues page 1 rather than
        coming from a second, differently sized pagination. Bounded by the
        conversation row bound; a source branch rarely has more than a few.
        """
        want = page * limit
        own: list = []
        full = False
        for fetch in range(1, -(-MAX_CONVERSATION_SIZE // MAX_PAGE_SIZE) + 1):
            batch_params = dict(params, per_page=MAX_PAGE_SIZE, page=fetch)
            nodes = api("GET", f"{self._project(repo)}/merge_requests", params=batch_params) or []
            for node in nodes:
                item = translate.proposal(node, repo)
                if item["sourceRepo"] != repo:
                    continue
                if neutral == "closed" and item["state"] == "open":
                    continue
                own.append(item)
            full = len(nodes) >= MAX_PAGE_SIZE
            if len(own) > want or not full:
                break
        chunk = own[(page - 1) * limit : want]
        more = len(own) > want or full
        return listing(chunk, limit, "proposals", returned=limit if more else 0)

    def proposal_view(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        base = f"{self._project(repo)}/merge_requests/{number}"
        node = api("GET", base)
        result: dict[str, Any] = {"proposal": translate.proposal(node, repo)}
        if payload.get("comments"):
            limit = validate_comment_limit(payload.get("limit"))
            comments, truncated = self._notes(api, f"{base}/notes", limit)
            result["comments"] = comments
            result["commentCount"] = len(comments)
            result["commentsTruncated"] = truncated
        if payload.get("diff"):
            result["diff"] = self._diff(api, base)
        return result

    def _diff(self, api: Callable, base: str) -> str:
        """A unified diff of the merge request.

        `raw_diffs` is the unified diff itself, and answers 5xx until GitLab
        has computed it -- seconds after a merge request is opened -- and 404
        on a self-managed instance older than the route. The JSON `diffs`
        endpoint carries the same hunks per file, so that is the fallback
        rather than a retry loop with a sleep in it. A merge request that does
        not exist answers 404 there too, so the fallback cannot hide one.

        The fallback is paged, and it says so in the diff when it stops early
        or when GitLab left a file's hunks out: an omission the caller cannot
        see reads as a file the change did not touch.

        On GitLab 16.11, `raw_diffs` answers 404, and `diffs` answers 500 to
        every request that sets `per_page`. When the first page answers 5xx
        with `per_page`, the fallback asks again without it. The page size is
        then GitLab's choice, so the fallback does not assume one. It stops at
        an empty page, at a page shorter than the first one, or at a page that
        repeats the previous one. It reads at most `DIFF_PAGES` pages that way,
        as it does with `per_page`, so the number of calls stays the same, and
        the diff says so when it stops early.
        """
        try:
            return api("GET", f"{base}/raw_diffs", raw="text/plain")
        except WorkspaceError as exc:
            # GitLab's own 5xx or 404 only. The transport's own refusals --
            # an answer over the broker's ceiling, a deadline that passed --
            # come back as 502 too, and falling back on those would fetch the
            # very diff the ceiling refused, ten pages at a time.
            if not (exc.status == 404 or exc.fields.get("code") == FORGE_UNAVAILABLE):
                raise
        out: list[str] = []
        size = 0
        shown = 0
        sized = True
        page_size = MAX_PAGE_SIZE
        previous: list[str] = []
        for page in range(1, self.DIFF_PAGES + 1):
            params = {"per_page": MAX_PAGE_SIZE, "page": page} if sized else {"page": page}
            try:
                files = api("GET", f"{base}/diffs", params=params) or []
            except WorkspaceError as exc:
                # GitLab 16.11 answers 500 when `per_page` is set. Only on the
                # first page, and only for GitLab's own 5xx: a later page that
                # fails is a real failure, and so is a 404.
                if not (sized and page == 1 and exc.fields.get("code") == FORGE_UNAVAILABLE):
                    raise
                sized = False
                files = api("GET", f"{base}/diffs", params={"page": page}) or []
                # GitLab chooses the page size, so the first page sets it. A
                # later page that is shorter, or empty, is the last page. An
                # empty first page returns below.
                page_size = len(files)
            paths = [str(item.get("new_path") or "") for item in files]
            if not files:
                return "".join(out)
            if not sized and paths == previous:
                # An instance that ignored `page` and sent the same page
                # again. Files past it, if any, cannot be read, so say so.
                out.append(
                    f"# diff may be cut short: GitLab sent page {page - 1} again when asked "
                    f"for page {page}, so files after the first {shown}, if any, are not shown\n"
                )
                return "".join(out)
            previous = paths
            shown += len(files)
            for item in files:
                old, new = item.get("old_path") or "", item.get("new_path") or ""
                out.append(f"diff --git a/{old} b/{new}\n")
                if not item.get("diff") and (item.get("too_large") or item.get("collapsed")):
                    out.append(f"# GitLab did not include the changes to {new}: too large to show\n")
                    continue
                out.append("--- " + ("/dev/null" if item.get("new_file") else f"a/{old}") + "\n")
                out.append("+++ " + ("/dev/null" if item.get("deleted_file") else f"b/{new}") + "\n")
                out.append(item.get("diff") or "")
                size += len(item.get("diff") or "")
            if size > self.DIFF_FALLBACK_CHARS:
                out.append(
                    f"# diff cut short: stopped after {size} characters of changes\n"
                )
                return "".join(out)
            if len(files) < page_size:
                return "".join(out)
        out.append(f"# diff cut short: only the first {shown} files are shown\n")
        return "".join(out)

    def proposal_comment(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        node = api(
            "POST",
            f"{self._project(repo)}/merge_requests/{number}/notes",
            body={"body": plain_text(validate_text(payload.get("body"), "body"))},
        )
        return {"comment": translate.comment(node)}

    def proposal_update(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        body: dict[str, Any] = {**self._label_params(payload), **self._text_fields(payload)}
        path = f"{self._project(repo)}/merge_requests/{number}"
        if "title" in body and not translate.is_draft_title(body["title"]):
            # On GitLab the draft marker is the title, and this forge may have
            # written it itself on create, where the caller never typed it. A
            # new title without it would mark the merge request ready -- on
            # GitHub the same call leaves `draft` alone -- so a draft keeps its
            # marker unless the caller asks otherwise by writing its own.
            current = api("GET", path) or {}
            if translate.proposal(current, repo)["draft"]:
                body["title"] = f"Draft: {body['title']}"
        # GitLab refuses an update that changes nothing (400, "at least one
        # parameter"), where GitHub answers the unchanged proposal; the answer
        # this verb promises is the proposal as it stands, so read it instead.
        node = api("PUT", path, body=body) if body else api("GET", path)
        return {"proposal": translate.proposal(node, repo)}

    def proposal_close(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        node = api(
            "PUT",
            f"{self._project(repo)}/merge_requests/{number}",
            body={"state_event": "close"},
        )
        return {"proposal": translate.proposal(node, repo)}

    def proposal_commits(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        limit = validate_limit(payload.get("limit"))
        page = validate_page(payload.get("page"))
        # GitLab lists a merge request's commits newest first and has no
        # parameter to turn that round; the verb promises oldest first, with
        # page 1 holding the oldest. Reversing each page would not do it -- on
        # a merge request longer than one page, page 1 would be the newest
        # commits -- so the list is read whole, up to the ceiling, and paged
        # here. Past the ceiling it is the newest COMMIT_CAP commits, where
        # GitHub's is the oldest; a caller after the tip reads `sourceRevision`
        # off the proposal on both.
        path = f"{self._project(repo)}/merge_requests/{number}/commits"
        nodes: list[dict] = []
        for fetch in range(1, -(-self.COMMIT_CAP // MAX_PAGE_SIZE) + 1):
            batch = api("GET", path, params={"per_page": MAX_PAGE_SIZE, "page": fetch}) or []
            nodes.extend(batch)
            if len(batch) < MAX_PAGE_SIZE:
                break
        commits = [translate.commit(node) for node in reversed(nodes[: self.COMMIT_CAP])]
        return listing(commits[(page - 1) * limit : page * limit], limit, "commits")

    # -- the readings sweep's calls -------------------------------------------

    def _authored(
        self, api: Callable, repo: str, author: str, state: str, per_page: int, page: int
    ) -> tuple[list, int | None]:
        # Filtered on the username: `author_username` and the `author_id` of
        # the same account answer the same merge requests.
        nodes, headers = api(
            "GET",
            f"{self._project(repo)}/merge_requests",
            params={
                "author_username": author,
                "state": state,
                "order_by": AUTHORED_ORDER_BY,
                "sort": AUTHORED_SORT,
                "per_page": per_page,
                "page": page,
            },
            with_headers=True,
        )
        return nodes or [], _total(headers)

    def proposal_list_by_author(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        author = validate_login(payload.get("author"))
        limit = validate_limit(payload.get("limit"))
        page = validate_page(payload.get("page"))
        nodes, total = self._authored(api, repo, author, AUTHORED_STATE, limit, page)
        answer = listing([translate.authored(node) for node in nodes], limit, "proposals")
        answer["total"] = total
        return answer

    # -- the batch listing -------------------------------------------------------

    def batch_list(self, graphql: Callable, repos: Sequence[str], query: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        try:
            return self._batch_combined(graphql, repos, query)
        except WorkspaceError as refused:
            shape = query["shape"]
            said = str(refused)
            if (
                shape != BATCH_ISSUES_UNLABELLED
                or refused.fields.get("code") != BATCH_FILTER_REFUSED_CODE
                or not any(marker in said for marker in BATCH_FILTER_REFUSED_MARKERS)
            ):
                raise
            # An instance that does not have the filter refuses the request
            # at validation, whichever projects it names.
            raise WorkspaceError(
                BATCH_FILTER_UNSUPPORTED_TEXT.format(shape=shape),
                status=BATCH_FILTER_UNSUPPORTED_STATUS,
                code=BATCH_FILTER_UNSUPPORTED_CODE,
                shape=shape,
            ) from refused

    def _batch_combined(self, graphql: Callable, repos: Sequence[str], query: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        shape = query["shape"]
        variables: dict[str, Any] = {}
        if "since" in BATCH_VARIABLES[shape]:
            variables["since"] = query["since"]
        if "label" in BATCH_VARIABLES[shape]:
            # GitLab reads `None` and `Any` here as keywords, as the REST filter does.
            variables["label"] = _filter_labels([query["label"]])
        if "labels" in BATCH_VARIABLES[shape]:
            # Names travel as a variable. `None` and `Any` are refused here as in the other filter.
            variables["labels"] = _filter_labels(query[BATCH_EXCLUDE_LABELS_FIELD])
        if "author" in BATCH_VARIABLES[shape]:
            variables["author"] = validate_login(query.get("author"))
        if "rows" in BATCH_VARIABLES[shape]:
            variables["rows"] = query["rows"]
        declared = [f"${name}: {kind}" for name, kind in BATCH_VARIABLES[shape].items()]
        asked = []
        # A project's path travels as a variable, never inside the document.
        for index, repo in enumerate(repos):
            alias = BATCH_ALIAS.format(index=index)
            declared.append(f"${alias}: ID!")
            variables[alias] = repo
            asked.append(f"{alias}: project(fullPath: ${alias}) {{ {BATCH_SELECTIONS[shape]} }}")
        data = graphql(f"query({', '.join(declared)}) {{ {' '.join(asked)} }}", variables)
        answers: dict[str, dict[str, Any]] = {}
        # Read by the alias each project was asked under: a key the answer
        # carries beside them is never read.
        for index, repo in enumerate(repos):
            alias = BATCH_ALIAS.format(index=index)
            project = data.get(alias) if isinstance(data, dict) else None
            if project is None and isinstance(data, dict) and alias in data:
                # GitLab answers null for a project that does not exist and for
                # one the token cannot read, alike. That project's answer says
                # so, and the others of the request still answer.
                answers[repo] = {BATCH_MISSING: True}
                continue
            if not isinstance(project, dict):
                # No answer under the alias, or one that is no project: the
                # request was not answered as asked.
                raise WorkspaceError(
                    BATCH_UNANSWERED_TEXT, status=BATCH_UNANSWERED_STATUS, code=BATCH_UNANSWERED_CODE
                )
            answers[repo] = self._batch_project(project, repo, query)
        return answers

    @staticmethod
    def _batch_project(project: Mapping[str, Any], repo: str, query: Mapping[str, Any]) -> dict[str, Any]:
        shape = query["shape"]
        if shape == BATCH_HEAD_REVISION:
            tree = (project.get("repository") or {}).get("tree") or {}
            # Empty for a project with no commit yet.
            return {"revision": str((tree.get("lastCommit") or {}).get("sha") or "")}
        connection = project.get("mergeRequests" if shape == BATCH_PROPOSALS_OPEN else "issues") or {}
        nodes = [node for node in (connection.get("nodes") or []) if isinstance(node, dict)]
        if shape == BATCH_PROPOSALS_OPEN:
            # Filtered on the author by GitLab, so every row is that author's.
            items = [translate.batch_proposal(node, repo, str(query.get("author") or "")) for node in nodes]
        else:
            items = [translate.batch_issue(node) for node in nodes]
        return batch_answer(shape, items, query["rows"])

    def proposal_tally(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        # One row a state is enough: the count is in the header.
        author = validate_login(payload.get("author"))
        tally: dict[str, Any] = {}
        for neutral, state in TALLY_STATES.items():
            _, total = self._authored(api, repo, author, state, 1, 1)
            if total is None:
                raise WorkspaceError(
                    f"GitLab answered the {neutral} merge requests with no `X-Total` count",
                    status=502,
                    code="FORGE_CALL_FAILED",
                )
            tally[neutral] = total
        return tally_with_open(tally)

    def proposal_reviews(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        # GitLab has approvals, not reviews: one unpaged answer naming every
        # approver. Its comments are notes, which the conversation reader has.
        number = validate_number(payload.get("number"))
        limit = validate_comment_limit(payload.get("limit"))
        answer = api("GET", f"{self._project(repo)}/merge_requests/{number}/approvals") or {}
        entries = [entry for entry in answer.get("approved_by") or [] if isinstance(entry, dict)]
        reviews = [translate.approval(entry) for entry in entries[:limit]]
        return {"reviews": reviews, "count": len(reviews), "truncated": len(entries) > limit}

    def proposal_closer(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        node = api("GET", f"{self._project(repo)}/merge_requests/{number}") or {}
        return translate.closer(node)

    def proposal_acknowledge(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        # Best-effort by contract. Any note -- conversation or diff -- takes an
        # award emoji; GitLab keys it on the merge request and the note
        # together, which is why `number` is in the request shape.
        number = validate_number(payload.get("number"), "number")
        comment = payload.get("comment") or {}
        if not isinstance(comment, dict):
            raise WorkspaceError("comment must be the {id, kind} of a comment")
        ident = validate_number(comment.get("id"), "comment.id")
        if str(comment.get("kind") or "") not in translate.ACKNOWLEDGEABLE:
            return {"acknowledged": False}
        try:
            api(
                "POST",
                f"{self._project(repo)}/merge_requests/{number}/notes/{ident}/award_emoji",
                body={"name": ACKNOWLEDGE_EMOJI},
            )
        except WorkspaceError as exc:
            # Already awarded is the state the caller asked for. GitLab says so
            # with a 404 whose message is the validation error, so the wording
            # is what tells it from a note that is not there.
            detail = str(exc.fields.get("detail") or "").lower()
            if not (exc.status == 404 and ALREADY_AWARDED in detail):
                raise
        return {"acknowledged": True}

    # -- issues -------------------------------------------------------------

    def issue_create(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        body: dict[str, Any] = {
            "title": validate_text(payload.get("title"), "title").strip(),
            "description": plain_text(validate_text(payload.get("body"), "body", required=False)),
        }
        labels = validate_labels(payload.get("labels"))
        if labels:
            body["labels"] = ",".join(labels)
        node = api("POST", f"{self._project(repo)}/issues", body=body)
        return {"issue": translate.issue(node)}

    def issue_list(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        limit = validate_limit(payload.get("limit"))
        params: dict[str, Any] = {
            "state": _states(validate_state(payload.get("state"))),
            "per_page": limit,
            "order_by": "created_at",
            "sort": "desc",
        }
        labels = _filter_labels(payload.get("labels"))
        if labels:
            params["labels"] = ",".join(labels)
        # Both halves of the filter are GitLab's own parameters on the listing
        # endpoint -- `not[labels]` and `search` -- so unlike GitHub there is
        # no second route with its own grammar and ordering.
        excluded = _filter_labels(payload.get("excludeLabels"))
        if excluded:
            params["not[labels]"] = ",".join(excluded)
        query = validate_text(payload.get("query"), "query", required=False).strip()
        if query:
            params["search"] = query
        # GitLab's issues endpoint returns issues only; GitHub's mixes in pull
        # requests, which is why this side needs no filtering and no paging past
        # them.
        nodes = api("GET", f"{self._project(repo)}/issues", params=params) or []
        return listing([translate.issue(node) for node in nodes], limit, "issues")

    def issue_view(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        base = f"{self._project(repo)}/issues/{number}"
        node = api("GET", base)
        result: dict[str, Any] = {"issue": translate.issue(node)}
        if payload.get("comments"):
            limit = validate_comment_limit(payload.get("limit"))
            comments, truncated = self._notes(api, f"{base}/notes", limit)
            result["comments"] = comments
            result["commentCount"] = len(comments)
            result["commentsTruncated"] = truncated
        return result

    def issue_comment(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        node = api(
            "POST",
            f"{self._project(repo)}/issues/{number}/notes",
            body={"body": plain_text(validate_text(payload.get("body"), "body"))},
        )
        return {"comment": translate.comment(node)}

    def issue_update(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        body: dict[str, Any] = {**self._label_params(payload), **self._text_fields(payload)}
        path = f"{self._project(repo)}/issues/{number}"
        node = api("PUT", path, body=body) if body else api("GET", path)
        return {"issue": translate.issue(node)}

    def issue_close(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        reason = validate_text(payload.get("reason"), "reason", required=False).strip()
        # Validated for parity with every forge; GitLab records no close reason.
        if reason and reason not in ("completed", "not-planned"):
            raise WorkspaceError("reason must be one of completed, not-planned")
        node = api(
            "PUT", f"{self._project(repo)}/issues/{number}", body={"state_event": "close"}
        )
        return {"issue": translate.issue(node)}

    # -- labels -------------------------------------------------------------

    def label_ensure(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        # Read, then create or update, as on every forge.
        name = validate_labels([payload.get("name")])[0]
        color = validate_text(payload.get("color"), "color", required=False).strip().lstrip("#")
        description = validate_text(payload.get("description"), "description", required=False)
        quoted = quote(name, safe="")
        labels = f"{self._project(repo)}/labels"
        try:
            existing = api("GET", f"{labels}/{quoted}")
        except WorkspaceError as exc:
            if exc.status != 404:
                raise
            body: dict[str, Any] = {"name": name, "color": f"#{color}" if color else DEFAULT_LABEL_COLOR}
            if description:
                body["description"] = description
            node = api("POST", labels, body=body)
        else:
            # Write only a change, as the GitHub forge does: a caller ensures
            # the same labels on every run.
            changes: dict[str, Any] = {}
            held = existing if isinstance(existing, dict) else {}
            if color and str(held.get("color") or "").lstrip("#").lower() != color.lower():
                changes["color"] = f"#{color}"
            if description and (held.get("description") or "") != description:
                changes["description"] = description
            node = api("PUT", f"{labels}/{quoted}", body=changes) if changes else existing
        return {"label": translate.label(node)}

    def commit_status_set(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        revision = validate_revision(payload.get("revision"), "revision")
        state = validate_status_state(payload.get("state"))
        context = validate_status_context(payload.get("context"))
        description = validate_text(payload.get("description"), "description", required=False)[
            :MAX_STATUS_DESCRIPTION
        ]
        gitlab_state = "failed" if state == "failure" else state
        api(
            "POST",
            f"{self._project(repo)}/statuses/{revision}",
            body={"state": gitlab_state, "name": context, "description": description},
        )
        return {
            "status": {
                "revision": revision,
                "state": state,
                "context": context,
                "description": description,
            }
        }

    def commit_status_get(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """The status of this name with the highest id among the latest ones GitLab keeps."""
        revision = validate_revision(payload.get("revision"), "revision")
        context = validate_status_context(payload.get("context"))
        # Newest first is asked for and not relied on: a GitLab that does not
        # know the two parameters answers oldest first.
        rows = api(
            "GET",
            f"{self._project(repo)}/repository/commits/{revision}/statuses",
            params={"name": context, "order_by": "id", "sort": "desc", "per_page": MAX_PAGE_SIZE},
        ) or []
        if len(rows) >= MAX_PAGE_SIZE:
            raise commit_status_unread(self.name, revision)
        ours = [
            row for row in rows
            if isinstance(row, dict) and row.get("name") == context and isinstance(row.get("id"), int)
        ]
        if not ours:
            return {"status": None}
        newest = max(ours, key=lambda row: row["id"])
        return commit_status_answer(revision, context, newest.get("status"), STATUS_STATES, newest.get("description"))
