"""Read-only upstream release lookup and verification for kube-agents self-update.

The credential broker serves this module as ``POST /v1/releases/check`` for the
shell sandbox, whose NetworkPolicy reaches DNS and the broker alone. The broker
also calls :func:`verify_bump` before lowering a ``KUBE_AGENTS_VERSION_BUMP``
pull request grade for auto-merge eligibility.

Every request targets the hardcoded public ``gke-labs/kube-agents`` GitHub
Releases API with no credentials and no caller-supplied URL or repository, so
the route cannot be redirected to another host. Conditional ``If-None-Match``
requests return ``not_modified`` on HTTP 304 without consuming GitHub's
unauthenticated hourly rate limit. A short bounded TTL cache and per-process
rate limit prevent repeated calls from exhausting GitHub's shared egress-IP
unauthenticated quota.

Stdlib only: both ``credential-proxy`` and ``agent-sandbox`` ship this module.
"""

from __future__ import annotations

import calendar
import collections
import copy
import email.utils
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

ROUTE = "/v1/releases/check"
ROUTE_PREFIX = "/v1/releases/"

UPSTREAM_REPO = "gke-labs/kube-agents"
GITHUB_WEB_BASE = "https://github.com"
GITHUB_API_BASE = "https://api.github.com"
UPSTREAM_WEB_URL = f"{GITHUB_WEB_BASE}/{UPSTREAM_REPO}"
LATEST_RELEASE_URL = f"{GITHUB_API_BASE}/repos/{UPSTREAM_REPO}/releases/latest"
RELEASE_BY_TAG_URL_TEMPLATE = f"{GITHUB_API_BASE}/repos/{UPSTREAM_REPO}/releases/tags/{{tag}}"
RELEASES_LIST_URL_TEMPLATE = f"{GITHUB_API_BASE}/repos/{UPSTREAM_REPO}/releases?per_page={{per_page}}&page={{page}}"

# Official registries that publish the signed `kube-agents` Helm chart
# (`docs/site/src/content/docs/deploy/release-versioning.md`).
CHART_NAME = "kube-agents"
OFFICIAL_CHART_REPOS = (
    "ghcr.io/gke-labs/kube-agents/charts",
    "us-docker.pkg.dev/kube-agents-release/kube-agents/charts",
)
OFFICIAL_OCI_CHART_URLS = tuple(f"oci://{repo}/{CHART_NAME}" for repo in OFFICIAL_CHART_REPOS)

# Public placeholder in `charts/kube-agents/Chart.yaml` on un-tagged `main`.
PLACEHOLDER_CHART_VERSION = "0.1.0"
PLACEHOLDER_VERSION_PREFIX = "0.0.0"

# Release boundary where A2A NATS requires a one-way step-up
# (2.11.17 -> 2.12.15 -> 2.14.10) with rollback floor 0.51.0.
NATS_HOP_MIN_VERSION = (0, 54, 0)
NATS_HOP_VERSION_STR = "0.54.0"
NATS_HOP_ROLLBACK_FLOOR = "0.51.0"

USER_AGENT = "kube-agents-self-update"
ACCEPT_HEADER = "application/vnd.github+json"
GITHUB_API_VERSION_HEADER = "X-GitHub-Api-Version"
GITHUB_API_VERSION = "2022-11-28"
HTTP_TIMEOUT_SECONDS = 15.0
DEFAULT_TOTAL_DEADLINE_SECONDS = 25.0
MIN_SOCKET_TIMEOUT_SECONDS = 0.25
READ_CHUNK_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
RELEASES_PER_PAGE = 100
MAX_RELEASE_PAGES = 5
MAX_RELEASES_RETURNED = 100
MAX_ITEMS_PER_SECTION = 40
MAX_LINE_CHARS = 240
MAX_ETAG_CHARS = 256
MAX_SEMVER_CHARS = 64
MAX_INT_HEADER_DIGITS = 10
MAX_RETRY_AFTER_SECONDS = 24 * 3600
SECONDARY_RATE_LIMIT_RETRY_SECONDS = 300
VERIFY_CACHE_TTL_SECONDS = 300.0
MAX_VERIFY_CACHE_ENTRIES = 256
CHECK_CACHE_TTL_SECONDS = 60.0
MAX_CHECK_CACHE_ENTRIES = 64
RATE_LIMIT_WINDOW_SECONDS = 60.0
RATE_LIMIT_MAX_REQUESTS = 12
DEFAULT_RETRY_AFTER_SECONDS = 3600
ELLIPSIS = "..."
ELLIPSIS_LEN = len(ELLIPSIS)

STATUS_OK = "ok"
STATUS_NOT_MODIFIED = "not_modified"
STATUS_ERROR = "error"
HTTP_OK_MIN = 200
HTTP_OK_MAX_EXCLUSIVE = 300
STATUS_NOT_FOUND = 404
STATUS_NOT_MODIFIED_CODE = 304
STATUS_FORBIDDEN = 403
STATUS_TOO_MANY_REQUESTS = 429
RATE_LIMIT_STATUSES = frozenset({STATUS_FORBIDDEN, STATUS_TOO_MANY_REQUESTS})
HEADER_ETAG = "ETag"
HEADER_IF_NONE_MATCH = "If-None-Match"
HEADER_RETRY_AFTER = "Retry-After"
HEADER_RATELIMIT_REMAINING = "X-RateLimit-Remaining"
HEADER_RATELIMIT_RESET = "X-RateLimit-Reset"
HEADER_USER_AGENT = "User-Agent"
HEADER_ACCEPT = "Accept"

# Strict SemVer 2.0.0 core version (`X.Y.Z`, no `v` prefix, no prerelease or
# build suffix, no leading zeros on multi-digit integers).
_STRICT_SEMVER_RE = re.compile(r"\A(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
# Printable ASCII ETag values only (strong or weak, quoted or unquoted),
# disallowing a bare leading `-` so CLI flag forwarding never misparses one.
_ETAG_RE = re.compile(
    r'\A(?:(?:W/)?"[A-Za-z0-9!#$%&\'()*+,./:;<=>?@^_`{|}~-]{1,250}"'
    r'|[A-Za-z0-9!#$%&\'()*+,./:;<=>?@^_`{|}~][A-Za-z0-9!#$%&\'()*+,./:;<=>?@^_`{|}~-]{0,249})\Z'
)
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})[ \t]+(.*?)[ \t#]*$")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_CONVENTIONAL_PREFIX_RE = re.compile(
    r"^(?P<kind>[a-z][a-z0-9_-]*)(?:\([^)]*\))?(?P<bang>!)?:\s*(?P<rest>.+)$",
    re.IGNORECASE,
)
_BREAKING_MARKER_RE = re.compile(r"(?:^|\b)BREAKING[ -]CHANGE(?:S)?\s*:", re.IGNORECASE)
_AFFECTED_VEX_RE = re.compile(r":\s*(?:affected|under investigation)\b", re.IGNORECASE)
_NOT_AFFECTED_VEX_RE = re.compile(r":\s*not affected\b", re.IGNORECASE)
_PR_LINK_RE = re.compile(r"\s+by\s+@\S+\s+in\s+(https://github\.com/gke-labs/kube-agents/pull/\d+)\s*$")
_UNSAFE_TEXT_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_HTML_COMMENT_DELIMITERS = ("<!--", "--!>", "-->")
_UNSAFE_URL_CHARS_RE = re.compile(r"[\s()<>\"'`]")
_HEADING_LEAD_TRIM_RE = re.compile(r"^[^a-z0-9]+")

_EMPTY_KNOWN_ISSUES = frozenset(
    {
        "none",
        "none.",
        "none reported",
        "none reported.",
        "none at release time",
        "none at release time.",
        "no known issues",
        "no known issues.",
        "no known issues in this release.",
        "no known issues for this release.",
    }
)
_EMPTY_KNOWN_ISSUES_PREFIXES = ("none at release time", "no known issues")
_SECURITY_HEADING_TOKENS = frozenset({"security", "security advisories"})
_BREAKING_HEADING_PREFIXES = ("breaking change", "breaking changes")
_KNOWN_ISSUES_HEADING_TOKENS = frozenset({"known issues"})
_CONTRIBUTORS_HEADING_TOKENS = frozenset({"new contributors"})
# Includes all six changelog category titles from `.github/release.yml` (pinned
# by `test_release_broker.py`) plus GitHub's default headings.
CHANGES_HEADING_TOKENS = frozenset(
    {
        "what's changed",
        "features",
        "bug fixes",
        "changes",
        "features & capabilities",
        "bug fixes & stability",
        "security & hardening",
        "documentation & demos",
        "infrastructure & maintenance",
        "other changes",
    }
)
_OPENVEX_SUFFIX = ".openvex.json"
_CHECKSUMS_FILENAME = "checksums.txt"
_CHECKSUMS_BUNDLE_FILENAME = "checksums.txt.bundle"
_ASSET_KEYS = ("openvex", "openvex_bundle", "checksums", "checksums_bundle")
_UPGRADE_DOC_REL_PATH = "docs/site/src/content/docs/install/upgrade.md"
_ROLLBACK_DOC_REL_PATH = "docs/site/src/content/docs/deploy/rollback.md"

WIRE_ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException)

# Signature of the injectable HTTP GET helper used by tests:
# `(url, headers) -> (status_code, response_headers_mapping, body_bytes)`.
FetchResponse = tuple[int, Mapping[str, str], bytes]
FetchFn = Callable[[str, Mapping[str, str]], FetchResponse]

_VERIFY_CACHE_LOCK = threading.Lock()
_VERIFY_CACHE: dict[tuple[str, str], tuple[float, bool, str]] = {}
_CHECK_CACHE_LOCK = threading.Lock()
_CHECK_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_STAMPS: collections.deque[float] = collections.deque()


class ReleaseBrokerError(Exception):
    """Raised when an upstream release query fails or receives invalid input."""

    def __init__(self, message: str, *, retry_after: int | None = None, bad_request: bool = False) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.bad_request = bad_request


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so callers cannot be steered off ``api.github.com``."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise ReleaseBrokerError(f"upstream release API returned unexpected redirect ({code})")


# Module-level opener for the public GitHub API host (no credentials attached).
# Audited in `scripts/test_urlopen_proxy_decisions.py`.
_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def parse_semver(value: Any) -> tuple[int, int, int] | None:
    """Return ``(major, minor, patch)`` for a strict ``X.Y.Z`` string, else None."""
    if not isinstance(value, str) or len(value) > MAX_SEMVER_CHARS:
        return None
    match = _STRICT_SEMVER_RE.fullmatch(value)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def is_placeholder_version(value: str) -> bool:
    """Return True for the untagged chart placeholder version."""
    return value == PLACEHOLDER_CHART_VERSION or value.startswith(PLACEHOLDER_VERSION_PREFIX)


def _normalize_etag(value: Any) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or len(value) > MAX_ETAG_CHARS:
        raise ReleaseBrokerError("etag must be a valid HTTP ETag string", bad_request=True)
    stripped = value.strip()
    if not _ETAG_RE.fullmatch(stripped):
        raise ReleaseBrokerError("etag must be a valid HTTP ETag string", bad_request=True)
    return stripped


def _safe_response_etag(value: str) -> str:
    if not value:
        return ""
    try:
        return _normalize_etag(value)
    except ReleaseBrokerError:
        return ""


def _header_get(headers: Mapping[str, str], name: str) -> str:
    target = name.casefold()
    for key, val in headers.items():
        if str(key).casefold() == target:
            return str(val).strip()
    return ""


def clamp_retry_after(seconds: int | float) -> int:
    """Clamp a retry delay in seconds into ``[1, MAX_RETRY_AFTER_SECONDS]``."""
    if seconds >= MAX_RETRY_AFTER_SECONDS:
        return MAX_RETRY_AFTER_SECONDS
    if seconds <= 1:
        return 1
    return int(seconds)


def _parse_retry_after(headers: Mapping[str, str], now: float) -> int | None:
    raw = _header_get(headers, HEADER_RETRY_AFTER)
    if raw:
        if raw.isascii() and raw.isdigit():
            if len(raw) > MAX_INT_HEADER_DIGITS:
                return MAX_RETRY_AFTER_SECONDS
            return clamp_retry_after(int(raw))
        try:
            parsed = email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            parsed = None
        if parsed is not None:
            try:
                epoch = parsed.timestamp() if parsed.tzinfo is not None else float(calendar.timegm(parsed.timetuple()))
            except (OverflowError, OSError, ValueError):
                return MAX_RETRY_AFTER_SECONDS
            return clamp_retry_after(epoch - now)
    remaining = _header_get(headers, HEADER_RATELIMIT_REMAINING)
    reset = _header_get(headers, HEADER_RATELIMIT_RESET)
    if remaining == "0" and reset.isascii() and reset.isdigit():
        if len(reset) > MAX_INT_HEADER_DIGITS:
            return MAX_RETRY_AFTER_SECONDS
        return clamp_retry_after(int(reset) - now)
    return None


def _remaining_timeout(deadline: float | None, clock: Callable[[], float] = time.monotonic) -> float:
    if deadline is None:
        return HTTP_TIMEOUT_SECONDS
    remaining = deadline - clock()
    if remaining <= 0:
        raise ReleaseBrokerError("upstream release lookup exceeded request deadline")
    return max(MIN_SOCKET_TIMEOUT_SECONDS, min(HTTP_TIMEOUT_SECONDS, remaining))


def _default_fetch(
    url: str,
    headers: Mapping[str, str],
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FetchResponse:
    timeout = _remaining_timeout(deadline, clock)
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            chunks: list[bytes] = []
            total = 0
            while True:
                if deadline is not None and clock() >= deadline:
                    raise ReleaseBrokerError("upstream release response exceeded request deadline")
                chunk = resp.read(READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_RESPONSE_BYTES:
                    raise ReleaseBrokerError(f"upstream release response exceeded {MAX_RESPONSE_BYTES} bytes")
                chunks.append(chunk)
            return int(resp.status), dict(resp.headers.items()), b"".join(chunks)
    except urllib.error.HTTPError as exc:
        try:
            resp_headers = dict(exc.headers.items()) if exc.headers is not None else {}
            code = int(exc.code)
        finally:
            try:
                exc.close()
            except Exception:  # noqa: BLE001 -- best-effort socket close
                pass
        return code, resp_headers, b""
    except WIRE_ERRORS as exc:
        raise ReleaseBrokerError(f"could not reach upstream release API ({type(exc).__name__})") from exc


def _request_json(
    url: str,
    *,
    etag: str = "",
    fetch: FetchFn = _default_fetch,
    now: float | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    allow_not_found: bool = False,
) -> tuple[int, Mapping[str, str], Any]:
    headers = {
        HEADER_USER_AGENT: USER_AGENT,
        HEADER_ACCEPT: ACCEPT_HEADER,
        GITHUB_API_VERSION_HEADER: GITHUB_API_VERSION,
    }
    if etag:
        headers[HEADER_IF_NONE_MATCH] = etag
    if fetch is _default_fetch:
        status, resp_headers, raw = _default_fetch(url, headers, deadline=deadline, clock=clock)
    else:
        status, resp_headers, raw = fetch(url, headers)
    if status == STATUS_NOT_MODIFIED_CODE:
        return status, resp_headers, None
    if allow_not_found and status == STATUS_NOT_FOUND:
        return status, resp_headers, None
    if status in RATE_LIMIT_STATUSES:
        retry_after = _parse_retry_after(resp_headers, time.time() if now is None else now)
        if status == STATUS_TOO_MANY_REQUESTS or retry_after is not None:
            raise ReleaseBrokerError(
                f"upstream release API rate-limited (HTTP {status})",
                retry_after=retry_after or DEFAULT_RETRY_AFTER_SECONDS,
            )
        raise ReleaseBrokerError(
            f"upstream release API returned HTTP {status}",
            retry_after=SECONDARY_RATE_LIMIT_RETRY_SECONDS,
        )
    if status < HTTP_OK_MIN or status >= HTTP_OK_MAX_EXCLUSIVE:
        raise ReleaseBrokerError(f"upstream release API returned HTTP {status}")
    try:
        return status, resp_headers, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReleaseBrokerError("upstream release API returned invalid JSON") from exc


def sanitize_untrusted_line(text: str) -> str:
    """Collapse whitespace and strip control chars, BiDi controls, and HTML comments."""
    cleaned = _UNSAFE_TEXT_RE.sub("", text)
    while True:
        updated = cleaned
        for delimiter in _HTML_COMMENT_DELIMITERS:
            updated = updated.replace(delimiter, "")
        if updated == cleaned:
            break
        cleaned = updated
    return " ".join(cleaned.strip().split())


def _clean_line(text: str) -> str:
    cleaned = sanitize_untrusted_line(text)
    if len(cleaned) > MAX_LINE_CHARS:
        return cleaned[: MAX_LINE_CHARS - ELLIPSIS_LEN].rstrip() + ELLIPSIS
    return cleaned


def _format_change_entry(text: str) -> str:
    """Shorten GitHub's generated ``by @user in <url>`` suffix to a compact link."""
    match = _PR_LINK_RE.search(text)
    if match is None:
        return _clean_line(text)
    pr_url = match.group(1)
    pr_num = pr_url.rsplit("/", 1)[-1]
    prefix = _clean_line(text[: match.start()])
    return f"{prefix} ([#{pr_num}]({pr_url}))"


def _canonical_asset_url(tag: str, name: str) -> str:
    quoted_tag = urllib.parse.quote(tag, safe="")
    quoted_name = urllib.parse.quote(name, safe="")
    return f"{UPSTREAM_WEB_URL}/releases/download/{quoted_tag}/{quoted_name}"


def _extract_release_assets(tag: str, assets: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(assets, list):
        return out
    expected_vex = f"{CHART_NAME}-{tag}{_OPENVEX_SUFFIX}"
    for item in assets:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "")
        url = str(item.get("browser_download_url") or "")
        if not url.startswith(f"{UPSTREAM_WEB_URL}/releases/download/") or _UNSAFE_URL_CHARS_RE.search(url):
            continue
        if name == expected_vex:
            out["openvex"] = _canonical_asset_url(tag, name)
        elif name == f"{expected_vex}.bundle":
            out["openvex_bundle"] = _canonical_asset_url(tag, name)
        elif name == _CHECKSUMS_FILENAME:
            out["checksums"] = _canonical_asset_url(tag, name)
        elif name == _CHECKSUMS_BUNDLE_FILENAME:
            out["checksums_bundle"] = _canonical_asset_url(tag, name)
    return out


def _classify_heading(raw_heading: str) -> str:
    normalized = sanitize_untrusted_line(raw_heading).rstrip(":").strip().casefold()
    stripped = _HEADING_LEAD_TRIM_RE.sub("", normalized).strip()
    for candidate in (normalized, stripped):
        if candidate in _SECURITY_HEADING_TOKENS:
            return "security"
        if any(candidate.startswith(prefix) for prefix in _BREAKING_HEADING_PREFIXES):
            return "breaking"
        if candidate in _KNOWN_ISSUES_HEADING_TOKENS:
            return "known_issues"
        if candidate in CHANGES_HEADING_TOKENS:
            return "changes"
        if candidate in _CONTRIBUTORS_HEADING_TOKENS:
            return "contributors"
    return stripped or normalized


def summarize_release_body(tag: str, body: Any) -> dict[str, Any]:
    """Deterministically extract breaking changes, security notices, features, and fixes."""
    text = body if isinstance(body, str) else ""
    section = ""
    section_depth = 0
    fence = ""
    breaking: list[str] = []
    breaking_seen: set[str] = set()
    affected_security: list[str] = []
    known_issues: list[str] = []
    features: list[str] = []
    fixes: list[str] = []
    not_affected_count = 0
    other_count = 0
    total_changes = 0
    breaking_total = 0
    affected_total = 0
    known_issues_total = 0
    features_total = 0
    fixes_total = 0

    def _record_breaking(entry: str) -> None:
        nonlocal breaking_total
        if not entry or entry in breaking_seen:
            return
        breaking_seen.add(entry)
        breaking_total += 1
        if len(breaking) < MAX_ITEMS_PER_SECTION:
            breaking.append(entry)

    def _record_bounded(target: list[str], entry: str) -> bool:
        if not entry:
            return False
        if len(target) < MAX_ITEMS_PER_SECTION:
            target.append(entry)
        return True

    for raw_line in text.splitlines():
        fence_match = _FENCE_RE.match(raw_line)
        if fence_match is not None:
            run, info = fence_match.group(1), fence_match.group(2)
            if not fence:
                if not (run[0] == "`" and "`" in info):
                    fence = run
            elif run[0] == fence[0] and len(run) >= len(fence) and not info.strip():
                fence = ""
            continue
        if fence:
            continue

        heading_match = _HEADING_RE.match(raw_line)
        if heading_match is not None:
            depth = len(heading_match.group(1))
            classified = _classify_heading(heading_match.group(2))
            # Keep `###` subsections inside a parent `## Breaking Changes` or
            # `## Security` section unless they open a new recognized section.
            if section in ("breaking", "security") and depth > section_depth and classified not in (
                "breaking",
                "security",
                "known_issues",
                "changes",
                "contributors",
            ):
                continue
            section = classified
            section_depth = depth
            continue

        stripped_line = raw_line.strip()
        if not stripped_line or section == "contributors":
            continue
        # Skip well-formed single-line HTML comments (such as GitHub's generated
        # "Release notes generated using configuration in .github/release.yml"
        # marker placed immediately after "### Known Issues"). Unclosed comments
        # and lines with trailing text after "-->" stay visible to fail closed.
        if (
            stripped_line.startswith("<!--")
            and len(stripped_line) >= len("<!---->")
            and stripped_line.find("-->", len("<!--")) == len(stripped_line) - len("-->")
        ):
            continue

        bullet_match = _BULLET_RE.match(raw_line)
        if section == "security":
            if bullet_match is not None:
                item = bullet_match.group(1)
                # Check affected before not_affected so a line containing both fails closed.
                if _AFFECTED_VEX_RE.search(item):
                    if _record_bounded(affected_security, _clean_line(item)):
                        affected_total += 1
                elif _NOT_AFFECTED_VEX_RE.search(item):
                    not_affected_count += 1
                conv = _CONVENTIONAL_PREFIX_RE.match(item)
                if (conv is not None and conv.group("bang")) or _BREAKING_MARKER_RE.search(item):
                    _record_breaking(_format_change_entry(item))
            elif _BREAKING_MARKER_RE.search(raw_line):
                _record_breaking(_clean_line(stripped_line))
            continue

        if section == "breaking":
            if bullet_match is not None:
                _record_breaking(_format_change_entry(bullet_match.group(1)))
            else:
                _record_breaking(_clean_line(stripped_line))
            continue

        if section == "known_issues":
            item_raw = bullet_match.group(1).strip() if bullet_match is not None else stripped_line
            item_fold = item_raw.casefold()
            if item_fold in _EMPTY_KNOWN_ISSUES or any(
                item_fold.startswith(prefix) for prefix in _EMPTY_KNOWN_ISSUES_PREFIXES
            ):
                continue
            if _record_bounded(known_issues, _clean_line(item_raw)):
                known_issues_total += 1
            if _BREAKING_MARKER_RE.search(item_raw):
                _record_breaking(_clean_line(item_raw))
            continue

        if bullet_match is not None:
            item = bullet_match.group(1)
            conv = _CONVENTIONAL_PREFIX_RE.match(item)
            formatted = _format_change_entry(item)
            if (conv is not None and conv.group("bang")) or _BREAKING_MARKER_RE.search(item):
                if section == "changes":
                    total_changes += 1
                _record_breaking(formatted)
                continue
            if section == "changes":
                total_changes += 1
                if conv is not None:
                    kind = conv.group("kind").casefold()
                    if kind == "feat":
                        if _record_bounded(features, formatted):
                            features_total += 1
                    elif kind == "fix":
                        if _record_bounded(fixes, formatted):
                            fixes_total += 1
                    else:
                        other_count += 1
                else:
                    other_count += 1
            continue

        if _BREAKING_MARKER_RE.search(raw_line):
            _record_breaking(_clean_line(stripped_line))

    return {
        "tag": tag,
        "breaking": breaking,
        "breaking_total": breaking_total,
        "affected_security": affected_security,
        "affected_security_total": affected_total,
        "not_affected_security_count": not_affected_count,
        "known_issues": known_issues,
        "known_issues_total": known_issues_total,
        "features": features,
        "features_total": features_total,
        "fixes": fixes,
        "fixes_total": fixes_total,
        "other_count": other_count,
        "total_changes": total_changes,
    }


def _summarize_release(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    if raw.get("draft") is True or raw.get("prerelease") is True:
        return None
    tag = str(raw.get("tag_name") or "").strip()
    if parse_semver(tag) is None:
        return None
    summary = summarize_release_body(tag, raw.get("body"))
    summary.update(
        {
            "name": _clean_line(str(raw.get("name") or f"Release {tag}")),
            "published_at": sanitize_untrusted_line(str(raw.get("published_at") or "")),
            "html_url": f"{UPSTREAM_WEB_URL}/releases/tag/{tag}",
            "assets": _extract_release_assets(tag, raw.get("assets")),
        }
    )
    return summary


def build_links(
    current_version: str,
    target_version: str,
    target_assets: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return canonical upstream documentation, diff, and release artifact links."""
    safe_target = (
        target_version
        if parse_semver(target_version) is not None
        else urllib.parse.quote(str(target_version or ""), safe="")
    )
    links = {
        "release": f"{UPSTREAM_WEB_URL}/releases/tag/{safe_target}",
        "releases": f"{UPSTREAM_WEB_URL}/releases",
        "upgrade_guide": f"{UPSTREAM_WEB_URL}/blob/{safe_target}/{_UPGRADE_DOC_REL_PATH}",
        "rollback_guide": f"{UPSTREAM_WEB_URL}/blob/{safe_target}/{_ROLLBACK_DOC_REL_PATH}",
    }
    if parse_semver(current_version) is not None and current_version != target_version:
        links["compare"] = f"{UPSTREAM_WEB_URL}/compare/{current_version}...{safe_target}"
    if target_assets:
        for key in _ASSET_KEYS:
            val = target_assets.get(key)
            if (
                isinstance(val, str)
                and val.startswith(f"{UPSTREAM_WEB_URL}/releases/download/")
                and not _UNSAFE_URL_CHARS_RE.search(val)
            ):
                links[key] = val
    return links


def _fetch_releases_range(
    since_tuple: tuple[int, int, int],
    target_tuple: tuple[int, int, int],
    *,
    fetch: FetchFn,
    now: float | None,
    deadline: float | None,
    clock: Callable[[], float],
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch published GA releases in ``(since_tuple, target_tuple]``, oldest first.

    GitHub orders ``/releases`` by creation/publication time descending, not
    strictly by SemVer (backport patches on older release lines can appear on
    page 1). Stopping on a patch release ``since_tuple`` (e.g. ``0.59.1``) would
    miss newer minor releases published earlier than the backport, so we only
    stop early when the chronological base ``.0`` release
    ``(since_tuple[0], since_tuple[1], 0)`` is observed (or when the final short
    page is reached). If the base ``.0`` release is never seen before
    ``MAX_RELEASE_PAGES``, ``range_complete`` stays ``False`` (fail closed).
    """
    collected: dict[str, dict[str, Any]] = {}
    stop_tuple = (since_tuple[0], since_tuple[1], 0)
    reached_since = False
    for page in range(1, MAX_RELEASE_PAGES + 1):
        url = RELEASES_LIST_URL_TEMPLATE.format(per_page=RELEASES_PER_PAGE, page=page)
        _, _, data = _request_json(url, fetch=fetch, now=now, deadline=deadline, clock=clock)
        if not isinstance(data, list):
            raise ReleaseBrokerError("upstream releases list response was not a JSON array")
        if not data:
            reached_since = True
            break
        for entry in data:
            if not isinstance(entry, Mapping):
                continue
            item = _summarize_release(entry)
            if item is None:
                continue
            ver = parse_semver(item["tag"])
            if ver is None:
                continue
            if ver == stop_tuple:
                reached_since = True
                continue
            if ver == since_tuple:
                continue
            if since_tuple < ver <= target_tuple:
                collected[item["tag"]] = item
        if len(data) < RELEASES_PER_PAGE:
            reached_since = True
            break
        if reached_since or len(collected) > MAX_RELEASES_RETURNED:
            break
    ordered = sorted(collected.values(), key=lambda r: parse_semver(r["tag"]) or (0, 0, 0))
    if len(ordered) > MAX_RELEASES_RETURNED:
        return ordered[:MAX_RELEASES_RETURNED], False
    return ordered, reached_since


def _effective_deadline(
    deadline: float | None,
    *,
    apply_default: bool,
    clock: Callable[[], float],
) -> float | None:
    if not apply_default and deadline is None:
        return None
    cap = clock() + DEFAULT_TOTAL_DEADLINE_SECONDS
    if deadline is None:
        return cap
    return min(deadline, cap)


def _prune_bounded_cache(cache: dict[Any, tuple[Any, ...]], now_mono: float, max_entries: int) -> None:
    expired = [key for key, entry in cache.items() if entry[0] <= now_mono]
    for key in expired:
        cache.pop(key, None)
    while len(cache) >= max_entries:
        oldest_key = min(cache, key=lambda k: cache[k][0])
        cache.pop(oldest_key, None)


def check_rate_limit(
    *,
    clock: Callable[[], float] = time.monotonic,
    max_requests: int = RATE_LIMIT_MAX_REQUESTS,
    window_seconds: float = RATE_LIMIT_WINDOW_SECONDS,
) -> int | None:
    """Record one caller request; return retry-after seconds if the limit is exceeded."""
    now_mono = clock()
    cutoff = now_mono - window_seconds
    with _RATE_LIMIT_LOCK:
        while _RATE_LIMIT_STAMPS and _RATE_LIMIT_STAMPS[0] <= cutoff:
            _RATE_LIMIT_STAMPS.popleft()
        if len(_RATE_LIMIT_STAMPS) >= max_requests:
            wait = _RATE_LIMIT_STAMPS[0] + window_seconds - now_mono
            return clamp_retry_after(wait)
        _RATE_LIMIT_STAMPS.append(now_mono)
    return None


def check_releases(
    payload: Any,
    *,
    fetch: FetchFn = _default_fetch,
    now: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    deadline: float | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Query ``gke-labs/kube-agents`` for the latest release and optional delta range.

    Accepted JSON keys (all optional):
    - ``etag``: prior HTTP ``ETag`` for ``releases/latest`` conditional lookup.
    - ``since_version``: strict ``X.Y.Z`` installed version for delta summary.
    - ``target_version``: strict ``X.Y.Z`` pin to inspect instead of ``latest``.
    """
    if payload is None:
        payload = {}
    if not isinstance(payload, Mapping):
        raise ReleaseBrokerError("request body must be a JSON object", bad_request=True)

    etag = _normalize_etag(payload.get("etag"))
    since_raw = str(payload.get("since_version") or "").strip()
    target_raw = str(payload.get("target_version") or "").strip()
    since_tuple = parse_semver(since_raw) if since_raw else None
    if since_raw and since_tuple is None:
        raise ReleaseBrokerError("since_version must be a strict X.Y.Z SemVer string", bad_request=True)
    target_tuple = parse_semver(target_raw) if target_raw else None
    if target_raw and target_tuple is None:
        raise ReleaseBrokerError("target_version must be a strict X.Y.Z SemVer string", bad_request=True)

    is_live_fetch = fetch is _default_fetch
    cache_key = (since_raw, target_raw, etag)
    now_mono = clock()
    if use_cache and is_live_fetch:
        with _CHECK_CACHE_LOCK:
            cached = _CHECK_CACHE.get(cache_key)
            if cached is not None and cached[0] > now_mono:
                return copy.deepcopy(cached[1])

    req_deadline = _effective_deadline(deadline, apply_default=is_live_fetch, clock=clock)

    if target_raw:
        url = RELEASE_BY_TAG_URL_TEMPLATE.format(tag=urllib.parse.quote(target_raw, safe=""))
        status, resp_headers, raw_target = _request_json(
            url,
            fetch=fetch,
            now=now,
            deadline=req_deadline,
            clock=clock,
            allow_not_found=True,
        )
        if status == STATUS_NOT_FOUND or not isinstance(raw_target, Mapping):
            raise ReleaseBrokerError(f"release {target_raw} was not found on {UPSTREAM_REPO}")
        target_summary = _summarize_release(raw_target)
        if target_summary is None:
            raise ReleaseBrokerError(f"release {target_raw} is a draft, prerelease, or non-SemVer tag")
        latest_summary = target_summary
        new_etag = _safe_response_etag(_header_get(resp_headers, HEADER_ETAG))
    else:
        status, resp_headers, raw_latest = _request_json(
            LATEST_RELEASE_URL,
            etag=etag,
            fetch=fetch,
            now=now,
            deadline=req_deadline,
            clock=clock,
        )
        if status == STATUS_NOT_MODIFIED_CODE:
            result_nm = {
                "status": STATUS_NOT_MODIFIED,
                "repository": UPSTREAM_REPO,
                "etag": _safe_response_etag(_header_get(resp_headers, HEADER_ETAG)) or etag,
            }
            if use_cache and is_live_fetch:
                with _CHECK_CACHE_LOCK:
                    _prune_bounded_cache(_CHECK_CACHE, clock(), MAX_CHECK_CACHE_ENTRIES)
                    _CHECK_CACHE[cache_key] = (clock() + CHECK_CACHE_TTL_SECONDS, copy.deepcopy(result_nm))
            return result_nm
        if not isinstance(raw_latest, Mapping):
            raise ReleaseBrokerError("upstream latest release response was not a JSON object")
        latest_summary = _summarize_release(raw_latest)
        if latest_summary is None:
            raise ReleaseBrokerError(f"latest release on {UPSTREAM_REPO} is not a published SemVer GA release")
        target_summary = latest_summary
        target_raw = latest_summary["tag"]
        target_tuple = parse_semver(target_raw)
        new_etag = _safe_response_etag(_header_get(resp_headers, HEADER_ETAG))

    releases: list[dict[str, Any]] = []
    range_complete = True
    if since_tuple is not None and target_tuple is not None and target_tuple > since_tuple:
        releases, range_complete = _fetch_releases_range(
            since_tuple,
            target_tuple,
            fetch=fetch,
            now=now,
            deadline=req_deadline,
            clock=clock,
        )
        if not any(r["tag"] == target_raw for r in releases):
            if len(releases) >= MAX_RELEASES_RETURNED:
                range_complete = False
            releases.append(target_summary)
            releases.sort(key=lambda r: parse_semver(r["tag"]) or (0, 0, 0))
    elif target_summary is not None:
        releases = [target_summary]

    answer = {
        "status": STATUS_OK,
        "repository": UPSTREAM_REPO,
        "etag": new_etag,
        "latest": latest_summary,
        "target": target_summary,
        "releases": releases,
        "range_complete": range_complete,
        "links": build_links(since_raw, target_raw, target_summary.get("assets")),
    }
    if use_cache and is_live_fetch:
        with _CHECK_CACHE_LOCK:
            _prune_bounded_cache(_CHECK_CACHE, clock(), MAX_CHECK_CACHE_ENTRIES)
            _CHECK_CACHE[cache_key] = (clock() + CHECK_CACHE_TTL_SECONDS, copy.deepcopy(answer))
    return answer


def error_answer(message: str, *, retry_after: int | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"status": STATUS_ERROR, "repository": UPSTREAM_REPO, "error": message}
    if retry_after is not None:
        out["retry_after"] = retry_after
    return out


def clear_caches() -> None:
    """Clear in-process caches and rate-limit timestamps (for tests)."""
    with _VERIFY_CACHE_LOCK:
        _VERIFY_CACHE.clear()
    with _CHECK_CACHE_LOCK:
        _CHECK_CACHE.clear()
    with _RATE_LIMIT_LOCK:
        _RATE_LIMIT_STAMPS.clear()


def verify_bump(
    old_version: str,
    new_version: str,
    *,
    fetch: FetchFn = _default_fetch,
    clock: Callable[[], float] = time.monotonic,
    deadline: float | None = None,
    use_cache: bool = True,
) -> tuple[bool, str]:
    """Fail-closed broker gate for auto-merging a ``kube-agents`` version bump.

    Verifies that ``new_version`` is a strictly newer, same-major, published GA
    GitHub Release on ``gke-labs/kube-agents`` (not starting from the ``0.1.0``
    placeholder, not advancing ``MINOR`` before ``1.0.0`` because
    ``docs/site/src/content/docs/install/upgrade.md`` lists non-``!`` changes for
    existing installs, and not crossing the one-way ``0.54.0`` NATS bus hop),
    that every release in ``(old_version, new_version]`` was inspected with no
    reported breaking changes or affected OpenVEX statements, and that the
    target release reports no known issues.
    """
    old_t = parse_semver(old_version)
    new_t = parse_semver(new_version)
    if old_t is None or new_t is None:
        return False, "kube-agents version bump requires strict X.Y.Z SemVer tags"
    if is_placeholder_version(old_version):
        return False, f"kube-agents placeholder version {old_version} cannot be auto-merged; human review required"
    if new_t <= old_t:
        return False, f"kube-agents version {new_version} is not newer than {old_version}"
    if new_t[0] != old_t[0]:
        return False, f"kube-agents major version bump {old_version} -> {new_version} requires human review"
    if old_t[0] == 0 and new_t[1] != old_t[1]:
        return (
            False,
            f"kube-agents pre-1.0 minor bump {old_version} -> {new_version} requires human review "
            "(upgrade.md lists non-! changes for existing installs; only patch bumps qualify before 1.0.0)",
        )
    if old_t < NATS_HOP_MIN_VERSION <= new_t:
        return (
            False,
            f"kube-agents bump {old_version} -> {new_version} crosses {NATS_HOP_VERSION_STR} "
            f"(one-way NATS server step-up; rollback floor {NATS_HOP_ROLLBACK_FLOOR}); human review required",
        )

    cache_key = (old_version, new_version)
    now_mono = clock()
    if use_cache:
        with _VERIFY_CACHE_LOCK:
            cached = _VERIFY_CACHE.get(cache_key)
            if cached is not None and cached[0] > now_mono:
                return cached[1], cached[2]

    try:
        answer = check_releases(
            {"since_version": old_version, "target_version": new_version},
            fetch=fetch,
            clock=clock,
            deadline=deadline,
            use_cache=use_cache,
        )
    except ReleaseBrokerError as exc:
        return False, f"could not verify upstream kube-agents release {new_version}: {exc}"

    releases = answer.get("releases") or []
    target_obj = answer.get("target") if isinstance(answer.get("target"), Mapping) else {}
    if not answer.get("range_complete"):
        result = (
            False,
            f"could not inspect every kube-agents release between {old_version} and {new_version}; human review required",
        )
    else:
        breaking_tags = [str(r["tag"]) for r in releases if r.get("breaking_total")]
        affected_tags = [str(r["tag"]) for r in releases if r.get("affected_security_total")]
        if breaking_tags:
            result = (
                False,
                f"kube-agents release(s) {', '.join(breaking_tags)} report breaking changes; human review required",
            )
        elif affected_tags:
            result = (
                False,
                f"kube-agents release(s) {', '.join(affected_tags)} report affected security statements; human review required",
            )
        elif int(target_obj.get("known_issues_total") or 0) > 0:
            result = (
                False,
                f"kube-agents release {new_version} reports known issues; human review required",
            )
        else:
            result = (True, f"verified published kube-agents release {new_version} with no reported breaking changes")

    if use_cache:
        with _VERIFY_CACHE_LOCK:
            _prune_bounded_cache(_VERIFY_CACHE, now_mono, MAX_VERIFY_CACHE_ENTRIES)
            _VERIFY_CACHE[cache_key] = (now_mono + VERIFY_CACHE_TTL_SECONDS, result[0], result[1])
    return result
