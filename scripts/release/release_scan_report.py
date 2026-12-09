#!/usr/bin/env python3
"""Reports the Artifact Analysis vulnerability scan results of one release's images.

For each release image at the release tag in an Artifact Registry repository,
this script resolves the tag to its platform images, reads the scan state and
the vulnerability occurrences of each from the Container Analysis API, and
prints one table with a row per image (its scan state, its findings by
severity, TOTAL, and FIX AVAILABLE, the number with a fixed version), a TOTAL
row, and then the findings under the `--group-by` keys.

    python3 scripts/release/release_scan_report.py \\
      --version 1.2.3 --project PROJECT --location us --repository REPOSITORY \\
      --fix yes --group-by severity,cve

`--version`, `--project`, `--location` and `--repository` are required unless
`--from-json` is given. The image list is `REQUIRED_RELEASE_IMAGES` of
`scripts/release/common.sh`, of this checkout or of `--release-commit`;
`--image` names the images instead. The checkout's list can name an image a
release older than the checkout does not have; that image is `not published`,
and `--release-commit` with the release's tag or commit reads the list the
release had. `--release-commit` goes with neither `--image` nor `--from-json`.

It needs `crane` with credentials for the registry host (for Artifact Registry,
`gcloud auth configure-docker HOST` gives them), a `gcloud` credential that may
read the repository and its occurrences, and `git` for `--release-commit`.

A finding is one vulnerability in one version of one package of one image. The
platforms of an image that carry it are kept on the finding, so the same
finding in two platforms counts once. Its `severity` is the effective severity,
the distribution's own rating where it has one, which is what the filters, the
groups and the table count; `note_severity` is the rating of the vulnerability
note, often higher. `--min-severity` keeps the findings with no severity
(UNSPECIFIED): an unrated finding is not a low one. With `--severity` too,
`--severity` wins: only the severities it names are kept, UNSPECIFIED among
them only when it names it.

An image with no scan result is not an image with zero findings. Each platform
has a state: `scanned`, `pending`, `failed`, `unsupported` or `not scanned`
(Artifact Analysis has no record of it, or gives a status this script does not
know). An image the registry does not hold at the tag is `not published`. The
table and the CSV count the findings of `scanned` platforms only. An image with
no scanned platform shows `-`, not `0`. An image with some platforms scanned
and some not is `partial`: its counts, and the severity, fix and platforms of
each of its findings, cover the scanned platforms only. Both are named under
the table and on stderr. `(stale)` after a state means Artifact Analysis
stopped updating the image's findings (it does so for an image nobody pulled
for 30 days); they are as old as `last_scan`, which the JSON holds for each
platform. `(analysis errors)` after `scanned` means the scan finished and
reported errors, so its findings may be incomplete; stderr names the image.

Formats: `table`; `csv`, one row per counted finding the filters keep, with no
scan state; `json`, everything the script read (every image, platform, state
and finding, filtered or not) and the filters of the run under `filters`.
`--from-json` reads that file back, to filter and group again without a second
read of the API. `--group-by` is for the table only.

It reads only: the registry through `crane`, the API with the access token
`gcloud auth print-access-token` prints.

Exit codes: 0 with a report, also when an image has no scan result. 1 with no
report for a missing required argument, an image list that cannot be read (a
failed `git show` included), a `--from-json` file that cannot be read or is
not a report of this script, an `--image` name the `--from-json` report does
not hold, a registry, credential or API error, or a registry that holds none
of the images. 2 when the argument parser refuses an argument.

Standard library only, beside the `crane`, `gcloud` and `git` commands.
"""

import argparse
import collections
import concurrent.futures
import csv
import http.client
import io
import json
import pathlib
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

# Where the release image list lives, and the array that holds it: the list
# the release pipeline itself promotes and signs. The two patterns are the
# grammar `required_release_images_in_text` in common.sh and
# `parse_required_release_images` in tests/testing/release.py read;
# tests/test_release_scan_report.py runs one table of inputs through all three.
REPOSITORY_ROOT = pathlib.Path(__file__).resolve().parents[2]
IMAGE_LIST_REPOSITORY_PATH = "scripts/release/common.sh"
IMAGE_LIST_BLOCK_RE = re.compile(r"REQUIRED_RELEASE_IMAGES=\((.*?)\)", re.DOTALL)
IMAGE_LIST_ENTRY_RE = re.compile(r'^\s*"([^"\s]+)"\s*$', re.MULTILINE)
# `-C` so the commit is read in this repository whatever the caller's
# directory, and `--end-of-options` so a value that starts with `-` is a
# revision and not an option.
GIT_SHOW_COMMAND = ("git", "-C", str(REPOSITORY_ROOT), "show", "--end-of-options")

# How text is read and written, what an undecodable byte of an error body
# becomes, and the indent of the JSON report.
ENCODING = "utf-8"
DECODE_ERRORS = "replace"
JSON_INDENT = 2

# The commands this script runs, and how long one may take.
CRANE_MANIFEST_COMMAND = ("crane", "manifest")
CRANE_DIGEST_COMMAND = ("crane", "digest")
CRANE_CONFIG_COMMAND = ("crane", "config")
ACCESS_TOKEN_COMMAND = ("gcloud", "auth", "print-access-token")
COMMAND_TIMEOUT_SECONDS = 120
# What the registry answers for a tag or a repository it does not hold. Any
# other `crane` failure is an error, not a missing image.
REGISTRY_ABSENT_MARKERS = ("MANIFEST_UNKNOWN", "NAME_UNKNOWN")

# An Artifact Registry Docker host, and the URI Artifact Analysis files an
# image's occurrences under.
REGISTRY_HOST_FORMAT = "{location}-docker.pkg.dev"
RESOURCE_URI_FORMAT = "https://{repository}@{digest}"
# The API. Occurrences of a regional or multi-regional repository are under
# that location, not under the project alone.
OCCURRENCES_URL_FORMAT = "https://containeranalysis.googleapis.com/v1/projects/{project}/locations/{location}/occurrences"
OCCURRENCE_FILTER_FORMAT = 'kind="{kind}" AND resourceUrl="{resource}"'
KIND_VULNERABILITY = "VULNERABILITY"
KIND_DISCOVERY = "DISCOVERY"
# The largest page the API serves.
OCCURRENCES_PAGE_SIZE = 1000
HTTP_TIMEOUT_SECONDS = 60
# The request header that carries the access token, and its value.
TOKEN_HEADER = "Authorization"
BEARER_FORMAT = "Bearer {token}"
# How many platforms are read at once.
FETCH_WORKERS = 8

# The fields of a manifest and of an API response this script reads in more
# than one place.
MANIFEST_ENTRIES = "manifests"
MANIFEST_OS = "os"
MANIFEST_ARCHITECTURE = "architecture"
API_OCCURRENCES = "occurrences"
API_NEXT_PAGE_TOKEN = "nextPageToken"
API_EFFECTIVE_SEVERITY = "effectiveSeverity"
API_FULL_NAME = "fullName"

# An index entry that is not an image: the build attestation of a platform.
UNKNOWN_PLATFORM_PART = "unknown"
ATTESTATION_ANNOTATION = "vnd.docker.reference.type"
# A fixed version of this kind means "no version has the fix".
FIXED_VERSION_KIND_NONE = "MAXIMUM"
# Between the parts of a platform name and of a note name.
PATH_SEPARATOR = "/"

# The severities the API rates a finding with, worst first, and the one a
# finding with none of them gets (the API's own word for that is
# SEVERITY_UNSPECIFIED, or no field at all).
RATED_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "MINIMAL")
SEVERITY_UNSPECIFIED = "UNSPECIFIED"
SEVERITIES = (*RATED_SEVERITIES, SEVERITY_UNSPECIFIED)

# The states of a platform, and of an image the registry does not hold.
STATE_SCANNED = "scanned"
STATE_PENDING = "pending"
STATE_FAILED = "failed"
STATE_UNSUPPORTED = "unsupported"
STATE_NOT_SCANNED = "not scanned"
STATE_NOT_PUBLISHED = "not published"
# The API's `analysisStatus` values, by the state each one is. Any other value
# is `not scanned`: a status this script does not know is not a result.
ANALYSIS_STATUS_STATES = {
    "FINISHED_SUCCESS": STATE_SCANNED,
    "COMPLETE": STATE_SCANNED,
    "PENDING": STATE_PENDING,
    "SCANNING": STATE_PENDING,
    "FINISHED_FAILED": STATE_FAILED,
    "FINISHED_UNSUPPORTED": STATE_UNSUPPORTED,
}
# Artifact Analysis stops the updates of an image nobody pulled for 30 days;
# its findings are then as old as `last_scan`.
CONTINUOUS_ANALYSIS_INACTIVE = "INACTIVE"
STALE_SUFFIX = " (stale)"
# A finished scan whose discovery occurrence lists `analysisError` entries. The
# API reference describes the field; no image this script was run against had
# one, so what a real one means for the findings is not verified. The scan
# stays `scanned` and is marked, and stderr says its counts may be incomplete.
ERROR_SUFFIX = " (analysis errors)"
# Before the platform states of an image with scanned and unscanned platforms.
PARTIAL_PREFIX = "partial: "
PLATFORM_STATES = (
    STATE_SCANNED,
    STATE_PENDING,
    STATE_FAILED,
    STATE_UNSUPPORTED,
    STATE_NOT_SCANNED,
)

# The keys of the report `--format json` writes: the report, an image, a
# platform of an image.
KEY_VERSION = "version"
KEY_REGISTRY = "registry"
KEY_IMAGES = "images"
KEY_FINDINGS = "findings"
KEY_FILTERS = "filters"
# Where the image list of the report came from; only the checkout's can name
# an image the release never had.
KEY_IMAGE_LIST = "image_list"
IMAGE_LIST_CHECKOUT = "checkout"
IMAGE_LIST_COMMIT = "release-commit"
IMAGE_LIST_ARGUMENT = "image-argument"
KEY_PUBLISHED = "published"
KEY_PLATFORM = "platform"
KEY_DIGEST = "digest"
KEY_STATE = "state"
KEY_LAST_SCAN = "last_scan"
KEY_STALE = "stale"
KEY_ANALYSIS_ERROR = "analysis_error"
# The keys of a finding, which are also the CSV columns.
FIELD_IMAGE = "image"
FIELD_CVE = "cve"
FIELD_SEVERITY = "severity"
FIELD_NOTE_SEVERITY = "note_severity"
FIELD_CVSS = "cvss"
FIELD_FIX = "fix"
FIELD_PACKAGE = "package"
FIELD_VERSION = "version"
FIELD_FIXED_VERSION = "fixed_version"
FIELD_PACKAGE_TYPE = "package_type"
FIELD_PLATFORMS = "platforms"
FINDING_FIELDS = (
    FIELD_IMAGE,
    FIELD_CVE,
    FIELD_SEVERITY,
    FIELD_NOTE_SEVERITY,
    FIELD_CVSS,
    FIELD_FIX,
    FIELD_PACKAGE,
    FIELD_VERSION,
    FIELD_FIXED_VERSION,
    FIELD_PACKAGE_TYPE,
    FIELD_PLATFORMS,
)
# What makes two findings the same finding on two platforms.
FINDING_IDENTITY = (
    FIELD_IMAGE,
    FIELD_CVE,
    FIELD_PACKAGE,
    FIELD_VERSION,
    FIELD_PACKAGE_TYPE,
)
# What `--group-by` takes.
GROUP_KEYS = (FIELD_IMAGE, FIELD_SEVERITY, FIELD_FIX, FIELD_PACKAGE, FIELD_CVE)
FIX_YES = "yes"
FIX_NO = "no"

# The arguments a read of the registry and the API needs, and the filter
# arguments, by the names argparse gives them.
READ_ARGUMENTS = ("version", "project", "location", "repository")
ARGUMENT_MIN_SEVERITY = "min_severity"
FILTER_ARGUMENTS = (
    FIELD_IMAGE,
    FIELD_SEVERITY,
    ARGUMENT_MIN_SEVERITY,
    FIELD_FIX,
    FIELD_PACKAGE,
    FIELD_CVE,
)
MIN_SEVERITY_NOTE = " (findings with no severity are kept)"

FORMAT_TABLE = "table"
FORMAT_JSON = "json"
FORMAT_CSV = "csv"
FORMATS = (FORMAT_TABLE, FORMAT_JSON, FORMAT_CSV)
# The table's column headings beside the severities, and its last row's name.
HEADING_IMAGE = "IMAGE"
HEADING_STATE = "STATE"
HEADING_TOTAL = "TOTAL"
HEADING_FIX_AVAILABLE = "FIX AVAILABLE"
LIST_SEPARATOR = ","
NAME_SEPARATOR = ", "
PLATFORM_SEPARATOR = " "
COLUMN_GAP = "  "
NO_COUNT = "-"
GROUP_INDENT = "  "
PROGRAM = "release_scan_report"
EXIT_ERROR = 1


class ScanReportError(Exception):
    """A fault that leaves no report to print."""


def parse_image_list(text):
    """The names `REQUIRED_RELEASE_IMAGES` lists in a `common.sh` text."""
    block = IMAGE_LIST_BLOCK_RE.search(text)
    if not block:
        raise ScanReportError(
            f"{IMAGE_LIST_REPOSITORY_PATH} has no REQUIRED_RELEASE_IMAGES list"
        )
    lines = [line for line in block.group(1).splitlines() if line.strip()]
    names = IMAGE_LIST_ENTRY_RE.findall(block.group(1))
    if len(set(names)) != len(lines):
        raise ScanReportError(
            f"{IMAGE_LIST_REPOSITORY_PATH}: an entry of REQUIRED_RELEASE_IMAGES"
            " is not one quoted name on its own line, or a name is there twice"
        )
    if not names:
        raise ScanReportError(f"{IMAGE_LIST_REPOSITORY_PATH} lists no release image")
    return names


def run_command(command):
    """Runs a command; returns (exit code, stdout, stderr)."""
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, UnicodeDecodeError, subprocess.TimeoutExpired) as error:
        raise ScanReportError(f"cannot run {command[0]}: {error}") from error
    return done.returncode, done.stdout, done.stderr


def _checked(run, command):
    code, out, err = run(command)
    if code != 0:
        raise ScanReportError(
            f"{' '.join(command)} failed: {err.strip() or out.strip()}"
        )
    return out


def release_images(release_commit, run):
    """The release image names, of the checkout or of a commit."""
    if release_commit:
        revision = f"{release_commit}:{IMAGE_LIST_REPOSITORY_PATH}"
        text = _checked(run, (*GIT_SHOW_COMMAND, revision))
    else:
        path = REPOSITORY_ROOT / IMAGE_LIST_REPOSITORY_PATH
        try:
            text = path.read_text(encoding=ENCODING)
        except (OSError, UnicodeDecodeError) as error:
            raise ScanReportError(f"cannot read {path}: {error}") from error
    return parse_image_list(text)


def _parse_json(text, what):
    try:
        return json.loads(text)
    except ValueError as error:
        raise ScanReportError(f"{what} is not JSON: {error}") from error


def resolve_platforms(repository, version, run):
    """The (platform, digest) pairs of an image tag, or None when the registry does not hold it."""
    reference = f"{repository}:{version}"
    code, out, err = run((*CRANE_MANIFEST_COMMAND, reference))
    if code != 0:
        if any(marker in err for marker in REGISTRY_ABSENT_MARKERS):
            return None
        raise ScanReportError(f"cannot read the manifest of {reference}: {err.strip()}")
    manifest = _parse_json(out, f"the manifest of {reference}")
    try:
        if MANIFEST_ENTRIES not in manifest:
            digest = _checked(run, (*CRANE_DIGEST_COMMAND, reference)).strip()
            config = _parse_json(
                _checked(run, (*CRANE_CONFIG_COMMAND, reference)),
                f"the config of {reference}",
            )
            return [(_platform_name(config), digest)]
        platforms = _index_platforms(manifest)
    except (AttributeError, KeyError, TypeError) as error:
        raise ScanReportError(
            f"the manifest of {reference} is not one this script can read: {error!r}"
        ) from error
    if not platforms:
        raise ScanReportError(f"the index of {reference} lists no platform image")
    return platforms


def _index_platforms(index):
    platforms = []
    for entry in index[MANIFEST_ENTRIES]:
        platform = entry.get("platform") or {}
        if ATTESTATION_ANNOTATION in (entry.get("annotations") or {}):
            continue
        named = (platform.get(MANIFEST_OS), platform.get(MANIFEST_ARCHITECTURE))
        if UNKNOWN_PLATFORM_PART in named:
            continue
        platforms.append((_platform_name(platform), entry["digest"]))
    return platforms


def _platform_name(platform):
    parts = [
        platform.get(MANIFEST_OS),
        platform.get(MANIFEST_ARCHITECTURE),
        platform.get("variant"),
    ]
    return PATH_SEPARATOR.join(part for part in parts if part) or UNKNOWN_PLATFORM_PART


def http_get_json(url, token):
    """One authenticated GET of the API."""
    request = urllib.request.Request(
        url, headers={TOKEN_HEADER: BEARER_FORMAT.format(token=token)}
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            body = response.read()
    except urllib.error.HTTPError as error:
        detail = error.read().decode(ENCODING, errors=DECODE_ERRORS).strip()
        raise ScanReportError(
            f"the Container Analysis API answered {error.code}: {detail}"
        ) from error
    except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
        raise ScanReportError(
            f"cannot reach the Container Analysis API: {error}"
        ) from error
    return _parse_json(body, "the Container Analysis API response")


def list_occurrences(project, location, kind, resource, fetch):
    """Every occurrence of one kind for one resource URI, across pages."""
    base = OCCURRENCES_URL_FORMAT.format(project=project, location=location)
    query = {
        "filter": OCCURRENCE_FILTER_FORMAT.format(kind=kind, resource=resource),
        "pageSize": str(OCCURRENCES_PAGE_SIZE),
    }
    occurrences = []
    while True:
        page = fetch(f"{base}?{urllib.parse.urlencode(query)}")
        if not isinstance(page, dict):
            raise ScanReportError(
                "the Container Analysis API response is not an object"
            )
        found = page.get(API_OCCURRENCES) or []
        if not isinstance(found, list) or not all(isinstance(o, dict) for o in found):
            raise ScanReportError(
                "the Container Analysis API response lists no occurrence objects"
            )
        occurrences.extend(found)
        if not page.get(API_NEXT_PAGE_TOKEN):
            return occurrences
        query["pageToken"] = page[API_NEXT_PAGE_TOKEN]


def platform_state(discoveries):
    """What the discovery occurrences of a platform say of its scan, as the platform's keys."""
    discovery = {}
    if discoveries:
        newest = max(discoveries, key=lambda found: found.get("updateTime", ""))
        discovery = newest.get("discovery") or {}
    state = ANALYSIS_STATUS_STATES.get(
        discovery.get("analysisStatus"), STATE_NOT_SCANNED
    )
    return {
        KEY_STATE: state,
        KEY_LAST_SCAN: discovery.get("lastScanTime", ""),
        KEY_STALE: discovery.get("continuousAnalysis") == CONTINUOUS_ANALYSIS_INACTIVE,
        KEY_ANALYSIS_ERROR: state == STATE_SCANNED
        and bool(discovery.get("analysisError")),
    }


def _rated(value):
    """A severity the API gave, or None for an absent or unspecified one."""
    return value if value in RATED_SEVERITIES else None


def occurrence_findings(image, platform, occurrence):
    """One finding per package issue of a vulnerability occurrence."""
    vulnerability = occurrence.get("vulnerability") or {}
    cve = occurrence.get("noteName", "").rsplit(PATH_SEPARATOR, 1)[-1]
    note_severity = _rated(vulnerability.get("severity"))
    occurrence_severity = _rated(vulnerability.get(API_EFFECTIVE_SEVERITY))
    findings = []
    for issue in vulnerability.get("packageIssue") or []:
        fixed = issue.get("fixedVersion") or {}
        fixed_version = fixed.get(API_FULL_NAME, "")
        if fixed.get("kind") == FIXED_VERSION_KIND_NONE:
            fixed_version = ""
        severity = (
            _rated(issue.get(API_EFFECTIVE_SEVERITY))
            or occurrence_severity
            or note_severity
            or SEVERITY_UNSPECIFIED
        )
        findings.append(
            {
                FIELD_IMAGE: image,
                FIELD_CVE: cve,
                FIELD_SEVERITY: severity,
                FIELD_NOTE_SEVERITY: note_severity or SEVERITY_UNSPECIFIED,
                FIELD_CVSS: _score(vulnerability.get("cvssScore")),
                FIELD_FIX: FIX_YES if fixed_version else FIX_NO,
                FIELD_PACKAGE: issue.get("affectedPackage", ""),
                FIELD_VERSION: (issue.get("affectedVersion") or {}).get(
                    API_FULL_NAME, ""
                ),
                FIELD_FIXED_VERSION: fixed_version,
                FIELD_PACKAGE_TYPE: issue.get("packageType", ""),
                FIELD_PLATFORMS: [platform],
            }
        )
    return findings


def _score(value):
    """The value as a score, or None for a value that is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def merge_findings(findings):
    """Joins the copies of a finding that differ only in platform.

    The worst of each severity, the highest score and a fixed version win.
    """
    merged = {}
    for finding in findings:
        identity = tuple(finding[field] for field in FINDING_IDENTITY)
        kept = merged.get(identity)
        if kept is None:
            merged[identity] = dict(finding)
            merged[identity][FIELD_PLATFORMS] = list(finding[FIELD_PLATFORMS])
            continue
        kept[FIELD_PLATFORMS] = sorted(
            set(kept[FIELD_PLATFORMS]) | set(finding[FIELD_PLATFORMS])
        )
        for field in (FIELD_SEVERITY, FIELD_NOTE_SEVERITY):
            if _rank(finding[field]) < _rank(kept[field]):
                kept[field] = finding[field]
        scores = [
            score
            for score in (kept[FIELD_CVSS], finding[FIELD_CVSS])
            if isinstance(score, (int, float))
        ]
        kept[FIELD_CVSS] = max(scores, default=None)
        if finding[FIELD_FIX] == FIX_YES and kept[FIELD_FIX] == FIX_NO:
            kept[FIELD_FIX] = FIX_YES
            kept[FIELD_FIXED_VERSION] = finding[FIELD_FIXED_VERSION]
    return sorted(merged.values(), key=_finding_order)


def _rank(severity):
    return SEVERITIES.index(severity)


def _finding_order(finding):
    return (
        finding[FIELD_IMAGE],
        _rank(finding[FIELD_SEVERITY]),
        finding[FIELD_CVE],
        finding[FIELD_PACKAGE],
        finding[FIELD_VERSION],
    )


def collect(args, images, image_list, run, fetch):
    """Reads the registry and the API; returns the report data.

    The copies of a finding are joined over an image's scanned platforms, and
    apart from them over its other platforms, so a finding the report counts
    takes nothing from a platform with no finished scan.
    """
    host = REGISTRY_HOST_FORMAT.format(location=args.location)
    registry = f"{host}/{args.project}/{args.repository}"
    image_records = []
    jobs = []
    for image in images:
        repository = f"{registry}/{image}"
        platforms = resolve_platforms(repository, args.version, run)
        record = {
            FIELD_IMAGE: image,
            KEY_PUBLISHED: platforms is not None,
            FIELD_PLATFORMS: [],
        }
        image_records.append(record)
        for platform, digest in platforms or []:
            entry = {KEY_PLATFORM: platform, KEY_DIGEST: digest}
            record[FIELD_PLATFORMS].append(entry)
            resource = RESOURCE_URI_FORMAT.format(repository=repository, digest=digest)
            jobs.append((image, entry, resource))
    if not jobs:
        raise ScanReportError(
            f"{registry} holds none of the {len(images)} images at {args.version}"
        )

    def read(job):
        image, entry, resource = job
        discoveries = list_occurrences(
            args.project, args.location, KIND_DISCOVERY, resource, fetch
        )
        vulnerabilities = list_occurrences(
            args.project, args.location, KIND_VULNERABILITY, resource, fetch
        )
        try:
            entry.update(platform_state(discoveries))
            found = []
            for occurrence in vulnerabilities:
                found.extend(
                    occurrence_findings(image, entry[KEY_PLATFORM], occurrence)
                )
        except (AttributeError, KeyError, TypeError) as error:
            raise ScanReportError(
                "the Container Analysis API response for"
                f" {resource} is not one this script can read: {error!r}"
            ) from error
        return entry[KEY_STATE] == STATE_SCANNED, found

    counted, uncounted = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        for is_scanned, found in pool.map(read, jobs):
            (counted if is_scanned else uncounted).extend(found)
    findings = merge_findings(counted) + merge_findings(uncounted)
    return {
        KEY_VERSION: args.version,
        KEY_REGISTRY: registry,
        KEY_IMAGE_LIST: image_list,
        KEY_IMAGES: image_records,
        KEY_FINDINGS: sorted(findings, key=_finding_order),
    }


def load_report(path):
    """A report `--format json` wrote."""
    try:
        text = pathlib.Path(path).read_text(encoding=ENCODING)
    except (OSError, UnicodeDecodeError) as error:
        raise ScanReportError(f"cannot read {path}: {error}") from error
    data = _parse_json(text, path)
    try:
        _check_report(data)
    except KeyError as error:
        problem = f"it has no {error}"
    except (AttributeError, TypeError, ValueError) as error:
        problem = str(error)
    else:
        return data
    raise ScanReportError(f"{path} is not a report this script wrote: {problem}")


def _check_report(data):
    """Raises on a report the renderers would fail on or miscount."""
    if not isinstance(data, dict):
        raise ValueError("it is not an object")
    for key in (KEY_VERSION, KEY_REGISTRY):
        if not isinstance(data[key], str):
            raise ValueError(f"{key} is not a string")
    for key in (KEY_IMAGES, KEY_FINDINGS):
        if not isinstance(data[key], list):
            raise ValueError(f"{key} is not a list")
    for record in data[KEY_IMAGES]:
        image = record[FIELD_IMAGE]
        if not isinstance(image, str) or not isinstance(record[KEY_PUBLISHED], bool):
            raise ValueError("an image has no name or no published flag")
        for entry in record[FIELD_PLATFORMS]:
            if not isinstance(entry[KEY_PLATFORM], str):
                raise ValueError(f"a platform of {image} has no name")
            if entry[KEY_STATE] not in PLATFORM_STATES:
                raise ValueError(f"{entry[KEY_STATE]!r} of {image} is not a state")
    for finding in data[KEY_FINDINGS]:
        for field in FINDING_FIELDS:
            if field == FIELD_PLATFORMS:
                if not isinstance(finding[field], list) or not all(
                    isinstance(platform, str) for platform in finding[field]
                ):
                    raise ValueError("the platforms of a finding are not names")
            elif field == FIELD_CVSS:
                if finding[field] is not None and (
                    isinstance(finding[field], bool)
                    or not isinstance(finding[field], (int, float))
                ):
                    raise ValueError(f"the {field} of a finding is not a number")
            elif not isinstance(finding[field], str):
                raise ValueError(f"the {field} of a finding is not a string")
        if finding[FIELD_SEVERITY] not in SEVERITIES:
            raise ValueError(f"{finding[FIELD_SEVERITY]!r} is not a severity")
        if finding[FIELD_FIX] not in (FIX_YES, FIX_NO):
            raise ValueError(f"{finding[FIELD_FIX]!r} is not {FIX_YES} or {FIX_NO}")


def scanned_platforms(record):
    """The platforms of an image that have a finished scan."""
    return [
        entry[KEY_PLATFORM]
        for entry in record[FIELD_PLATFORMS]
        if entry[KEY_STATE] == STATE_SCANNED
    ]


def unscanned_platforms(record):
    """`platform: state` for each platform of an image with no finished scan."""
    return [
        f"{entry[KEY_PLATFORM]}: {entry[KEY_STATE]}"
        for entry in record[FIELD_PLATFORMS]
        if entry[KEY_STATE] != STATE_SCANNED
    ]


def counted_findings(report):
    """The findings at least one scanned platform of their image carries."""
    scanned = {
        record[FIELD_IMAGE]: set(scanned_platforms(record))
        for record in report[KEY_IMAGES]
    }
    return [
        finding
        for finding in report[KEY_FINDINGS]
        if scanned.get(finding[FIELD_IMAGE], set()) & set(finding[FIELD_PLATFORMS])
    ]


def filter_findings(findings, filters):
    """The findings the filters keep.

    `--min-severity` keeps the unrated ones, unless `--severity` leaves them out.
    """
    severities = set(filters[FIELD_SEVERITY] or SEVERITIES)
    minimum = filters[ARGUMENT_MIN_SEVERITY]
    if minimum:
        severities &= set(SEVERITIES[: _rank(minimum) + 1]) | {SEVERITY_UNSPECIFIED}
    kept = []
    for finding in findings:
        if finding[FIELD_SEVERITY] not in severities:
            continue
        if filters[FIELD_FIX] and finding[FIELD_FIX] != filters[FIELD_FIX]:
            continue
        if any(
            filters[field] and finding[field] not in filters[field]
            for field in (FIELD_IMAGE, FIELD_PACKAGE, FIELD_CVE)
        ):
            continue
        kept.append(finding)
    return kept


def describe_filters(filters):
    """The active filters as `name=value` words, or an empty string."""
    words = []
    for name in FILTER_ARGUMENTS:
        value = filters[name]
        if not value:
            continue
        if isinstance(value, list):
            value = LIST_SEPARATOR.join(value)
        note = ""
        if name == ARGUMENT_MIN_SEVERITY and not filters[FIELD_SEVERITY]:
            note = MIN_SEVERITY_NOTE
        words.append(f"{name.replace('_', '-')}={value}{note}")
    return COLUMN_GAP.join(words)


def image_state(record):
    """One image's state, in words: the platforms' common state, or each platform's."""
    if not record[KEY_PUBLISHED]:
        return STATE_NOT_PUBLISHED
    states = {
        entry[KEY_PLATFORM]: entry[KEY_STATE]
        + (STALE_SUFFIX if entry.get(KEY_STALE) else "")
        + (ERROR_SUFFIX if entry.get(KEY_ANALYSIS_ERROR) else "")
        for entry in record[FIELD_PLATFORMS]
    }
    if len(set(states.values())) == 1:
        return next(iter(states.values()))
    each = NAME_SEPARATOR.join(
        f"{platform}: {state}" for platform, state in sorted(states.items())
    )
    partial = scanned_platforms(record) and unscanned_platforms(record)
    return (PARTIAL_PREFIX if partial else "") + each


def _table(rows):
    widths = [
        max(len(str(row[column])) for row in rows) for column in range(len(rows[0]))
    ]
    lines = []
    for row in rows:
        cells = [str(cell).ljust(width) for cell, width in zip(row, widths)]
        lines.append(COLUMN_GAP.join(cells).rstrip())
    return lines


def render_image_table(images, findings):
    """The per-image table: state, findings by severity, total, and how many have a fix."""
    counts = collections.defaultdict(collections.Counter)
    fixable = collections.Counter()
    for finding in findings:
        counts[finding[FIELD_IMAGE]][finding[FIELD_SEVERITY]] += 1
        fixable[finding[FIELD_IMAGE]] += finding[FIELD_FIX] == FIX_YES
    rows = [
        (
            HEADING_IMAGE,
            HEADING_STATE,
            *SEVERITIES,
            HEADING_TOTAL,
            HEADING_FIX_AVAILABLE,
        )
    ]
    totals = collections.Counter()
    fixable_total = 0
    blank = [NO_COUNT] * (len(SEVERITIES) + 2)
    any_result = False
    for record in sorted(images, key=lambda record: record[FIELD_IMAGE]):
        image = record[FIELD_IMAGE]
        if not scanned_platforms(record):
            rows.append((image, image_state(record), *blank))
            continue
        any_result = True
        by_severity = [counts[image][severity] for severity in SEVERITIES]
        rows.append(
            (image, image_state(record), *by_severity, sum(by_severity), fixable[image])
        )
        totals.update(counts[image])
        fixable_total += fixable[image]
    severity_totals = [totals[severity] for severity in SEVERITIES]
    if any_result:
        rows.append(
            (HEADING_TOTAL, "", *severity_totals, sum(severity_totals), fixable_total)
        )
    else:
        rows.append((HEADING_TOTAL, "", *blank))
    return _table(rows)


def render_groups(findings, group_by):
    """The findings under one heading per combination of the `group_by` keys."""
    columns = [field for field in FINDING_FIELDS if field not in group_by]
    groups = collections.defaultdict(list)
    for finding in findings:
        groups[tuple(finding[key] for key in group_by)].append(finding)

    def order(key):
        return tuple(
            _rank(part) if name == FIELD_SEVERITY else part
            for name, part in zip(group_by, key)
        )

    lines = []
    for key in sorted(groups, key=order):
        members = groups[key]
        heading = COLUMN_GAP.join(f"{name}={part}" for name, part in zip(group_by, key))
        images = {finding[FIELD_IMAGE] for finding in members}
        lines.append("")
        lines.append(f"{heading}  ({len(members)} findings in {len(images)} images)")
        rows = [tuple(column.upper() for column in columns)]
        rows.extend(
            tuple(_cell(finding[column]) for column in columns) for finding in members
        )
        lines.extend(GROUP_INDENT + line for line in _table(rows))
    return lines


def _cell(value):
    if value is None:
        return ""
    return PLATFORM_SEPARATOR.join(value) if isinstance(value, list) else value


def scan_warnings(images):
    """(images with no scan result, `image (platform: state)` for partly scanned ones)."""
    without, partial = [], []
    for record in sorted(images, key=lambda record: record[FIELD_IMAGE]):
        if not scanned_platforms(record):
            without.append(record[FIELD_IMAGE])
        elif unscanned_platforms(record):
            missing = NAME_SEPARATOR.join(unscanned_platforms(record))
            partial.append(f"{record[FIELD_IMAGE]} ({missing})")
    return without, partial


def render_table(report, images, findings, filters, group_by):
    """The readable report."""
    lines = [f"Release {report[KEY_VERSION]} in {report[KEY_REGISTRY]}"]
    active = describe_filters(filters)
    if active:
        lines.append(f"Filters (the counts are of the findings they keep): {active}")
    lines.append("")
    lines.extend(render_image_table(images, findings))
    without, partial = scan_warnings(images)
    if without or partial:
        lines.append("")
    if without:
        lines.append(
            f"No scan result (not zero findings): {NAME_SEPARATOR.join(without)}"
        )
    if partial:
        lines.append(
            "Partly scanned (the counts cover the scanned platforms only): "
            + NAME_SEPARATOR.join(partial)
        )
    if group_by:
        lines.extend(render_groups(findings, group_by))
    return "\n".join(lines) + "\n"


def render_json(report, filters):
    """Everything read, filtered or not, with the filters of this run."""
    return json.dumps({**report, KEY_FILTERS: filters}, indent=JSON_INDENT) + "\n"


def render_csv(findings):
    """One row per finding."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(FINDING_FIELDS)
    for finding in findings:
        writer.writerow([_cell(finding[field]) for field in FINDING_FIELDS])
    return out.getvalue()


def _list_argument(choices=None, normalise=str):
    def parse(value):
        items = [normalise(item.strip()) for item in value.split(LIST_SEPARATOR)]
        items = list(dict.fromkeys(item for item in items if item))
        if not items:
            raise argparse.ArgumentTypeError("must name at least one value")
        for item in items:
            if choices and item not in choices:
                raise argparse.ArgumentTypeError(
                    f"{item!r} is not one of {NAME_SEPARATOR.join(choices)}"
                )
        return items

    return parse


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    severities = NAME_SEPARATOR.join(SEVERITIES)
    unless = "; required unless --from-json"
    parser.add_argument(
        "--version", help=f"the release tag of the images, for example 1.2.3{unless}"
    )
    parser.add_argument(
        "--project", help=f"the project of the Artifact Registry repository{unless}"
    )
    parser.add_argument(
        "--location", help=f"the location of the repository, for example us{unless}"
    )
    parser.add_argument(
        "--repository", help=f"the name of the Artifact Registry repository{unless}"
    )
    parser.add_argument(
        "--release-commit",
        help="read the release image list from this commit or tag, not the"
        " checkout; not with --image or --from-json",
    )
    parser.add_argument(
        "--from-json",
        help="read a report --format json wrote, not the registry and the API",
    )
    parser.add_argument(
        "--image",
        type=_list_argument(),
        help="these images, comma-separated: the ones to read, in place of the"
        " release list, or with --from-json the ones to show",
    )
    parser.add_argument(
        "--severity",
        type=_list_argument(SEVERITIES, str.upper),
        help=f"only these effective severities, comma-separated, from: {severities};"
        " with --min-severity too, this one decides whether"
        f" {SEVERITY_UNSPECIFIED} is kept",
    )
    parser.add_argument(
        "--min-severity",
        type=str.upper,
        choices=SEVERITIES,
        help="only this effective severity and worse; findings with no severity"
        f" ({SEVERITY_UNSPECIFIED}) are kept too, unless --severity leaves"
        " them out",
    )
    parser.add_argument(
        "--fix",
        choices=(FIX_YES, FIX_NO),
        help="only findings with, or without, a fixed version",
    )
    parser.add_argument(
        "--package", type=_list_argument(), help="only these packages, comma-separated"
    )
    parser.add_argument(
        "--cve",
        type=_list_argument(),
        help="only these vulnerability ids, comma-separated",
    )
    parser.add_argument(
        "--group-by",
        type=_list_argument(GROUP_KEYS),
        default=[],
        help="with --format table, list the findings under these keys,"
        f" comma-separated, from: {NAME_SEPARATOR.join(GROUP_KEYS)}",
    )
    parser.add_argument(
        "--format",
        choices=FORMATS,
        default=FORMAT_TABLE,
        help="table (the default); csv, one row per counted finding the filters"
        " keep and no scan state; json, everything read, unfiltered, with the"
        " filters recorded",
    )
    return parser


def build_report(args, run=run_command, fetch=None):
    """The report data, read back from a file or from the registry and the API."""
    if args.from_json:
        return load_report(args.from_json)
    missing = [name for name in READ_ARGUMENTS if not getattr(args, name)]
    if missing:
        raise ScanReportError(
            "missing " + NAME_SEPARATOR.join(f"--{name}" for name in missing)
        )
    if args.image:
        images, image_list = args.image, IMAGE_LIST_ARGUMENT
    else:
        images = release_images(args.release_commit, run)
        image_list = IMAGE_LIST_COMMIT if args.release_commit else IMAGE_LIST_CHECKOUT
    if fetch is None:
        token = _checked(run, ACCESS_TOKEN_COMMAND).strip()
        if not token:
            raise ScanReportError("gcloud printed no access token")

        def fetch(url):
            return http_get_json(url, token)

    return collect(args, images, image_list, run, fetch)


def main(argv=None, run=run_command, fetch=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.group_by and args.format != FORMAT_TABLE:
        parser.error(f"--group-by is for --format {FORMAT_TABLE} only")
    if args.release_commit and (args.image or args.from_json):
        parser.error("--release-commit goes with neither --image nor --from-json")
    try:
        report = build_report(args, run, fetch)
        held = {record[FIELD_IMAGE] for record in report[KEY_IMAGES]}
        unknown = [image for image in args.image or [] if image not in held]
        if unknown:
            raise ScanReportError(
                f"the report holds no image named {NAME_SEPARATOR.join(unknown)}"
            )
    except ScanReportError as error:
        print(f"{PROGRAM}: {error}", file=sys.stderr)
        return EXIT_ERROR
    filters = {name: getattr(args, name) for name in FILTER_ARGUMENTS}
    findings = filter_findings(counted_findings(report), filters)
    images = [
        record
        for record in report[KEY_IMAGES]
        if not args.image or record[FIELD_IMAGE] in args.image
    ]
    if args.format == FORMAT_JSON:
        sys.stdout.write(render_json(report, filters))
    elif args.format == FORMAT_CSV:
        sys.stdout.write(render_csv(findings))
    else:
        sys.stdout.write(render_table(report, images, findings, filters, args.group_by))
    without, partial = scan_warnings(images)
    for image in without:
        record = next(record for record in images if record[FIELD_IMAGE] == image)
        print(
            f"{PROGRAM}: {image} has no scan result: {image_state(record)}",
            file=sys.stderr,
        )
    for words in partial:
        print(f"{PROGRAM}: partly scanned: {words}", file=sys.stderr)
    for record in images:
        if any(entry.get(KEY_ANALYSIS_ERROR) for entry in record[FIELD_PLATFORMS]):
            print(
                f"{PROGRAM}: {record[FIELD_IMAGE]}: the scan finished with analysis"
                " errors; its findings may be incomplete",
                file=sys.stderr,
            )
    unpublished = [record for record in images if not record[KEY_PUBLISHED]]
    if unpublished and report.get(KEY_IMAGE_LIST) == IMAGE_LIST_CHECKOUT:
        print(
            f"{PROGRAM}: the image list is this checkout's; --release-commit with"
            " the release's tag or commit reads the list the release had",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
