#!/usr/bin/env python3
"""GitHub: which calls to make, and nothing about how they are made.

Only the API is used, never `gh pr` or `gh issue`. Those subcommands infer the
repository from a nearby `.git/config` -- the one file this whole design exists
to keep out of the credentialed process -- and they format for a human, which
is not something a translation can be written against. So this class is a REST
client's *description* of a REST client: it names paths, parameters and bodies,
and the transport the broker built for it does the calling.

`transport = "cli"` is the only reason `gh` is in the broker image at all: it
was already there for the App installation flow, so borrowing it costs nothing.
That is a fact about this install's history rather than about GitHub, which is
why it is one word here and not a shape the interface has to have.

A GitHub Enterprise Server instance is the same class at the host the install
declares, with the in-process HTTP transport at `https://<host>/api/v3` and a
write token minted into memory rather than into the CLI's store. The calls are
the same calls: the instance serves the REST API github.com serves, under that
prefix. One read is no REST call and is made on github.com only: the merge
queue state of a pull request, a fixed GraphQL document (`MERGE_QUEUE_QUERY`).
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote

import repo_ref

from ..base import (
    BATCH_COMBINED_SHAPES,
    BATCH_HEAD_REVISION,
    BATCH_ISSUES_UPDATED,
    BATCH_PROPOSALS_OPEN,
    COLLABORATION_VERBS,
    Forge,
    ProposalStateUnread,
    QUOTA_RESOURCE_CORE,
    QuotaReading,
    RepositoryNameDiffers,
    WorkspaceError,
    batch_answer,
    empty_repository,
    listing,
    quota_reading,
    TALLY_TOTAL,
    tally_with_open,
    MAX_STATUS_ROWS,
    STATUS_FAILURE,
    STATUS_PENDING,
    STATUS_SUCCESS,
    commit_status_answer,
    combined_status_rows,
    commit_status_unread,
)
from ..credentials import (
    BrokeredCredential,
    Credential,
    MintedReadCredential,
    MintedWriteCredential,
    NoCredential,
)
from ..errors import UNRECOGNISED
from ..validate import (
    MAX_CONVERSATION_SIZE,
    MAX_PAGE_SIZE,
    MAX_STATUS_DESCRIPTION,
    repo_segments,
    short_branch,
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

# The media type that makes the pull-request endpoint answer with a unified
# diff instead of JSON.
DIFF_MEDIA_TYPE = "application/vnd.github.v3.diff"


# How many `/issues` pages one `issue-list` reads to get past the pull requests
# GitHub mixes in. Enough for a label a few hundred proposals share; bounded
# so a repository that is nearly all proposals cannot make one call unbounded.
MAX_ISSUE_PAGES = 10

# The `issue-list` field that asks for one `/issues` request and no more:
# `truncated` then says whether that page came back full, pull requests counted.
ONE_PAGE_FIELD = "onePage"

# GitHub's commit-status states as the broker's: `error` is not green.
STATUS_STATES = {
    STATUS_SUCCESS: STATUS_SUCCESS,
    STATUS_PENDING: STATUS_PENDING,
    STATUS_FAILURE: STATUS_FAILURE,
    "error": STATUS_FAILURE,
}

# `repos/{r}/collaborators/{login}/permission` values that mean "may write".
WRITE_PERMISSIONS = frozenset({"admin", "write", "maintain"})

# The headers GitHub reports the credential's request quota in, on every REST
# answer, a refusal included (`reset` in epoch seconds), and the one that names
# which quota they describe. Search and GraphQL each spend a quota of their
# own: `quota_from_headers` reads `core` alone (the readings sweep paces its
# searches separately), `resource_quota_from_headers` reads whichever is named.
RATE_LIMIT_HEADER = "x-ratelimit-limit"
RATE_REMAINING_HEADER = "x-ratelimit-remaining"
RATE_RESET_HEADER = "x-ratelimit-reset"
RATE_RESOURCE_HEADER = "x-ratelimit-resource"
CORE_RESOURCE = QUOTA_RESOURCE_CORE
SEARCH_RESOURCE = "search"
GRAPHQL_RESOURCE = "graphql"
# The GraphQL endpoint's route under the API root, and the last segment of its
# URL on github.com and on GHES (`/api/graphql`) alike.
GRAPHQL_ROUTE = "graphql"
# What a path holds when it is a whole URL and not a route under the API root.
URL_MARK = "://"
# The search limit is counted per minute; the others per hour.
SEARCH_WINDOW_SECONDS = 60.0
# What makes `gh api` print the answer's status line and headers before the body.
CLI_HEADERS_ARGS = ("--include",)

# How many of a pull request's commits GitHub serves: the endpoint stops there,
# however long the branch. GitLab's and Gitea's commit readers stop at the same
# depth, so the verb answers alike on every forge.
COMMIT_CAP = 250

# The search route an author's proposals are listed and counted through, and
# the order a listing is asked in: newest activity first, so that a bounded
# walk holds the proposals that changed and the same set from sweep to sweep.
SEARCH_PATH = "search/issues"
AUTHORED_SORT = "updated"
AUTHORED_ORDER = "desc"
ISSUE_SEARCH_SORT = "created"
ISSUE_SEARCH_ORDER = "desc"
ISSUE_STATE_ALL = "all"
ISSUE_TYPE_QUALIFIER = "is:issue"
TOTAL_COUNT_KEY = "total_count"
SEARCH_UNQUOTABLE_LABEL_CHARS = ('"', "\\")
# The order a batch listing asks the issue and pull request listings in: most
# recently updated first.
BATCH_ORDER = {"sort": "updated", "direction": "desc"}
# The search answer's flag for a query that timed out before it matched
# everything: its items and its count may both be short.
INCOMPLETE_RESULTS = "incomplete_results"

# The qualifiers that count an author's proposals by outcome. `is:closed`
# alone would count merged ones twice.
# What a tally raises when GitHub's search answers no count or an incomplete
# one: the forge call failed, as a gateway failure.
TALLY_FAILED_STATUS = 502
TALLY_FAILED_CODE = "FORGE_CALL_FAILED"
# A labelled listing with a hit that has no usable number fails the same way.
LISTING_FAILED_STATUS = TALLY_FAILED_STATUS
LISTING_FAILED_CODE = TALLY_FAILED_CODE
# The states the tally searches; `open` is the one count less these two.
TALLY_QUALIFIERS = {
    "merged": "is:merged",
    "closed": "is:unmerged is:closed",
}

# The issue event that records a close, and who made it.
CLOSED_EVENT = "closed"

# Branch protection and ruleset inspection constants (`branch_protection`).
PROTECTION_STATUS_OK = "ok"
PROTECTION_STATUS_NONE = "none"
PROTECTION_STATUS_UNREADABLE = "unreadable"
BRANCH_NOT_PROTECTED_MARKER = "branch not protected"
RULESET_PR_RULE_TYPE = "pull_request"
BYPASS_ALLOWANCE_KEYS = ("users", "teams", "apps")
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
MAX_RULESET_LOOKUPS = 10

# The list of the proposals of a branch, on the transport that follows a
# redirect of the forge: before the list, the adapter reads the repository and
# compares the name that the forge answers for with the name that the install
# has. The other transport refuses each redirect itself.
TRANSPORT_THAT_FOLLOWS_A_REDIRECT = "cli"
# The field of the answer of `GET repos/{repo}` with the name of the
# repository that the forge answers for. When the two names differ, the
# refusal is `RepositoryNameDiffers`.
REPOSITORY_NAME_FIELD = "full_name"
# The reads of the proposal rule of an unattended write (`branch_proposals`,
# `proposal_armed_states`).
#
# What `branch_proposals` asks of the pull request list beside the head: each
# state in one walk, so that a pull request that changes its state during the
# read is not between two lists. The order is fixed, oldest first: a pull
# request keeps its place when its state changes, and a new one comes at the
# end of the walk.
BRANCH_PROPOSALS_QUERY = {"state": "all", "sort": "created", "direction": "asc"}
# What each read names when it raises `ProposalStateUnread`, in the words of
# that refusal: "github cannot read <this>". The strict translations have
# their own names in `translate`.
UNREAD_BRANCH_PROPOSALS = "the list of the proposals of a branch"
UNREAD_BRANCH_PROPOSALS_CUT = "the whole list of the proposals of a branch"
UNREAD_PROPOSAL = "the proposal"
UNREAD_REVIEWS = "the reviews of a proposal"
UNREAD_REVIEWS_CUT = "the whole list of the reviews of a proposal"
UNREAD_MERGE_QUEUE = translate.UNREAD_MERGE_QUEUE
# The one GraphQL document of this module: whether one pull request is in
# GitHub's merge queue. The text is fixed: a call gives the owner, the name
# and the number as variables and no part of the document. It asks the number
# back, so that the answer can be held to the pull request that was asked for.
MERGE_QUEUE_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) {"
    " repository(owner: $owner, name: $name) {"
    " pullRequest(number: $number) { number isInMergeQueue } } }"
)
# The transport that reaches GitHub's GraphQL endpoint through the route
# `graphql`: the CLI of github.com. A GitHub Enterprise Server host has the
# HTTP transport, and the merge queue is not read there.
MERGE_QUEUE_TRANSPORT = "cli"


#: The hosts the github.com forge resolves: github.com and the spelling of it a
#: registered URL may carry.
DOTCOM_HOSTS = ("github.com", "www.github.com")

#: Domains under which GitHub runs its own services. A host at or under one is
#: never a GitHub Enterprise Server instance, so no forge is built there with
#: a minted token and a private CA. The operator refuses the same domains
#: (`ReservedDomains` in gitprovider.go); this is the broker's own check for a
#: configuration written another way.
GITHUB_OWNED_DOMAINS = (
    "github.com", "githubusercontent.com", "githubassets.com", "githubapp.com",
    "github.io", "github.dev", "ghe.com",
)


def _label_unchanged(existing: Any, body: Mapping[str, Any]) -> bool:
    """Whether the label GitHub holds already is what `body` would PATCH it to.

    GitHub answers the colour in lower case without `#`, and a label with no
    description as null or "". A field `body` leaves out is not changed.
    """
    if not isinstance(existing, dict) or existing.get("name") != body["name"]:
        return False
    color = body.get("color")
    if color is not None and str(existing.get("color") or "").lower() != str(color).lower():
        return False
    description = body.get("description")
    return description is None or (existing.get("description") or "") == description


def _item_number(node: Mapping[str, Any]) -> int | None:
    """The `number` of a listed item when the forge sent an integer, else `None`.

    The forge's answer is another party's text. A boolean is an `int` to Python
    and is not an item's number; a list or an object is not a set element.
    """
    value = node.get("number")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _bare_host(host: str) -> str:
    """``host`` without a ``:<port>`` suffix, for the checks that judge the name only."""
    name, sep, port = host.rpartition(":")
    return name if sep and port.isdigit() else host


def _github_owned(host: str) -> bool:
    host = _bare_host(host)
    return any(host == domain or host.endswith("." + domain) for domain in GITHUB_OWNED_DOMAINS)

#: The REST API's prefix on a GitHub Enterprise Server instance.
ENTERPRISE_API_PREFIX = "/api/v3"


class GitHubForge(Forge):
    name = "github"
    hosts = DOTCOM_HOSTS
    proposal_noun = "pull request"
    verbs = COLLABORATION_VERBS
    transport = "cli"
    cli = "gh"
    # From gh 2.97 `gh api` refuses a body that is not JSON and holds ESC, and
    # from 2.106 a C1 character too: exit 1 and nothing on stdout, even into a
    # pipe. A raw read is a diff, which can hold either in a changed file. gh
    # before 2.97 refuses the flag, so it ships with the image's gh.
    cli_raw_read_args = ("--allow-escape-sequences",)
    cli_headers_args = CLI_HEADERS_ARGS
    # `gh auth status` asks the GraphQL endpoint who the credential is.
    cli_whoami_route = GRAPHQL_ROUTE
    quota_windows = {SEARCH_RESOURCE: SEARCH_WINDOW_SECONDS}
    quota_resources = frozenset({CORE_RESOURCE, SEARCH_RESOURCE, GRAPHQL_RESOURCE})
    error_overrides = ERROR_OVERRIDES
    acknowledges = True
    labels = True
    commit_statuses = True
    search_routes = frozenset({SEARCH_PATH})
    # GitHub uses the first of these files that it finds; the broker's
    # CODEOWNERS rule reads each.
    # https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners
    codeowners_paths = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
    COMMIT_CAP = COMMIT_CAP

    @staticmethod
    def quota_from_headers(headers: Mapping[str, Any]) -> QuotaReading | None:
        """The `core` quota an answer reports, on github.com and GHES alike.

        An answer that names another resource (`search`, `graphql`) says
        nothing of `core`, and is not read; one that names none is read as
        `core`, which is what GitHub reports on a REST route that does not say.
        """
        resource = str(headers.get(RATE_RESOURCE_HEADER) or "").strip().lower()
        if resource and resource != CORE_RESOURCE:
            return None
        return quota_reading(headers, RATE_LIMIT_HEADER, RATE_REMAINING_HEADER, RATE_RESET_HEADER)

    @staticmethod
    def quota_resource(path: str) -> str:
        """`search` for a search route, `graphql` for the GraphQL endpoint, else `core`."""
        route = path.split("?", 1)[0].strip("/")
        if route in GitHubForge.search_routes:
            return SEARCH_RESOURCE
        # The endpoint by its own name, or by its whole URL as `whoami_graphql`
        # holds it; a repository named `graphql` is neither.
        if route == GRAPHQL_ROUTE or (URL_MARK in route and route.rsplit("/", 1)[-1] == GRAPHQL_ROUTE):
            return GRAPHQL_RESOURCE
        return CORE_RESOURCE

    @classmethod
    def resource_quota_from_headers(cls, headers: Mapping[str, Any]) -> tuple[str, QuotaReading] | None:
        """The quota an answer reports under the resource it names (`core` when it names none)."""
        reading = quota_reading(headers, RATE_LIMIT_HEADER, RATE_REMAINING_HEADER, RATE_RESET_HEADER)
        if reading is None:
            return None
        resource = str(headers.get(RATE_RESOURCE_HEADER) or "").strip().lower()
        return resource or CORE_RESOURCE, reading

    @staticmethod
    def quota_scope(path: str) -> str:
        """The repository's owner, casefolded: the sweep token is minted per
        owner (`mint_sweep_token` asks Minty for the owner's installation), and
        each App installation has a quota of its own."""
        return path.strip("/").split("/", 1)[0].casefold()

    def __init__(
        self,
        refresh: Callable[[str, str], None] | None = None,
        mint: Callable[[str, str], str] | None = None,
        host: str = "github.com",
        mint_write: Callable[[str, str], str] | None = None,
        ca_file: str = "",
        ca_source: str = "",
        drop_write: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self._mint = mint
        host = (host or "").strip().lower()
        if host in repo_ref.GITHUB_HOSTS:
            # Every spelling of github.com, ssh.github.com included, is the
            # github.com forge. github.com presents a certificate the public CAs sign, and a
            # private CA must never vouch for it: the operator refuses
            # caBundleRef there, and a configuration written another way is
            # refused here too.
            if ca_file:
                raise ValueError(f"the {self.name} forge at {host} names a caFile; only a GitHub Enterprise Server host may")
            self.credential = BrokeredCredential(self.name, refresh)
            return
        if _bare_host(host) in repo_ref.GITHUB_HOSTS or _github_owned(host):
            # github.com with a port, or a host under a domain where GitHub runs its
            # own services: never a GitHub Enterprise Server host, so never given a
            # minted write token or a private CA.
            raise ValueError(f"{host} is a service GitHub operates, not a GitHub Enterprise Server host")
        # A GitHub Enterprise Server instance: one host, the in-process
        # transport, and a write token in memory. No CLI: gh is never logged
        # in to the instance, so its store and its git helper never hold a
        # token for it.
        self.hosts = (host,)
        self.transport = "http"
        self.cli = ""
        self.api_url = f"https://{host}{ENTERPRISE_API_PREFIX}"
        self.ca_file = ca_file
        self.ca_source = ca_source
        # An installation token cannot read `GET /user` (403), so the login
        # comes from GraphQL `viewer`, which answers for an App installation
        # with its bot login: the same query `gh auth status` makes on
        # github.com. On a GitHub Enterprise Server, GraphQL is at /api/graphql.
        self.whoami_graphql = f"https://{host}/api/graphql"
        self.credential = MintedWriteCredential(self.name, mint_write, host, drop_write)

    @classmethod
    def for_config(cls, config: Mapping[str, Any]) -> Iterable[Forge]:
        """One, or none when the install's forge configuration leaves GitHub out.

        With no forge configuration at all (`forges` absent or None) the
        install predates it and is GitHub, as every install has been. With one,
        GitHub is built only if an entry names it -- a GitLab-only install has
        no GitHub to resolve a bare name to. The entry's host is github.com,
        or a GitHub Enterprise Server host. An install serves one GitHub host,
        so entries naming two hosts are refused rather than built side by side.
        `refresh`, `mint` and `mint_write` are the privileged operations the
        credentials are handed: the CLI refresh is github.com's, the write mint
        a GitHub Enterprise Server instance's, and the read mint both.
        """
        entries = config.get("forges")
        host = "github.com"
        ca_file = ca_source = ""
        if entries is not None:
            mine = [entry for entry in entries if entry.get("provider") == cls.name]
            if not mine:
                return ()
            hosts = {str(entry.get("host") or "").strip().lower() for entry in mine}
            folded = {"github.com" if h in repo_ref.GITHUB_HOSTS else h for h in hosts}
            if len(folded) > 1:
                raise ValueError(
                    f"the {cls.name} forge is configured at {', '.join(sorted(folded))}; "
                    "an install serves one GitHub host"
                )
            host = folded.pop()
            if not host:
                raise ValueError(f"a {cls.name} forge entry names no host")
            for entry in mine:
                if entry.get("port") not in (None, "", 0):
                    raise ValueError(
                        f"port is not supported for {cls.name}: the broker reaches "
                        f"{host} on its standard HTTPS port only"
                    )
                if entry.get("scheme") not in (None, "", "https"):
                    raise ValueError(
                        f"scheme {entry.get('scheme')!r} is not supported for {cls.name}"
                    )
                # Refused rather than ignored: the same key narrows a forge
                # whose credential reaches a whole host, and accepted here it
                # would read as narrowing this one. The App installation's
                # repository selection is what scopes this forge's token.
                if entry.get("allowed_paths") is not None:
                    raise ValueError(
                        f"allowedPaths is not supported for {cls.name}: scope the "
                        "App installation's repositories instead"
                    )
                # One CA bundle per host, as the operator renders it.
                if entry.get("ca_file"):
                    if ca_file and entry["ca_file"] != ca_file:
                        raise ValueError(f"the {cls.name} forge at {host} names two caFiles")
                    ca_file = str(entry["ca_file"])
                    ca_source = str(entry.get("ca_source") or "")
        return (
            cls(
                refresh=config.get("refresh"),
                mint=config.get("mint"),
                host=host,
                mint_write=config.get("mint_write"),
                ca_file=ca_file,
                ca_source=ca_source,
                drop_write=config.get("drop_write"),
            ),
        )

    def read_credential(self, repo: str) -> Credential:
        """A `contents: read` App installation token for `repo`, per clone.

        Minted from the repository's own policy in the minter (the operator
        renders one per `context_repos` entry) by the executor, which refuses
        the mint for a repository not registered as context. Presented to git as
        an `extraheader` on this host, never installed. Without a mint operation
        -- an install with no minter -- there is nothing to present.
        """
        if self._mint is None:
            return NoCredential()
        # github.com keeps git's own redirect handling, so a repository
        # renamed there still clones; on a GitHub Enterprise Server a redirect
        # is refused, so the token never follows one to another host.
        return MintedReadCredential(
            self.name, self._mint, self.hosts[0], pin_redirects=self.hosts[0] not in DOTCOM_HOSTS
        )

    # -- identity -----------------------------------------------------------

    def parse(self, url: str) -> str:
        try:
            parts = repo_segments(url, self.hosts)
        except repo_ref.RepoRefError as error:
            raise WorkspaceError(
                f"{url!r} is not a GitHub repository on {self.hosts[0]}; expected owner/name"
            ) from error
        if len(parts) != 2:
            raise WorkspaceError(
                f"{url!r} is not a GitHub repository; expected owner/name"
            )
        return "/".join(parts)

    def clone_url(self, repo: str) -> str:
        return f"https://{self.hosts[0]}/{repo}.git"

    def file_url(self, repo: str) -> str:
        return f"https://{self.hosts[0]}/{repo}/blob/{{ref}}/{{path}}"

    # -- shared by two verbs ------------------------------------------------

    def _comments(
        self, api: Callable, repo: str, number: int, payload: dict
    ) -> tuple[list, bool]:
        # The conversation tab. For an issue that is the whole discussion; for
        # a proposal it is one of three places -- see `_proposal_comments`.
        #
        # The second half of the answer is whether the page filled, and it is
        # not optional. A truncated conversation looks exactly like a complete
        # one, and the caller that reads a conversation is deciding which
        # requests it has already answered: a marker past the ceiling is a
        # marker it cannot see, so it answers the same request again on every
        # tick, forever. Saying so is what lets that caller refuse instead.
        limit = validate_comment_limit(payload.get("limit"))
        nodes, truncated = self._conversation_pages(
            api, f"repos/{repo}/issues/{number}/comments", limit
        )
        return [translate.comment(node, "issue") for node in nodes], truncated

    @staticmethod
    def _conversation_pages(api: Callable, path: str, limit: int) -> tuple[list, bool]:
        """Up to `limit` nodes from a comment endpoint, and whether it held more.

        Page by page, because a limit past one page is exactly the case the
        caller cares about. A caller whose limit fits one page makes one call,
        as it always has; truncated when the last page it read was full.
        """
        per_page = min(limit, MAX_PAGE_SIZE)
        nodes: list = []
        page = 1
        while True:
            batch = api("GET", path, params={"per_page": per_page, "page": page}) or []
            nodes += batch
            full = len(batch) >= per_page
            if not full or len(nodes) >= limit:
                # A short last page can still overshoot a limit that is not a
                # multiple of the page size; what is cut here is truncation too.
                return nodes[:limit], full or len(nodes) > limit
            page += 1

    def _proposal_comments(
        self, api: Callable, repo: str, number: int, payload: dict
    ) -> tuple[list, bool]:
        # GitHub splits one human-visible conversation across three endpoints:
        # the conversation tab, inline review comments on the diff, and the
        # summary body of a review. A reviewer typing "please fix this" has no
        # idea which one they used, so reading fewer than three means a caller
        # ignores requests at random. Each comment carries which one it came
        # from as `kind`, because that decides whether it can be acknowledged
        # (a review summary has no reaction endpoint) and whether `path` and
        # `line` mean anything. Oldest first, across all three.
        limit = validate_comment_limit(payload.get("limit"))
        out, truncated = self._comments(api, repo, number, payload)
        inline, inline_full = self._conversation_pages(
            api, f"repos/{repo}/pulls/{number}/comments", limit
        )
        out += [translate.comment(node, "review_comment") for node in inline]
        reviews, reviews_full = self._conversation_pages(
            api, f"repos/{repo}/pulls/{number}/reviews", limit
        )
        out += [
            translate.comment(node, "review")
            for node in reviews
            # A review with no summary body is an approval or a state change,
            # not an utterance. A body that is not a text is no summary either.
            if isinstance(node.get("body"), str) and node["body"].strip()
        ]
        # Any one of the three filling its page truncates the conversation, and
        # the reviews page is judged on what the forge sent rather than on what
        # survived the body test -- a page of bodiless approvals is still a
        # page, and there may be an utterance behind it.
        truncated = truncated or inline_full or reviews_full
        # `ref` and not `id` as the tie-break: two of these three endpoints
        # number independently, so a conversation comment and a review comment
        # can share an id and the order between them would depend on which of
        # two equal keys the sort happened to see first. `ref` carries the kind
        # as well, so it is unique across the merge and the order is stable.
        out.sort(key=lambda c: (c["created"], c["ref"]))
        return out, truncated

    @staticmethod
    def _label_changes(payload: dict) -> tuple[list[str], list[str]]:
        # Validated before the first call an update makes, so a bad label
        # cannot leave a half-applied edit behind.
        return validate_labels(payload.get("labelsAdd")), validate_labels(payload.get("labelsRemove"))

    def _labels(self, api: Callable, repo: str, number: int, payload: dict) -> None:
        # Labels live on the issue side of GitHub's model for proposals too.
        # Adds are one call; each removal is its own, because that is the API.
        add, remove = self._label_changes(payload)
        if add:
            api("POST", f"repos/{repo}/issues/{number}/labels", body={"labels": add})
        for name in remove:
            try:
                api("DELETE", f"repos/{repo}/issues/{number}/labels/{quote(name, safe='')}")
            except WorkspaceError as exc:
                # A label that is not on the issue is the state the caller asked
                # for, and GitHub answers 404 for it. Letting that through would
                # abort the whole update before the PATCH runs, so a `labelsAdd`
                # travelling with the removal would be dropped too: the resolver
                # sends `{labelsAdd: [status:<terminal>], labelsRemove:
                # [status:in-progress]}` in one call, and the stale sweep may
                # already have taken the claim label off. The `gh issue edit
                # --remove-label` calls this replaces were tolerant of it.
                if exc.status != 404:
                    raise

    def can_write(
        self, api: Callable, repo: str, login: str, bot: bool = False
    ) -> bool | None:
        # The collaborator-permission endpoint rather than `author_association`
        # off a comment: an App installation token sees every association as
        # NONE, which is the blindness forge.py's history records. A 404 is a
        # definitive no; any other failure is not an answer and says so.
        #
        # An automation's login gets its App spelling back before it is asked
        # about. `translate.actor` took `[bot]` off every author this forge
        # emitted, so a caller relaying a comment author has `renovate` in hand
        # for the App `renovate[bot]`, and the endpoint answers for whichever
        # principal it is given: bare, it is the permission of the *user*
        # `renovate` -- a stranger, or nobody (404, "is not a user") -- and
        # never the App's. The caller cannot re-add a suffix it was never
        # allowed to know about, which is why it says `bot` and this side
        # spells it.
        if not login:
            return False
        subject = login if not bot or login.endswith("[bot]") else f"{login}[bot]"
        quoted = quote(subject, safe="")
        try:
            data = api("GET", f"repos/{repo}/collaborators/{quoted}/permission")
        except WorkspaceError as exc:
            return False if exc.status == 404 else None
        permission = str((data or {}).get("permission") or "").strip().lower()
        return permission in WRITE_PERMISSIONS

    # -- proposals ----------------------------------------------------------

    def proposal_create(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        body = {
            "title": validate_text(payload.get("title"), "title").strip(),
            "body": validate_text(payload.get("body"), "body", required=False),
            "head": validate_branch(payload.get("source"), "source"),
            "base": validate_branch(payload.get("target"), "target"),
        }
        if payload.get("draft"):
            body["draft"] = True
        node = api("POST", f"repos/{repo}/pulls", body=body)
        return {"proposal": translate.proposal(node)}

    def proposal_list(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        limit = validate_limit(payload.get("limit"))
        params: dict[str, Any] = {
            "state": validate_state(payload.get("state")),
            "per_page": limit,
        }
        # Sent only when it says something. The first page is what an
        # unqualified `GET /pulls` answers, and the recorded requests every
        # forge is tested against were taken without it.
        page = validate_page(payload.get("page"))
        if page > 1:
            params["page"] = page
        source = payload.get("source")
        if source is not None:
            # Asked as a filter rather than by listing everything and matching
            # on `source` here, because "is there an open proposal for the
            # branch I just published" is the question every submitting caller
            # asks, and a page of the newest twenty proposals answers it wrong
            # on a busy repository.
            #
            # The owner qualifier is this repository's own. The bare branch
            # name is also accepted here and matches the same branch on every
            # fork, which would let a fork's proposal answer for ours; a
            # published branch always lives on the repository itself.
            branch = validate_branch(source, "source")
            owner = repo.split("/")[0]
            params["head"] = f"{owner}:{branch}"
        target = payload.get("target")
        if target is not None:
            params["base"] = validate_branch(target, "target")
        labels = validate_labels(payload.get("labels"))
        if source is not None:
            # Behind each check of the request, so that a request of another
            # form is refused before a call is made.
            if self.transport == TRANSPORT_THAT_FOLLOWS_A_REDIRECT:
                self._require_the_named_repository(api, repo)
        if labels and "head" in params:
            # The branch is the narrower question, and `/pulls` answers it
            # exactly; the label filter below reads only the label's newest
            # hits. So read the branch's proposals a full page at a time and
            # match the labels here, stopping once there is one match past the
            # caller's page or the forge runs out; the caller's page and limit
            # then count matches, not candidates. GitHub compares label names
            # without regard to case.
            query = {key: value for key, value in params.items() if key != "page"}
            query["per_page"] = MAX_PAGE_SIZE
            wanted = {label.casefold() for label in labels}
            start = (page - 1) * limit
            matches: list[dict[str, Any]] = []
            forge_page = 1
            while True:
                nodes = api(
                    "GET",
                    f"repos/{repo}/pulls",
                    params={**query, "page": forge_page} if forge_page > 1 else query,
                )
                matches += [
                    item
                    for item in (translate.proposal(node) for node in nodes)
                    if wanted <= {label.casefold() for label in item["labels"]}
                ]
                if len(matches) > start + limit or len(nodes) < MAX_PAGE_SIZE:
                    break
                forge_page += 1
            proposals = matches[start : start + limit]
            return {
                "proposals": proposals,
                "count": len(proposals),
                "truncated": len(matches) > start + limit,
            }
        if labels:
            return self._proposals_labelled(api, repo, params, labels)
        nodes = api("GET", f"repos/{repo}/pulls", params=params)
        return listing([translate.proposal(node) for node in nodes], limit, "proposals")

    def _require_the_named_repository(self, api: Callable, repo: str) -> None:
        """Refuse when the forge answers for another repository than `repo`.

        One read of the repository by the name that the install has. The two
        names compare without letter case, as the list of the install's
        repositories compares a name. An answer with no name is a forge call
        that did not answer.
        """
        node = api("GET", f"repos/{repo}")
        name = node.get(REPOSITORY_NAME_FIELD) if isinstance(node, dict) else None
        if not isinstance(name, str):
            raise WorkspaceError(UNRECOGNISED.text, status=UNRECOGNISED.status, code=UNRECOGNISED.code)
        if name.lower() != repo.lower():
            raise RepositoryNameDiffers()

    def _proposals_labelled(
        self, api: Callable, repo: str, params: dict[str, Any], labels: list[str]
    ) -> dict[str, Any]:
        """The proposals carrying every one of `labels`, a page at a time.

        `/pulls` takes no label filter. The issues endpoint does, and on GitHub
        a pull request is an issue, so the filter is asked there -- not of the
        search API, whose index lags a write by seconds: a sweep that opens a
        proposal and lists again would not find it and open a second one. The
        issue shape carries no head, so each hit is read back as a pull
        request. `base` is not an issue filter and is matched on what comes
        back; a `head` never reaches here (see `proposal_list`).

        Read back from the newest pages of `/pulls` rather than one request per
        hit, because a label shared by every proposal a stream ever opened
        names hundreds of them and a page of `/pulls` carries a hundred.
        """
        query: dict[str, Any] = {
            "state": params["state"],
            "per_page": params["per_page"],
            "labels": ",".join(labels),
        }
        if "page" in params:
            query["page"] = params["page"]
        nodes = api("GET", f"repos/{repo}/issues", params=query)
        # A hit whose number is not an integer cannot be read back as a pull request.
        # Left out, it would read as "no pull request" to a caller that lists them
        # all, so the listing fails by name.
        wanted = [_item_number(node) for node in nodes if "pull_request" in node]
        if None in wanted:
            raise WorkspaceError(
                "GitHub listed a pull request with a number that is not an integer",
                status=LISTING_FAILED_STATUS,
                code=LISTING_FAILED_CODE,
            )
        pulls = self._pulls_by_number(api, repo, params["state"], wanted)
        proposals = [translate.proposal(pulls[number]) for number in wanted]
        if "base" in params:
            proposals = [item for item in proposals if item["target"] == params["base"]]
        # Judged on what the forge sent, as `issue-list` is: a full page of
        # issues filtered down to its pull requests is still a page.
        return listing(proposals, params["per_page"], "proposals", returned=len(nodes))

    def _pulls_by_number(
        self, api: Callable, repo: str, state: str, numbers: list[int]
    ) -> dict[int, dict]:
        """The pull requests numbered `numbers`, read as few requests as it can.

        Newest first through `/pulls`, stopping once every number is found or
        the pages run older than the oldest one wanted. A label on a few old
        proposals in a busy repository would have that scan wade through every
        newer one, so it gets half as many pages as there are numbers left to
        find, and whatever it has not found by then is read one at a time:
        never much more than reading each one, and on a stream's own label a
        page or two instead of hundreds.
        """
        found: dict[int, dict] = {}
        left = set(numbers)
        page = 1
        while left and page <= len(left) // 2:
            batch = api(
                "GET",
                f"repos/{repo}/pulls",
                params={
                    "state": state,
                    "sort": "created",
                    "direction": "desc",
                    "per_page": MAX_PAGE_SIZE,
                    "page": page,
                },
            ) or []
            for node in batch:
                number = _item_number(node)
                if number in left:
                    found[number] = node
                    left.discard(number)
            # A last row with no usable number reads as an absent one: older than any wanted.
            if len(batch) < MAX_PAGE_SIZE or (
                left and (_item_number(batch[-1]) or 0) < min(left)
            ):
                break
            page += 1
        for number in sorted(left, reverse=True):
            found[number] = api("GET", f"repos/{repo}/pulls/{number}")
        return found

    def proposal_view(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        node = api("GET", f"repos/{repo}/pulls/{number}")
        result: dict[str, Any] = {"proposal": translate.proposal(node)}
        if payload.get("comments"):
            comments, truncated = self._proposal_comments(api, repo, number, payload)
            result["comments"] = comments
            result["commentCount"] = len(comments)
            result["commentsTruncated"] = truncated
        if payload.get("diff"):
            result["diff"] = api(
                "GET", f"repos/{repo}/pulls/{number}", raw=DIFF_MEDIA_TYPE
            )
        return result

    def proposal_comment(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        node = api(
            "POST",
            f"repos/{repo}/issues/{number}/comments",
            body={"body": validate_text(payload.get("body"), "body")},
        )
        return {"comment": translate.comment(node, "issue")}

    def proposal_update(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        self._label_changes(payload)
        body: dict[str, Any] = {}
        if payload.get("title") is not None:
            body["title"] = validate_text(payload.get("title"), "title").strip()
        if payload.get("body") is not None:
            body["body"] = validate_text(payload.get("body"), "body", required=False)
        # One PATCH whatever was given, so the answer is always the proposal
        # as it now stands; GitHub returns it unchanged for an empty patch.
        # Labels first, then the PATCH: the answer is the proposal as it now
        # stands, and a read taken before the labels landed would report them
        # missing -- seen live on the first run of this verb.
        self._labels(api, repo, number, payload)
        node = api("PATCH", f"repos/{repo}/pulls/{number}", body=body)
        return {"proposal": translate.proposal(node)}

    def proposal_close(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        node = api("PATCH", f"repos/{repo}/pulls/{number}", body={"state": "closed"})
        return {"proposal": translate.proposal(node)}

    def proposal_commits(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        limit = validate_limit(payload.get("limit"))
        page = validate_page(payload.get("page"))
        # Oldest first, which is GitHub's order for this endpoint and the one
        # the verb promises. The commit a caller most often wants is the newest,
        # so the caller that needs it walks to the last page -- and on a
        # proposal past COMMIT_CAP commits it never arrives at one: GitHub stops
        # serving there, and the last entry is the 250th commit rather than the
        # branch tip. A caller that needs the tip reads `sourceRevision` off the
        # proposal instead; `submit_suggestion.stale_tip` says why, and is the
        # one that was bitten.
        #
        # One call at the caller's own page size, as every other listing
        # verb makes. The page that reaches the cap says `truncated` from
        # arithmetic alone: its window straddles COMMIT_CAP and GitHub served
        # exactly up to it, where judged by its length alone a short page would
        # read as the end of a branch GitHub has stopped serving. A page past
        # the cap is empty without a call, so a caller walking pages stops
        # there. The first page is asked without `page`, as GitHub's
        # unqualified route answers it.
        start = (page - 1) * limit
        if start >= self.COMMIT_CAP:
            return listing([], limit, "commits")
        params: dict[str, Any] = {"per_page": limit}
        if page > 1:
            params["page"] = page
        nodes = api("GET", f"repos/{repo}/pulls/{number}/commits", params=params) or []
        nodes = nodes[: self.COMMIT_CAP - start]
        answer = listing([translate.commit(node) for node in nodes], limit, "commits")
        reaches_cap = page * limit >= self.COMMIT_CAP and len(nodes) == self.COMMIT_CAP - start
        answer["truncated"] = answer["truncated"] or reaches_cap
        return answer

    # -- the readings sweep's calls -------------------------------------------

    @staticmethod
    def _author_query(repo: str, payload: dict) -> str:
        # `author` is the login, or `app/<slug>` for an App installation,
        # which the caller decides; validated because it is read from inside
        # the query, where a space would start another qualifier.
        author = validate_login(payload.get("author"))
        return f"repo:{repo} is:pr author:{author}"

    def proposal_list_by_author(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        # The search API, because `/pulls` takes no author filter, and an
        # author's proposals filtered out of everyone's would spend the page
        # on other people's. Its index lags a write by seconds, which a
        # periodic count absorbs. GitHub Enterprise Server serves the same
        # route under its API prefix.
        query = self._author_query(repo, payload)
        limit = validate_limit(payload.get("limit"))
        page = validate_page(payload.get("page"))
        found = api(
            "GET",
            SEARCH_PATH,
            params={
                "q": query,
                "sort": AUTHORED_SORT,
                "order": AUTHORED_ORDER,
                "per_page": limit,
                "page": page,
            },
        ) or {}
        answer = listing(
            [translate.authored(node) for node in found.get("items") or []], limit, "proposals"
        )
        total = found.get("total_count")
        answer["total"] = total if isinstance(total, int) and not isinstance(total, bool) else None
        if found.get(INCOMPLETE_RESULTS) is True:
            # The search timed out on GitHub's side and this page may lack
            # items the total counts; it is never the end of a listing.
            answer["truncated"] = True
            answer["incomplete"] = True
        return answer

    # -- the batch listing, one call per repository ------------------------------

    def batch_rows(self, api: Callable, repo: str, query: Mapping[str, Any]) -> dict[str, Any]:
        shape = query["shape"]
        if shape in BATCH_COMBINED_SHAPES:
            # Answered by a combined request alone, and this forge has none.
            return super().batch_rows(api, repo, query)
        if shape == BATCH_HEAD_REVISION:
            # The commit listing starts at the head of the default branch. An
            # empty repository is refused, not answered with no row.
            try:
                nodes = api("GET", f"repos/{repo}/commits", params={"per_page": 1}) or []
            except WorkspaceError as refused:
                if not empty_repository(refused):
                    raise
                nodes = []
            head = nodes[0] if nodes and isinstance(nodes[0], dict) else {}
            return {"revision": str(head.get("sha") or "")}
        rows = query["rows"]
        params: dict[str, Any] = {**BATCH_ORDER, "per_page": rows}
        if shape == BATCH_PROPOSALS_OPEN:
            # This listing takes no author filter: the broker compares the author.
            nodes = api("GET", f"repos/{repo}/pulls", params={**params, "state": "open"}) or []
            return batch_answer(shape, [translate.proposal(node) for node in nodes], rows)
        if shape == BATCH_ISSUES_UPDATED:
            params.update({"state": "all", "since": query["since"]})
        else:
            params.update({"state": "open", "labels": query["label"]})
        nodes = api("GET", f"repos/{repo}/issues", params=params) or []
        # The issue listing carries pull requests too. `complete` is judged on
        # what GitHub sent, as `listing` judges `truncated`.
        issues = [translate.issue(node) for node in nodes if "pull_request" not in node]
        return batch_answer(shape, issues, rows, returned=len(nodes))

    def proposal_tally(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        query = self._author_query(repo, payload)
        tally: dict[str, Any] = {}
        # The states are separate searches, not one snapshot; the unqualified
        # query's count is the one number the sweep sums the states to, and
        # `open` is derived from it rather than searched.
        for state, qualifier in {**TALLY_QUALIFIERS, TALLY_TOTAL: ""}.items():
            found = api("GET", SEARCH_PATH, params={"q": f"{query} {qualifier}".strip(), "per_page": 1}) or {}
            total = found.get("total_count")
            if not isinstance(total, int) or isinstance(total, bool):
                raise WorkspaceError(
                    "GitHub's search answered with no count", status=TALLY_FAILED_STATUS, code=TALLY_FAILED_CODE
                )
            if found.get(INCOMPLETE_RESULTS) is True:
                raise WorkspaceError(
                    "GitHub's search timed out and its count is incomplete",
                    status=TALLY_FAILED_STATUS,
                    code=TALLY_FAILED_CODE,
                )
            tally[state] = total
        return tally_with_open(tally)

    def proposal_reviews(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        # The reviews `proposal-view` reads, without its bodiless-review drop:
        # a plain approval is the review a count most needs. Truncated on the
        # rows GitHub sent, as there: a pending review it drops is still a row.
        number = validate_number(payload.get("number"))
        limit = validate_comment_limit(payload.get("limit"))
        nodes, truncated = self._conversation_pages(
            api, f"repos/{repo}/pulls/{number}/reviews", limit
        )
        reviews = [item for item in (translate.review(node) for node in nodes) if item]
        return {"reviews": reviews, "count": len(reviews), "truncated": truncated}

    def proposal_closer(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        # The last `closed` event: a proposal closed, reopened and closed
        # again was closed by whoever closed it last.
        number = validate_number(payload.get("number"))
        events, _ = self._conversation_pages(
            api, f"repos/{repo}/issues/{number}/events", MAX_CONVERSATION_SIZE
        )
        closes = [event for event in events if event.get("event") == CLOSED_EVENT]
        return translate.closer(closes[-1] if closes else None)

    def proposal_acknowledge(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        # Best-effort by contract: a courtesy so the reviewer sees something
        # inside the tick. A review summary has no reaction endpoint, which is
        # `False` rather than an error.
        #
        # Validated although nothing here reads it: the reaction endpoint is
        # keyed on the comment alone, but `number` is in the verb's request
        # shape for the forges whose award-emoji route needs the proposal too.
        # A request every forge accepts and one forge refuses is the parity the
        # shared validators exist to hold, so it is checked where it is not
        # used.
        validate_number(payload.get("number"), "number")
        comment = payload.get("comment") or {}
        if not isinstance(comment, dict):
            raise WorkspaceError("comment must be the {id, kind} of a comment")
        kind = str(comment.get("kind") or "")
        ident = validate_number(comment.get("id"), "comment.id")
        if kind == "issue":
            path = f"repos/{repo}/issues/comments/{ident}/reactions"
        elif kind == "review_comment":
            path = f"repos/{repo}/pulls/comments/{ident}/reactions"
        else:
            return {"acknowledged": False}
        api("POST", path, body={"content": "eyes"})
        return {"acknowledged": True}

    # -- issues -------------------------------------------------------------

    def issue_create(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        body: dict[str, Any] = {
            "title": validate_text(payload.get("title"), "title").strip(),
            "body": validate_text(payload.get("body"), "body", required=False),
        }
        labels = validate_labels(payload.get("labels"))
        if labels:
            body["labels"] = labels
        node = api("POST", f"repos/{repo}/issues", body=body)
        return {"issue": translate.issue(node)}

    def issue_list(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        limit = validate_limit(payload.get("limit"))
        params: dict[str, Any] = {
            "state": validate_state(payload.get("state")),
            "per_page": limit,
        }
        labels = validate_labels(payload.get("labels"))
        if labels:
            params["labels"] = ",".join(labels)
        # The negative half of the same filter. Asked of the forge rather than
        # applied to the answer here, because a page is not the repository: a
        # caller asking for "open issues nobody has claimed" on a repository
        # with a hundred claimed ones gets a full page of exclusions and an
        # empty result, which reads as a quiet repository. Every poller that
        # watches a queue by label needs this shape of question.
        excluded = validate_labels(payload.get("excludeLabels"))
        query = validate_text(payload.get("query"), "query", required=False).strip()
        if query or excluded:
            issues, truncated = self._issue_search(
                api, repo, params["state"], labels, excluded, query, limit
            )
        elif payload.get(ONE_PAGE_FIELD) is True:
            # One request. A full page may hide issues behind the pull requests
            # in it, so it is reported truncated and the caller asks again.
            nodes = api("GET", f"repos/{repo}/issues", params=params) or []
            issues = [node for node in nodes if "pull_request" not in node]
            truncated = len(nodes) >= limit
        else:
            issues, truncated, starved_by_proposals = self._issue_pages(api, repo, params, limit)
            can_search_labels = not any(
                ch in name for name in labels for ch in SEARCH_UNQUOTABLE_LABEL_CHARS
            )
            if starved_by_proposals and can_search_labels:
                # `/repos/{repo}/issues` mixes pull requests in newest-first order;
                # once MAX_ISSUE_PAGES pages fill with PRs, an older open issue
                # (such as a long-lived audit ledger) disappears behind them. Fall
                # back to the Search API's `is:issue` filter, keeping any freshly
                # created issues `/issues` already proved exist ahead of search
                # results so search-index lag never hides a brand-new issue.
                search_issues, search_truncated = self._issue_search(
                    api, repo, params["state"], labels, excluded, query, limit
                )
                seen_numbers = {
                    num for node in issues if (num := _item_number(node)) is not None
                }
                merged = list(issues)
                for node in search_issues:
                    num = _item_number(node)
                    if num is not None and num in seen_numbers:
                        continue
                    if num is not None:
                        seen_numbers.add(num)
                    merged.append(node)
                issues = merged
                truncated = search_truncated or len(issues) > limit
        kept = [translate.issue(node) for node in issues[:limit]]
        return {"issues": kept, "count": len(kept), "truncated": truncated}

    @staticmethod
    def _issue_search(
        api: Callable,
        repo: str,
        state: str,
        labels: list[str],
        excluded: list[str],
        query: str,
        limit: int,
    ) -> tuple[list[dict], bool]:
        """List issues via GitHub's Search API (`is:issue`), newest first."""
        terms = ([query] if query else []) + [f"repo:{repo}", ISSUE_TYPE_QUALIFIER]
        if state != ISSUE_STATE_ALL:
            terms.append(f"is:{state}")
        terms += [f'label:"{name}"' for name in labels]
        terms += [f'-label:"{name}"' for name in excluded]
        found = api(
            "GET",
            SEARCH_PATH,
            params={
                "q": " ".join(terms),
                "per_page": limit,
                "sort": ISSUE_SEARCH_SORT,
                "order": ISSUE_SEARCH_ORDER,
            },
        )
        body = found if isinstance(found, dict) else {}
        nodes = body.get("items") or []
        issues = [node for node in nodes if "pull_request" not in node]
        total = body.get(TOTAL_COUNT_KEY)
        has_more_total = (
            isinstance(total, int) and not isinstance(total, bool) and total > len(nodes)
        )
        truncated = (
            len(nodes) >= limit
            or body.get(INCOMPLETE_RESULTS) is True
            or has_more_total
        )
        return issues, truncated

    @staticmethod
    def _issue_pages(
        api: Callable, repo: str, params: dict[str, Any], limit: int
    ) -> tuple[list[dict], bool, bool]:
        """Up to `limit` issues from `/issues`, whether more remain, and whether PRs starved the walk.

        GitHub's issues endpoint returns pull requests too -- a PR *is* an
        issue there. Nowhere else models it that way, and a caller that asked
        for issues and got proposals mixed in would have to know that. The
        `pull_request` key is how they are told apart, and it is applied after
        the page is fetched, so a label proposals share can fill a whole page
        with nothing to return. Reading that page as the answer is how a caller
        concludes an issue it is looking for does not exist, so this reads on
        until it has `limit` issues or the forge runs out, within a bound. The
        pages are full-sized whatever `limit` is, so that bound reaches as far
        for a caller asking for five as for one asking for a hundred.

        Truncated when the last page read was full (the forge may hold more)
        or more than `limit` issues survived. A short last page means the forge
        ran out, so `limit` issues read there is the whole answer.
        """
        issues: list[dict] = []
        query = {**params, "per_page": MAX_PAGE_SIZE}
        full = False
        saw_proposals = False
        for page in range(1, MAX_ISSUE_PAGES + 1):
            nodes = api("GET", f"repos/{repo}/issues", params={**query, "page": page}) or []
            for node in nodes:
                if "pull_request" in node:
                    saw_proposals = True
                else:
                    issues.append(node)
            full = len(nodes) >= MAX_PAGE_SIZE
            if len(issues) >= limit or not full:
                break
        starved = len(issues) < limit and full and saw_proposals
        return issues, full or len(issues) > limit, starved

    def issue_view(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        node = api("GET", f"repos/{repo}/issues/{number}")
        if "pull_request" in node:
            raise WorkspaceError(
                f"#{number} is a {self.proposal_noun}, not an issue; "
                "read it with `proposal view`"
            )
        result: dict[str, Any] = {"issue": translate.issue(node)}
        if payload.get("comments"):
            comments, truncated = self._comments(api, repo, number, payload)
            result["comments"] = comments
            result["commentCount"] = len(comments)
            result["commentsTruncated"] = truncated
        return result

    def issue_comment(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        node = api(
            "POST",
            f"repos/{repo}/issues/{number}/comments",
            body={"body": validate_text(payload.get("body"), "body")},
        )
        return {"comment": translate.comment(node, "issue")}

    def issue_update(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        self._label_changes(payload)
        body: dict[str, Any] = {}
        if payload.get("title") is not None:
            body["title"] = validate_text(payload.get("title"), "title").strip()
        if payload.get("body") is not None:
            body["body"] = validate_text(payload.get("body"), "body", required=False)
        # Labels first, then the PATCH: the answer is the issue as it now
        # stands, and a read taken before the labels landed would report them
        # missing -- seen live on the first run of this verb.
        self._labels(api, repo, number, payload)
        node = api("PATCH", f"repos/{repo}/issues/{number}", body=body)
        return {"issue": translate.issue(node)}

    def issue_close(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        reason = validate_text(payload.get("reason"), "reason", required=False).strip()
        body: dict[str, Any] = {"state": "closed"}
        if reason:
            if reason not in ("completed", "not-planned"):
                raise WorkspaceError("reason must be one of completed, not-planned")
            body["state_reason"] = reason.replace("-", "_")
        node = api("PATCH", f"repos/{repo}/issues/{number}", body=body)
        return {"issue": translate.issue(node)}

    # -- labels -------------------------------------------------------------

    def label_ensure(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        # Read, then create or update. Creating first and reading the 422 back
        # would work on GitHub and nowhere else; a read that 404s is the
        # portable spelling of "does not exist yet".
        name = validate_labels([payload.get("name")])[0]
        body: dict[str, Any] = {"name": name}
        color = validate_text(payload.get("color"), "color", required=False).strip().lstrip("#")
        if color:
            body["color"] = color
        description = validate_text(payload.get("description"), "description", required=False)
        if description:
            body["description"] = description
        quoted = quote(name, safe="")
        try:
            existing = api("GET", f"repos/{repo}/labels/{quoted}")
        except WorkspaceError as exc:
            if exc.status != 404:
                raise
            node = api("POST", f"repos/{repo}/labels", body=body)
        else:
            # Write only a change. A caller ensures the same labels on every
            # run, and a PATCH that changes nothing is still a label write,
            # after which GitHub's label-filtered issue list can leave out an
            # issue that carries the label for a short time.
            if _label_unchanged(existing, body):
                node = existing
            else:
                node = api("PATCH", f"repos/{repo}/labels/{quoted}", body=body)
        return {"label": translate.label(node)}

    def commit_status_set(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        revision = validate_revision(payload.get("revision"), "revision")
        state = validate_status_state(payload.get("state"))
        context = validate_status_context(payload.get("context"))
        description = validate_text(payload.get("description"), "description", required=False)[
            :MAX_STATUS_DESCRIPTION
        ]
        api(
            "POST",
            f"repos/{repo}/statuses/{revision}",
            body={"state": state, "context": context, "description": description},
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
        """From the combined status, which holds each context's newest status once."""
        revision = validate_revision(payload.get("revision"), "revision")
        context = validate_status_context(payload.get("context"))
        for page in range(1, MAX_STATUS_ROWS // MAX_PAGE_SIZE + 1):
            answer = api(
                "GET",
                f"repos/{repo}/commits/{revision}/status",
                params={"per_page": MAX_PAGE_SIZE, "page": page},
            )
            rows = combined_status_rows(self.name, revision, answer)
            for node in rows:
                if isinstance(node, dict) and node.get("context") == context:
                    return commit_status_answer(
                        revision, context, node.get("state"), STATUS_STATES, node.get("description")
                    )
            # Counted as the forge sent them: a row dropped here is still a row of a full page.
            if len(rows) < MAX_PAGE_SIZE:
                return {"status": None}
        raise commit_status_unread(self.name, revision)

    def branch_protection(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """Read branch protection, active rulesets, and repository auto-merge setting."""
        branch = validate_branch(payload.get("branch"), "branch")
        quoted = quote(branch, safe="")

        allow_auto_merge: bool | None = None
        try:
            repo_node = api("GET", f"repos/{repo}")
            if isinstance(repo_node, dict) and isinstance(repo_node.get("allow_auto_merge"), bool):
                allow_auto_merge = repo_node["allow_auto_merge"]
        except WorkspaceError as exc:
            if exc.status not in (HTTP_FORBIDDEN, HTTP_NOT_FOUND):
                raise

        branch_protected: bool | None = None
        try:
            branch_node = api("GET", f"repos/{repo}/branches/{quoted}")
            if isinstance(branch_node, dict) and isinstance(branch_node.get("protected"), bool):
                branch_protected = branch_node["protected"]
        except WorkspaceError as exc:
            if exc.status not in (HTTP_FORBIDDEN, HTTP_NOT_FOUND):
                raise

        required_approvals = 0
        require_code_owners = False
        has_bypass_actors = False
        protection_status = PROTECTION_STATUS_NONE
        protection_reason = ""
        if branch_protected is not False:
            try:
                prot = api("GET", f"repos/{repo}/branches/{quoted}/protection")
                protection_status = PROTECTION_STATUS_OK
                reviews = prot.get("required_pull_request_reviews") if isinstance(prot, dict) else None
                if isinstance(reviews, dict):
                    count = reviews.get("required_approving_review_count")
                    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                        required_approvals = count
                    require_code_owners = bool(reviews.get("require_code_owner_reviews"))
                    bypass = reviews.get("bypass_pull_request_allowances")
                    if isinstance(bypass, dict) and any(bool(bypass.get(key)) for key in BYPASS_ALLOWANCE_KEYS):
                        has_bypass_actors = True
            except WorkspaceError as exc:
                detail = f"{exc} {exc.fields.get('detail', '')}".lower()
                if exc.status == HTTP_NOT_FOUND and BRANCH_NOT_PROTECTED_MARKER in detail:
                    protection_status = PROTECTION_STATUS_NONE
                elif exc.status in (HTTP_FORBIDDEN, HTTP_NOT_FOUND):
                    protection_status = PROTECTION_STATUS_UNREADABLE
                    protection_reason = f"HTTP {exc.status}"
                else:
                    raise

        rulesets_status = PROTECTION_STATUS_NONE
        rulesets_reason = ""
        ruleset_ids: list[int] = []
        try:
            rules = api("GET", f"repos/{repo}/rules/branches/{quoted}")
            if isinstance(rules, list) and rules:
                rulesets_status = PROTECTION_STATUS_OK
                for rule in rules:
                    if not isinstance(rule, dict) or rule.get("type") != RULESET_PR_RULE_TYPE:
                        continue
                    params = rule.get("parameters")
                    if isinstance(params, dict):
                        count = params.get("required_approving_review_count")
                        if isinstance(count, int) and not isinstance(count, bool) and count > required_approvals:
                            required_approvals = count
                        if params.get("require_code_owner_review"):
                            require_code_owners = True
                    ruleset_id = rule.get("ruleset_id")
                    if (
                        isinstance(ruleset_id, int)
                        and not isinstance(ruleset_id, bool)
                        and ruleset_id not in ruleset_ids
                        and len(ruleset_ids) < MAX_RULESET_LOOKUPS
                    ):
                        ruleset_ids.append(ruleset_id)
        except WorkspaceError as exc:
            if exc.status in (HTTP_FORBIDDEN, HTTP_NOT_FOUND):
                rulesets_status = PROTECTION_STATUS_UNREADABLE
                rulesets_reason = f"HTTP {exc.status}"
            else:
                raise

        if ruleset_ids and not has_bypass_actors:
            for ruleset_id in ruleset_ids:
                try:
                    ruleset = api("GET", f"repos/{repo}/rulesets/{ruleset_id}")
                except WorkspaceError as exc:
                    if exc.status in (HTTP_FORBIDDEN, HTTP_NOT_FOUND):
                        continue
                    raise
                if isinstance(ruleset, dict) and ruleset.get("bypass_actors"):
                    has_bypass_actors = True
                    break

        return {
            "branch": branch,
            "allowAutoMerge": allow_auto_merge,
            "protection": {
                "status": protection_status,
                "reason": protection_reason,
                "requiredApprovals": required_approvals,
                "requireCodeOwners": require_code_owners,
                "hasBypassActors": has_bypass_actors,
                "rulesetsStatus": rulesets_status,
                "rulesetsReason": rulesets_reason,
            },
        }

    # -- the reads of the proposal rule of an unattended write -------------------
    #
    # Not verbs: no route serves them (see `Forge.branch_proposals`). Each read
    # is strict. An answer that is not in the expected form raises
    # `ProposalStateUnread`, and no state has a default. A forge call that
    # fails is not caught: its error passes with the status of the forge. The
    # read of the repository before the list of a branch keeps its own two
    # errors (`_require_the_named_repository`).

    def branch_proposals(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """The proposals of `repo` whose head is `payload["branch"]`.

        `proposals`: each open pull request and each closed one that is not
        merged, as `number` and `state`, oldest first. One list with each
        state is read to its end. The head filter carries the owner of this
        repository, as in `proposal_list`: a pull request from a fork of
        another owner is not asked for, and a row of a fork of the same owner
        raises. A branch name in the `refs/heads/` form is read as its short
        name. On the transport that follows a redirect, the repository is
        read before the list, as in `proposal_list`: a forge that answers for
        another name raises `RepositoryNameDiffers`, and no list is read.
        """
        # The short name is validated again: `refs/heads/` alone leaves none.
        branch = validate_branch(short_branch(validate_branch(payload.get("branch"), "branch")), "branch")
        # Behind the check of the branch, so that a request of another form
        # is refused before a call is made.
        if self.transport == TRANSPORT_THAT_FOLLOWS_A_REDIRECT:
            self._require_the_named_repository(api, repo)
        owner = repo.split("/")[0]
        proposals: list[dict[str, Any]] = []
        numbers: set[int] = set()
        for node in self._branch_proposal_rows(api, repo, f"{owner}:{branch}"):
            proposal = translate.strict_branch_proposal(node, branch, repo)
            # A number that comes two times: the pages are not one list.
            if proposal["number"] in numbers:
                raise ProposalStateUnread(self.name, UNREAD_BRANCH_PROPOSALS_CUT)
            numbers.add(proposal["number"])
            if proposal["state"] != translate.STRICT_STATE_MERGED:
                proposals.append(proposal)
        return {"proposals": proposals}

    def _branch_proposal_rows(self, api: Callable, repo: str, head: str) -> list:
        """Each row of the pull request list of one head, read to its end.

        It raises for a page that is no list: an empty answer is not an empty
        list. It raises for a list that is cut: its rows reach
        `MAX_CONVERSATION_SIZE` and no page was short, so GitHub can hold more.
        The limit counts the merged rows too.
        """
        rows: list = []
        page = 1
        while True:
            batch = api(
                "GET",
                f"repos/{repo}/pulls",
                params={**BRANCH_PROPOSALS_QUERY, "head": head, "per_page": MAX_PAGE_SIZE, "page": page},
            )
            if not isinstance(batch, list):
                raise ProposalStateUnread(self.name, UNREAD_BRANCH_PROPOSALS)
            rows += batch
            if len(batch) < MAX_PAGE_SIZE:
                return rows
            if len(rows) >= MAX_CONVERSATION_SIZE:
                raise ProposalStateUnread(self.name, UNREAD_BRANCH_PROPOSALS_CUT)
            page += 1

    def proposal_armed_states(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        """Four states of proposal `payload["number"]`, each read from GitHub.

        The pull request gives its labels and its auto-merge request. Its
        reviews give `approvingReview`. The read of the merge queue comes
        last, behind the three other reads. On a GitHub Enterprise Server
        host that read is not built, so there this method raises on each
        call.
        """
        number = validate_number(payload.get("number"))
        node = api("GET", f"repos/{repo}/pulls/{number}")
        # The answer must be the pull request that was asked for. A boolean is
        # an `int` to Python, so the type is compared exactly.
        found = node.get("number") if isinstance(node, dict) else None
        if type(found) is not int or found != number:
            raise ProposalStateUnread(self.name, UNREAD_PROPOSAL)
        labels = translate.strict_label_names(node)
        auto_merge = translate.strict_auto_merge(node)
        approving_review = self._approving_review(api, repo, number)
        return {
            "labels": labels,
            "approvingReview": approving_review,
            "autoMerge": auto_merge,
            "mergeQueue": self._merge_queue(api, repo, number),
        }

    def _approving_review(self, api: Callable, repo: str, number: int) -> bool:
        """Whether one review of the full list of a pull request is an approval.

        Each page and each review is read strictly, also behind an approval.
        It raises for a page that is no list, and for a list with more than
        `MAX_CONVERSATION_SIZE` reviews. The head that a review was made on is
        not compared: an approval of an older head counts.
        """
        reviews: list = []
        page = 1
        while True:
            batch = api(
                "GET",
                f"repos/{repo}/pulls/{number}/reviews",
                params={"per_page": MAX_PAGE_SIZE, "page": page},
            )
            if not isinstance(batch, list):
                raise ProposalStateUnread(self.name, UNREAD_REVIEWS)
            reviews += batch
            if len(reviews) > MAX_CONVERSATION_SIZE:
                raise ProposalStateUnread(self.name, UNREAD_REVIEWS_CUT)
            if len(batch) < MAX_PAGE_SIZE:
                break
            page += 1
        # A list first, and `any` behind it: `any` over the reviews themselves
        # would stop at the first approval and leave the rest not read.
        approvals = [translate.strict_review_approves(node) for node in reviews]
        return any(approvals)

    def _merge_queue(self, api: Callable, repo: str, number: int) -> bool:
        """Whether a pull request is in GitHub's merge queue.

        One GraphQL query with a fixed text, `MERGE_QUEUE_QUERY`: the one
        GraphQL call that this adapter makes through `api`. It is a POST to
        the route `graphql`,
        and it changes nothing on GitHub. The answer is read strictly
        (`translate.strict_merge_queue`). On a GitHub Enterprise Server host
        the read is not built: it raises and makes no call. No state is a
        constant, so that is no plain "no".
        """
        if self.transport != MERGE_QUEUE_TRANSPORT:
            raise ProposalStateUnread(self.name, UNREAD_MERGE_QUEUE)
        owner, name = repo.split("/", 1)
        # The path is a literal: the conformance row that reads each write
        # call of the adapters reads a fixed path here. It is `GRAPHQL_ROUTE`.
        answer = api(
            "POST",
            "graphql",
            body={"query": MERGE_QUEUE_QUERY, "variables": {"owner": owner, "name": name, "number": number}},
        )
        return translate.strict_merge_queue(answer, number)
