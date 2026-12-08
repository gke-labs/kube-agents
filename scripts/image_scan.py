#!/usr/bin/env python3
"""The image scan: the image list, the vulnerability and license scans, the upload and the report.

`.github/workflows/image-scan.yml` runs these commands in one job, in this order:

    python3 scripts/image_scan.py list --inventory images.json --release 1.2.3 > images-to-scan.json
    python3 scripts/image_scan.py scan --images images-to-scan.json --work DIR --public-output new-count
    python3 scripts/image_scan.py upload --work DIR --repository OWNER/NAME --ref REF --sha SHA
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

`report` writes the job summary and the baseline for the next run. A finding is
one vulnerability id in one package of one image. The baseline is one list of
the Critical and High findings of all images; a finding that it does not have
is new. An image in which `trivy` finds no package list is a state of its own:
the scan says nothing about it, so its zero is not a result.

The workflow is a report: it stops no merge and no release, and no command
fails on a vulnerability, a new one included. A check must also depend only on
the commit, so no command fails when something outside the commit fails: a
registry, the database of `trivy`, `trivy` itself, or code scanning. The image
then shows in the summary as "not scanned" or "not sent to code scanning", with
the reason, and the command exits 0. A command exits with another code only
for a fault of its own input.

`--public-output` says how much of a finding the summary, the log and the files
of a run show, because each person can read the job summary, the log and the
artifacts of a public repository:

- `ids`: the summary has a count for each image and names each new finding.
  The workflow keeps the full results as an artifact.
- `ids-with-fix`: as `ids`, but the summary names a new finding only if it has
  a fix. The artifact still names each finding.
- `counts`: the summary has a count for each image and names no finding.
- `new-count`: the summary has only the count of the new findings.

No value makes a finding private. The workflow keeps the baseline in the
Actions cache, and the run of each pull request can read that cache. With `ids`
and `ids-with-fix` the baseline holds each finding with its image. With
`counts` and `new-count` it holds a SHA-256 of each finding with its image, and
the SHA-256 has no key: a person who runs the same scan on the public images
can turn each value back into its image, id and package, and so get each count.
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
# The run address that a baseline can carry into the summary of the next run.
RUN_URL_RE = re.compile(r"https://[A-Za-z0-9./_-]+")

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

BASELINE_SCHEMA = 1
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


def upload_sarif(work: Path, repository: str, ref: str, sha: str, run=None, sleep=None) -> list[dict]:
    """Send each SARIF file to code scanning and wait until it is read. Returns the name and the reason of each upload that failed."""
    run, sleep = run or subprocess.run, sleep or time.sleep
    problems, pending = {}, {}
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
            if status not in (PROCESSING_PENDING, PROCESSING_COMPLETE):
                problems[name] = f"code scanning did not read the upload (state: {status})"[:REASON_LENGTH]
        if not pending:
            break
        sleep(PROCESSING_WAIT_SECONDS)
    for name in pending:
        problems[name] = f"code scanning did not read the upload in the time of this run (state: {PROCESSING_PENDING})"
    return [{"name": name, "reason": problems[name]} for name in sorted(problems)]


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
    """The baseline of an earlier run, or None if there is none that this run can compare with."""
    if path is None or not path.is_file():
        return None
    try:
        baseline = json.loads(path.read_text(encoding="utf-8"))
        if baseline["schema"] != BASELINE_SCHEMA:
            return None
        # A baseline of ids and a baseline of hashes cannot be compared.
        if baseline["hashed"] != (public_output in HASHED_OUTPUTS):
            return None
        # The two texts go into the summary: take only the forms that this file writes.
        if not RELEASE_RE.fullmatch(baseline["release"]) or not (baseline["run"] == "" or RUN_URL_RE.fullmatch(baseline["run"])):
            return None
        for key in ("images", "findings"):
            if not isinstance(baseline[key], list) or not all(isinstance(item, str) for item in baseline[key]):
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


def build_report(rows: list[dict], work: Path, baseline: dict | None, release: str, run_url: str, public_output: str) -> dict:
    """The state of each image, the new findings, and the baseline for the next run."""
    hashed = public_output in HASHED_OUTPUTS
    old_names = set(baseline["images"]) if baseline else set()
    old_findings = set(baseline["findings"]) if baseline else set()
    images, no_packages, new_findings, not_scanned = [], [], [], []
    next_names, next_findings = set(), set()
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
        next_names.add(name)
        next_findings.update(in_baseline)
    if not_scanned:
        # An image that was not scanned keeps its last known state, so that its next good scan still shows
        # what is new. The list has no part for an image, so each old finding stays until a run scans each
        # image. Until then, a finding that left a scanned image and comes back is not counted as new; code
        # scanning still has it.
        next_names.update(image["name"] for image in not_scanned if image["name"] in old_names)
        next_findings.update(old_findings)
    return {
        "release": release,
        "public_output": public_output,
        "baseline": baseline,
        "images": images,
        "no_packages": no_packages,
        "new_findings": new_findings,
        "not_scanned": not_scanned,
        "not_uploaded": read_not_uploaded(work),
        "next_baseline": {
            "schema": BASELINE_SCHEMA,
            "hashed": hashed,
            "release": release,
            "run": run_url,
            "images": sorted(next_names),
            "findings": sorted(next_findings),
        },
    }


def render_summary(report: dict) -> str:
    """The job summary, as Markdown."""
    images, no_packages, not_scanned, not_uploaded = report["images"], report["no_packages"], report["not_scanned"], report["not_uploaded"]
    new_findings, baseline, public_output = report["new_findings"], report["baseline"], report["public_output"]
    lines = [f"## Image vulnerability scan: release {report['release']}", ""]
    lines.append(
        f"{len(images) + len(no_packages)} images scanned ({len(no_packages)} of them with no package list), "
        f"{len(not_scanned)} not scanned. This report stops no merge and no release."
    )
    lines.append("")
    if baseline:
        source = f" ([run]({baseline['run']}))" if baseline["run"] else ""
        lines.append(f"Baseline: the scan of release {baseline['release']}{source}.")
    else:
        lines.append("Baseline: none. This run has no earlier result to compare with, so it counts no finding as new.")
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


def command_upload(arguments: argparse.Namespace) -> int:
    work = Path(arguments.work)
    problems = upload_sarif(work, arguments.repository, arguments.ref, arguments.sha)
    (work / NOT_UPLOADED_FILE).write_text(json.dumps(problems) + "\n", encoding="utf-8")
    for problem in problems:
        print(f"::warning title=Image vulnerability scan::{problem['name']} was not sent to code scanning", flush=True)
    return 0


def command_report(arguments: argparse.Namespace) -> int:
    baseline = read_baseline(Path(arguments.baseline) if arguments.baseline else None, arguments.public_output)
    rows = read_rows(arguments.images)
    report = build_report(rows, Path(arguments.work), baseline, arguments.release, arguments.run_url, arguments.public_output)
    baseline_out = Path(arguments.baseline_out)
    baseline_out.parent.mkdir(parents=True, exist_ok=True)
    baseline_out.write_text(json.dumps(report["next_baseline"], indent=1, sort_keys=True) + "\n", encoding="utf-8")
    with open(arguments.summary, "a", encoding="utf-8") as summary:
        summary.write(render_summary(report))
        # After the baseline and the vulnerability part are written, so that the license part cannot cost either.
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
    uploader.set_defaults(run=command_upload)
    reporter = commands.add_parser("report", help="write the job summary and the baseline for the next run")
    reporter.add_argument("--images", required=True, help="the output of `list`")
    reporter.add_argument("--work", required=True, help="the work folder")
    reporter.add_argument("--release", required=True, help="the release tag that was scanned")
    reporter.add_argument("--public-output", required=True, choices=PUBLIC_OUTPUTS)
    reporter.add_argument("--baseline", help="the baseline file of an earlier run, if there is one")
    reporter.add_argument("--baseline-out", required=True, help="where to write the baseline for the next run")
    reporter.add_argument("--summary", required=True, help="the file to add the Markdown summary to")
    reporter.add_argument("--run-url", default="", help="the address of this run, kept in the baseline")
    reporter.set_defaults(run=command_report)
    arguments = parser.parse_args(argv)
    try:
        return arguments.run(arguments)
    except (ValueError, KeyError, TypeError, OSError) as problem:
        print(f"image_scan.py: {type(problem).__name__}: {problem}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
