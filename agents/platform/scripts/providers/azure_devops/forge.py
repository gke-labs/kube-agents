#!/usr/bin/env python3
"""Azure DevOps Repos: which calls to make, and nothing about how they are made.

One class serves dev.azure.com (Azure DevOps Services) and self-hosted Azure
DevOps Server instances: the registry builds one instance per configured host.
The transport is the broker's in-process HTTP client; the credential is a
static pre-minted Microsoft Entra bearer token stored in a Secret, presented
as `Authorization: Bearer` to the API and to git via `StaticFileCredential`. `allowed_paths` narrows the token to the organizations
(`<org>`) or projects (`<org>/<project>`) this install acts on before the token
is spent. A second, read-only token in the same Secret (`read-token`), when
present, is used for context repository clones (`read_credential`).

What Azure DevOps does differently from the shapes every caller expects, and
where it is absorbed:

- three-level repository paths (`<org>/<project>/<repo>`) with `/_git/` in
  clone and web URLs (`https://<host>/<org>/<project>/_git/<repo>`);
- no issue tracker verbs: the six `issue-*` verbs are omitted so fleet-audit
  ledgers route to the install's report store (`STORE_LEDGER`);
- no broker-managed labels and no comment reactions: `labels = False` and
  `acknowledges = False`;
- REST endpoints are versioned with `api-version=7.1` query parameters;
- `status` uses `active`, `completed`, and `abandoned` rather than `open`,
  `merged`, and `closed`.
"""

from __future__ import annotations

import difflib
import hashlib
import re
from typing import Any, Callable, Iterable, Mapping

import difflib
import hashlib
import repo_ref

from ..base import (
    BATCH_HEAD_REVISION,
    BATCH_PROPOSALS_OPEN,
    Forge,
    MAX_STATUS_ROWS,
    STATUS_FAILURE,
    STATUS_PENDING,
    STATUS_SUCCESS,
    WorkspaceError,
    batch_answer,
    commit_status_answer,
    commit_status_unread,
    listing,
    newest_update_first,
)
from ..credentials import BEARER_GIT_USERNAME, Credential, NoCredential, StaticFileCredential
from ..validate import (
    MAX_CONVERSATION_SIZE,
    MAX_STATUS_DESCRIPTION,
    repo_segments,
    validate_branch,
    validate_comment_limit,
    validate_limit,
    validate_number,
    validate_page,
    validate_revision,
    validate_state,
    validate_status_context,
    validate_status_state,
    validate_text,
)
from . import translate
from .errors import ERROR_OVERRIDES, GIT_REFUSED

#: Default Azure DevOps Services host.
HOST = repo_ref.AZURE_DEVOPS_CANONICAL_HOST

#: REST API version sent on Git endpoints.
API_VERSION = "7.1"

#: REST API version sent on the connectionData identity endpoint.
CONNECTION_DATA_API_VERSION = "7.1-preview"

#: URL layout segment inserted between `<org>/<project>` and `<repo>`.
GIT_PATH_SEGMENT = "_git"

#: Segment counts for repository parsing.
CANONICAL_PATH_DEPTH = 3
CONTRACT_TWO_SEGMENT_DEPTH = 2
MAX_ALLOWED_PREFIX_DEPTH = 2

#: HTTP authorization header and format.
TOKEN_HEADER = "Authorization"
TOKEN_FORMAT = "Bearer {token}"

#: Maximum rows requested per page from Azure DevOps Git listings.
PAGE_SIZE = 100

#: Azure DevOps thread status for an active comment thread and text comment type.
THREAD_STATUS_ACTIVE = 1
COMMENT_TYPE_TEXT = 1

#: Genre stamped on commit statuses written by this broker.
STATUS_GENRE = "kube-agents"

#: Azure DevOps commit status states mapped to broker states.
STATUS_STATES = {
    "succeeded": STATUS_SUCCESS,
    "pending": STATUS_PENDING,
    "failed": STATUS_FAILURE,
    "error": STATUS_FAILURE,
    "notApplicable": STATUS_FAILURE,
}

#: Broker commit status states mapped to Azure DevOps status states.
BROKER_TO_ADO_STATUS = {
    STATUS_SUCCESS: "succeeded",
    STATUS_PENDING: "pending",
    STATUS_FAILURE: "failed",
}

#: Neutral proposal tally buckets mapped to Azure DevOps PR statuses.
TALLY_STATUSES = {
    "open": "active",
    "merged": "completed",
    "closed": "abandoned",
}

#: HTTP statuses that indicate connectionData cannot identify this token.
IDENTITY_REFUSED_STATUSES = frozenset({401, 403})

#: HTTP status for disallowed repository outside allowedPaths.
HTTP_FORBIDDEN = 403

#: HTTP status for a file path absent at a commit when building a diff.
HTTP_NOT_FOUND = 404

#: HTTP status for a forge listing that exceeds the broker's read ceiling.
HTTP_BAD_GATEWAY = 502

#: Sentinel path used in unified diff headers for added or deleted files.
DIFF_NULL_PATH = "/dev/null"

#: Unified diff generation limits and markers.
DIFF_CONTEXT_LINES = 3
DIFF_MAX_FILES = 100
DIFF_MAX_CHARS = 256 * 1024
DIFF_REGULAR_FILE_MODE = "100644"
DIFF_ZERO_BLOB_ID = "0000000"
DIFF_NO_NEWLINE_MARKER = r"\ No newline at end of file"
DIFF_RAW_MEDIA_TYPE = "text/plain"
DIFF_BINARY_SENTINEL = "\x00"
DIFF_VERSION_TYPE_COMMIT = "commit"
DIFF_COMMON_COMMIT_TRUE = "true"

#: Azure DevOps `diffs/commits` change types handled when formatting diff headers.
CHANGE_TYPE_ADD = "add"
CHANGE_TYPE_DELETE = "delete"
CHANGE_TYPE_RENAME = "rename"
CHANGE_TYPE_EDIT = "edit"

#: Pattern for a safe author identifier (email, login, or GUID) in query params.
_AUTHOR_RE = re.compile(r"[A-Za-z0-9._@+-]{1,255}")

#: Pattern for an Azure DevOps user GUID accepted by `searchCriteria.creatorId`.
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _git_blob_id(text: str) -> str:
    """The SHA-1 git object id of `text` stored as a blob."""
    data = text.encode("utf-8")
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _split_lines_lf(text: str) -> list[str]:
    """Split `text` on `\\n` only, keeping each line's trailing `\\n`."""
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _unified_hunks(old_text: str, new_text: str, from_path: str, to_path: str) -> list[str]:
    """Build unified diff header (`---`/`+++`) and `@@` hunk lines."""
    raw = difflib.unified_diff(
        _split_lines_lf(old_text),
        _split_lines_lf(new_text),
        fromfile=from_path,
        tofile=to_path,
        n=DIFF_CONTEXT_LINES,
    )
    out: list[str] = []
    for line in raw:
        if line.endswith("\n"):
            out.append(line[:-1])
        else:
            out.append(line)
            out.append(DIFF_NO_NEWLINE_MARKER)
    return out


def _change_types(raw: Any) -> frozenset[str]:
    """Parse an Azure DevOps `changeType` flag string (e.g. `'add, edit'`)."""
    text = str(raw or CHANGE_TYPE_EDIT)
    return frozenset(part.strip().lower() for part in text.split(",") if part.strip())


def _past_the_ceiling() -> WorkspaceError:
    """The refusal for a listing whose rows exceed the broker's read ceiling."""
    return WorkspaceError(
        f"Azure DevOps holds more than {MAX_CONVERSATION_SIZE} pull requests in this "
        "listing; the broker refuses rather than returning a short count",
        status=HTTP_BAD_GATEWAY,
        code="FORGE_CALL_FAILED",
    )


def _matches_author(row: dict[str, Any], author: str) -> bool:
    """Whether a pull request row's `createdBy` matches `author` (UPN or GUID)."""
    want = author.casefold()
    created_by = row.get("createdBy")
    if translate.actor(created_by).casefold() == want:
        return True
    if isinstance(created_by, dict):
        return str(created_by.get("id") or "").strip().casefold() == want
    return False


def _reading_author(value: Any) -> str:
    """Validate an author filter value before passing it as a query parameter."""
    if not isinstance(value, str) or not _AUTHOR_RE.fullmatch(value.strip()):
        raise WorkspaceError("author is not an acceptable account name")
    return value.strip()


def _allowed_prefix(path: str, host: str) -> str:
    """One `allowedPaths` entry: `<org>` or `<org>/<project>`."""
    if any(character.isspace() for character in path):
        raise ValueError(f"allowedPaths entry {path!r} for {host} contains whitespace")
    trimmed = path.strip("/")
    if not trimmed:
        raise ValueError(
            f"an allowedPaths entry for {host} names no organization or project ({path!r}); "
            "write <org> or <org>/<project>, or [] on its own for every project the token reaches"
        )
    try:
        segments = repo_segments(trimmed, (host,))
    except repo_ref.RepoRefError as error:
        raise ValueError(
            f"allowedPaths entry {trimmed!r} for {host} is not an organization or project path"
        ) from error
    if not (1 <= len(segments) <= MAX_ALLOWED_PREFIX_DEPTH):
        raise ValueError(
            f"allowedPaths entry {trimmed!r} for {host} must be <org> or <org>/<project>"
        )
    if segments[0].casefold() == host:
        raise ValueError(
            f"allowedPaths entry {path!r} names the host {host}, not an organization on it"
        )
    if any(seg.casefold() == GIT_PATH_SEGMENT for seg in segments):
        raise ValueError(
            f"allowedPaths entry {path!r} for {host} contains reserved segment {GIT_PATH_SEGMENT!r}"
        )
    return "/".join(segments).casefold()


def _split_repo(repo: str) -> tuple[str, str, str]:
    """Split a validated repository path into `(org, project, name)`.

    Three-segment `<org>/<project>/<repo>` is the canonical form. Two-segment
    `<org>/<project>` (as passed directly by shared contract tests) expands to
    `<org>/<project>/<project>`, matching Azure DevOps's default repository
    convention.
    """
    parts = [part for part in repo.strip("/").split("/") if part]
    if len(parts) == CANONICAL_PATH_DEPTH:
        return parts[0], parts[1], parts[2]
    if len(parts) == CONTRACT_TWO_SEGMENT_DEPTH:
        return parts[0], parts[1], parts[1]
    raise WorkspaceError(
        f"{repo!r} is not a valid Azure DevOps repository; expected organization/project/repository"
    )


class AzureDevOpsForge(Forge):
    name = "azure-devops"
    proposal_noun = "pull request"
    verbs = (
        "proposal-create",
        "proposal-list",
        "proposal-view",
        "proposal-comment",
        "proposal-update",
        "proposal-close",
        "proposal-commits",
    )
    transport = "http"
    error_overrides = ERROR_OVERRIDES
    git_refused = GIT_REFUSED
    acknowledges = False
    labels = False
    commit_statuses = True
    identity_required = True
    proposal_updated_tracks_activity = False
    codeowners_paths = ("CODEOWNERS", ".azuredevops/CODEOWNERS")
    default_hosts = (HOST,)
    unconfigured = (
        "no credential is configured for dev.azure.com: declare an azure-devops forge in "
        "the PlatformAgent's spec.integration.forges, with a credentialsRef naming a "
        "Secret that holds the access token under the key `token`",
    )

    #: How many of a pull request's commits `proposal_commits` reads.
    COMMIT_CAP = 250

    def __init__(
        self,
        host: str,
        token_path: str,
        allowed_paths: Iterable[str] = (),
        read_token_path: str = "",
        ca_file: str = "",
        ca_source: str = "",
        identity: str = "",
    ) -> None:
        super().__init__()
        self.host = host.strip().lower()
        self.hosts = (self.host,)
        self.api_url = f"https://{self.host}"
        self.credential = self._stored(token_path)
        self.read_token_path = read_token_path
        if read_token_path:
            self._stored(read_token_path)
        self.allowed_paths = tuple(_allowed_prefix(path, self.host) for path in allowed_paths)
        self.ca_file = ca_file
        self.ca_source = ca_source
        self.identity = identity.strip()
        if self.identity and not _AUTHOR_RE.fullmatch(self.identity):
            raise ValueError(
                f"the {self.name} forge's identity {self.identity!r} is not a valid account ID "
                "or unique name; write a bare GUID (without braces) or email using letters, "
                "digits and . _ @ + -"
            )
        self._guid_identity = self.identity if _UUID_RE.fullmatch(self.identity) else ""
        self._identity_probed = bool(self.identity)
        self._resolved_creator_ids: dict[str, str] = {}

    def _stored(self, token_path: str) -> StaticFileCredential:
        """A token file, as git and the API are handed it."""
        return StaticFileCredential(
            token_path,
            self.host,
            header=TOKEN_HEADER,
            header_format=TOKEN_FORMAT,
            username=BEARER_GIT_USERNAME,
        )

    @classmethod
    def for_config(cls, config: Mapping[str, Any]) -> Iterable[Forge]:
        """Every configured Azure DevOps Services or Server instance."""
        built = []
        for entry in config.get("forges") or ():
            if entry.get("provider") != cls.name:
                continue
            host = str(entry.get("host") or "").strip().lower()
            if not host:
                raise ValueError(f"an {cls.name} forge entry names no host")
            ca_file = str(entry.get("ca_file") or "")
            if host == HOST and ca_file:
                raise ValueError(
                    f"the {cls.name} forge at {HOST} names a caFile; {HOST} uses the public CAs"
                )
            token_path = str(entry.get("token_path") or "")
            if not token_path:
                raise ValueError(f"the {cls.name} forge at {host} names no tokenPath")
            allowed = entry.get("allowed_paths")
            if allowed is None:
                raise ValueError(
                    f"the {cls.name} forge at {host} names no allowedPaths: list the "
                    "organizations or projects it may reach, or [] for every project"
                )
            built.append(
                cls(
                    host=host,
                    token_path=token_path,
                    allowed_paths=allowed,
                    read_token_path=str(entry.get("read_token_path") or ""),
                    ca_file=ca_file,
                    ca_source=str(entry.get("ca_source") or ""),
                    identity=str(entry.get("identity") or ""),
                )
            )
        return tuple(built)

    def read_credential(self, repo: str) -> Credential:
        """The optional read-only token (`read-token`) for context clones."""
        if not self.read_token_path:
            return NoCredential()
        credential = self._stored(self.read_token_path)
        if not credential.holds_token():
            return NoCredential()
        return credential

    # -- identity -----------------------------------------------------------

    def _ensure_identity(self, api: Callable) -> None:
        """Resolve `self._guid_identity` once before translating actors when `identity` is unset."""
        if self._identity_probed:
            return
        try:
            self.whoami(api)
        except WorkspaceError:
            return
        self._identity_probed = True

    def whoami(self, api: Callable) -> str | None:
        """The login or account ID this token acts as."""
        if self.identity:
            return self.identity
        org = self.allowed_paths[0].split("/")[0] if self.allowed_paths else ""
        path = f"{org}/_apis/connectionData" if org else "_apis/connectionData"
        try:
            answer = api("GET", path, params={"api-version": CONNECTION_DATA_API_VERSION})
        except WorkspaceError as exc:
            if exc.status in IDENTITY_REFUSED_STATUSES:
                self._identity_probed = True
                return ""
            raise
        self._identity_probed = True
        if not isinstance(answer, dict):
            return ""
        user = answer.get("authenticatedUser")
        if not isinstance(user, dict):
            return ""
        user_id = str(user.get("id") or "").strip()
        props = user.get("properties")
        if isinstance(props, dict):
            account = props.get("Account")
            if isinstance(account, dict) and account.get("$value"):
                account_value = str(account["$value"]).strip()
                if account_value:
                    self._guid_identity = ""
                    if _UUID_RE.fullmatch(user_id):
                        self._resolved_creator_ids[account_value.casefold()] = user_id
                    return account_value
        if _UUID_RE.fullmatch(user_id):
            self._guid_identity = user_id
        return user_id

    # -- repository addressing ----------------------------------------------

    def parse(self, url: str) -> str:
        """`organization/project/repository`, stripping `/_git/` from pasted URLs."""
        try:
            ref = repo_ref.parse(url)
            if ref.host and ref.host not in self.hosts:
                raise repo_ref.RepoRefError(url)
            parts: tuple[str, ...] = ref.segments
            if not ref.host and len(parts) > 1 and parts[0].lower() in self.hosts:
                parts = parts[1:]
        except repo_ref.RepoRefError as error:
            raise WorkspaceError(
                f"{url!r} is not a repository on {self.host}; expected organization/project/repository"
            ) from error
        if ref.host != repo_ref.AZURE_DEVOPS_CANONICAL_HOST:
            parts = repo_ref.normalize_azure_devops_git_path(parts)
        if len(parts) != CANONICAL_PATH_DEPTH or any(
            part.casefold() == GIT_PATH_SEGMENT for part in parts
        ):
            raise WorkspaceError(
                f"{url!r} is not a repository on {self.host}; expected organization/project/repository"
            )
        org_lower = parts[0].casefold()
        org_proj_lower = f"{parts[0]}/{parts[1]}".casefold()
        if self.allowed_paths and org_lower not in self.allowed_paths and org_proj_lower not in self.allowed_paths:
            raise WorkspaceError(
                f"{'/'.join(parts)} is outside the organizations or projects this install's "
                f"{self.name} forge is allowed to act on",
                status=HTTP_FORBIDDEN,
                code="REPOSITORY_NOT_ALLOWED",
            )
        return "/".join(parts)

    def clone_url(self, repo: str) -> str:
        org, project, name = _split_repo(repo)
        return f"https://{self.host}/{org}/{project}/{GIT_PATH_SEGMENT}/{name}"

    def file_url(self, repo: str) -> str | None:
        """No single `{ref}` file URL template exists on Azure DevOps.

        Azure DevOps requires a type-discriminated `version=` prefix (`GC` for a
        commit SHA, `GB` for a branch, `GT` for a tag), so a static template
        hard-coding `GC{ref}` breaks branch-name and `HEAD` links. Returning
        `None` omits `fileUrl` from `capabilities` per the `Forge.file_url`
        contract.
        """
        return None

    @staticmethod
    def _repo_api(repo: str) -> str:
        org, project, name = _split_repo(repo)
        return f"{org}/{project}/_apis/git/repositories/{name}"

    def _web_base(self, repo: str) -> str:
        org, project, name = _split_repo(repo)
        return f"https://{self.host}/{org}/{project}/{GIT_PATH_SEGMENT}/{name}"

    def can_write(
        self, api: Callable, repo: str, login: str, bot: bool = False
    ) -> bool | None:
        """Unknown for human accounts; False for empty or automation accounts."""
        if not login or bot:
            return False
        return None

    # -- proposals ----------------------------------------------------------

    def proposal_create(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        self.refuse_labels("proposal-create", payload)
        source = validate_branch(payload.get("source"), "source")
        target = validate_branch(payload.get("target"), "target")
        body: dict[str, Any] = {
            "title": validate_text(payload.get("title"), "title").strip(),
            "description": validate_text(payload.get("body"), "body", required=False),
            "sourceRefName": f"{translate.REFS_HEADS_PREFIX}{source}",
            "targetRefName": f"{translate.REFS_HEADS_PREFIX}{target}",
        }
        if payload.get("draft"):
            body["isDraft"] = True
        node = api(
            "POST",
            f"{self._repo_api(repo)}/pullrequests",
            params={"api-version": API_VERSION},
            body=body,
        )
        self._ensure_identity(api)
        return {
            "proposal": translate.proposal(
                node or {}, repo, self._web_base(repo), identity_guid=self._guid_identity
            )
        }

    def proposal_list(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        self.refuse_labels("proposal-list", payload)
        limit = validate_limit(payload.get("limit"))
        neutral = validate_state(payload.get("state"))
        page = validate_page(payload.get("page"))
        params: dict[str, Any] = {
            "api-version": API_VERSION,
            "searchCriteria.status": "active" if neutral == "open" else "all",
        }
        source = payload.get("source")
        if source is not None:
            params["searchCriteria.sourceRefName"] = (
                f"{translate.REFS_HEADS_PREFIX}{validate_branch(source, 'source')}"
            )
        target = payload.get("target")
        if target is not None:
            params["searchCriteria.targetRefName"] = (
                f"{translate.REFS_HEADS_PREFIX}{validate_branch(target, 'target')}"
            )
        web_base = self._web_base(repo)
        path = f"{self._repo_api(repo)}/pullrequests"
        self._ensure_identity(api)
        if neutral != "closed":
            params["$top"] = limit
            params["$skip"] = (page - 1) * limit
            answer = api("GET", path, params=params) or {}
            rows = [row for row in (answer.get("value") or []) if isinstance(row, dict)]
            items = [
                translate.proposal(row, repo, web_base, identity_guid=self._guid_identity)
                for row in rows[:limit]
            ]
            return listing(items, limit, "proposals", returned=len(rows))
        # Azure DevOps splits closed PRs into `completed` and `abandoned`; page
        # `all` with `$skip` and filter out `active` rows so both outcomes are
        # included and pages past the first 1,000 rows remain reachable.
        start = (page - 1) * limit
        need = start + limit + 1
        scan_limit = start + limit + MAX_CONVERSATION_SIZE
        closed_items: list[dict[str, Any]] = []
        skip = 0
        scanned = 0
        while len(closed_items) < need:
            page_params = {**params, "$top": PAGE_SIZE, "$skip": skip}
            answer = api("GET", path, params=page_params) or {}
            rows = [row for row in (answer.get("value") or []) if isinstance(row, dict)]
            if not rows:
                break
            scanned += len(rows)
            for row in rows:
                item = translate.proposal(row, repo, web_base, identity_guid=self._guid_identity)
                if item["state"] != translate.STATE_OPEN:
                    closed_items.append(item)
            if len(closed_items) >= need:
                break
            if len(rows) < PAGE_SIZE:
                break
            if scanned >= scan_limit:
                raise _past_the_ceiling()
            skip += len(rows)
        chunk = closed_items[start : start + limit]
        more = len(closed_items) > start + limit
        return listing(chunk, limit, "proposals", returned=limit if more else 0)

    def proposal_view(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        base = f"{self._repo_api(repo)}/pullrequests/{number}"
        web_base = self._web_base(repo)
        self._ensure_identity(api)
        node = api("GET", base, params={"api-version": API_VERSION}) or {}
        result: dict[str, Any] = {
            "proposal": translate.proposal(node, repo, web_base, identity_guid=self._guid_identity)
        }
        if payload.get("comments"):
            limit = validate_comment_limit(payload.get("limit"))
            comments, truncated = self._comments(api, f"{base}/threads", limit, web_base, number)
            result["comments"] = comments
            result["commentCount"] = len(comments)
            result["commentsTruncated"] = truncated
        if payload.get("diff"):
            result["diff"] = self._diff(api, repo, node)
        return result

    def _comments(
        self, api: Callable, path: str, limit: int, web_base: str, pr_number: int
    ) -> tuple[list[dict[str, Any]], bool]:
        """Up to `limit` non-system, non-deleted comments across PR threads."""
        answer = api("GET", path, params={"api-version": API_VERSION}) or {}
        threads = [row for row in (answer.get("value") or []) if isinstance(row, dict)]
        kept: list[dict[str, Any]] = []
        for thread in threads:
            if thread.get("isDeleted"):
                continue
            for raw_comment in thread.get("comments") or []:
                if not isinstance(raw_comment, dict) or translate.is_ignored_comment(raw_comment):
                    continue
                kept.append(
                    translate.comment(
                        raw_comment,
                        thread=thread,
                        web_base=web_base,
                        pr_number=pr_number,
                        identity_guid=self._guid_identity,
                    )
                )
        kept.sort(key=lambda item: item["created"])
        return kept[:limit], len(kept) > limit

    def _fetch_item_text(self, api: Callable, repo: str, file_path: str, commit: str) -> str | None:
        """Read a text file at `commit` via the Git Items endpoint, or None if absent or binary."""
        try:
            content = api(
                "GET",
                f"{self._repo_api(repo)}/items",
                params={
                    "api-version": API_VERSION,
                    "path": f"/{file_path}",
                    "versionDescriptor.version": commit,
                    "versionDescriptor.versionType": DIFF_VERSION_TYPE_COMMIT,
                },
                raw=DIFF_RAW_MEDIA_TYPE,
            )
        except WorkspaceError as exc:
            if exc.status == HTTP_NOT_FOUND:
                return None
            raise
        if not isinstance(content, str) or DIFF_BINARY_SENTINEL in content:
            return None
        return content

    def _diff(self, api: Callable, repo: str, node: dict[str, Any]) -> str:
        """Build a unified diff with hunks between target and source commits."""
        base_commit = translate._commit_id(node, "lastMergeTargetCommit")
        target_commit = translate._commit_id(node, "lastMergeSourceCommit")
        if not (base_commit and target_commit):
            return "# Azure DevOps did not name both commits of this pull request, so no diff is shown\n"
        changes: list[dict[str, Any]] = []
        skip = 0
        truncated_note = ""
        common_commit = ""
        while len(changes) < DIFF_MAX_FILES:
            answer = api(
                "GET",
                f"{self._repo_api(repo)}/diffs/commits",
                params={
                    "api-version": API_VERSION,
                    "baseVersion": base_commit,
                    "baseVersionType": DIFF_VERSION_TYPE_COMMIT,
                    "targetVersion": target_commit,
                    "targetVersionType": DIFF_VERSION_TYPE_COMMIT,
                    "diffCommonCommit": DIFF_COMMON_COMMIT_TRUE,
                    "$top": PAGE_SIZE,
                    "$skip": skip,
                },
            ) or {}
            if not common_commit and isinstance(answer, dict):
                reported = str(answer.get("commonCommit") or "").strip()
                if reported:
                    common_commit = reported
            batch = [c for c in (answer.get("changes") or []) if isinstance(c, dict)]
            all_included = answer.get("allChangesIncluded")
            if not batch:
                if all_included is False:
                    truncated_note = "# diff cut short: Azure DevOps did not include all changed files"
                break
            for entry in batch:
                item = entry.get("item") if isinstance(entry.get("item"), dict) else {}
                if item.get("isFolder"):
                    continue
                if len(changes) >= DIFF_MAX_FILES:
                    truncated_note = f"# diff cut short: only the first {DIFF_MAX_FILES} files are shown"
                    break
                changes.append(entry)
            if truncated_note:
                break
            if all_included is True:
                break
            if all_included is not False and len(batch) < PAGE_SIZE:
                break
            skip += len(batch)
            if len(changes) >= DIFF_MAX_FILES:
                truncated_note = f"# diff cut short: only the first {DIFF_MAX_FILES} files are shown"
                break
        if not changes and not truncated_note:
            return ""
        old_commit = common_commit or base_commit
        lines: list[str] = []
        size = 0
        for entry in changes:
            item = entry.get("item") if isinstance(entry.get("item"), dict) else {}
            file_path = str(item.get("path") or "").lstrip("/")
            if not file_path:
                continue
            tokens = _change_types(entry.get("changeType"))
            old_path = str(entry.get("sourceServerItem") or "").lstrip("/")
            is_add = CHANGE_TYPE_ADD in tokens
            is_delete = CHANGE_TYPE_DELETE in tokens and not is_add
            is_rename = CHANGE_TYPE_RENAME in tokens and bool(old_path) and not is_add and not is_delete

            old_text: str | None = "" if is_add else self._fetch_item_text(
                api, repo, old_path if is_rename else file_path, old_commit
            )
            new_text: str | None = "" if is_delete else self._fetch_item_text(
                api, repo, file_path, target_commit
            )
            if old_text is None or new_text is None:
                header_old = old_path if is_rename else file_path
                lines.append(f"diff --git a/{header_old} b/{file_path}")
                lines.append(
                    f"# Azure DevOps did not include the changes to {file_path}: file content unavailable or binary"
                )
                continue

            if is_add:
                block = [
                    f"diff --git a/{file_path} b/{file_path}",
                    f"new file mode {DIFF_REGULAR_FILE_MODE}",
                    f"index {DIFF_ZERO_BLOB_ID}..{_git_blob_id(new_text)}",
                    *_unified_hunks("", new_text, DIFF_NULL_PATH, f"b/{file_path}"),
                ]
            elif is_delete:
                block = [
                    f"diff --git a/{file_path} b/{file_path}",
                    f"deleted file mode {DIFF_REGULAR_FILE_MODE}",
                    f"index {_git_blob_id(old_text)}..{DIFF_ZERO_BLOB_ID}",
                    *_unified_hunks(old_text, "", f"a/{file_path}", DIFF_NULL_PATH),
                ]
            elif is_rename:
                block = [
                    f"diff --git a/{old_path} b/{file_path}",
                    f"rename from {old_path}",
                    f"rename to {file_path}",
                ]
                if old_text != new_text:
                    block.extend(_unified_hunks(old_text, new_text, f"a/{old_path}", f"b/{file_path}"))
            else:
                block = [
                    f"diff --git a/{file_path} b/{file_path}",
                    f"index {_git_blob_id(old_text)}..{_git_blob_id(new_text)} {DIFF_REGULAR_FILE_MODE}",
                    *_unified_hunks(old_text, new_text, f"a/{file_path}", f"b/{file_path}"),
                ]
            lines.extend(block)
            size += sum(len(line) + 1 for line in block)
            if size > DIFF_MAX_CHARS:
                truncated_note = f"# diff cut short: stopped after {size} characters of changes"
                break
        if truncated_note:
            lines.append(truncated_note)
        return "\n".join(lines) + ("\n" if lines else "")

    def proposal_comment(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        text = validate_text(payload.get("body"), "body")
        thread = api(
            "POST",
            f"{self._repo_api(repo)}/pullrequests/{number}/threads",
            params={"api-version": API_VERSION},
            body={
                "comments": [
                    {
                        "parentCommentId": 0,
                        "content": text,
                        "commentType": COMMENT_TYPE_TEXT,
                    }
                ],
                "status": THREAD_STATUS_ACTIVE,
            },
        ) or {}
        comments = thread.get("comments") if isinstance(thread, dict) else None
        first = comments[0] if isinstance(comments, list) and comments and isinstance(comments[0], dict) else {}
        self._ensure_identity(api)
        return {
            "comment": translate.comment(
                first,
                thread=thread,
                web_base=self._web_base(repo),
                pr_number=number,
                identity_guid=self._guid_identity,
            )
        }

    def proposal_update(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        self.refuse_labels("proposal-update", payload)
        number = validate_number(payload.get("number"))
        body: dict[str, Any] = {}
        if payload.get("title") is not None:
            body["title"] = validate_text(payload.get("title"), "title").strip()
        if payload.get("body") is not None:
            body["description"] = validate_text(payload.get("body"), "body", required=False)
        path = f"{self._repo_api(repo)}/pullrequests/{number}"
        web_base = self._web_base(repo)
        self._ensure_identity(api)
        if not body:
            current = api("GET", path, params={"api-version": API_VERSION}) or {}
            return {
                "proposal": translate.proposal(
                    current, repo, web_base, identity_guid=self._guid_identity
                )
            }
        node = api("PATCH", path, params={"api-version": API_VERSION}, body=body) or {}
        return {
            "proposal": translate.proposal(node, repo, web_base, identity_guid=self._guid_identity)
        }

    def proposal_close(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        node = api(
            "PATCH",
            f"{self._repo_api(repo)}/pullrequests/{number}",
            params={"api-version": API_VERSION},
            body={"status": "abandoned"},
        ) or {}
        self._ensure_identity(api)
        return {
            "proposal": translate.proposal(
                node, repo, self._web_base(repo), identity_guid=self._guid_identity
            )
        }

    def proposal_commits(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        limit = validate_limit(payload.get("limit"))
        page = validate_page(payload.get("page"))
        answer = api(
            "GET",
            f"{self._repo_api(repo)}/pullrequests/{number}/commits",
            params={"api-version": API_VERSION, "$top": self.COMMIT_CAP},
        ) or {}
        nodes = [row for row in (answer.get("value") or []) if isinstance(row, dict)]
        web_base = self._web_base(repo)
        commits = [translate.commit(node, web_base) for node in reversed(nodes[: self.COMMIT_CAP])]
        return listing(commits[(page - 1) * limit : page * limit], limit, "commits")

    # -- commit statuses ----------------------------------------------------

    def commit_status_set(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        revision = validate_revision(payload.get("revision"), "revision")
        state = validate_status_state(payload.get("state"))
        context = validate_status_context(payload.get("context"))
        description = validate_text(payload.get("description"), "description", required=False)[
            :MAX_STATUS_DESCRIPTION
        ]
        api(
            "POST",
            f"{self._repo_api(repo)}/commits/{revision}/statuses",
            params={"api-version": API_VERSION},
            body={
                "state": BROKER_TO_ADO_STATUS[state],
                "description": description,
                "context": {"name": context, "genre": STATUS_GENRE},
            },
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
        revision = validate_revision(payload.get("revision"), "revision")
        context = validate_status_context(payload.get("context"))
        rows: list[dict[str, Any]] = []
        skip = 0
        more = False
        while len(rows) < MAX_STATUS_ROWS:
            answer = api(
                "GET",
                f"{self._repo_api(repo)}/commits/{revision}/statuses",
                params={"api-version": API_VERSION, "top": PAGE_SIZE, "skip": skip},
            ) or {}
            batch = [row for row in (answer.get("value") or []) if isinstance(row, dict)]
            rows.extend(batch)
            if len(batch) < PAGE_SIZE:
                break
            skip += len(batch)
            if len(rows) >= MAX_STATUS_ROWS:
                more = True
                break
        ours = [
            row
            for row in rows
            if isinstance(row.get("context"), dict)
            and row["context"].get("name") == context
            and row["context"].get("genre") == STATUS_GENRE
        ]
        if not ours:
            if more:
                raise commit_status_unread(self.name, revision)
            return {"status": None}
        newest = max(ours, key=lambda row: str(row.get("creationDate") or ""))
        return commit_status_answer(
            revision, context, newest.get("state"), STATUS_STATES, newest.get("description")
        )

    # -- the readings sweep's calls -----------------------------------------

    def _creator_id(self, payload: Mapping[str, Any], author: str) -> str | None:
        """User GUID for `searchCriteria.creatorId`, or None if only a UPN/email is known."""
        author_id = payload.get("authorId")
        if isinstance(author_id, str) and _UUID_RE.fullmatch(author_id.strip()):
            return author_id.strip()
        if _UUID_RE.fullmatch(author):
            return author
        return self._resolved_creator_ids.get(author.casefold())

    def _page_all_for_author(
        self, api: Callable, path: str, ado_status: str, author: str
    ) -> list[dict[str, Any]]:
        """Read up to `MAX_CONVERSATION_SIZE` PRs and filter client-side by `author`.

        Refuses with `_past_the_ceiling()` when unread rows remain past the cap
        so neither listings nor tallies silently return a short answer.
        """
        matched: list[dict[str, Any]] = []
        scanned = 0
        skip = 0
        while True:
            answer = api(
                "GET",
                path,
                params={
                    "api-version": API_VERSION,
                    "searchCriteria.status": ado_status,
                    "$top": PAGE_SIZE,
                    "$skip": skip,
                },
            ) or {}
            batch = [row for row in (answer.get("value") or []) if isinstance(row, dict)]
            if not batch:
                break
            scanned += len(batch)
            matched.extend(row for row in batch if _matches_author(row, author))
            if len(batch) < PAGE_SIZE:
                break
            if scanned >= MAX_CONVERSATION_SIZE:
                raise _past_the_ceiling()
            skip += len(batch)
        return matched

    def proposal_list_by_author(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        author = _reading_author(payload.get("author"))
        limit = validate_limit(payload.get("limit"))
        page = validate_page(payload.get("page"))
        path = f"{self._repo_api(repo)}/pullrequests"
        web_base = self._web_base(repo)
        self._ensure_identity(api)
        creator_id = self._creator_id(payload, author)
        if creator_id is not None:
            answer = api(
                "GET",
                path,
                params={
                    "api-version": API_VERSION,
                    "searchCriteria.status": "all",
                    "searchCriteria.creatorId": creator_id,
                    "$top": limit,
                    "$skip": (page - 1) * limit,
                },
            ) or {}
            rows = [row for row in (answer.get("value") or []) if isinstance(row, dict)]
            proposals = [
                translate.authored(row, repo, web_base, identity_guid=self._guid_identity)
                for row in rows[:limit]
            ]
            return {
                "proposals": proposals,
                "count": len(proposals),
                "truncated": len(rows) >= limit,
                "total": None,
            }
        own = self._page_all_for_author(api, path, "all", author)
        window = own[(page - 1) * limit : page * limit]
        proposals = [
            translate.authored(row, repo, web_base, identity_guid=self._guid_identity)
            for row in window
        ]
        return {
            "proposals": proposals,
            "count": len(proposals),
            "truncated": len(own) > page * limit,
            "total": None,
        }

    def proposal_tally(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        author = _reading_author(payload.get("author"))
        creator_id = self._creator_id(payload, author)
        tally: dict[str, int] = {}
        path = f"{self._repo_api(repo)}/pullrequests"
        for neutral, ado_status in TALLY_STATUSES.items():
            if creator_id is None:
                tally[neutral] = len(self._page_all_for_author(api, path, ado_status, author))
                continue
            total_for_state = 0
            skip = 0
            while True:
                answer = api(
                    "GET",
                    path,
                    params={
                        "api-version": API_VERSION,
                        "searchCriteria.status": ado_status,
                        "searchCriteria.creatorId": creator_id,
                        "$top": PAGE_SIZE,
                        "$skip": skip,
                    },
                ) or {}
                batch = [row for row in (answer.get("value") or []) if isinstance(row, dict)]
                if not batch:
                    break
                total_for_state += len(batch)
                if len(batch) < PAGE_SIZE:
                    break
                if total_for_state >= MAX_CONVERSATION_SIZE:
                    raise _past_the_ceiling()
                skip += len(batch)
            tally[neutral] = total_for_state
        return tally

    def proposal_reviews(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        limit = validate_comment_limit(payload.get("limit"))
        answer = api(
            "GET",
            f"{self._repo_api(repo)}/pullrequests/{number}/reviewers",
            params={"api-version": API_VERSION},
        ) or {}
        rows = [row for row in (answer.get("value") or []) if isinstance(row, dict)]
        self._ensure_identity(api)
        found = [
            item
            for item in (
                translate.review(row, number, identity_guid=self._guid_identity) for row in rows
            )
            if item
        ]
        return {
            "reviews": found[:limit],
            "count": len(found[:limit]),
            "truncated": len(found) > limit,
        }

    def proposal_closer(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:
        number = validate_number(payload.get("number"))
        node = api(
            "GET",
            f"{self._repo_api(repo)}/pullrequests/{number}",
            params={"api-version": API_VERSION},
        ) or {}
        self._ensure_identity(api)
        return translate.closer(node, identity_guid=self._guid_identity)

    # -- batch listing, one call per repository -----------------------------

    def batch_rows(self, api: Callable, repo: str, query: Mapping[str, Any]) -> dict[str, Any]:
        shape = query["shape"]
        if shape == BATCH_HEAD_REVISION:
            answer = api(
                "GET",
                f"{self._repo_api(repo)}/commits",
                params={"api-version": API_VERSION, "$top": 1},
            ) or {}
            rows = [row for row in (answer.get("value") or []) if isinstance(row, dict)]
            revision = str(rows[0].get("commitId") or "") if rows else ""
            return {"revision": revision}
        if shape != BATCH_PROPOSALS_OPEN:
            return super().batch_rows(api, repo, query)
        rows = query["rows"]
        answer = api(
            "GET",
            f"{self._repo_api(repo)}/pullrequests",
            params={
                "api-version": API_VERSION,
                "searchCriteria.status": "active",
                "$top": rows,
            },
        ) or {}
        nodes = [row for row in (answer.get("value") or []) if isinstance(row, dict)]
        web_base = self._web_base(repo)
        self._ensure_identity(api)
        items = newest_update_first(
            translate.proposal(node, repo, web_base, identity_guid=self._guid_identity)
            for node in nodes
        )
        return batch_answer(shape, items, rows, returned=len(nodes))
