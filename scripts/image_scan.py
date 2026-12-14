#!/usr/bin/env python3
"""The image scan: the image list, the vulnerability and license scans, the upload and the report.

`.github/workflows/image-scan.yml` runs these commands in one job, in this order:

    python3 scripts/image_scan.py list --inventory images.json --release 1.2.3 > images-to-scan.json
    python3 scripts/image_scan.py baseline --images images-to-scan.json --repository OWNER/NAME --ref REF ...
    python3 scripts/image_scan.py scan --images images-to-scan.json --work DIR --public-output new-count
    python3 scripts/image_scan.py upload --work DIR --repository OWNER/NAME --ref REF --sha SHA ...
    python3 scripts/image_scan.py report --images images-to-scan.json --work DIR --public-output new-count ...

`list` prints one row for each `first-party` and each `third-party` entry of
`images.json`. A `build-time` entry is a base image; its packages are inside
the first-party images, so the scan of those covers it. An entry that `list`
cannot resolve is an error: `scripts/test_image_scan.py` runs `list` on the
`images.json` of the tree, so a new form of entry fails the tests of the pull
request that adds it.

`scan` runs `trivy` on each image and keeps three files for an image in the
work folder: the full result, a SARIF file with the Critical and High findings,
and a reduced file with what the report needs. It then runs `trivy` a second
time on the image with the license scanner, and keeps the license list of the
image and its counts; see "Licenses" below. `upload` sends each SARIF file
to code scanning as one analysis with the category `image-scan/<image>`. GitHub
takes at most 20 runs in one SARIF file, and the inventory has more images than
that.

`baseline` reads the baseline from code scanning, before the upload of the run.
The baseline of an image is the newest analysis of its category that a
scheduled or a manual run of the workflow on the default branch uploaded. The
list of analyses does not name the run of an analysis, so `baseline` joins the
two lists: an analysis belongs to a run when its time is inside the time of
the newest attempt of exactly one run of the workflow and its commit is the
commit of that run. A `release` run uploads too, and its analyses are no
baseline: that run compares and does not move the baseline. An analysis that
`baseline` cannot join is skipped, and the image then takes an older baseline,
or none if it has no older one in the time that `baseline` reads. With an older
baseline, a finding that came after it counts as new one more time; a finding
that the older analysis has is not new. With no baseline the image has no new
finding, and the summary names the image. After the upload, `upload` reads each
analysis of the run back and compares it with the result of the scan, because
the baseline of the next run is that analysis.

`report` writes the job summary. A finding is one vulnerability id in one
package of one image. A finding that the baseline of its image does not have
is new. An image with no baseline has no new finding. An image in which
`trivy` finds no package list is a state of its own: the scan says nothing
about it, so its zero is not a result.

The workflow is a report: it stops no merge and no release, and no command
fails on a vulnerability, a new one included. A check must also depend only on
the commit, so no command fails when something outside the commit fails: a
registry, the database of `trivy`, `trivy` itself, or code scanning. The image
then shows in the summary as "not scanned" or "not sent to code scanning", with
the reason, and the command exits 0. A baseline that cannot be read shows as
"Baseline: none", or as an image with an older baseline or with none; the log
of the read has the reason. A command exits with another code only for a fault
of its own input.

`--public-output` says how much of a finding the summary, the log and the files
of a run show, because each person can read the job summary, the log and the
artifacts of a public repository:

- `ids`: the summary has a count for each image and names each new finding.
  The workflow keeps the full results as an artifact.
- `ids-with-fix`: as `ids`, but the summary names a new finding only if it has
  a fix. The artifact still names each finding.
- `counts`: the summary has a count for each image and names no finding.
- `new-count`: the summary has only the count of the new findings.

No value makes a finding private: each image is public. With `ids` and
`ids-with-fix` the reduced files and the baseline file of a run hold each
finding with its image. With `counts` and `new-count` these files hold a
SHA-256 of each finding with its image, and the SHA-256 has no key: a person
who runs the same scan on the public images can turn each value back into its
image, id and package, and so get each count. The full result and the SARIF
file of an image name each finding with each value; with `counts` and
`new-count` these two files are in no artifact.
`counts` and `new-count` keep the ids, and with `new-count` the counts for an
image, out of what this scan prints and keeps as an artifact. That is all.

Licenses: the second scan lists the license of each package that `trivy` finds
in an image (operating system packages, and language packages such as Python
and npm; a Go binary records no license), with the category `trivy` files it
under: forbidden, restricted, reciprocal, notice, permissive, unencumbered or
unknown. The summary has the count of each category for each image and names
each package with a forbidden license; a forbidden license gives a warning. The
license list of each image is kept as an artifact. `--public-output` does not
apply to it: the license of a package in a public image is not a finding about
a weakness. Licenses go to no code scanning analysis and no baseline:
`trivy` files GPL and LGPL as restricted, at the High level, and a Debian image
has hundreds of those, which the third-party software page already covers. A
license scan that fails leaves the vulnerability result of its image as it is,
and the image shows as "licenses not scanned".
"""

from __future__ import annotations

import argparse
import base64
import datetime
import gzip
import hashlib
import json
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

SCANNED_ORIGINS = ("first-party", "third-party")
SKIPPED_ORIGINS = ("build-time",)
RELEASE_TAG_POLICY = "release"

# Most severe first: the order of the report columns and of two findings with one key.
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
# The severities that go to code scanning and into the baseline.
ALERT_SEVERITIES = ("CRITICAL", "HIGH")

OUTPUT_IDS = "ids"
OUTPUT_IDS_WITH_FIX = "ids-with-fix"
OUTPUT_COUNTS = "counts"
OUTPUT_NEW_COUNT = "new-count"
PUBLIC_OUTPUTS = (OUTPUT_IDS, OUTPUT_IDS_WITH_FIX, OUTPUT_COUNTS, OUTPUT_NEW_COUNT)
# The outputs that name no finding: the reduced files and the baseline hold hashes then.
HASHED_OUTPUTS = (OUTPUT_COUNTS, OUTPUT_NEW_COUNT)

# A release tag of this repository, for example 1.2.3.
RELEASE_RE = re.compile(r"\d+\.\d+\.\d+")
# An image name becomes a file name and a code scanning category.
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
# The address and the start time of a run, which the baseline carries into the summary.
RUN_URL_RE = re.compile(r"https://[A-Za-z0-9./_-]+")
RUN_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
RUN_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# GitHub-hosted runners share the addresses that Docker Hub counts anonymous pulls
# against, so the first pull of a Docker Hub image goes to the mirror
# (.agents/rules/github_actions.md, "Pull Docker Hub images through mirror.gcr.io").
DOCKER_HUB_PREFIX = "docker.io/"
MIRROR_PREFIX = "mirror.gcr.io/"

TRIVY = "trivy"
# `remote`: read the registry, not a container runtime of the runner. One platform, so that each run reads the same image.
# The severity of a finding comes from NVD, then from the GitHub advisories, then from OSV, then from the default of
# `trivy`. `comprehensive` finds more than the default, with some false positives.
SCAN_ARGUMENTS = (
    "image", "--image-src", "remote", "--platform", "linux/amd64", "--scanners", "vuln",
    "--vuln-severity-source", "nvd,ghsa,osv,auto", "--detection-priority", "comprehensive",
    "--format", "json", "--timeout", "20m", "--quiet",
)  # fmt: skip
# The license scan: the same image source and platform, the license scanner only.
LICENSE_ARGUMENTS = (
    "image", "--image-src", "remote", "--platform", "linux/amd64", "--scanners", "license",
    "--format", "json", "--timeout", "20m", "--quiet",
)  # fmt: skip
# The categories of `trivy`, from the one that most limits a use to the one that limits least; another value counts as unknown.
LICENSE_CATEGORIES = ("forbidden", "restricted", "reciprocal", "notice", "permissive", "unencumbered", "unknown")
FORBIDDEN = "forbidden"
SARIF_ARGUMENTS = ("convert", "--format", "sarif", "--severity", ",".join(ALERT_SEVERITIES))
CATEGORY_PREFIX = "image-scan/"

# The folders and files of the work folder.
RESULT_DIR = "scan"
SARIF_DIR = "sarif"
REDUCED_DIR = "reduced"
RESULT_SUFFIX = ".json"
SARIF_SUFFIX = ".sarif"
REDUCED_SUFFIX = ".summary.json"
ERROR_SUFFIX = ".error"
LICENSE_DIR = "licenses"
# The full license result of `trivy`: not in RESULT_DIR, which the full results artifact keeps.
LICENSE_RESULT_DIR = "license-scan"
LICENSE_RESULT_SUFFIX = ".licenses.json"
LICENSE_REDUCED_SUFFIX = ".licenses.summary.json"
LICENSE_ERROR_SUFFIX = ".licenses.error"
NOT_UPLOADED_FILE = "not-uploaded.json"
# All images together: `scan` starts no scan after 40 minutes. One try of `trivy` has 20 minutes
# (SCAN_ARGUMENTS, LICENSE_ARGUMENTS) and a scan has two tries, so the last scan to start ends by
# minute 80, inside the time limit of the job. The budget is read before the vulnerability scan of
# an image and again before its license scan, so one image never runs two scans past it.
SCAN_BUDGET_SECONDS = 40 * 60

GH = "gh"
# The name that code scanning shows for the analyses; without it the name is "API".
TOOL_NAME = "Trivy"
PROCESSING_PENDING = "pending"
PROCESSING_COMPLETE = "complete"
# Code scanning reads an upload after it accepts it: 30 rounds of reads, 10 seconds apart, for all uploads together.
PROCESSING_TRIES = 30
PROCESSING_WAIT_SECONDS = 10

# The baseline is read from code scanning. `SCAN_WORKFLOW` is the file name of the workflow that runs this script.
SCAN_WORKFLOW = "image-scan.yml"
BRANCH_REF_PREFIX = "refs/heads/"
# The events of a run whose upload is a baseline: the scheduled run, and a run that a person starts.
BASELINE_EVENTS = ("schedule", "workflow_dispatch")
# The events of a run that has no baseline.
NO_BASELINE_EVENTS = ("pull_request",)
# An image that the newer runs did not send to code scanning takes a baseline that is at most this old.
BASELINE_DAYS = 30
# The page size of the two lists, and the most pages that one read takes. The list of runs has some
# runs a day. The list of analyses has two for each image a day: 30 pages hold BASELINE_DAYS of them
# for up to 50 images. With more images, an image that the newer runs did not send takes a baseline that is less old.
PAGE_SIZE = 100
RUN_PAGES = 10
ANALYSIS_PAGES = 30
# The read stops after this number of analyses that cannot be read, so that a limit of the API costs few calls.
ANALYSIS_READ_FAILURES = 3
# One call of `api_get` has this time: each read of the baseline and of the read-back. A call that gives no
# answer is a read that failed. The calls of `upload_sarif` have no such limit.
API_TIMEOUT_SECONDS = 60
SARIF_ACCEPT = "Accept: application/sarif+json"
# `trivy` starts the message of a SARIF result with this line; the text after it is the package of `findings()`.
PACKAGE_LINE = "Package: "
READ_BACK_NOT_READ = "the analysis of this run cannot be read from code scanning"
READ_BACK_DIFFERS = "the findings in code scanning are not the findings of the scan"
BASELINE_SCHEMA = 2
# The job summary of GitHub has a size limit.
NEW_FINDINGS_SHOWN = 200
FORBIDDEN_SHOWN = 200
REASON_LENGTH = 300


def image_list(inventory: dict, release: str) -> list[dict]:
    """One row for each image that an install pulls: its name, its reference, and where to pull it first."""
    if not RELEASE_RE.fullmatch(release):
        raise ValueError(f"the release {release!r} does not have the form 1.2.3")
    rows = []
    for entry in inventory["images"]:
        name, origin = entry["name"], entry["origin"]
        if origin in SKIPPED_ORIGINS:
            continue
        if origin not in SCANNED_ORIGINS:
            raise ValueError(f"{name}: the origin {origin!r} is not known to the scan; add it to scripts/image_scan.py")
        if not NAME_RE.fullmatch(name):
            raise ValueError(f"the image name {name!r} cannot be a file name and a code scanning category")
        if entry.get("tagPolicy") == RELEASE_TAG_POLICY:
            tag = release
        elif entry.get("tag"):
            tag = entry["tag"]
        else:
            raise ValueError(f"{name}: the entry has no `tag` and no `tagPolicy: {RELEASE_TAG_POLICY}`")
        reference = f"{entry['repository']}:{tag}"
        pull = reference
        if reference.startswith(DOCKER_HUB_PREFIX):
            pull = MIRROR_PREFIX + reference[len(DOCKER_HUB_PREFIX) :]
        rows.append({"name": name, "ref": reference, "pull": pull})
    names = [row["name"] for row in rows]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"more than one entry has the name: {', '.join(duplicates)}")
    if not rows:
        raise ValueError("the inventory has no image to scan")
    return rows


def findings(scan: dict) -> dict[str, dict]:
    """The findings of one `trivy` result, one for each vulnerability id and package."""
    found: dict[str, dict] = {}
    for result in scan.get("Results") or []:
        for vulnerability in result.get("Vulnerabilities") or []:
            severity = str(vulnerability.get("Severity", "")).upper()
            if severity not in SEVERITIES:
                severity = "UNKNOWN"
            key = f"{vulnerability['VulnerabilityID']} {vulnerability['PkgName']}"
            finding = {
                "id": str(vulnerability["VulnerabilityID"]),
                "package": str(vulnerability["PkgName"]),
                "severity": severity,
                "installed": vulnerability.get("InstalledVersion", ""),
                "fixed": vulnerability.get("FixedVersion", ""),
            }
            # `trivy` names one package again for each file that has it. Keep the most severe.
            if key not in found or SEVERITIES.index(severity) < SEVERITIES.index(found[key]["severity"]):
                found[key] = finding
    return found


def reduce_scan(name: str, scan: dict, public_output: str) -> dict:
    """What the report needs of one `trivy` result: the counts, and the Critical and High findings."""
    found = findings(scan)
    alerts = {key: finding for key, finding in found.items() if finding["severity"] in ALERT_SEVERITIES}
    reduced = {
        # `trivy` writes one result block for each package list that it finds, also for one with no vulnerability.
        "packages": bool(scan.get("Results")),
        "counts": {severity: sum(1 for finding in found.values() if finding["severity"] == severity) for severity in SEVERITIES},
        "with_fix": sum(1 for finding in alerts.values() if finding["fixed"]),
        "alerts": alerts,
    }
    if public_output in HASHED_OUTPUTS:
        # The image name is in the hash, so that one finding in two images gives two values.
        reduced["alerts"] = {hashlib.sha256(f"{name} {key}".encode()).hexdigest(): {} for key in alerts}
    return reduced


def last_line(text: str) -> str:
    """The last line of a log that is not blank: `trivy` ends some errors with blank lines."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def run_tool(run, command: list[str], **options):
    """Run `trivy` or `gh`. A tool that cannot start is a failure of that call, not of this script.

    The output of a tool can hold text of a registry. A byte in it that is not UTF-8 becomes the
    replacement character: it must not end this script.
    """
    try:
        return run(command, text=True, errors="replace", **options)
    except OSError as problem:
        return subprocess.CompletedProcess(command, 127, stdout="", stderr=f"`{command[0]}` could not start ({type(problem).__name__})\n")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, 124, stdout="", stderr=f"`{command[0]}` gave no answer in the time of the call\n")


def print_log(text: str) -> None:
    """Print the log of a tool. Part of it comes from a registry, so the runner must read no workflow command in it."""
    if not text.strip():
        return
    stop = secrets.token_hex(16)
    print(f"::stop-commands::{stop}\n{text.rstrip()}\n::{stop}::", flush=True)


def run_trivy_image(row: dict, work: Path, arguments: tuple[str, ...], result: Path, run) -> str:
    """Run `trivy image` with these arguments into the result file. Returns the reason if it gave no result, else an empty text."""
    reason = ""
    # The mirror first for a Docker Hub image, then the reference of the inventory. For another
    # registry the two are equal, and the second try is a retry.
    for reference in (row["pull"], row["ref"]):
        print(f"{TRIVY} image {reference}", flush=True)
        # In the work folder, so that no file of the repository (an ignore file, a config) changes a result.
        completed = run_tool(run, [TRIVY, *arguments, "--output", str(result), reference], cwd=work, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
        print_log(completed.stderr)
        if completed.returncode == 0:
            return ""
        result.unlink(missing_ok=True)
        reason = last_line(completed.stderr) or f"`{TRIVY}` ended with the code {completed.returncode} and no message"
    return reason


def scan_image(row: dict, work: Path, public_output: str, run=None) -> str:
    """Scan one image and write its three files. Returns the reason if the image has no result, else an empty text."""
    run = run or subprocess.run
    name = row["name"]
    result = work / RESULT_DIR / f"{name}{RESULT_SUFFIX}"
    sarif = work / SARIF_DIR / f"{name}{SARIF_SUFFIX}"
    reason = run_trivy_image(row, work, SCAN_ARGUMENTS, result, run)
    if reason:
        return reason
    try:
        reduced = reduce_scan(name, json.loads(result.read_text(encoding="utf-8")), public_output)
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as problem:
        return f"the result of `{TRIVY}` cannot be read ({type(problem).__name__})"
    completed = run_tool(run, [TRIVY, *SARIF_ARGUMENTS, "--output", str(sarif), str(result)], cwd=work, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
    print_log(completed.stderr)
    if completed.returncode != 0:
        sarif.unlink(missing_ok=True)
        return last_line(completed.stderr) or f"`{TRIVY} convert` ended with the code {completed.returncode} and no message"
    try:
        # The category makes each image its own analysis in code scanning. The text after the last `/` is a run id; it stays empty.
        document = json.loads(sarif.read_text(encoding="utf-8"))
        for sarif_run in document["runs"]:
            sarif_run["automationDetails"] = {"id": f"{CATEGORY_PREFIX}{name}/"}
        sarif.write_text(json.dumps(document), encoding="utf-8")
    except (ValueError, KeyError, TypeError, OSError) as problem:
        sarif.unlink(missing_ok=True)
        return f"the SARIF file of `{TRIVY}` cannot be read ({type(problem).__name__})"
    # Last, so that a reduced file says that the image has each of its files.
    (work / REDUCED_DIR / f"{name}{REDUCED_SUFFIX}").write_text(json.dumps(reduced, sort_keys=True) + "\n", encoding="utf-8")
    return ""


def license_list(scan: dict) -> list[dict]:
    """The licenses of one `trivy` license result: one entry for each package, license and place, sorted."""
    found = set()
    for result in scan.get("Results") or []:
        for license_ in result.get("Licenses") or []:
            category = str(license_.get("Category", "")).lower()
            if category not in LICENSE_CATEGORIES:
                category = "unknown"
            # `Target` is "OS Packages" or the language ("Python", "Node.js"); `FilePath` is empty for an operating system package.
            found.add((str(license_["PkgName"]), str(license_["Name"]), category, str(result.get("Target", "")), str(license_.get("FilePath", ""))))
    return [dict(zip(("package", "license", "category", "target", "path"), item)) for item in sorted(found)]


def reduce_licenses(listed: list[dict]) -> dict:
    """What the report needs of one license list: the count of each category, and the packages with a forbidden license."""
    # One package at two places (two copies of a Python package) is one package here.
    unique = sorted({(item["package"], item["license"], item["category"]) for item in listed})
    return {
        "counts": {category: sum(1 for item in unique if item[2] == category) for category in LICENSE_CATEGORIES},
        "forbidden": [{"package": package, "license": license_} for package, license_, category in unique if category == FORBIDDEN],
    }


def scan_licenses(row: dict, work: Path, run=None) -> str:
    """Scan the licenses of one image and write its license list and reduced file. Returns the reason if it has no result."""
    run = run or subprocess.run
    name = row["name"]
    result = work / LICENSE_RESULT_DIR / f"{name}{LICENSE_RESULT_SUFFIX}"
    reason = run_trivy_image(row, work, LICENSE_ARGUMENTS, result, run)
    if reason:
        return reason
    try:
        listed = license_list(json.loads(result.read_text(encoding="utf-8")))
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as problem:
        return f"the license result of `{TRIVY}` cannot be read ({type(problem).__name__})"
    (work / LICENSE_DIR / f"{name}.json").write_text(json.dumps({"image": row["ref"], "licenses": listed}, indent=1) + "\n", encoding="utf-8")
    # Last, so that a reduced file says that the image has its license list.
    (work / REDUCED_DIR / f"{name}{LICENSE_REDUCED_SUFFIX}").write_text(json.dumps(reduce_licenses(listed), sort_keys=True) + "\n", encoding="utf-8")
    return ""


def upload_sarif(work: Path, repository: str, ref: str, sha: str, run=None, sleep=None) -> tuple[list[dict], dict[str, str]]:
    """Send each SARIF file to code scanning and wait until it is read.

    Returns the name and the reason of each upload that failed, and the upload id of each image that code scanning read.
    """
    run, sleep = run or subprocess.run, sleep or time.sleep
    problems, pending, complete = {}, {}, {}
    for sarif in sorted((work / SARIF_DIR).glob(f"*{SARIF_SUFFIX}")):
        name = sarif.name[: -len(SARIF_SUFFIX)]
        body = {"commit_sha": sha, "ref": ref, "tool_name": TOOL_NAME, "sarif": base64.b64encode(gzip.compress(sarif.read_bytes())).decode("ascii")}
        completed = run_tool(run, [GH, "api", "--method", "POST", f"repos/{repository}/code-scanning/sarifs", "--input", "-"], input=json.dumps(body), capture_output=True)
        try:
            if completed.returncode != 0:
                raise ValueError(last_line(completed.stderr) or f"`{GH}` ended with the code {completed.returncode}")
            pending[name] = str(json.loads(completed.stdout)["id"])
        except (ValueError, KeyError, TypeError) as problem:
            problems[name] = f"code scanning did not take the upload: {problem}"[:REASON_LENGTH]
    for _ in range(PROCESSING_TRIES):
        for name, upload in list(pending.items()):
            completed = run_tool(run, [GH, "api", f"repos/{repository}/code-scanning/sarifs/{upload}"], capture_output=True)
            try:
                status = json.loads(completed.stdout)["processing_status"] if completed.returncode == 0 else PROCESSING_PENDING
            except (ValueError, KeyError, TypeError):
                status = PROCESSING_PENDING
            if status != PROCESSING_PENDING:
                del pending[name]
            if status == PROCESSING_COMPLETE:
                complete[name] = upload
            elif status != PROCESSING_PENDING:
                problems[name] = f"code scanning did not read the upload (state: {status})"[:REASON_LENGTH]
        if not pending:
            break
        sleep(PROCESSING_WAIT_SECONDS)
    for name in pending:
        problems[name] = f"code scanning did not read the upload in the time of this run (state: {PROCESSING_PENDING})"
    return [{"name": name, "reason": problems[name]} for name in sorted(problems)], complete


def api_get(run, path: str, accept: str = ""):
    """One GET of the GitHub API. None when the call fails, gives no answer in its time, or gives an answer that is not JSON."""
    completed = run_tool(run, [GH, "api", *(["-H", accept] if accept else []), path], capture_output=True, timeout=API_TIMEOUT_SECONDS)
    if completed.returncode != 0:
        return None
    try:
        return json.loads(completed.stdout)
    except ValueError:
        return None


def api_time(text: str) -> datetime.datetime:
    """A time of the GitHub API, for example 2026-01-02T03:04:05Z."""
    return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def baseline_text(name: str, key: str, hashed: bool) -> str:
    """One finding of one image, as the baseline holds it: `build_report` compares with the same text."""
    text = f"{name} {key}"
    return hashlib.sha256(text.encode()).hexdigest() if hashed else text


def sarif_keys(document) -> set[str]:
    """The finding keys of a SARIF document that code scanning gives back: `findings()` makes the same key from the result of `trivy`."""
    keys = set()
    for sarif_run in document["runs"]:
        for result in sarif_run.get("results") or []:
            package = next((line[len(PACKAGE_LINE) :] for line in str(result["message"]["text"]).splitlines() if line.startswith(PACKAGE_LINE)), None)
            if package is None:
                raise ValueError("a result has no package line")
            keys.add(f"{result['ruleId']} {package}")
    return keys


def scan_runs(run, repository: str, since: datetime.date) -> list[dict] | None:
    """Each run of the scan workflow that started on or after a day, of each event. None if the list is not complete."""
    runs = []
    for page in range(1, RUN_PAGES + 1):
        answer = api_get(run, f"repos/{repository}/actions/workflows/{SCAN_WORKFLOW}/runs?created=%3E%3D{since.isoformat()}&per_page={PAGE_SIZE}&page={page}")
        try:
            rows = answer["workflow_runs"]
            for item in rows:
                runs.append(
                    {
                        "id": int(item["id"]),
                        "event": str(item["event"]),
                        "branch": str(item["head_branch"]),
                        "sha": str(item["head_sha"]),
                        "url": str(item["html_url"]),
                        # The time of the newest attempt. `created_at` stays at the first attempt, so with it a run
                        # that a person starts again would hold each analysis of the hours or days between.
                        "start": api_time(item["run_started_at"]),
                        "end": api_time(item["updated_at"]),
                    }
                )
        except (KeyError, TypeError, ValueError):
            return None
        if len(rows) < PAGE_SIZE:
            return runs
    return None


def baseline_run(analysis: dict, runs: list[dict], branch: str) -> dict | None:
    """The scheduled or manual run on the default branch that uploaded an analysis, or None if no such run can be named."""
    if analysis.get("error"):
        return None
    made = api_time(analysis["created_at"])
    # A run of each event counts here: an analysis in the time of two runs belongs to no run that this script can name.
    # The time of a run is that of its newest attempt, so the upload of an earlier attempt is not in the time of its
    # own run: a second attempt does not compare with its first one. Such an upload counts for another run only if
    # that run was in progress at that time and has the same commit.
    holders = [item for item in runs if item["start"] <= made <= item["end"]]
    if len(holders) != 1:
        return None
    holder = holders[0]
    if holder["event"] not in BASELINE_EVENTS or holder["branch"] != branch or holder["sha"] != analysis["commit_sha"]:
        return None
    return holder


def read_code_scanning_baseline(repository: str, ref: str, names: list[str], public_output: str, no_baseline: bool = False, run=None, now=None) -> dict:
    """The baseline of each image, from the analyses of code scanning.

    A read that fails gives a smaller baseline, never an error: `unread` counts the analyses that could not be
    read, and `problem` says why the read stopped.
    """
    run = run or subprocess.run
    now = now or datetime.datetime.now(datetime.timezone.utc)
    hashed = public_output in HASHED_OUTPUTS
    since = now - datetime.timedelta(days=BASELINE_DAYS)
    baseline = {"schema": BASELINE_SCHEMA, "hashed": hashed, "images": {}, "findings": [], "skipped": 0, "unread": 0, "problem": ""}
    runs = scan_runs(run, repository, since.date())
    if runs is None:
        baseline["problem"] = "the list of the runs of the scan could not be read"
        return baseline
    print(f"The list of the runs of the scan: {len(runs)} runs since {since.date().isoformat()}.", flush=True)
    if no_baseline:
        baseline["problem"] = "a run of this event reads no baseline"
        return baseline
    branch = ref[len(BRANCH_REF_PREFIX) :] if ref.startswith(BRANCH_REF_PREFIX) else ""
    wanted, found = set(names), set()
    for page in range(1, ANALYSIS_PAGES + 1):
        rows = api_get(run, f"repos/{repository}/code-scanning/analyses?tool_name={TOOL_NAME}&ref={ref}&sort=created&direction=desc&per_page={PAGE_SIZE}&page={page}")
        if not isinstance(rows, list):
            baseline["problem"] = "the list of the analyses of code scanning could not be read"
            break
        too_old = False
        for analysis in rows:
            try:
                # The list has the newest analysis first.
                if api_time(analysis["created_at"]) < since:
                    too_old = True
                    break
                category = str(analysis["category"])
                name = category[len(CATEGORY_PREFIX) :] if category.startswith(CATEGORY_PREFIX) else ""
                if name not in wanted or name in baseline["images"]:
                    continue
                holder = baseline_run(analysis, runs, branch)
                if holder is None:
                    baseline["skipped"] += 1
                    continue
                keys = sarif_keys(api_get(run, f"repos/{repository}/code-scanning/analyses/{int(analysis['id'])}", SARIF_ACCEPT))
            except (KeyError, TypeError, ValueError, AttributeError):
                baseline["unread"] += 1
                if baseline["unread"] >= ANALYSIS_READ_FAILURES:
                    baseline["problem"] = f"{baseline['unread']} analyses of code scanning could not be read"
                    break
                continue
            baseline["images"][name] = {"run": holder["id"], "event": holder["event"], "url": holder["url"], "start": holder["start"].strftime(RUN_TIME_FORMAT)}
            found.update(baseline_text(name, key, hashed) for key in keys)
        if baseline["problem"] or too_old or len(baseline["images"]) == len(wanted) or len(rows) < PAGE_SIZE:
            break
    baseline["findings"] = sorted(found)
    return baseline


def read_back(work: Path, repository: str, ref: str, complete: dict[str, str], public_output: str, run=None) -> list[dict]:
    """Compare what code scanning holds for each upload of this run with the result of the scan.

    The baseline of the next run is the analysis of this run. Returns the name and the reason of each image whose
    analysis is not equal to the result of the scan, or cannot be read.
    """
    run = run or subprocess.run
    hashed = public_output in HASHED_OUTPUTS
    rows = api_get(run, f"repos/{repository}/code-scanning/analyses?tool_name={TOOL_NAME}&ref={ref}&sort=created&direction=desc&per_page={PAGE_SIZE}")
    by_upload = {str(analysis.get("sarif_id")): analysis for analysis in rows if isinstance(analysis, dict)} if isinstance(rows, list) else {}
    problems = []
    for name, upload in sorted(complete.items()):
        try:
            keys = sarif_keys(api_get(run, f"repos/{repository}/code-scanning/analyses/{int(by_upload[upload]['id'])}", SARIF_ACCEPT))
        except (KeyError, TypeError, ValueError, AttributeError):
            problems.append({"name": name, "reason": READ_BACK_NOT_READ})
            continue
        reduced, _ = read_reduced(work, name)
        # The texts of the two sides as the next run compares them.
        scanned = None if reduced is None else {key if hashed else f"{name} {key}" for key in reduced["alerts"]}
        if scanned != {baseline_text(name, key, hashed) for key in keys}:
            problems.append({"name": name, "reason": READ_BACK_DIFFERS})
    return problems


def read_reduced(work: Path, name: str) -> tuple[dict | None, str]:
    """The reduced result of one image, or None and the reason why the image has no result."""
    reduced_file, error = work / REDUCED_DIR / f"{name}{REDUCED_SUFFIX}", work / REDUCED_DIR / f"{name}{ERROR_SUFFIX}"
    if reduced_file.is_file():
        try:
            reduced = json.loads(reduced_file.read_text(encoding="utf-8"))
            if set(reduced["counts"]) != set(SEVERITIES) or not isinstance(reduced["alerts"], dict) or not isinstance(reduced["packages"], bool):
                raise ValueError("it does not have the form that `scan` writes")
            int(reduced["with_fix"])
            return reduced, ""
        except (ValueError, KeyError, TypeError) as problem:
            return None, f"the result of this image cannot be read ({type(problem).__name__}: {problem})"[:REASON_LENGTH]
    if error.is_file():
        reason = " ".join(error.read_text(encoding="utf-8", errors="replace").split())
        return None, reason[:REASON_LENGTH] or f"{TRIVY} failed and gave no message"
    return None, "the scan gave no result for this image; the log of the job has the cause"


def read_license_reduced(work: Path, name: str) -> tuple[dict | None, str]:
    """The reduced license result of one image, or None and the reason why it has none."""
    reduced_file, error = work / REDUCED_DIR / f"{name}{LICENSE_REDUCED_SUFFIX}", work / REDUCED_DIR / f"{name}{LICENSE_ERROR_SUFFIX}"
    if reduced_file.is_file():
        try:
            reduced = json.loads(reduced_file.read_text(encoding="utf-8"))
            if set(reduced["counts"]) != set(LICENSE_CATEGORIES) or not isinstance(reduced["forbidden"], list):
                raise ValueError("it does not have the form that `scan` writes")
            for category in LICENSE_CATEGORIES:
                int(reduced["counts"][category])
            for item in reduced["forbidden"]:
                str(item["package"]), str(item["license"])
            return reduced, ""
        except (ValueError, KeyError, TypeError, OSError) as problem:
            return None, f"the license result of this image cannot be read ({type(problem).__name__}: {problem})"[:REASON_LENGTH]
    if error.is_file():
        reason = " ".join(error.read_text(encoding="utf-8", errors="replace").split())
        return None, reason[:REASON_LENGTH] or f"{TRIVY} failed and gave no message"
    return None, "the scan gave no license result for this image; the log of the job has the cause"


def build_license_report(rows: list[dict], work: Path) -> dict:
    """The license counts of each image, the packages with a forbidden license, and the images with no license result."""
    images, no_license, forbidden, not_scanned = [], [], [], []
    for row in rows:
        reduced, reason = read_license_reduced(work, row["name"])
        if reduced is None:
            not_scanned.append({"name": row["name"], "ref": row["ref"], "reason": reason})
            continue
        if any(reduced["counts"].values()):
            images.append({"name": row["name"], "counts": reduced["counts"]})
        else:
            no_license.append(row["name"])
        forbidden.extend({"name": row["name"], **item} for item in reduced["forbidden"])
    return {"images": images, "no_license": no_license, "forbidden": forbidden, "not_scanned": not_scanned}


def render_license_summary(report: dict, release: str) -> str:
    """The license part of the job summary, as Markdown."""
    images, no_license, forbidden, not_scanned = report["images"], report["no_license"], report["forbidden"], report["not_scanned"]
    lines = [f"## Image license scan: release {release}", ""]
    lines.append(
        f"{len(images) + len(no_license)} images scanned ({len(no_license)} of them with no license found), "
        f"{len(not_scanned)} not scanned. This report stops no merge and no release. "
        "A count is of packages with a license in that category: a package with two licenses counts once for each. "
        "The license list of each image is an artifact of this run."
    )
    lines.append("")
    if images:
        lines.append("| Image | " + " | ".join(category.capitalize() for category in LICENSE_CATEGORIES) + " |")
        lines.append("| --- |" + " ---: |" * len(LICENSE_CATEGORIES))
        for image in sorted(images, key=lambda item: item["name"]):
            lines.append(f"| `{image['name']}` | " + " | ".join(str(image["counts"][category]) for category in LICENSE_CATEGORIES) + " |")
        lines.append("")
    lines.append(f"### Packages with a forbidden license: {len(forbidden)}")
    lines.append("")
    for item in forbidden[:FORBIDDEN_SHOWN]:
        # The package and license names come from an image: show them as code.
        lines.append(f"- `{item['name']}`: {as_code(item['package'])} ({as_code(item['license'])})")
    if len(forbidden) > FORBIDDEN_SHOWN:
        lines.append(f"- and {len(forbidden) - FORBIDDEN_SHOWN} more with the same form")
    if forbidden:
        lines.append("")
    lines.append(f"### No license found: {len(no_license)}")
    lines.append("")
    if no_license:
        lines.append("The scanner found no license in these images, for example an image of Go binaries alone, so the table says nothing about them.")
        lines.append("")
        lines.extend(f"- `{name}`" for name in no_license)
        lines.append("")
    lines.append(f"### Licenses not scanned: {len(not_scanned)}")
    lines.append("")
    for image in not_scanned:
        lines.append(f"- `{image['name']}` ({as_code(image['ref'])}): {as_code(image['reason'])}")
    if not_scanned:
        lines.append("")
        lines.append("An image in this list is not an image with no license.")
        lines.append("")
    return "\n".join(lines) + "\n"


def read_baseline(path: Path | None, public_output: str) -> dict | None:
    """The baseline that `baseline` wrote, or None if it has no image that this run can compare with."""
    if path is None or not path.is_file():
        return None
    try:
        baseline = json.loads(path.read_text(encoding="utf-8"))
        if baseline["schema"] != BASELINE_SCHEMA:
            return None
        # A baseline of ids and a baseline of hashes cannot be compared.
        if baseline["hashed"] != (public_output in HASHED_OUTPUTS):
            return None
        if not isinstance(baseline["images"], dict) or not baseline["images"]:
            return None
        for source in baseline["images"].values():
            # The run, its address and its time go into the summary: take only the forms that this file writes.
            if not isinstance(source["run"], int) or not RUN_URL_RE.fullmatch(source["url"]) or not RUN_TIME_RE.fullmatch(source["start"]):
                return None
        if not isinstance(baseline["findings"], list) or not all(isinstance(item, str) for item in baseline["findings"]):
            return None
    except (ValueError, KeyError, TypeError):
        return None
    return baseline


def read_not_uploaded(work: Path) -> list[dict]:
    """The uploads to code scanning that failed, as `upload` wrote them."""
    try:
        problems = json.loads((work / NOT_UPLOADED_FILE).read_text(encoding="utf-8"))
        return [{"name": str(problem["name"]), "reason": str(problem["reason"])} for problem in problems]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def as_code(text: str) -> str:
    """A text of a registry or of a tool, as Markdown code: the summary shows it and reads no Markdown in it."""
    return "`" + " ".join(text.replace("`", "\x27").split())[:REASON_LENGTH] + "`"


def build_report(rows: list[dict], work: Path, baseline: dict | None, release: str, public_output: str) -> dict:
    """The state of each image and the new findings."""
    hashed = public_output in HASHED_OUTPUTS
    old_names = set(baseline["images"]) if baseline else set()
    old_findings = set(baseline["findings"]) if baseline else set()
    images, no_packages, new_findings, not_scanned = [], [], [], []
    for row in rows:
        name = row["name"]
        reduced, reason = read_reduced(work, name)
        if reduced is None:
            not_scanned.append({"name": name, "ref": row["ref"], "reason": reason})
            continue
        alerts = reduced["alerts"]
        # The text of a finding in the baseline: its hash, which has the image name in it, or the image name and the finding.
        in_baseline = {(key if hashed else f"{name} {key}"): key for key in alerts}
        new = None
        if name in old_names:
            new = sorted(text for text in in_baseline if text not in old_findings)
            new_findings.extend({"name": name, "key": in_baseline[text], **alerts[in_baseline[text]]} for text in new)
        if reduced["packages"]:
            images.append({"name": name, "counts": reduced["counts"], "with_fix": reduced["with_fix"], "new": None if new is None else len(new)})
        else:
            no_packages.append(name)
    # An image that was not scanned sends nothing to code scanning, so the next run still finds its older
    # analysis: its next good scan shows what is new since then.
    return {
        "release": release,
        "public_output": public_output,
        "baseline": baseline,
        "names": [row["name"] for row in rows],
        "images": images,
        "no_packages": no_packages,
        "new_findings": new_findings,
        "not_scanned": not_scanned,
        "not_uploaded": read_not_uploaded(work),
    }


def code_list(names: list[str]) -> str:
    """Image names as Markdown code. `list` takes only a name of the form of NAME_RE."""
    return ", ".join(f"`{name}`" for name in names)


def baseline_line(report: dict) -> str:
    """The line of the summary that says which run the baseline is of."""
    baseline = report["baseline"]
    if not baseline:
        return "Baseline: none. This run has no earlier result to compare with, so it counts no finding as new."
    sources = baseline["images"]
    newest = max(sources.values(), key=lambda source: (source["start"], source["run"]))
    older = sorted(name for name, source in sources.items() if source["run"] != newest["run"])
    absent = sorted(name for name in report["names"] if name not in sources)
    line = f"Baseline: the scan [run {newest['run']}]({newest['url']}) that started at {newest['start']}, for {len(sources) - len(older)} of {len(report['names'])} images."
    if older:
        line += f" An older run for: {code_list(older)}."
    if absent:
        line += f" No baseline, and so no new finding, for: {code_list(absent)}."
    return line


def render_summary(report: dict) -> str:
    """The job summary, as Markdown."""
    images, no_packages, not_scanned, not_uploaded = report["images"], report["no_packages"], report["not_scanned"], report["not_uploaded"]
    new_findings, public_output = report["new_findings"], report["public_output"]
    lines = [f"## Image vulnerability scan: release {report['release']}", ""]
    lines.append(
        f"{len(images) + len(no_packages)} images scanned ({len(no_packages)} of them with no package list), "
        f"{len(not_scanned)} not scanned. This report stops no merge and no release."
    )
    lines.append("")
    lines.append(baseline_line(report))
    lines.append("")
    if public_output != OUTPUT_NEW_COUNT:
        lines.append("| Image | Critical | High | Medium | Low | Unknown | Critical and High with a fix | New Critical and High |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for image in sorted(images, key=lambda item: [-item["counts"][severity] for severity in SEVERITIES] + [item["name"]]):
            counts = " | ".join(str(image["counts"][severity]) for severity in SEVERITIES)
            new = "no baseline" if image["new"] is None else str(image["new"])
            lines.append(f"| `{image['name']}` | {counts} | {image['with_fix']} | {new} |")
        lines.append("")
    lines.append(f"### New Critical and High findings since the baseline: {len(new_findings)}")
    lines.append("")
    if public_output in HASHED_OUTPUTS:
        listed = []
        lines.append("This report names no finding. Code scanning has each one.")
        lines.append("")
    else:
        listed = [finding for finding in new_findings if finding["fixed"] or public_output == OUTPUT_IDS]
    for finding in listed[:NEW_FINDINGS_SHOWN]:
        # The id, the package and the versions come from an image and from the vulnerability data: show them as code.
        fix = f"fixed in {as_code(str(finding['fixed']))}" if finding["fixed"] else "no fix yet"
        lines.append(
            f"- `{finding['name']}`: {as_code(finding['id'])} in {as_code(finding['package'])} "
            f"{as_code(str(finding['installed']))} ({finding['severity'].capitalize()}, {fix})"
        )
    if len(listed) > NEW_FINDINGS_SHOWN:
        lines.append(f"- and {len(listed) - NEW_FINDINGS_SHOWN} more with the same form")
    if public_output == OUTPUT_IDS_WITH_FIX and len(listed) < len(new_findings):
        lines.append(f"- {len(new_findings) - len(listed)} new findings have no fix yet; this report does not name them")
    if new_findings and public_output not in HASHED_OUTPUTS:
        lines.append("")
    lines.append(f"### No package list: {len(no_packages)}")
    lines.append("")
    if no_packages:
        lines.append("The scanner found no package list in these images, so it says nothing about them. They are not images with no finding.")
        lines.append("")
        lines.extend(f"- `{name}`" for name in no_packages)
        lines.append("")
    lines.append(f"### Not scanned: {len(not_scanned)}")
    lines.append("")
    for image in not_scanned:
        lines.append(f"- `{image['name']}` ({as_code(image['ref'])}): {as_code(image['reason'])}")
    if not_scanned:
        lines.append("")
        lines.append("An image in this list is not an image with no finding.")
        lines.append("")
    if not_uploaded:
        lines.append(f"### Not sent to code scanning: {len(not_uploaded)}")
        lines.append("")
        lines.extend(f"- `{image['name']}`: {as_code(image['reason'])}" for image in not_uploaded)
        lines.append("")
        lines.append("Code scanning still has the findings of the run before for these images.")
        lines.append("")
    return "\n".join(lines) + "\n"


def read_rows(path: str) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))["include"]


def command_list(arguments: argparse.Namespace) -> int:
    inventory = json.loads(Path(arguments.inventory).read_text(encoding="utf-8"))
    print(json.dumps({"include": image_list(inventory, arguments.release)}, separators=(",", ":")))
    return 0


def command_scan(arguments: argparse.Namespace) -> int:
    work = Path(arguments.work).resolve()
    for folder in (RESULT_DIR, SARIF_DIR, REDUCED_DIR, LICENSE_DIR, LICENSE_RESULT_DIR):
        (work / folder).mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    for row in read_rows(arguments.images):
        # Workflow commands: the log of each image folds, and a failure shows as an annotation on the run.
        print(f"::group::{row['name']}", flush=True)
        no_time = f"the scan had no time left for this image ({SCAN_BUDGET_SECONDS // 60} minutes for all images)"
        reason = no_time if time.monotonic() - start > SCAN_BUDGET_SECONDS else scan_image(row, work, arguments.public_output)
        license_reason = no_time if time.monotonic() - start > SCAN_BUDGET_SECONDS else scan_licenses(row, work)
        print("::endgroup::", flush=True)
        if reason:
            (work / REDUCED_DIR / f"{row['name']}{ERROR_SUFFIX}").write_text(reason + "\n", encoding="utf-8")
            print(f"::warning title=Image vulnerability scan::{row['name']} was not scanned", flush=True)
        if license_reason:
            (work / REDUCED_DIR / f"{row['name']}{LICENSE_ERROR_SUFFIX}").write_text(license_reason + "\n", encoding="utf-8")
            print(f"::warning title=Image license scan::the licenses of {row['name']} were not scanned", flush=True)
    return 0


def command_baseline(arguments: argparse.Namespace) -> int:
    names = [row["name"] for row in read_rows(arguments.images)]
    no_baseline = arguments.event in NO_BASELINE_EVENTS
    baseline = read_code_scanning_baseline(arguments.repository, arguments.ref, names, arguments.public_output, no_baseline=no_baseline)
    out = Path(arguments.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(baseline, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    # The log lines say which run each baseline is of. Each text in them is a name of `list`, a number, or a text of this script.
    sources = baseline["images"]
    print(f"Baseline from code scanning: {len(sources)} of {len(names)} images.", flush=True)
    by_run: dict[int, list[str]] = {}
    for name in sorted(sources):
        by_run.setdefault(sources[name]["run"], []).append(name)
    for number in sorted(by_run, reverse=True):
        source = sources[by_run[number][0]]
        print(f"- run {number} ({source['event']}, started {source['start']}): {len(by_run[number])} images: {', '.join(by_run[number])}", flush=True)
    absent = sorted(name for name in names if name not in sources)
    if absent:
        print(f"- no baseline: {', '.join(absent)}", flush=True)
    print(f"Analyses that are not of one scheduled or manual run on the default branch, and so not a baseline: {baseline['skipped']}", flush=True)
    print(f"Analyses that could not be read from code scanning: {baseline['unread']}", flush=True)
    if baseline["problem"]:
        print(f"The read of the baseline stopped: {baseline['problem']}.", flush=True)
        if not no_baseline:
            print("::warning title=Image vulnerability scan::The baseline could not be read in full from code scanning", flush=True)
    return 0


def command_upload(arguments: argparse.Namespace) -> int:
    work = Path(arguments.work)
    problems, complete = upload_sarif(work, arguments.repository, arguments.ref, arguments.sha)
    (work / NOT_UPLOADED_FILE).write_text(json.dumps(problems) + "\n", encoding="utf-8")
    for problem in problems:
        print(f"::warning title=Image vulnerability scan::{problem['name']} was not sent to code scanning", flush=True)
    differ = read_back(work, arguments.repository, arguments.ref, complete, arguments.public_output)
    print(f"Read back from code scanning: {len(complete) - len(differ)} of {len(complete)} analyses are equal to the result of the scan.", flush=True)
    for problem in differ:
        print(f"::warning title=Image vulnerability scan::{problem['name']}: {problem['reason']}", flush=True)
    return 0


def command_report(arguments: argparse.Namespace) -> int:
    baseline = read_baseline(Path(arguments.baseline) if arguments.baseline else None, arguments.public_output)
    rows = read_rows(arguments.images)
    report = build_report(rows, Path(arguments.work), baseline, arguments.release, arguments.public_output)
    with open(arguments.summary, "a", encoding="utf-8") as summary:
        summary.write(render_summary(report))
        # After the vulnerability part is written, so that the license part cannot cost it.
        licenses = build_license_report(rows, Path(arguments.work))
        summary.write("\n" + render_license_summary(licenses, arguments.release))
    if report["new_findings"]:
        print(f"::warning title=Image vulnerability scan::{len(report['new_findings'])} new Critical or High findings since the baseline")
    if licenses["forbidden"]:
        print(f"::warning title=Image license scan::{len(licenses['forbidden'])} packages with a forbidden license")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    lister = commands.add_parser("list", help="print the images to scan")
    lister.add_argument("--inventory", required=True, help="the images.json of the release")
    lister.add_argument("--release", required=True, help="the release tag, for example 1.2.3")
    lister.set_defaults(run=command_list)
    reader = commands.add_parser("baseline", help="read the baseline of each image from code scanning")
    reader.add_argument("--images", required=True, help="the output of `list`")
    reader.add_argument("--repository", required=True, help="OWNER/NAME")
    reader.add_argument("--ref", required=True, help="the full git reference of the default branch")
    reader.add_argument("--public-output", required=True, choices=PUBLIC_OUTPUTS)
    reader.add_argument("--event", required=True, help="the event of this run")
    reader.add_argument("--out", required=True, help="where to write the baseline for `report`")
    reader.set_defaults(run=command_baseline)
    scanner = commands.add_parser("scan", help="scan each image and write its files into the work folder")
    scanner.add_argument("--images", required=True, help="the output of `list`")
    scanner.add_argument("--work", required=True, help="the work folder")
    scanner.add_argument("--public-output", required=True, choices=PUBLIC_OUTPUTS)
    scanner.set_defaults(run=command_scan)
    uploader = commands.add_parser("upload", help="send each SARIF file of the work folder to code scanning")
    uploader.add_argument("--work", required=True, help="the work folder")
    uploader.add_argument("--repository", required=True, help="OWNER/NAME")
    uploader.add_argument("--ref", required=True, help="the full git reference that the alerts belong to")
    uploader.add_argument("--sha", required=True, help="the commit of that reference")
    uploader.add_argument("--public-output", required=True, choices=PUBLIC_OUTPUTS)
    uploader.set_defaults(run=command_upload)
    reporter = commands.add_parser("report", help="write the job summary")
    reporter.add_argument("--images", required=True, help="the output of `list`")
    reporter.add_argument("--work", required=True, help="the work folder")
    reporter.add_argument("--release", required=True, help="the release tag that was scanned")
    reporter.add_argument("--public-output", required=True, choices=PUBLIC_OUTPUTS)
    reporter.add_argument("--baseline", help="the file that `baseline` wrote, if there is one")
    reporter.add_argument("--summary", required=True, help="the file to add the Markdown summary to")
    reporter.set_defaults(run=command_report)
    arguments = parser.parse_args(argv)
    try:
        return arguments.run(arguments)
    except (ValueError, KeyError, TypeError, OSError) as problem:
        print(f"image_scan.py: {type(problem).__name__}: {problem}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
