"""github_api.py — shared GitHub API client for repository maintenance scripts.

Combines bounded retries on transient errors (5xx, 429, secondary rate limit 403)
with automatic list endpoint pagination (`get_all`), so callers neither drop
writes on transient blips nor silently truncate multi-page lists. `graphql()`
goes through the same retries and raises on an `errors` body, so a partial
answer is never mistaken for a whole one. `get_object_pages()` pages the
Actions list endpoints that wrap their page in an object (`workflows()` is
one caller), and `is_refusal()` is the 4xx test
the scheduled sweeps share for "ours to fix" against "wait for the next one".
`has_marker_comment()` is the sweeps' check for a comment they already posted.
`GuardedGitHubAPI` adds two guards for a script that writes issues: a dry
run refuses each request that is not a GET, and a request that must not go
out twice can be sent one time only.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
GRAPHQL_PATH = "/graphql"
DEFAULT_USER_AGENT = "kube-agents-scripts"

REQUEST_ATTEMPTS = 3
REQUEST_RETRY_SECONDS = 5
REQUEST_RETRY_CEILING = 60
PER_PAGE = 100
HTTP_GET = "GET"
# The status that separates GitHub refusing a request from GitHub failing.
SERVER_ERROR_FLOOR = 500
TOO_MANY_REQUESTS = 429
# What `urllib.request` can raise once `HTTPError` is handled: `URLError` plus
# dropped connections (`RemoteDisconnected`, `IncompleteRead`, `BadStatusLine`)
# and socket errors (`ConnectionError`, `TimeoutError`) that escape unwrapped.
CONNECTION_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError)
TRANSPORT_ERRORS = (urllib.error.HTTPError, *CONNECTION_ERRORS)


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _rate_limited(error: urllib.error.HTTPError) -> bool:
    """Whether a 403 is GitHub throttling rather than refusing.

    A secondary rate limit comes back as 403, not 429, and is the one 4xx worth
    retrying on a write path. It carries `Retry-After`, or an exhausted primary
    quota; a permissions 403 carries neither, so this does not turn a missing
    permission into fifteen seconds of retries.
    """
    headers = getattr(error, "headers", None) or {}
    return headers.get("Retry-After") is not None or headers.get("x-ratelimit-remaining") == "0"


def _retry_delay(error: urllib.error.HTTPError) -> int:
    """`Retry-After` when GitHub names one, capped, else the fixed backoff."""
    headers = getattr(error, "headers", None) or {}
    requested = headers.get("Retry-After")
    if requested and str(requested).strip().isdigit():
        return min(int(str(requested).strip()), REQUEST_RETRY_CEILING)
    return REQUEST_RETRY_SECONDS


def is_refusal(error) -> bool:
    """A 4xx other than a rate limit: a permission or a request GitHub rejects,
    which retrying will not change and a person has to fix. A scheduled sweep
    reds on one of these and leaves anything else to its next run."""
    return (
        isinstance(error, urllib.error.HTTPError)
        and error.code < SERVER_ERROR_FLOOR
        and error.code != TOO_MANY_REQUESTS
        and not _rate_limited(error)
    )


class GitHubAPI:
    def __init__(
        self,
        repo: str,
        token: str,
        root: str = API_ROOT,
        user_agent: str = DEFAULT_USER_AGENT,
        opener=urllib.request.urlopen,
        sleep=time.sleep,
    ):
        self.repo = repo
        self.token = token
        self.root = root
        self.user_agent = user_agent
        self.opener = opener
        self.sleep = sleep

    def request(self, method: str, path: str, payload=None, tolerate=()):
        """One API call, retried on the failures that are worth retrying.

        A dropped write is the failure this whole client exists to prevent — so
        a 5xx, a 429, and the 403 form of a secondary rate limit each get three
        attempts, honouring `Retry-After` when GitHub sends one. A 403 that is
        really a missing permission is not retried. `tolerate` names status
        codes the caller has a meaning for; they come back as None instead of
        raising.
        """
        body = None if payload is None else json.dumps(payload).encode()
        for attempt in range(1, REQUEST_ATTEMPTS + 1):
            request = urllib.request.Request(
                f"{self.root}{path}",
                method=method,
                data=body,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                    "User-Agent": self.user_agent,
                    "X-GitHub-Api-Version": API_VERSION,
                },
            )
            try:
                with self.opener(request) as response:
                    raw = response.read()
                return json.loads(raw) if raw else None
            except urllib.error.HTTPError as error:
                if error.code in tolerate:
                    return None
                retryable = (
                    error.code == 429
                    or 500 <= error.code < 600
                    or (error.code == 403 and _rate_limited(error))
                )
                if not retryable or attempt == REQUEST_ATTEMPTS:
                    raise
                log(f"{method} {path} returned {error.code}; retrying ({attempt}/{REQUEST_ATTEMPTS})")
                delay = _retry_delay(error)
            except CONNECTION_ERRORS as error:
                if attempt == REQUEST_ATTEMPTS:
                    raise
                reason = getattr(error, "reason", None) or error
                log(f"{method} {path} unreachable ({reason}); retrying ({attempt}/{REQUEST_ATTEMPTS})")
                delay = REQUEST_RETRY_SECONDS
            self.sleep(delay)

    def get(self, path: str, tolerate=()):
        return self.request("GET", path, tolerate=tolerate)

    def get_all(self, path: str, per_page: int = PER_PAGE):
        """Every page of a list endpoint. A truncated list reads as complete."""
        separator = "&" if "?" in path else "?"
        items = []
        page = 1
        while True:
            batch = self.request("GET", f"{path}{separator}per_page={per_page}&page={page}")
            if not isinstance(batch, list):
                return items
            items.extend(batch)
            if len(batch) < per_page:
                return items
            page += 1

    def get_object_pages(self, path: str, key: str, query=None):
        """Every page of an endpoint that wraps its list as `{"total_count": n, <key>: [...]}`.

        The Actions list endpoints (workflows, workflow runs, a commit's check
        runs) answer that way, so `get_all`, which pages a bare list, cannot
        read them. An empty page ends the loop as well as reaching the total,
        so a total that overstates the list cannot spin this.
        """
        found = []
        page = 1
        while True:
            encoded = urllib.parse.urlencode({**(query or {}), "per_page": PER_PAGE, "page": page})
            batch = self.get(f"{path}?{encoded}")
            found.extend(batch[key])
            if not batch[key] or len(found) >= batch["total_count"]:
                return found
            page += 1

    def workflows(self):
        """Every workflow the repository has, paged to the endpoint's own total."""
        return self.get_object_pages(f"/repos/{self.repo}/actions/workflows", "workflows")

    def post(self, path: str, payload=None, tolerate=()):
        return self.request("POST", path, payload, tolerate=tolerate)

    def patch(self, path: str, payload=None, tolerate=()):
        return self.request("PATCH", path, payload, tolerate=tolerate)

    def delete(self, path: str, tolerate=()):
        return self.request("DELETE", path, tolerate=tolerate)

    def graphql(self, query: str, variables=None):
        """One GraphQL call. Errors in the body are raised, not returned.

        GraphQL answers 200 to a query that failed and puts the failure under
        `errors`, so a caller reading `data` alone would take a partial answer
        for a whole one.
        """
        result = self.post(GRAPHQL_PATH, {"query": query, "variables": variables or {}})
        errors = (result or {}).get("errors")
        if errors:
            raise RuntimeError(f"GraphQL: {errors}")
        return result["data"]


class DryRunWrite(RuntimeError):
    """A dry run tried a request that is not a GET."""


class Unanswered(Exception):
    """A request got a server error or no answer, so GitHub possibly did it. `cause` is the error."""

    def __init__(self, cause):
        super().__init__(str(cause))
        self.cause = cause


class GuardedGitHubAPI(GitHubAPI):
    """`GitHubAPI` with two guards for a script that writes issues.

    With `dry_run`, a request that is not a GET raises `DryRunWrite`. While a
    caller holds `_no_resend` set, a server error or a lost answer raises
    `Unanswered` and the request is not sent again. `__init__` takes the
    user agent from the class attribute `user_agent`.
    """

    user_agent = DEFAULT_USER_AGENT

    def __init__(self, repo, token, dry_run=False, opener=urllib.request.urlopen, sleep=None):
        extra = {} if sleep is None else {"sleep": sleep}
        super().__init__(repo=repo, token=token, user_agent=self.user_agent, opener=self._open, **extra)
        self.dry_run = dry_run
        self._send = opener
        self._no_resend = False

    def _open(self, request):
        """Send one request and read its body inside the `_no_resend` guard.

        While `_no_resend` is set, a server error or a lost answer (at `urlopen`
        or during `response.read()`) ends the request: `GitHubAPI.request` does
        not send it again by itself."""
        try:
            with self._send(request) as response:
                raw = response.read()
            return contextlib.nullcontext(io.BytesIO(raw))
        except urllib.error.HTTPError as error:
            if self._no_resend and error.code >= SERVER_ERROR_FLOOR:
                raise Unanswered(error) from error
            raise
        except CONNECTION_ERRORS as error:
            if self._no_resend:
                raise Unanswered(error) from error
            raise

    def request(self, method, path, payload=None, tolerate=()):
        if self.dry_run and method != HTTP_GET:
            raise DryRunWrite(f"a dry run does not send {method} {path}")
        return super().request(method, path, payload, tolerate=tolerate)


def has_marker_comment(api: GitHubAPI, number: int, marker: str, since: str | None = None) -> bool:
    """Whether a comment on issue or pull request ``number`` starts with ``marker``.

    The sweeps open their own comments with a hidden marker, so a later run
    can tell it already posted one. ``since`` (an ISO 8601 time) reads only
    the comments updated from then on. A failed read is raised, not taken for
    "none": each caller decides what a failed read costs it.
    """
    path = f"/repos/{api.repo}/issues/{number}/comments"
    if since:
        path = f"{path}?since={since}"
    return any((comment.get("body") or "").startswith(marker) for comment in api.get_all(path))
