#!/usr/bin/env python3
"""File or update deduplicated GitHub issues for Critical and High image CVEs.

Reads the full Trivy JSON outputs written by `scripts/image_scan.py scan`
(`<work>/scan/<image>.json`, or `--results-dir`) inside the same workflow job
so raw scan results are never uploaded as a public artifact.

Findings are filtered to CRITICAL and HIGH severities:

- Fixable (`FixedVersion` non-empty): grouped by `(pkg_name, fixed_version)`
  with hidden marker `<!-- image-scan-key: fix:<pkg>:<fixed> -->` and label
  `ci:cve-remediation`. Optionally assigned via `--assignee`.
- Unfixed (`FixedVersion` empty): filtered against covered `(vulnerability,
  image)` pairs in `scripts/release/openvex_statements.json` (and restricted
  to `first-party` images when `--inventory` is passed, matching the scope
  `openvex_statements.json` accepts), then grouped by `VulnerabilityID` with
  hidden marker `<!-- image-scan-key: vex:<cve> -->` and label `ci:cve-vex`.
  Never assigned, because OpenVEX statements require human security-approver
  review.

Existing open and closed issues with the workflow labels are listed with strict
pagination validation (`state=all`) so a truncated or malformed response stops
the run instead of being treated as "no issues", and a closed issue suppresses
re-filing only for the same scanned release when every currently affected image
is already listed in that closed issue (failing open if the release differs or
the image list is missing or truncated). Only
bot-created issues that are not human-claimed are updated in place (and skipped
when an image currently listed on the issue failed to scan in this run). Before
creating a new issue, a bounded GitHub search also checks for an open PR or
human-owned issue whose title matches the package (with a remediation/bump
keyword or CVE ID) or the CVE ID.

`--dry-run` prints planned actions and refuses any non-GET GitHub API request.
Writes require `refs/heads/main`, or a `refs/tags/` ref on a `release` event,
and never run on `pull_request`. New issue creation is capped at `--max-issues`
per run so a first rollout cannot flood the tracker.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from github_api import PER_PAGE, TRANSPORT_ERRORS, DryRunWrite, GuardedGitHubAPI, Unanswered, log  # noqa: E402

DEFAULT_REPO = "gke-labs/kube-agents"
REPO_ENV = "GITHUB_REPOSITORY"
REF_ENV = "GITHUB_REF"
EVENT_ENV = "GITHUB_EVENT_NAME"
SUMMARY_ENV = "GITHUB_STEP_SUMMARY"
TOKEN_ENVS = ("GITHUB_TOKEN", "GH_TOKEN")
USER_AGENT = "kube-agents-image-scan-issues"

MAIN_BRANCH = "main"
MAIN_REF = f"refs/heads/{MAIN_BRANCH}"
TAG_REF_PREFIX = "refs/tags/"
RELEASE_EVENT = "release"
PULL_REQUEST_EVENT = "pull_request"

DEFAULT_OPENVEX_PATH = Path("scripts/release/openvex_statements.json")
SCAN_SUBDIR = "scan"
REDUCED_SUBDIR = "reduced"
JSON_SUFFIX = ".json"
ERROR_SUFFIX = ".error"

# Keys of full Trivy JSON output.
RESULTS_KEY = "Results"
TARGET_KEY = "Target"
VULNERABILITIES_KEY = "Vulnerabilities"
VULN_ID_KEY = "VulnerabilityID"
PKG_NAME_KEY = "PkgName"
INSTALLED_KEY = "InstalledVersion"
FIXED_KEY = "FixedVersion"
SEVERITY_KEY = "Severity"
PUBLISHED_KEY = "PublishedDate"
PRIMARY_URL_KEY = "PrimaryURL"

# Keys of scripts/release/openvex_statements.json and images.json.
VEX_STATEMENTS_KEY = "statements"
VEX_VULN_KEY = "vulnerability"
VEX_IMAGES_KEY = "images"
INVENTORY_IMAGES_KEY = "images"
INVENTORY_NAME_KEY = "name"
INVENTORY_ORIGIN_KEY = "origin"
FIRST_PARTY_ORIGIN = "first-party"

ALERT_SEVERITIES = ("CRITICAL", "HIGH")
# OpenVEX severities tracked by this filer. Note: `SECURITY.md` currently lists
# Critical-only for OpenVEX and 30 days for High fixable; keep this constant
# paired with `DUE_DAYS` while the step ships gated off pending policy alignment.
VEX_SEVERITIES = ("CRITICAL", "HIGH")
SEVERITY_RANK = {name: index for index, name in enumerate(ALERT_SEVERITIES)}
KIND_FIX = "fix"
KIND_VEX = "vex"
KIND_RANK = {KIND_FIX: 0, KIND_VEX: 1}

DUE_DAYS = 7
DATE_FORMAT = "%Y-%m-%d"
ISO_UTC_SUFFIX = "Z"
ISO_UTC_OFFSET = "+00:00"

LABEL_REMEDIATION = "ci:cve-remediation"
LABEL_REMEDIATION_COLOR = "b60205"
LABEL_REMEDIATION_DESCRIPTION = "Fixable Critical or High container image vulnerability"
LABEL_VEX = "ci:cve-vex"
LABEL_VEX_COLOR = "d93f0b"
LABEL_VEX_DESCRIPTION = "Unfixed Critical or High container image vulnerability needing an OpenVEX statement"
LABEL_SPECS = {
    LABEL_REMEDIATION: (LABEL_REMEDIATION_COLOR, LABEL_REMEDIATION_DESCRIPTION),
    LABEL_VEX: (LABEL_VEX_COLOR, LABEL_VEX_DESCRIPTION),
}
NEEDS_HUMAN_LABEL = "needs-human"
BOT_LOGIN = "github-actions[bot]"
ISSUE_OPEN = "open"
ISSUE_STATE_ALL = "all"
PULL_REQUEST_KEY = "pull_request"
SEARCH_ITEMS_KEY = "items"
UNPROCESSABLE = 422

MARKER_PREFIX = "<!-- image-scan-key: "
MARKER_SUFFIX = " -->"
MARKER_TEMPLATE = MARKER_PREFIX + "{key}" + MARKER_SUFFIX
MARKER_RE = re.compile(r"^<!-- image-scan-key: ((?:fix|vex):[^\r\n>]+?) -->[ \t\r]*$", re.MULTILINE)
RELEASE_MARKER_PREFIX = "<!-- image-scan-release: "
RELEASE_MARKER_TEMPLATE = RELEASE_MARKER_PREFIX + "{release}" + MARKER_SUFFIX
RELEASE_MARKER_RE = re.compile(r"^<!-- image-scan-release: ([^\r\n>]+?) -->[ \t\r]*$", re.MULTILINE)
RELEASE_LINE_RE = re.compile(r"^- \*\*Release scanned:\*\* `([^`\r\n]+)`[ \t\r]*$", re.MULTILINE)
IMAGES_MARKER_PREFIX = "<!-- image-scan-images: "
IMAGES_MARKER_TEMPLATE = IMAGES_MARKER_PREFIX + "{images}" + MARKER_SUFFIX
IMAGES_MARKER_RE = re.compile(r"^<!-- image-scan-images: ([^\r\n>]+?) -->[ \t\r]*$", re.MULTILINE)
IMAGE_SECTION_HEADERS = ("## Affected images", "## Images missing OpenVEX coverage")
SECTION_HEADING_PREFIX = "## "
IMAGE_BULLET_RE = re.compile(r"^- `([^`\r\n]+)`[ \t\r]*$")
MORE_ITEMS_RE = re.compile(r"^- and \d+ more[ \t\r]*$")
MAX_IMAGES_MARKER_CHARS = 2048
DUE_LINE_RE = re.compile(r"^- \*\*Due:\*\* (\d{4}-\d{2}-\d{2}) \(([^)\r\n]+)\)[ \t\r]*$", re.MULTILINE)

KEY_SEP = ":"
COMMA_SEP = ","
COMMA_JOIN = ", "
SPACE = " "
CRLF = "\r\n"
LF = "\n"
# Excludes `:` (`KEY_SEP`) so tokens cannot collide across marker segments.
UNSAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._/+@~,-]+")
DOUBLE_DASH_RE = re.compile(r"-{2,}")
TOKEN_REPLACEMENT = "_"
SINGLE_DASH = "-"
TOKEN_HASH_LEN = 8
TOKEN_MAX_LEN = 120

SAFE_URL_RE = re.compile(r"^https://[A-Za-z0-9._~:/?#\[\]@!$&'*+,;=%-]+$")
CVE_PREFIX = "CVE-"
GHSA_PREFIX = "GHSA-"
NVD_URL_TEMPLATE = "https://nvd.nist.gov/vuln/detail/{vuln_id}"
GHSA_URL_TEMPLATE = "https://github.com/advisories/{vuln_id}"

SEARCH_TERM_RE = re.compile(r"^[A-Za-z0-9._:/+@~-]+$")
TERM_BOUNDARY_LEFT = r"(?<![A-Za-z0-9._-])"
TERM_BOUNDARY_RIGHT = r"(?![A-Za-z0-9._-])"
# Require a remediation/security signal on open-PR/issue title matches for
# fixable packages so unrelated titles like "add helm value" do not suppress CVEs.
REMEDIATION_TITLE_RE = re.compile(
    r"\b(?:bump|upgrade|update|cve-\d{4}-\d+|ghsa-[a-z0-9-]+|security|vuln(?:erabilit(?:y|ies))?|openvex|vex|patch)\b",
    re.IGNORECASE,
)
MIN_SEARCH_TERM_LEN = 4
SEARCH_PER_PAGE = 20
MAX_SEARCH_CALLS = 15

DEFAULT_MAX_ISSUES = 10
# Match kube-agents-robot's untrusted-body limit (`MAX_ISSUE_BODY_CHARS`).
MAX_BODY_CHARS = 8192
MAX_TITLE_CHARS = 256
MAX_CODE_SPAN_CHARS = 200
MAX_ITEMS_SHOWN = 50
TITLE_ELLIPSIS = "..."

# Issue-eligible Dockerfile tools managed by `scripts/tool_pin_issues.py`
# (module paths match `scripts/tool_pin_report.py`).
TOOL_PIN_WORKFLOW = "image-pin-report.yml"
TOOL_PIN_MODULES = {
    "helm": ("helm", "helm.sh/helm/v3"),
    "yq": ("yq", "github.com/mikefarah/yq/v4"),
    "gh": ("gh", "github.com/cli/cli/v2"),
}
TOOL_PIN_BINARIES = tuple(TOOL_PIN_MODULES)
TOOL_PIN_DISPATCH_CMD = "gh workflow run " + TOOL_PIN_WORKFLOW + " --repo {repo} -f skip_cooldown=true"

OPENVEX_REPO_PATH = "scripts/release/openvex_statements.json"
IMAGE_SCAN_WORKFLOW = ".github/workflows/image-scan.yml"
SCRIPT_REPO_PATH = "scripts/image_scan_issues.py"
SUMMARY_HEAD = "## CVE remediation and OpenVEX issues"
DRY_RUN_NOTE = "Dry run: nothing written."
UNKNOWN_VALUE = "unknown"
FALLBACK_DUE_SOURCE = "today UTC; no PublishedDate in scan"
PUBLISHED_DUE_SOURCE = "earliest PublishedDate {date}; proxy when fix-release date is unavailable"
FALLBACK_DUE_MARKER = "no PublishedDate in scan"

CONFLICT_ISSUE = "human-owned issue"
CONFLICT_PR = "open PR"
IMAGE_BULLET_TEMPLATE = "- `{image}`"

TITLE_FIX = "security(images): bump {pkg} to {fixed} ({severity}, {count_label})"
TITLE_VEX = "security(images): add OpenVEX assessment for {vuln_id} ({severity})"
TRUNCATION_NOTE = "\n_Output truncated to stay within {limit} characters._\n"

ACTION_OPEN = "open"
ACTION_UPDATE = "update"
ACTION_KEEP = "keep"
ACTION_SKIP = "skip"
ACTION_CAP = "cap"

EXIT_OK = 0
EXIT_FAILURE = 1


class BadAnswer(RuntimeError):
    """GitHub returned a response that is not the expected list of issues."""


@dataclasses.dataclass(frozen=True)
class Finding:
    image: str
    vuln_id: str
    pkg_name: str
    installed: str
    fixed: str
    severity: str
    published: datetime.date | None
    url: str
    target: str


@dataclasses.dataclass(frozen=True)
class IssueCandidate:
    kind: str
    marker_key: str
    label: str
    severity: str
    due_date: datetime.date
    due_is_fallback: bool
    title: str
    body: str
    search_term: str
    vuln_ids: tuple[str, ...] = ()
    pkg_token: str = ""
    assignee: str | None = None
    tool_pins: tuple[str, ...] = ()
    release: str = ""
    images: tuple[str, ...] = ()


def _is_issue(value: object) -> bool:
    return isinstance(value, dict) and isinstance(value.get("number"), int) and isinstance(value.get("state"), str)


class GitHubAPI(GuardedGitHubAPI):
    """Guarded client with strict issue-list validation and single-send issue creation."""

    user_agent = USER_AGENT

    def labelled_issues(self, label: str) -> list[dict]:
        """Return every open and closed issue carrying `label`, excluding pull requests.

        Raises `BadAnswer` if any page is not a list of issue dicts so a broken
        read is never mistaken for "no issues".
        """
        query = urllib.parse.urlencode({"labels": label, "state": ISSUE_STATE_ALL, "per_page": PER_PAGE})
        issues: list[dict] = []
        page = 1
        while True:
            batch = self.get(f"/repos/{self.repo}/issues?{query}&page={page}")
            if not isinstance(batch, list) or not all(_is_issue(item) for item in batch):
                raise BadAnswer(f"page {page} of issues for label {label!r} is not a list of issues")
            issues.extend(item for item in batch if PULL_REQUEST_KEY not in item)
            if len(batch) < PER_PAGE:
                return sorted(issues, key=lambda item: item["number"])
            page += 1

    def search_open_by_title(self, term: str) -> list[dict]:
        """Search open issues and PRs in this repo whose title contains `term`."""
        query_text = f'repo:{self.repo} is:open "{term}" in:title'
        query = urllib.parse.urlencode({"q": query_text, "per_page": SEARCH_PER_PAGE})
        payload = self.get(f"/search/issues?{query}")
        if not isinstance(payload, dict) or not isinstance(payload.get(SEARCH_ITEMS_KEY), list):
            raise BadAnswer(f"search response for {term!r} is not an object with an items list")
        return [item for item in payload[SEARCH_ITEMS_KEY] if _is_issue(item)]

    def ensure_label(self, label: str) -> None:
        color, description = LABEL_SPECS[label]
        self.post(
            f"/repos/{self.repo}/labels",
            {"name": label, "color": color, "description": description},
            tolerate=(UNPROCESSABLE,),
        )

    def create_issue(self, title: str, body: str, label: str, assignee: str | None = None) -> dict:
        """Create one issue with single-send protection against duplicate creation."""
        path = f"/repos/{self.repo}/issues"
        payload: dict[str, object] = {"title": title, "body": body, "labels": [label]}
        self._no_resend = True
        try:
            if assignee:
                try:
                    return self.post(path, {**payload, "assignees": [assignee]})
                except urllib.error.HTTPError as error:
                    if error.code != UNPROCESSABLE:
                        raise
                    log(f"GitHub refused assignee {assignee!r}; creating issue without assignee")
            return self.post(path, payload)
        except Unanswered as error:
            raise error.cause from None
        finally:
            self._no_resend = False

    def update_issue(self, number: int, title: str, body: str) -> dict:
        return self.patch(f"/repos/{self.repo}/issues/{number}", {"title": title, "body": body})


def collapse_ws(text: str) -> str:
    return SPACE.join(str(text).split())


def as_code(text: str) -> str:
    """Render untrusted text inside a Markdown inline code span safely."""
    cleaned = collapse_ws(text).replace("`", "'").replace("|", "/")
    return f"`{cleaned[:MAX_CODE_SPAN_CHARS]}`"


def as_table_cell(text: str) -> str:
    return as_code(text)


def sanitize_title(text: str) -> str:
    cleaned = collapse_ws(text).replace("`", "'")
    if len(cleaned) <= MAX_TITLE_CHARS:
        return cleaned
    return cleaned[: MAX_TITLE_CHARS - len(TITLE_ELLIPSIS)] + TITLE_ELLIPSIS


def safe_token(raw: str) -> str:
    """Convert an arbitrary string into a comment-safe, collision-resistant marker token."""
    stripped = raw.strip()
    cleaned = UNSAFE_TOKEN_RE.sub(TOKEN_REPLACEMENT, stripped)
    cleaned = DOUBLE_DASH_RE.sub(SINGLE_DASH, cleaned).strip(TOKEN_REPLACEMENT)
    if cleaned and cleaned == stripped and len(cleaned) <= TOKEN_MAX_LEN:
        return cleaned
    digest = hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:TOKEN_HASH_LEN]
    prefix_limit = TOKEN_MAX_LEN - TOKEN_HASH_LEN - 1
    prefix = cleaned[:prefix_limit].rstrip(SINGLE_DASH)
    return f"{prefix}{SINGLE_DASH}{digest}" if prefix else digest


def normalize_fixed(raw: str) -> str:
    parts = [collapse_ws(part) for part in raw.split(COMMA_SEP)]
    return COMMA_JOIN.join(part for part in parts if part)


def fixed_for_key(normalized_fixed: str) -> str:
    return COMMA_SEP.join(part.strip() for part in normalized_fixed.split(COMMA_SEP) if part.strip())


def parse_published_date(value: object) -> datetime.date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(ISO_UTC_SUFFIX):
        text = text[: -len(ISO_UTC_SUFFIX)] + ISO_UTC_OFFSET
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(datetime.timezone.utc)
    return parsed.date()


def advisory_url(vuln_id: str, raw_url: object) -> str:
    if isinstance(raw_url, str):
        candidate = raw_url.strip()
        if SAFE_URL_RE.fullmatch(candidate):
            return candidate
    if vuln_id.startswith(CVE_PREFIX):
        return NVD_URL_TEMPLATE.format(vuln_id=urllib.parse.quote(vuln_id, safe=""))
    if vuln_id.startswith(GHSA_PREFIX):
        return GHSA_URL_TEMPLATE.format(vuln_id=urllib.parse.quote(vuln_id, safe=""))
    return ""


def load_first_party_images(path: Path) -> set[str]:
    """Return `first-party` image names from `images.json` (the OpenVEX-eligible set)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data.get(INVENTORY_IMAGES_KEY) if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError(f"{path}: expected an object with an {INVENTORY_IMAGES_KEY!r} list")
    names: set[str] = set()
    for entry in entries:
        if isinstance(entry, dict) and entry.get(INVENTORY_ORIGIN_KEY) == FIRST_PARTY_ORIGIN:
            name = entry.get(INVENTORY_NAME_KEY)
            if isinstance(name, str) and name.strip():
                names.add(name.strip())
    return names


def load_openvex_coverage(path: Path) -> set[tuple[str, str]]:
    """Return covered `(VULN_ID, image_name)` pairs from `openvex_statements.json`.

    Statements on `main` whose `applies_from` names an upcoming release are
    included so daily scans of the current release do not file duplicate VEX
    requests for assessments already merged for the next release.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get(VEX_STATEMENTS_KEY), list):
        raise ValueError(f"{path}: expected an object with a {VEX_STATEMENTS_KEY!r} list")
    covered: set[tuple[str, str]] = set()
    for statement in data[VEX_STATEMENTS_KEY]:
        if not isinstance(statement, dict):
            continue
        vuln_id = str(statement.get(VEX_VULN_KEY) or "").strip().upper()
        images = statement.get(VEX_IMAGES_KEY)
        if not vuln_id or not isinstance(images, list):
            continue
        for image in images:
            if isinstance(image, str) and image.strip():
                covered.add((vuln_id, image.strip()))
    return covered


def load_unscanned_images(work_dir: Path | None) -> set[str]:
    """Return image names recorded as failed in `<work>/reduced/*.error`."""
    if work_dir is None:
        return set()
    reduced_dir = work_dir / REDUCED_SUBDIR
    if not reduced_dir.is_dir():
        return set()
    names: set[str] = set()
    for path in reduced_dir.glob(f"*{ERROR_SUFFIX}"):
        names.add(path.name[: -len(ERROR_SUFFIX)])
    return names


def load_trivy_findings(results_dir: Path, warnings: list[str], unscanned: set[str]) -> list[Finding]:
    """Read full Trivy JSON files from `results_dir`, returning deduplicated Critical/High findings."""
    if not results_dir.is_dir():
        warnings.append(f"results directory does not exist: {results_dir}")
        return []
    deduped: dict[tuple[str, str, str, str, str], Finding] = {}
    for path in sorted(results_dir.glob(f"*{JSON_SUFFIX}")):
        image_name = path.name[: -len(JSON_SUFFIX)]
        try:
            raw_text = path.read_text(encoding="utf-8")
            if not raw_text.strip():
                warnings.append(f"{path.name}: empty Trivy JSON file; skipped")
                unscanned.add(image_name)
                continue
            scan = json.loads(raw_text)
        except (OSError, ValueError) as error:
            warnings.append(f"{path.name}: unreadable Trivy JSON ({type(error).__name__}); skipped")
            unscanned.add(image_name)
            continue
        if not isinstance(scan, dict):
            warnings.append(f"{path.name}: top-level Trivy JSON is not an object; skipped")
            unscanned.add(image_name)
            continue
        results = scan.get(RESULTS_KEY)
        if results is None:
            continue
        if not isinstance(results, list):
            warnings.append(f"{path.name}: {RESULTS_KEY!r} is not a list; skipped")
            unscanned.add(image_name)
            continue
        for result in results:
            if not isinstance(result, dict):
                continue
            target = str(result.get(TARGET_KEY) or "").strip()
            vulns = result.get(VULNERABILITIES_KEY) or []
            if not isinstance(vulns, list):
                continue
            for vuln in vulns:
                if not isinstance(vuln, dict):
                    continue
                vuln_id = str(vuln.get(VULN_ID_KEY) or "").strip()
                pkg_name = str(vuln.get(PKG_NAME_KEY) or "").strip()
                severity = str(vuln.get(SEVERITY_KEY) or "").strip().upper()
                if not vuln_id or not pkg_name or severity not in SEVERITY_RANK:
                    continue
                installed = str(vuln.get(INSTALLED_KEY) or "").strip()
                fixed = normalize_fixed(str(vuln.get(FIXED_KEY) or ""))
                published = parse_published_date(vuln.get(PUBLISHED_KEY))
                url = advisory_url(vuln_id, vuln.get(PRIMARY_URL_KEY))
                key = (image_name, vuln_id, pkg_name, installed, fixed)
                existing = deduped.get(key)
                if existing is None:
                    deduped[key] = Finding(image_name, vuln_id, pkg_name, installed, fixed, severity, published, url, target)
                    continue
                best_sev = severity if SEVERITY_RANK[severity] < SEVERITY_RANK[existing.severity] else existing.severity
                dates = [date for date in (existing.published, published) if date is not None]
                best_pub = min(dates) if dates else None
                best_url = existing.url or url
                best_target = existing.target or target
                deduped[key] = Finding(image_name, vuln_id, pkg_name, installed, fixed, best_sev, best_pub, best_url, best_target)
    return list(deduped.values())


def matching_tool_pins(findings_group: list[Finding]) -> tuple[str, ...]:
    matched: set[str] = set()
    for item in findings_group:
        pkg_lower = item.pkg_name.lower()
        target_name = Path(item.target).name.lower() if item.target else ""
        for tool, names in TOOL_PIN_MODULES.items():
            if any(pkg_lower == name or pkg_lower.startswith(f"{name}/") for name in names):
                matched.add(tool)
        if target_name in TOOL_PIN_BINARIES:
            matched.add(target_name)
    return tuple(sorted(matched))


def compute_due_date(dates: list[datetime.date], today: datetime.date) -> tuple[datetime.date, str, bool]:
    if dates:
        earliest = min(dates)
        return earliest + datetime.timedelta(days=DUE_DAYS), PUBLISHED_DUE_SOURCE.format(date=earliest.strftime(DATE_FORMAT)), False
    return today + datetime.timedelta(days=DUE_DAYS), FALLBACK_DUE_SOURCE, True


def _format_vuln_link(vuln_id: str, url: str) -> str:
    label = as_code(vuln_id)
    return f"[{label}]({url})" if url else label


def _cap_body(body: str) -> str:
    if len(body) <= MAX_BODY_CHARS:
        return body
    note = TRUNCATION_NOTE.format(limit=MAX_BODY_CHARS)
    keep = MAX_BODY_CHARS - len(note)
    return body[:keep].rstrip() + note


def _severity_breakdown(severities: list[str]) -> str:
    parts = [f"{severities.count(sev)} {sev.capitalize()}" for sev in ALERT_SEVERITIES if sev in severities]
    return " and ".join(parts)


def _metadata_markers(marker_key: str, release: str, images: tuple[str, ...]) -> list[str]:
    markers = [MARKER_TEMPLATE.format(key=marker_key)]
    if release:
        markers.append(RELEASE_MARKER_TEMPLATE.format(release=safe_token(release)))
    image_tokens = SPACE.join(safe_token(image) for image in images)
    if image_tokens:
        image_marker = IMAGES_MARKER_TEMPLATE.format(images=image_tokens)
        if len(image_marker) <= MAX_IMAGES_MARKER_CHARS:
            markers.append(image_marker)
    return markers


def _render_fix_body(
    marker_key: str,
    pkg_name: str,
    fixed: str,
    severity: str,
    due_date: datetime.date,
    due_source: str,
    release: str,
    group: list[Finding],
    tool_pins: tuple[str, ...],
    repo: str,
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    images = tuple(sorted({item.image for item in group}))
    installed = sorted({item.installed for item in group if item.installed})
    installed_text = COMMA_JOIN.join(as_code(ver) for ver in installed) if installed else as_code(UNKNOWN_VALUE)

    by_vuln: dict[str, tuple[str, str, datetime.date | None]] = {}
    for item in group:
        prev = by_vuln.get(item.vuln_id)
        if prev is None:
            by_vuln[item.vuln_id] = (item.severity, item.url, item.published)
        else:
            sev = item.severity if SEVERITY_RANK[item.severity] < SEVERITY_RANK[prev[0]] else prev[0]
            pub_dates = [d for d in (prev[2], item.published) if d is not None]
            by_vuln[item.vuln_id] = (sev, prev[1] or item.url, min(pub_dates) if pub_dates else None)
    sorted_vulns = sorted(by_vuln.items(), key=lambda pair: (SEVERITY_RANK[pair[1][0]], pair[0]))
    breakdown = _severity_breakdown([info[0] for _, info in sorted_vulns])

    lines = [
        *_metadata_markers(marker_key, release, images),
        "",
        f"Bump {as_code(pkg_name)} from {installed_text} to {as_code(fixed)} to resolve {breakdown} finding(s).",
        "",
        f"- **Highest severity:** {severity}",
        f"- **Due:** {due_date.strftime(DATE_FORMAT)} ({due_source})",
        f"- **Current version(s):** {installed_text}",
        f"- **Fixed version:** {as_code(fixed)}",
    ]
    if release:
        lines.append(f"- **Release scanned:** {as_code(release)}")
    lines.extend(["", "## Affected images", ""])
    for image in images[:MAX_ITEMS_SHOWN]:
        lines.append(f"- {as_code(image)}")
    if len(images) > MAX_ITEMS_SHOWN:
        lines.append(f"- and {len(images) - MAX_ITEMS_SHOWN} more")

    lines.extend(["", "## Vulnerabilities", "", "| ID | Severity | Published |", "| --- | --- | --- |"])
    for vuln_id, (sev, url, published) in sorted_vulns[:MAX_ITEMS_SHOWN]:
        pub_text = published.strftime(DATE_FORMAT) if published else UNKNOWN_VALUE
        lines.append(f"| {_format_vuln_link(vuln_id, url)} | {sev} | {pub_text} |")
    if len(sorted_vulns) > MAX_ITEMS_SHOWN:
        lines.append(f"\n_and {len(sorted_vulns) - MAX_ITEMS_SHOWN} more vulnerabilities in this package._")

    if tool_pins:
        cmd = TOOL_PIN_DISPATCH_CMD.format(repo=repo)
        tools_text = COMMA_JOIN.join(as_code(tool) for tool in tool_pins)
        lines.extend(
            [
                "",
                "## Tool pin dispatch",
                "",
                (
                    f"This finding affects Dockerfile tool pin(s): {tools_text}. "
                    "To generate a `tool-pin-patch` artifact immediately without waiting for the 7-day cooldown "
                    "(for manual application; no PR or `ci:tool-pin` issue is opened automatically), run:"
                ),
                "",
                f"```bash\n{cmd}\n```",
            ]
        )

    lines.extend(
        [
            "",
            "## Done when",
            "",
            f"- [ ] {as_code(pkg_name)} is updated to {as_code(fixed)} (or newer) in all affected images.",
            f"- [ ] The image scan in `{IMAGE_SCAN_WORKFLOW}` no longer reports these findings.",
            "",
            f"_Filed automatically by `{SCRIPT_REPO_PATH}` from `{IMAGE_SCAN_WORKFLOW}`._",
            "",
        ]
    )
    return _cap_body(LF.join(lines)), tuple(vid for vid, _ in sorted_vulns), images


def _render_vex_body(
    marker_key: str,
    vuln_id: str,
    severity: str,
    due_date: datetime.date,
    due_source: str,
    release: str,
    group: list[Finding],
) -> tuple[str, tuple[str, ...]]:
    url = next((item.url for item in group if item.url), "")
    images = tuple(sorted({item.image for item in group}))
    packages = sorted({(item.pkg_name, item.installed) for item in group})

    lines = [
        *_metadata_markers(marker_key, release, images),
        "",
        f"{_format_vuln_link(vuln_id, url)} is reported as {severity} with no upstream fix available yet, and is not covered by `{OPENVEX_REPO_PATH}` for the first-party image(s) below.",
        "",
        f"- **Severity:** {severity}",
        f"- **Due:** {due_date.strftime(DATE_FORMAT)} ({due_source})",
        "- **Status:** No upstream fix reported; requires human security-approver assessment.",
    ]
    if release:
        lines.append(f"- **Release scanned:** {as_code(release)}")
    lines.extend(["", "## Images missing OpenVEX coverage", ""])
    for image in images[:MAX_ITEMS_SHOWN]:
        lines.append(f"- {as_code(image)}")
    if len(images) > MAX_ITEMS_SHOWN:
        lines.append(f"- and {len(images) - MAX_ITEMS_SHOWN} more")

    lines.extend(["", "## Affected packages", "", "| Package | Installed version |", "| --- | --- |"])
    for pkg_name, installed in packages[:MAX_ITEMS_SHOWN]:
        lines.append(f"| {as_table_cell(pkg_name)} | {as_table_cell(installed or UNKNOWN_VALUE)} |")
    if len(packages) > MAX_ITEMS_SHOWN:
        lines.append(f"\n_and {len(packages) - MAX_ITEMS_SHOWN} more packages._")

    lines.extend(
        [
            "",
            "## Done when",
            "",
            f"- [ ] A maintainer adds an OpenVEX statement for {as_code(vuln_id)} covering the missing image(s) to `{OPENVEX_REPO_PATH}` (with `not_affected` justification or `affected` action statement), or an upstream fix supersedes this issue.",
            "- [ ] A `security-approvers` reviewer approves the change.",
            "",
            f"_Filed automatically by `{SCRIPT_REPO_PATH}` from `{IMAGE_SCAN_WORKFLOW}`._",
            "",
        ]
    )
    return _cap_body(LF.join(lines)), images


def build_candidates(
    all_findings: list[Finding],
    covered_vex: set[tuple[str, str]],
    today: datetime.date,
    repo: str,
    release: str = "",
    assignee: str | None = None,
    vex_images: set[str] | None = None,
) -> list[IssueCandidate]:
    """Group findings into fixable remediation candidates and unfixed OpenVEX candidates."""
    release_clean = collapse_ws(release)
    fix_groups: dict[tuple[str, str], list[Finding]] = {}
    vex_groups: dict[str, list[Finding]] = {}

    for item in all_findings:
        if item.fixed:
            fix_groups.setdefault((item.pkg_name, item.fixed), []).append(item)
        else:
            if item.severity not in VEX_SEVERITIES:
                continue
            if vex_images is not None and item.image not in vex_images:
                continue
            if (item.vuln_id.upper(), item.image) in covered_vex:
                continue
            vex_groups.setdefault(item.vuln_id, []).append(item)

    candidates: list[IssueCandidate] = []
    for (pkg_name, fixed), group in fix_groups.items():
        pkg_tok = safe_token(pkg_name)
        fix_tok = safe_token(fixed_for_key(fixed))
        marker_key = f"{KIND_FIX}{KEY_SEP}{pkg_tok}{KEY_SEP}{fix_tok}"
        severity = min((item.severity for item in group), key=lambda s: SEVERITY_RANK[s])
        dates = [item.published for item in group if item.published is not None]
        due_date, due_source, is_fallback = compute_due_date(dates, today)
        vuln_count = len({item.vuln_id for item in group})
        count_label = f"{vuln_count} CVE" if vuln_count == 1 else f"{vuln_count} CVEs"
        title = sanitize_title(TITLE_FIX.format(pkg=pkg_name, fixed=fixed, severity=severity, count_label=count_label))
        tool_pins = matching_tool_pins(group)
        body, vuln_ids, images = _render_fix_body(
            marker_key, pkg_name, fixed, severity, due_date, due_source, release_clean, group, tool_pins, repo
        )
        candidates.append(
            IssueCandidate(
                kind=KIND_FIX,
                marker_key=marker_key,
                label=LABEL_REMEDIATION,
                severity=severity,
                due_date=due_date,
                due_is_fallback=is_fallback,
                title=title,
                body=body,
                search_term=pkg_name,
                vuln_ids=vuln_ids,
                pkg_token=pkg_tok,
                assignee=assignee or None,
                tool_pins=tool_pins,
                release=release_clean,
                images=images,
            )
        )

    for vuln_id, group in vex_groups.items():
        marker_key = f"{KIND_VEX}{KEY_SEP}{safe_token(vuln_id)}"
        severity = min((item.severity for item in group), key=lambda s: SEVERITY_RANK[s])
        dates = [item.published for item in group if item.published is not None]
        due_date, due_source, is_fallback = compute_due_date(dates, today)
        title = sanitize_title(TITLE_VEX.format(vuln_id=vuln_id, severity=severity))
        body, images = _render_vex_body(marker_key, vuln_id, severity, due_date, due_source, release_clean, group)
        candidates.append(
            IssueCandidate(
                kind=KIND_VEX,
                marker_key=marker_key,
                label=LABEL_VEX,
                severity=severity,
                due_date=due_date,
                due_is_fallback=is_fallback,
                title=title,
                body=body,
                search_term=vuln_id,
                vuln_ids=(vuln_id,),
                assignee=None,
                release=release_clean,
                images=images,
            )
        )

    return sorted(
        candidates,
        key=lambda item: (SEVERITY_RANK[item.severity], KIND_RANK[item.kind], item.due_date, item.marker_key),
    )


def extract_marker_key(body: str | None) -> str | None:
    match = MARKER_RE.search(body or "")
    return match.group(1) if match else None


def extract_recorded_release(body: str | None) -> str:
    text = (body or "").replace(CRLF, LF)
    match = RELEASE_MARKER_RE.search(text)
    if match:
        return match.group(1).strip()
    line_match = RELEASE_LINE_RE.search(text)
    if line_match:
        return safe_token(line_match.group(1))
    return ""


def extract_recorded_images(body: str | None) -> set[str] | None:
    """Return recorded image tokens from a closed issue, or `None` if missing or truncated."""
    text = (body or "").replace(CRLF, LF)
    match = IMAGES_MARKER_RE.search(text)
    if match:
        tokens = set(match.group(1).split())
        return tokens or None
    in_section = False
    found: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if stripped in IMAGE_SECTION_HEADERS:
            in_section = True
            continue
        if not in_section:
            continue
        if stripped.startswith(SECTION_HEADING_PREFIX):
            break
        if not stripped:
            continue
        if MORE_ITEMS_RE.match(stripped):
            return None
        bullet = IMAGE_BULLET_RE.match(stripped)
        if bullet:
            found.add(safe_token(bullet.group(1)))
    return found or None


def _closed_issue_covers_candidate(issue: dict, candidate: IssueCandidate) -> bool:
    """Return True only when a closed issue records the same release and every affected image."""
    body = str(issue.get("body") or "")
    candidate_release = safe_token(candidate.release) if candidate.release else ""
    if extract_recorded_release(body) != candidate_release:
        return False
    recorded_images = extract_recorded_images(body)
    if not recorded_images:
        return False
    candidate_images = {safe_token(image) for image in candidate.images}
    return bool(candidate_images) and candidate_images.issubset(recorded_images)


def is_bot_created(issue: dict) -> bool:
    user = issue.get("user")
    return isinstance(user, dict) and user.get("login") == BOT_LOGIN


def is_human_claimed(issue: dict, expected_assignee: str | None) -> bool:
    labels = [label["name"] if isinstance(label, dict) else label for label in issue.get("labels") or []]
    if NEEDS_HUMAN_LABEL in labels:
        return True
    logins: set[str] = set()
    for assignee in issue.get("assignees") or []:
        if isinstance(assignee, dict) and assignee.get("login"):
            logins.add(str(assignee["login"]))
    single = issue.get("assignee")
    if isinstance(single, dict) and single.get("login"):
        logins.add(str(single["login"]))
    if expected_assignee:
        logins.discard(expected_assignee)
    return bool(logins)


def title_mentions_term(title: str, term: str) -> bool:
    if not title or not term:
        return False
    pattern = re.compile(f"{TERM_BOUNDARY_LEFT}{re.escape(term)}{TERM_BOUNDARY_RIGHT}", re.IGNORECASE)
    return pattern.search(title) is not None


def _title_is_remediation_match(title: str, candidate: IssueCandidate) -> bool:
    if not title_mentions_term(title, candidate.search_term):
        return False
    if candidate.kind == KIND_VEX:
        return True
    if REMEDIATION_TITLE_RE.search(title):
        return True
    return any(title_mentions_term(title, vid) for vid in candidate.vuln_ids)


def preserve_fallback_due_line(existing_body: str, candidate: IssueCandidate) -> tuple[str, str]:
    """Keep an existing open issue's fallback due date so daily runs do not slip the SLA."""
    default_due = candidate.due_date.strftime(DATE_FORMAT)
    if not candidate.due_is_fallback:
        return candidate.body, default_due
    old_match = DUE_LINE_RE.search(existing_body or "")
    if not old_match or FALLBACK_DUE_MARKER not in old_match.group(2):
        return candidate.body, default_due
    preserved_line = old_match.group(0).rstrip("\r\t ")
    return DUE_LINE_RE.sub(lambda _: preserved_line, candidate.body, count=1), old_match.group(1)


def _body_lists_unscanned(body: str, unscanned: set[str]) -> list[str]:
    if not unscanned:
        return []
    return sorted(image for image in unscanned if IMAGE_BULLET_TEMPLATE.format(image=image) in body)


def _find_labelled_conflict(candidate: IssueCandidate, open_labelled: list[dict]) -> tuple[str, int] | None:
    """Return `(kind_label, number)` if an already-fetched open labelled human issue covers `candidate`."""
    pkg_prefix = f"{KIND_FIX}{KEY_SEP}{candidate.pkg_token}{KEY_SEP}" if candidate.kind == KIND_FIX else ""
    for issue in open_labelled:
        key = extract_marker_key(issue.get("body"))
        if key is not None:
            if pkg_prefix and key.startswith(pkg_prefix) and (not is_bot_created(issue) or is_human_claimed(issue, candidate.assignee)):
                return CONFLICT_ISSUE, issue["number"]
        elif title_mentions_term(str(issue.get("title") or ""), candidate.search_term) and (
            not is_bot_created(issue) or is_human_claimed(issue, candidate.assignee)
        ):
            return CONFLICT_ISSUE, issue["number"]
    return None


def _find_search_conflict(
    api: GitHubAPI,
    candidate: IssueCandidate,
    warnings: list[str],
    search_cache: dict[str, list[dict] | None],
    search_budget: list[int],
) -> tuple[str, int] | None:
    """Return `(kind_label, number)` if a GitHub title search finds an open PR or human issue."""
    term = candidate.search_term.strip()
    if len(term) < MIN_SEARCH_TERM_LEN or not SEARCH_TERM_RE.fullmatch(term):
        return None
    if term not in search_cache:
        if search_budget[0] >= MAX_SEARCH_CALLS:
            return None
        search_budget[0] += 1
        try:
            search_cache[term] = api.search_open_by_title(term)
        except (*TRANSPORT_ERRORS, BadAnswer, ValueError) as error:
            warnings.append(f"open issue/PR search failed for {term!r}: {error}")
            search_cache[term] = None
    items = search_cache[term]
    if not items:
        return None
    for item in items:
        title = str(item.get("title") or "")
        if not _title_is_remediation_match(title, candidate):
            continue
        if PULL_REQUEST_KEY in item:
            return CONFLICT_PR, item["number"]
        key = extract_marker_key(item.get("body"))
        if key is not None and is_bot_created(item):
            continue
        if not is_bot_created(item) or is_human_claimed(item, candidate.assignee):
            return CONFLICT_ISSUE, item["number"]
    return None


def _index_by_marker(issues_by_label: dict[str, list[dict]]) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    """Deduplicate issues across labels by number, returning `(open_by_marker, closed_by_marker)`."""
    seen: dict[int, dict] = {}
    for issues in issues_by_label.values():
        for issue in issues:
            seen.setdefault(issue["number"], issue)
    open_by_marker: dict[str, list[dict]] = {}
    closed_by_marker: dict[str, list[dict]] = {}
    for number in sorted(seen):
        issue = seen[number]
        key = extract_marker_key(issue.get("body"))
        if key is None:
            continue
        target = open_by_marker if issue["state"] == ISSUE_OPEN else closed_by_marker
        target.setdefault(key, []).append(issue)
    return open_by_marker, closed_by_marker


def sync_issues(
    api: GitHubAPI,
    candidates: list[IssueCandidate],
    max_issues: int,
    dry_run: bool,
    unscanned: set[str],
    warnings: list[str],
    counts: dict[str, int],
) -> set[str]:
    """Apply candidate issues against GitHub, updating `counts` in place and printing each action."""
    hit_tool_pins: set[str] = set()
    for candidate in candidates:
        if candidate.kind == KIND_FIX and candidate.tool_pins:
            hit_tool_pins.update(candidate.tool_pins)

    all_by_label = {
        LABEL_REMEDIATION: api.labelled_issues(LABEL_REMEDIATION),
        LABEL_VEX: api.labelled_issues(LABEL_VEX),
    }
    open_by_label = {label: [item for item in items if item["state"] == ISSUE_OPEN] for label, items in all_by_label.items()}
    open_by_marker, closed_by_marker = _index_by_marker(all_by_label)

    ensured_labels: set[str] = set()
    search_cache: dict[str, list[dict] | None] = {}
    search_budget = [0]
    created = 0

    for candidate in candidates:
        matched_open = open_by_marker.get(candidate.marker_key, [])
        if matched_open:
            if len(matched_open) > 1:
                extras = COMMA_JOIN.join(f"#{item['number']}" for item in matched_open[1:])
                print(f"note     {candidate.marker_key}: multiple open issues ({extras}); inspecting #{matched_open[0]['number']}", flush=True)
            issue = matched_open[0]
            number = issue["number"]
            if not is_bot_created(issue) or is_human_claimed(issue, candidate.assignee):
                counts[ACTION_SKIP] += 1
                print(f"skip     #{number} ({candidate.marker_key}: human-owned or claimed)", flush=True)
                continue
            existing_body = str(issue.get("body") or "")
            existing_title = str(issue.get("title") or "")
            normalized_existing = existing_body.replace(CRLF, LF)
            missing_images = _body_lists_unscanned(normalized_existing, unscanned)
            if missing_images:
                counts[ACTION_KEEP] += 1
                names = COMMA_JOIN.join(missing_images)
                print(f"keep     #{number} ({candidate.marker_key}: unscanned image(s) {names}; not overwriting)", flush=True)
                continue
            new_body, effective_due = preserve_fallback_due_line(normalized_existing, candidate)
            if new_body == normalized_existing and candidate.title == existing_title:
                counts[ACTION_KEEP] += 1
                print(f"keep     #{number} ({candidate.marker_key}: unchanged)", flush=True)
                continue
            print(f"update   #{number} ({candidate.marker_key}: {candidate.severity}, due {effective_due})", flush=True)
            if not dry_run:
                api.update_issue(number, candidate.title, new_body)
            counts[ACTION_UPDATE] += 1
            continue

        matched_closed = closed_by_marker.get(candidate.marker_key, [])
        covering_closed = [item for item in matched_closed if _closed_issue_covers_candidate(item, candidate)]
        if covering_closed:
            counts[ACTION_SKIP] += 1
            print(f"skip     {candidate.marker_key}: closed issue #{covering_closed[-1]['number']} already tracks this", flush=True)
            continue

        conflict = _find_labelled_conflict(candidate, open_by_label[candidate.label])
        if conflict is not None:
            reason, number = conflict
            counts[ACTION_SKIP] += 1
            print(f"skip     {candidate.marker_key}: covered by {reason} #{number}", flush=True)
            continue

        if created >= max_issues:
            counts[ACTION_CAP] += 1
            print(f"cap      {candidate.marker_key}: deferred (reached --max-issues={max_issues})", flush=True)
            continue

        search_conflict = _find_search_conflict(api, candidate, warnings, search_cache, search_budget)
        if search_conflict is not None:
            reason, number = search_conflict
            counts[ACTION_SKIP] += 1
            print(f"skip     {candidate.marker_key}: covered by {reason} #{number}", flush=True)
            continue

        assignee_note = f", assignee {candidate.assignee}" if candidate.assignee else ""
        print(
            f"open     {candidate.marker_key} ({candidate.severity}, label {candidate.label}, due {candidate.due_date.strftime(DATE_FORMAT)}{assignee_note})",
            flush=True,
        )
        if dry_run:
            created += 1
            counts[ACTION_OPEN] += 1
            print(f"DRY-RUN title: {candidate.title}\nDRY-RUN label: {candidate.label}{assignee_note}\n{candidate.body}\n---", flush=True)
            continue
        if candidate.label not in ensured_labels:
            api.ensure_label(candidate.label)
            ensured_labels.add(candidate.label)
        created_issue = api.create_issue(candidate.title, candidate.body, candidate.label, candidate.assignee)
        created += 1
        counts[ACTION_OPEN] += 1
        if _is_issue(created_issue):
            open_by_marker.setdefault(candidate.marker_key, []).append(created_issue)

    return hit_tool_pins


def write_summary(
    summary_path: Path | None,
    counts: dict[str, int],
    hit_tool_pins: set[str],
    warnings: list[str],
    repo: str,
    dry_run: bool,
) -> None:
    if summary_path is None:
        return
    parts = [
        SUMMARY_HEAD,
        "",
        (
            f"Opened: {counts[ACTION_OPEN]}, updated: {counts[ACTION_UPDATE]}, "
            f"unchanged: {counts[ACTION_KEEP]}, skipped: {counts[ACTION_SKIP]}, "
            f"deferred by cap: {counts[ACTION_CAP]}."
        ),
    ]
    if hit_tool_pins:
        tools_text = COMMA_JOIN.join(f"`{tool}`" for tool in sorted(hit_tool_pins))
        cmd = TOOL_PIN_DISPATCH_CMD.format(repo=repo)
        parts.extend(
            [
                "",
                (
                    f"Fixable Critical/High finding(s) affect Dockerfile tool pin(s): {tools_text}. "
                    f"Dispatch `{TOOL_PIN_WORKFLOW}` with `skip_cooldown=true` to generate a `tool-pin-patch` "
                    "artifact for manual application (no PR or `ci:tool-pin` issue is opened automatically):"
                ),
                "",
                f"```bash\n{cmd}\n```",
            ]
        )
    if warnings:
        parts.extend(["", f"Warnings ({len(warnings)}): see the step log for details."])
    if dry_run:
        parts.extend(["", DRY_RUN_NOTE])
    with open(summary_path, "a", encoding="utf-8") as handle:
        handle.write(LF + LF.join(parts) + LF)


def ref_allowed_for_write(ref: str, event: str) -> bool:
    if event == PULL_REQUEST_EVENT:
        return False
    if ref == MAIN_REF:
        return True
    return event == RELEASE_EVENT and ref.startswith(TAG_REF_PREFIX)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--work", type=Path, help="image_scan.py work directory containing scan/*.json")
    source.add_argument("--results-dir", type=Path, help="directory containing full Trivy <image>.json files")
    parser.add_argument("--openvex", type=Path, default=DEFAULT_OPENVEX_PATH, help="path to openvex_statements.json")
    parser.add_argument("--inventory", type=Path, default=None, help="optional images.json used to restrict ci:cve-vex to first-party images")
    parser.add_argument("--release", default="", help="release tag being scanned (for example 0.62.0)")
    parser.add_argument("--repo", default=os.environ.get(REPO_ENV, DEFAULT_REPO), help=f"owner/name (default: ${REPO_ENV})")
    parser.add_argument("--ref", default=os.environ.get(REF_ENV, ""), help=f"git ref (default: ${REF_ENV})")
    parser.add_argument("--event", default=os.environ.get(EVENT_ENV, ""), help=f"workflow event name (default: ${EVENT_ENV})")
    parser.add_argument("--assignee", default="", help="optional GitHub login assigned to fixable remediation issues")
    parser.add_argument("--max-issues", type=int, default=DEFAULT_MAX_ISSUES, help=f"max new issues per run (default: {DEFAULT_MAX_ISSUES})")
    parser.add_argument("--summary", type=Path, default=None, help=f"Markdown summary path (default: ${SUMMARY_ENV})")
    parser.add_argument("--dry-run", action="store_true", help="print planned actions and refuse non-GET API calls")
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    opener=urllib.request.urlopen,
    now: datetime.datetime | None = None,
    sleep=None,
) -> int:
    args = parse_args(argv)
    if args.max_issues < 0:
        log("--max-issues must be 0 or greater")
        return EXIT_FAILURE
    if not args.dry_run and not ref_allowed_for_write(args.ref, args.event):
        log(f"writes require {MAIN_REF} (or a {TAG_REF_PREFIX}* ref on {RELEASE_EVENT}); got ref={args.ref!r} event={args.event!r}. Use --dry-run.")
        return EXIT_FAILURE
    token = next((os.environ[name] for name in TOKEN_ENVS if os.environ.get(name)), None)
    if not token:
        log(f"{' or '.join(TOKEN_ENVS)} is not set")
        return EXIT_FAILURE

    results_dir = args.results_dir if args.results_dir is not None else args.work / SCAN_SUBDIR
    summary_path = args.summary
    if summary_path is None:
        env_summary = os.environ.get(SUMMARY_ENV)
        summary_path = Path(env_summary) if env_summary else None

    try:
        covered_vex = load_openvex_coverage(args.openvex)
        vex_images = load_first_party_images(args.inventory) if args.inventory is not None else None
    except (OSError, ValueError) as error:
        log(f"failed to load metadata file: {error}")
        return EXIT_FAILURE

    warnings: list[str] = []
    unscanned = load_unscanned_images(args.work)
    all_findings = load_trivy_findings(results_dir, warnings, unscanned)
    today = (now or datetime.datetime.now(datetime.timezone.utc)).date()
    assignee = args.assignee.strip() or None
    candidates = build_candidates(all_findings, covered_vex, today, args.repo, release=args.release, assignee=assignee, vex_images=vex_images)

    counts = {ACTION_OPEN: 0, ACTION_UPDATE: 0, ACTION_KEEP: 0, ACTION_SKIP: 0, ACTION_CAP: 0}
    hit_tool_pins: set[str] = {tool for item in candidates if item.kind == KIND_FIX for tool in item.tool_pins}
    api = GitHubAPI(args.repo, token, dry_run=args.dry_run, opener=opener, sleep=sleep)
    try:
        sync_issues(api, candidates, args.max_issues, args.dry_run, unscanned, warnings, counts)
    except (*TRANSPORT_ERRORS, DryRunWrite, BadAnswer, ValueError) as error:
        log(f"the run stopped: {error}")
        return EXIT_FAILURE
    finally:
        for warning in warnings:
            log(f"warning: {warning}")
        write_summary(summary_path, counts, hit_tool_pins, warnings, args.repo, args.dry_run)

    print(DRY_RUN_NOTE if args.dry_run else "Done.", flush=True)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
