"""Tests for image_scan.py and for the gates of the workflow that runs it.

    python3 -m unittest scripts.test_image_scan
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import gzip
import io
import json
import sys
import tempfile
import types
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import image_scan  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "image-scan.yml"
RELEASE = "1.2.3"
# The time of each run in this file is fixed: no test reads the clock.
NOW = datetime.datetime(2026, 1, 3, 8, 30, tzinfo=datetime.timezone.utc)
MAIN_REF = "refs/heads/main"
IDS, IDS_WITH_FIX, COUNTS, NEW_COUNT = image_scan.PUBLIC_OUTPUTS
# Each id in this file is made up: a real id has a year.
FINDING_WORDS = ("CVE", "openssl", "zlib")


def entry(name, origin="third-party", repository="quay.io/example/app", **fields):
    return {"name": name, "origin": origin, "repository": repository, **fields}


def vulnerability(identifier, package, severity, fixed=""):
    return {"VulnerabilityID": identifier, "PkgName": package, "Severity": severity, "InstalledVersion": "1.0", "FixedVersion": fixed}


def trivy_result(*vulnerabilities):
    return {"SchemaVersion": 2, "Results": [{"Target": "app", "Vulnerabilities": list(vulnerabilities)}]}


def license_result(*licenses, target="OS Packages"):
    return {"SchemaVersion": 2, "Results": [{"Target": target, "Class": "license", "Licenses": list(licenses)}]}


def package_license(package, name, category, path=""):
    return {"PkgName": package, "Name": name, "Category": category, "Severity": "LOW", "FilePath": path}


def scanner(command):
    return command[command.index("--scanners") + 1]


def source(run=1, start="2026-01-02T08:30:00Z", event="schedule"):
    """The run that the baseline of one image is of, as `baseline` writes it."""
    return {"run": run, "event": event, "url": f"https://example.invalid/runs/{run}", "start": start}


def baseline(images, findings=(), hashed=False):
    """A baseline file. `images` is a list of names with one run for all, or a name-to-source mapping."""
    sources = images if isinstance(images, dict) else {name: source() for name in images}
    return {"schema": image_scan.BASELINE_SCHEMA, "hashed": hashed, "images": sources, "findings": list(findings), "skipped": 0, "problem": ""}


def scan_run(number, event="schedule", start="2026-01-02T08:30:00Z", end="2026-01-02T08:33:00Z", branch="main", sha="sha-main", created=None):
    """One run of the scan workflow, as the list of runs of GitHub gives it.

    `start` and `end` are the times of its newest attempt. `created` is the time of its first attempt, for a run
    that was started again; GitHub keeps that time in `created_at`.
    """
    return {
        "id": number,
        "event": event,
        "head_branch": branch,
        "head_sha": sha,
        "html_url": f"https://example.invalid/runs/{number}",
        "created_at": created or start,
        "run_started_at": start,
        "updated_at": end,
    }


def analysis(number, name, created, sha="sha-main", error=""):
    """One analysis, as the list of analyses of code scanning gives it. Its upload id is `id-<name>`, as FakeCodeScanning makes it."""
    return {"id": number, "category": f"image-scan/{name}", "created_at": created, "commit_sha": sha, "error": error, "sarif_id": f"id-{name}"}


def sarif_document(*pairs):
    """The SARIF that code scanning gives back for one analysis: one result for each vulnerability id and package."""
    results = [{"ruleId": identifier, "message": {"text": f"Package: {package}\nInstalled Version: 1.0\nVulnerability {identifier}\nSeverity: HIGH"}} for identifier, package in pairs]
    return {"version": "2.1.0", "runs": [{"results": results}]}


def row(name, registry="quay.io"):
    return {"name": name, "ref": f"{registry}/example/{name}:1", "pull": f"{registry}/example/{name}:1"}


def completed(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class WorkFolder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        for folder in (image_scan.RESULT_DIR, image_scan.SARIF_DIR, image_scan.REDUCED_DIR, image_scan.LICENSE_DIR, image_scan.LICENSE_RESULT_DIR):
            (self.work / folder).mkdir()

    def reduced(self, name, *vulnerabilities, public_output=IDS, scan=None):
        reduced = image_scan.reduce_scan(name, trivy_result(*vulnerabilities) if scan is None else scan, public_output)
        (self.work / image_scan.REDUCED_DIR / f"{name}.summary.json").write_text(json.dumps(reduced), encoding="utf-8")

    def error(self, name, text):
        (self.work / image_scan.REDUCED_DIR / f"{name}.error").write_text(text, encoding="utf-8")

    def licenses(self, name, *licenses):
        reduced = image_scan.reduce_licenses(image_scan.license_list(license_result(*licenses)))
        (self.work / image_scan.REDUCED_DIR / f"{name}.licenses.summary.json").write_text(json.dumps(reduced), encoding="utf-8")

    def license_error(self, name, text):
        (self.work / image_scan.REDUCED_DIR / f"{name}.licenses.error").write_text(text, encoding="utf-8")


class ImageListTest(unittest.TestCase):
    def test_a_release_entry_takes_the_release_tag_and_a_pinned_entry_keeps_its_tag(self):
        rows = image_scan.image_list(
            {
                "images": [
                    entry("own", "first-party", "ghcr.io/example/own", tagPolicy="release"),
                    entry("other", tag="v1.2.3@sha256:abc"),
                ]
            },
            RELEASE,
        )
        self.assertEqual(
            rows,
            [
                {"name": "own", "ref": "ghcr.io/example/own:1.2.3", "pull": "ghcr.io/example/own:1.2.3"},
                {"name": "other", "ref": "quay.io/example/app:v1.2.3@sha256:abc", "pull": "quay.io/example/app:v1.2.3@sha256:abc"},
            ],
        )

    def test_a_docker_hub_image_is_pulled_through_the_mirror_first(self):
        rows = image_scan.image_list({"images": [entry("nats", repository="docker.io/library/nats", tag="2.10@sha256:abc")]}, RELEASE)
        self.assertEqual(rows[0]["ref"], "docker.io/library/nats:2.10@sha256:abc")
        self.assertEqual(rows[0]["pull"], "mirror.gcr.io/library/nats:2.10@sha256:abc")

    def test_a_build_time_entry_is_not_scanned(self):
        rows = image_scan.image_list({"images": [entry("base", "build-time", tag="1"), entry("app", tag="1")]}, RELEASE)
        self.assertEqual([item["name"] for item in rows], ["app"])

    def test_an_entry_that_cannot_be_resolved_is_an_error_and_is_not_dropped(self):
        cases = {
            "an origin that the scan does not know": [entry("app", "sidecar", tag="1")],
            "no tag and no release policy": [entry("app")],
            "a build-time form on a shipped image": [entry("app", tagFrom={"file": "tags.env", "key": "X"})],
            "a name that cannot be a file name": [entry("../app", tag="1")],
            "the same name two times": [entry("app", tag="1"), entry("app", tag="2")],
            "nothing to scan": [entry("base", "build-time", tag="1")],
        }
        for label, images in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                image_scan.image_list({"images": images}, RELEASE)

    def test_a_release_that_is_not_a_release_tag_is_refused(self):
        for release in ("", "v1.2.3", "1.2", "1.2.3\n", "1.2.3; echo x", "main"):
            with self.subTest(release=release), self.assertRaises(ValueError):
                image_scan.image_list({"images": [entry("app", tag="1")]}, release)

    def test_the_inventory_of_the_repository_lists_each_shipped_image(self):
        inventory = json.loads((REPO / "images.json").read_text(encoding="utf-8"))
        rows = image_scan.image_list(inventory, RELEASE)
        shipped = [image["name"] for image in inventory["images"] if image["origin"] != "build-time"]
        self.assertEqual([item["name"] for item in rows], shipped)
        self.assertGreaterEqual(len(rows), 30)
        for item in rows:
            # The registry is the text before the first "/": compare the whole of it.
            self.assertNotEqual(item["pull"].split("/", 1)[0], "docker.io", item)


class ReduceTest(unittest.TestCase):
    def test_one_package_in_two_files_is_one_finding_with_the_most_severe_level(self):
        scan = {
            "Results": [
                {"Target": "a", "Vulnerabilities": [vulnerability("CVE-1", "openssl", "MEDIUM")]},
                {"Target": "b", "Vulnerabilities": [vulnerability("CVE-1", "openssl", "HIGH", fixed="1.1")]},
                {"Target": "c", "Vulnerabilities": [vulnerability("CVE-1", "zlib", "LOW")]},
                {"Target": "no finding"},
                {"Target": "null list", "Vulnerabilities": None},
            ]
        }
        found = image_scan.findings(scan)
        self.assertEqual(sorted(found), ["CVE-1 openssl", "CVE-1 zlib"])
        self.assertEqual(found["CVE-1 openssl"]["severity"], "HIGH")
        self.assertEqual(found["CVE-1 openssl"]["fixed"], "1.1")

    def test_a_severity_that_is_not_known_counts_as_unknown(self):
        found = image_scan.findings(trivy_result(vulnerability("CVE-1", "a", "negligible"), {"VulnerabilityID": "CVE-2", "PkgName": "b"}))
        self.assertEqual({finding["severity"] for finding in found.values()}, {"UNKNOWN"})

    def test_counts_each_severity_and_keeps_only_the_critical_and_high_findings(self):
        scan = trivy_result(
            vulnerability("CVE-1", "a", "CRITICAL", fixed="2"),
            vulnerability("CVE-2", "a", "HIGH"),
            vulnerability("CVE-3", "a", "HIGH", fixed="2"),
            vulnerability("CVE-4", "a", "MEDIUM", fixed="2"),
            vulnerability("CVE-5", "a", "LOW"),
        )
        for public_output in (IDS, IDS_WITH_FIX):
            reduced = image_scan.reduce_scan("api", scan, public_output)
            self.assertEqual(reduced["counts"], {"CRITICAL": 1, "HIGH": 2, "MEDIUM": 1, "LOW": 1, "UNKNOWN": 0})
            self.assertEqual(reduced["with_fix"], 2)
            self.assertEqual(sorted(reduced["alerts"]), ["CVE-1 a", "CVE-2 a", "CVE-3 a"])
            self.assertEqual(reduced["alerts"]["CVE-1 a"], {"id": "CVE-1", "package": "a", "severity": "CRITICAL", "installed": "1.0", "fixed": "2"})
            self.assertTrue(reduced["packages"])

    def test_a_result_with_no_result_block_has_no_package_list(self):
        for scan in ({"SchemaVersion": 2}, {"Results": []}, {"Results": None}):
            self.assertFalse(image_scan.reduce_scan("data", scan, IDS)["packages"])
        # A package list with no vulnerability is a result: its zero says something.
        self.assertTrue(image_scan.reduce_scan("app", {"Results": [{"Target": "app", "Class": "os-pkgs"}]}, IDS)["packages"])

    def test_an_output_that_names_no_finding_keeps_no_id_and_no_package(self):
        scan = trivy_result(vulnerability("CVE-1", "openssl", "CRITICAL", fixed="2"), vulnerability("CVE-2", "zlib", "HIGH"))
        for public_output in (COUNTS, NEW_COUNT):
            reduced = image_scan.reduce_scan("api", scan, public_output)
            text = json.dumps(reduced)
            for word in (*FINDING_WORDS, "1.0"):
                self.assertNotIn(word, text)
            self.assertEqual(reduced["counts"]["CRITICAL"], 1)
            self.assertEqual(reduced["with_fix"], 1)
            self.assertEqual(list(reduced["alerts"].values()), [{}, {}])
            # The same finding gives the same value in the next run, and another value in another image.
            self.assertEqual(sorted(reduced["alerts"]), sorted(image_scan.reduce_scan("api", scan, public_output)["alerts"]))
            self.assertFalse(set(reduced["alerts"]) & set(image_scan.reduce_scan("web", scan, public_output)["alerts"]))

    def test_the_last_line_of_a_log_skips_blank_lines(self):
        self.assertEqual(image_scan.last_line("INFO a\nFATAL 1 error occurred:\n\t* remote error: UNAUTHORIZED\n\n\n"), "* remote error: UNAUTHORIZED")
        self.assertEqual(image_scan.last_line("\n \n"), "")


class LicenseListTest(unittest.TestCase):
    def test_one_entry_for_each_package_license_and_place_sorted(self):
        scan = license_result(
            package_license("zlib", "Zlib", "notice"),
            package_license("bash", "GPL-3.0-or-later", "restricted"),
            package_license("bash", "GPL-3.0-or-later", "restricted"),
            package_license("bash", "GFDL-1.3-only", "restricted"),
        )
        listed = image_scan.license_list(scan)
        self.assertEqual([(item["package"], item["license"]) for item in listed], [("bash", "GFDL-1.3-only"), ("bash", "GPL-3.0-or-later"), ("zlib", "Zlib")])
        self.assertEqual(listed[0]["target"], "OS Packages")

    def test_a_category_that_is_not_known_counts_as_unknown(self):
        listed = image_scan.license_list(license_result(package_license("a", "X", "Strange"), package_license("b", "Y", "")))
        self.assertEqual({item["category"] for item in listed}, {"unknown"})

    def test_counts_each_category_and_names_only_the_forbidden_licenses(self):
        listed = image_scan.license_list(
            {"Results": [
                license_result(package_license("bash", "GPL-3.0-or-later", "restricted"))["Results"][0],
                license_result(package_license("lib", "AGPL-3.0-only", "forbidden", path="app/package.json"), package_license("left-pad", "MIT", "notice"), target="Node.js")["Results"][0],
                {"Target": "app", "Vulnerabilities": []},
            ]}
        )  # fmt: skip
        reduced = image_scan.reduce_licenses(listed)
        self.assertEqual(reduced["counts"], {"forbidden": 1, "restricted": 1, "reciprocal": 0, "notice": 1, "permissive": 0, "unencumbered": 0, "unknown": 0})
        self.assertEqual(reduced["forbidden"], [{"package": "lib", "license": "AGPL-3.0-only"}])

    def test_one_package_at_two_places_counts_once(self):
        scan = license_result(package_license("certifi", "MPL-2.0", "reciprocal", path="a/METADATA"), package_license("certifi", "MPL-2.0", "reciprocal", path="b/METADATA"), target="Python")
        self.assertEqual(len(image_scan.license_list(scan)), 2)
        self.assertEqual(image_scan.reduce_licenses(image_scan.license_list(scan))["counts"]["reciprocal"], 1)

    def test_a_result_with_no_license_has_zero_in_each_category(self):
        self.assertEqual(image_scan.reduce_licenses(image_scan.license_list(trivy_result())), {"counts": dict.fromkeys(image_scan.LICENSE_CATEGORIES, 0), "forbidden": []})


class FakeTrivy:
    """A stand-in for `trivy`: it pulls nothing. `fail` holds the references that cannot be scanned."""

    def __init__(self, fail=(), result=None, convert_code=0, stderr_of_failure="FATAL 1 error occurred:\n\t* remote error: UNAUTHORIZED\n\n", licenses=None, fail_licenses=()):
        self.fail, self.result, self.convert_code, self.stderr_of_failure = set(fail), result, convert_code, stderr_of_failure
        self.licenses, self.fail_licenses = licenses, set(fail_licenses)
        self.calls = []

    def __call__(self, command, **options):
        self.calls.append((command, options))
        output = Path(command[command.index("--output") + 1])
        if command[1] == "image" and scanner(command) == "license":
            if command[-1] in self.fail_licenses:
                output.write_text('{"partial": true', encoding="utf-8")
                return completed(1, stderr="FATAL the license scan failed\n")
            result = license_result(package_license("bash", "GPL-3.0-or-later", "restricted")) if self.licenses is None else self.licenses
            output.write_text(result if isinstance(result, str) else json.dumps(result), encoding="utf-8")
            return completed()
        if command[1] == "image":
            if command[-1] in self.fail:
                output.write_text('{"partial": true', encoding="utf-8")
                return completed(1, stderr=self.stderr_of_failure)
            result = trivy_result(vulnerability("CVE-1", "openssl", "HIGH")) if self.result is None else self.result
            output.write_text(result if isinstance(result, str) else json.dumps(result), encoding="utf-8")
            return completed(stderr="WARN a warning of a good scan\n")
        if self.convert_code:
            output.write_text("{", encoding="utf-8")
            return completed(self.convert_code, stderr="FATAL the report cannot be converted\n")
        output.write_text(json.dumps({"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "Trivy"}}, "results": []}]}), encoding="utf-8")
        return completed()


class ScanTest(WorkFolder):
    def scan(self, item, trivy, public_output=IDS):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reason = image_scan.scan_image(item, self.work, public_output, run=trivy)
        return reason, out.getvalue()

    def files(self):
        return sorted(str(path.relative_to(self.work)) for path in self.work.rglob("*") if path.is_file())

    def test_a_good_scan_writes_the_result_the_sarif_file_and_the_reduced_file(self):
        trivy = FakeTrivy()
        reason, out = self.scan(row("api"), trivy)
        self.assertEqual(reason, "")
        self.assertEqual(self.files(), ["reduced/api.summary.json", "sarif/api.sarif", "scan/api.json"])
        self.assertEqual([command[1] for command, _ in trivy.calls], ["image", "convert"])
        scan_command, options = trivy.calls[0]
        self.assertEqual(scan_command[-1], "quay.io/example/api:1")
        for flag in ("--image-src", "remote", "--platform", "linux/amd64", "--scanners", "vuln", "--quiet"):
            self.assertIn(flag, scan_command)
        # The severity sources, in their order, and the wider detection.
        self.assertEqual(scan_command[scan_command.index("--vuln-severity-source") + 1], "nvd,ghsa,osv,auto")
        self.assertEqual(scan_command[scan_command.index("--detection-priority") + 1], "comprehensive")
        # In the work folder, and with no input: no file of the repository reaches the scan.
        self.assertEqual(options["cwd"], self.work)
        convert_command = trivy.calls[1][0]
        self.assertEqual(convert_command[convert_command.index("--severity") + 1], "CRITICAL,HIGH")
        sarif = json.loads((self.work / "sarif" / "api.sarif").read_text(encoding="utf-8"))
        self.assertEqual(sarif["runs"][0]["automationDetails"], {"id": "image-scan/api/"})
        self.assertEqual(sorted(json.loads((self.work / "reduced" / "api.summary.json").read_text(encoding="utf-8"))["alerts"]), ["CVE-1 openssl"])
        self.assertIn("a warning of a good scan", out)

    def test_a_docker_hub_image_falls_back_from_the_mirror_to_the_inventory_reference(self):
        item = {"name": "nats", "ref": "docker.io/library/nats:2", "pull": "mirror.gcr.io/library/nats:2"}
        trivy = FakeTrivy(fail={"mirror.gcr.io/library/nats:2"})
        reason, _ = self.scan(item, trivy)
        self.assertEqual(reason, "")
        self.assertEqual([command[-1] for command, _ in trivy.calls if command[1] == "image"], ["mirror.gcr.io/library/nats:2", "docker.io/library/nats:2"])
        self.assertEqual(self.files(), ["reduced/nats.summary.json", "sarif/nats.sarif", "scan/nats.json"])

    def test_an_image_that_fails_two_times_gives_the_reason_and_no_file(self):
        trivy = FakeTrivy(fail={"quay.io/example/api:1"})
        reason, _ = self.scan(row("api"), trivy)
        self.assertEqual(reason, "* remote error: UNAUTHORIZED")
        self.assertEqual(len(trivy.calls), 2)
        self.assertEqual(self.files(), [])

    def test_a_failure_with_no_message_still_gives_a_reason(self):
        reason, _ = self.scan(row("api"), FakeTrivy(fail={"quay.io/example/api:1"}, stderr_of_failure="\n\n"))
        self.assertIn("ended with the code 1 and no message", reason)

    def test_a_result_that_cannot_be_read_or_converted_is_not_a_good_scan(self):
        reason, _ = self.scan(row("api"), FakeTrivy(result="{ not json"))
        self.assertIn("cannot be read", reason)
        self.assertNotIn("reduced/api.summary.json", self.files())
        reason, _ = self.scan(row("web"), FakeTrivy(convert_code=1))
        self.assertEqual(reason, "FATAL the report cannot be converted")
        self.assertEqual([name for name in self.files() if "web" in name], ["scan/web.json"])

    def test_an_output_that_names_no_finding_prints_and_reduces_none(self):
        for public_output in (COUNTS, NEW_COUNT):
            reason, out = self.scan(row("api"), FakeTrivy(), public_output)
            self.assertEqual(reason, "")
            reduced = (self.work / "reduced" / "api.summary.json").read_text(encoding="utf-8")
            for word in FINDING_WORDS:
                self.assertNotIn(word, reduced)
                self.assertNotIn(word, out)

    def test_a_tool_that_cannot_start_or_writes_a_bad_sarif_file_gives_a_reason(self):
        def missing(command, **options):
            raise FileNotFoundError(command[0])

        reason, _ = self.scan(row("api"), missing)
        self.assertEqual(reason, "`trivy` could not start (FileNotFoundError)")
        self.assertEqual(self.files(), [])

        class BadSarif(FakeTrivy):
            def __call__(self, command, **options):
                result = super().__call__(command, **options)
                if command[1] == "convert":
                    Path(command[command.index("--output") + 1]).write_text("[]", encoding="utf-8")
                return result

        reason, _ = self.scan(row("web"), BadSarif())
        self.assertIn("SARIF file of `trivy` cannot be read", reason)
        self.assertEqual(self.files(), ["scan/web.json"])

    def test_a_log_that_is_not_utf_8_does_not_end_the_scan(self):
        # A real child process, because the decode is in `subprocess`: the byte 0xff is not UTF-8.
        child = [sys.executable, "-c", "import sys; sys.stderr.buffer.write(b\"FATAL \\xff bad\\n\"); sys.exit(1)"]
        done = image_scan.run_tool(image_scan.subprocess.run, child, stdin=image_scan.subprocess.DEVNULL, stderr=image_scan.subprocess.PIPE)
        self.assertEqual((done.returncode, done.stderr), (1, "FATAL \ufffd bad\n"))
        # Each call of `trivy` goes through `run_tool` with these options.
        trivy = FakeTrivy()
        self.scan(row("api"), trivy)
        self.assertEqual(len(trivy.calls), 2)
        for _, options in trivy.calls:
            self.assertEqual((options["text"], options["errors"]), (True, "replace"))

    def test_the_log_of_a_tool_cannot_give_the_runner_a_workflow_command(self):
        hostile = "FATAL registry said:\n::warning::a line of a registry\n"
        _, out = self.scan(row("api"), FakeTrivy(fail={"quay.io/example/api:1"}, stderr_of_failure=hostile))
        lines = out.splitlines()
        position = lines.index("::warning::a line of a registry")
        stop = next(line for line in reversed(lines[:position]) if line.startswith("::stop-commands::"))
        token = stop[len("::stop-commands::") :]
        self.assertEqual(len(token), 32)
        self.assertIn(f"::{token}::", lines[position + 1 :])

    def scan_command(self, trivy, clock=None):
        images = self.work / "images-to-scan.json"
        images.write_text(json.dumps({"include": [row("api"), row("web")]}), encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(image_scan.subprocess, "run", trivy):
            with mock.patch.object(image_scan.time, "monotonic", clock or (lambda: 0.0)):
                code = image_scan.main(["scan", "--images", str(images), "--work", str(self.work), "--public-output", IDS])
        return code, out.getvalue()

    def scan_licenses(self, item, trivy):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reason = image_scan.scan_licenses(item, self.work, run=trivy)
        return reason, out.getvalue()

    def test_a_good_license_scan_writes_the_result_the_license_list_and_the_reduced_file(self):
        trivy = FakeTrivy()
        reason, _ = self.scan_licenses(row("api"), trivy)
        self.assertEqual(reason, "")
        # The full license result is not in scan/, which the full results artifact keeps.
        self.assertEqual(self.files(), ["license-scan/api.licenses.json", "licenses/api.json", "reduced/api.licenses.summary.json"])
        ((command, options),) = trivy.calls
        for flag in ("--image-src", "remote", "--platform", "linux/amd64", "--quiet"):
            self.assertIn(flag, command)
        self.assertEqual(scanner(command), "license")
        self.assertEqual(options["cwd"], self.work)
        listed = json.loads((self.work / "licenses" / "api.json").read_text(encoding="utf-8"))
        self.assertEqual(listed["image"], "quay.io/example/api:1")
        self.assertEqual([(item["package"], item["license"], item["category"]) for item in listed["licenses"]], [("bash", "GPL-3.0-or-later", "restricted")])

    def test_a_license_scan_falls_back_from_the_mirror_and_gives_a_reason_when_both_fail(self):
        item = {"name": "nats", "ref": "docker.io/library/nats:2", "pull": "mirror.gcr.io/library/nats:2"}
        reason, _ = self.scan_licenses(item, FakeTrivy(fail_licenses={"mirror.gcr.io/library/nats:2"}))
        self.assertEqual(reason, "")
        reason, _ = self.scan_licenses(row("api"), FakeTrivy(fail_licenses={"quay.io/example/api:1"}))
        self.assertEqual(reason, "FATAL the license scan failed")
        self.assertNotIn("reduced/api.licenses.summary.json", self.files())
        self.assertNotIn("license-scan/api.licenses.json", self.files())

    def test_a_license_result_that_cannot_be_read_is_not_a_good_scan(self):
        reason, _ = self.scan_licenses(row("api"), FakeTrivy(licenses="not json"))
        self.assertEqual(reason, "the license result of `trivy` cannot be read (JSONDecodeError)")
        reason, _ = self.scan_licenses(row("db"), FakeTrivy(licenses={"Results": [{"Licenses": [{"Name": "MIT"}]}]}))
        self.assertEqual(reason, "the license result of `trivy` cannot be read (KeyError)")
        self.assertEqual([name for name in self.files() if "summary" in name], [])

    def test_a_license_scan_that_fails_leaves_the_vulnerability_result_as_it_is(self):
        code, out = self.scan_command(FakeTrivy(fail_licenses={"quay.io/example/api:1"}))
        self.assertEqual(code, 0)
        self.assertTrue((self.work / "reduced" / "api.summary.json").is_file())
        self.assertFalse((self.work / "reduced" / "api.error").exists())
        self.assertEqual((self.work / "reduced" / "api.licenses.error").read_text(encoding="utf-8"), "FATAL the license scan failed\n")
        self.assertTrue((self.work / "reduced" / "web.licenses.summary.json").is_file())
        self.assertIn("::warning title=Image license scan::the licenses of api were not scanned", out)
        self.assertNotIn("api was not scanned", out)
        self.assertNotIn("::error", out)

    def test_the_scan_command_goes_on_after_an_image_that_fails_and_exits_0(self):
        # A registry, the scanner and its database are outside the commit: they give a warning, not a red job.
        code, out = self.scan_command(FakeTrivy(fail={"quay.io/example/api:1"}))
        self.assertEqual(code, 0)
        self.assertEqual((self.work / "reduced" / "api.error").read_text(encoding="utf-8"), "* remote error: UNAUTHORIZED\n")
        self.assertTrue((self.work / "reduced" / "web.summary.json").is_file())
        self.assertIn("::warning title=Image vulnerability scan::api was not scanned", out)
        self.assertNotIn("::error", out)

    def test_the_budget_is_read_again_before_the_license_scan_of_an_image(self):
        # The vulnerability scan of api starts inside the budget and ends past it: its license scan does not start.
        times = iter([0.0, 1.0, image_scan.SCAN_BUDGET_SECONDS + 1.0, image_scan.SCAN_BUDGET_SECONDS + 2.0, image_scan.SCAN_BUDGET_SECONDS + 3.0])
        trivy = FakeTrivy()
        code, out = self.scan_command(trivy, clock=lambda: next(times))
        self.assertEqual(code, 0)
        self.assertEqual([(command[-1], scanner(command)) for command, _ in trivy.calls if command[1] == "image"], [("quay.io/example/api:1", "vuln")])
        self.assertTrue((self.work / "reduced" / "api.summary.json").is_file())
        self.assertIn("no time left", (self.work / "reduced" / "api.licenses.error").read_text(encoding="utf-8"))
        self.assertIn("::warning title=Image license scan::the licenses of api were not scanned", out)

    def test_a_license_result_that_cannot_be_read_leaves_the_vulnerability_files_as_they_are(self):
        code, out = self.scan_command(FakeTrivy(licenses="not json"))
        self.assertEqual(code, 0)
        for name in ("api", "web"):
            self.assertTrue((self.work / "reduced" / f"{name}.summary.json").is_file())
            self.assertTrue((self.work / "sarif" / f"{name}.sarif").is_file())
            self.assertIn("cannot be read", (self.work / "reduced" / f"{name}.licenses.error").read_text(encoding="utf-8"))
        self.assertNotIn("Image vulnerability scan", out)

    def test_the_scan_command_starts_no_image_after_its_time_is_used(self):
        times = iter([0.0, 1.0, 2.0, image_scan.SCAN_BUDGET_SECONDS + 1.0, image_scan.SCAN_BUDGET_SECONDS + 2.0])
        trivy = FakeTrivy()
        code, out = self.scan_command(trivy, clock=lambda: next(times))
        self.assertEqual(code, 0)
        # One image, scanned for vulnerabilities and for licenses; the second image is not started.
        self.assertEqual([(command[-1], scanner(command)) for command, _ in trivy.calls if command[1] == "image"], [("quay.io/example/api:1", "vuln"), ("quay.io/example/api:1", "license")])
        self.assertIn("no time left for this image (40 minutes for all images)", (self.work / "reduced" / "web.licenses.error").read_text(encoding="utf-8"))
        self.assertIn("no time left for this image (40 minutes for all images)", (self.work / "reduced" / "web.error").read_text(encoding="utf-8"))
        self.assertIn("::warning title=Image vulnerability scan::web was not scanned", out)


class FakeCodeScanning:
    """A stand-in for `gh api` on the two code scanning addresses."""

    def __init__(self, refuse=(), states=None):
        self.refuse, self.states, self.posts, self.reads, self.decodes = set(refuse), states or {}, [], [], []

    def __call__(self, command, **options):
        self.decodes.append((options.get("text"), options.get("errors")))
        if "--method" in command:
            body = json.loads(options["input"])
            sarif = json.loads(gzip.decompress(base64.b64decode(body["sarif"])))
            name = sarif["runs"][0]["automationDetails"]["id"].split("/")[1]
            self.posts.append((command, body, name))
            if name in self.refuse:
                return completed(1, stderr="gh: Advanced Security must be enabled (HTTP 403)\n")
            return completed(stdout=json.dumps({"id": f"id-{name}", "url": "https://example.invalid"}))
        upload = command[-1].rsplit("/", 1)[1]
        self.reads.append(upload)
        states = self.states.get(upload, ["complete"])
        return completed(stdout=json.dumps({"processing_status": states.pop(0) if len(states) > 1 else states[0]}))


class UploadTest(WorkFolder):
    def sarif(self, name):
        document = {"version": "2.1.0", "runs": [{"automationDetails": {"id": f"image-scan/{name}/"}, "results": []}]}
        (self.work / "sarif" / f"{name}.sarif").write_text(json.dumps(document), encoding="utf-8")

    def upload(self, api):
        sleeps = []
        problems, self.complete = image_scan.upload_sarif(self.work, "owner/name", "refs/heads/main", "abc123", run=api, sleep=sleeps.append)
        return problems, sleeps

    def test_each_image_is_one_upload_for_the_given_ref_and_commit(self):
        self.sarif("api")
        self.sarif("web")
        api = FakeCodeScanning()
        problems, sleeps = self.upload(api)
        self.assertEqual(problems, [])
        self.assertEqual(sleeps, [])
        # The upload id of each image that code scanning read: the read-back finds the analysis with it.
        self.assertEqual(self.complete, {"api": "id-api", "web": "id-web"})
        self.assertEqual([name for _, _, name in api.posts], ["api", "web"])
        command, body, _ = api.posts[0]
        self.assertEqual(command, ["gh", "api", "--method", "POST", "repos/owner/name/code-scanning/sarifs", "--input", "-"])
        self.assertEqual({key: body[key] for key in ("commit_sha", "ref", "tool_name")}, {"commit_sha": "abc123", "ref": "refs/heads/main", "tool_name": "Trivy"})
        self.assertEqual(api.reads, ["id-api", "id-web"])
        # Each call of `gh` decodes its output with a replacement for a byte that is not UTF-8.
        self.assertEqual(api.decodes, [(True, "replace")] * 4)

    def test_an_upload_that_is_pending_is_read_again(self):
        self.sarif("api")
        problems, sleeps = self.upload(FakeCodeScanning(states={"id-api": ["pending", "pending", "complete"]}))
        self.assertEqual(problems, [])
        self.assertEqual(sleeps, [image_scan.PROCESSING_WAIT_SECONDS] * 2)

    def test_an_upload_that_is_refused_failed_or_never_read_is_a_problem_and_the_others_go_on(self):
        for name in ("api", "db", "slow", "web"):
            self.sarif(name)
        api = FakeCodeScanning(refuse={"api"}, states={"id-db": ["failed"], "id-slow": ["pending"]})
        problems, sleeps = self.upload(api)
        self.assertEqual(
            problems,
            [
                {"name": "api", "reason": "code scanning did not take the upload: gh: Advanced Security must be enabled (HTTP 403)"},
                {"name": "db", "reason": "code scanning did not read the upload (state: failed)"},
                {"name": "slow", "reason": "code scanning did not read the upload in the time of this run (state: pending)"},
            ],
        )
        # One wait for all uploads together, not one for each: the time of the step has a limit.
        self.assertEqual(len(sleeps), image_scan.PROCESSING_TRIES)
        self.assertEqual([name for _, _, name in api.posts], ["api", "db", "slow", "web"])
        # Only the upload that code scanning read is read back.
        self.assertEqual(self.complete, {"web": "id-web"})

    def test_the_upload_command_writes_what_failed_and_exits_0(self):
        # Code scanning is outside the commit: an upload that fails gives a warning and a line in the report.
        self.sarif("api")
        self.sarif("web")

        def no_gh(command, **options):
            raise FileNotFoundError(command[0])

        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(image_scan.subprocess, "run", no_gh):
            code = image_scan.main(["upload", "--work", str(self.work), "--repository", "owner/name", "--ref", MAIN_REF, "--sha", "abc123", "--public-output", IDS])
        self.assertEqual(code, 0)
        written = json.loads((self.work / image_scan.NOT_UPLOADED_FILE).read_text(encoding="utf-8"))
        self.assertEqual([problem["name"] for problem in written], ["api", "web"])
        self.assertIn("`gh` could not start (FileNotFoundError)", written[0]["reason"])
        self.assertIn("::warning title=Image vulnerability scan::api was not sent to code scanning", out.getvalue())
        self.assertEqual(image_scan.read_not_uploaded(self.work), written)
        # No upload was read, so no analysis is read back.
        self.assertIn("Read back from code scanning: 0 of 0 analyses", out.getvalue())


class FakeGitHub:
    """A stand-in for the GET calls of `gh api`: the list of runs, the list of analyses, and the SARIF of one analysis.

    `fail` holds the kinds of call that fail ("runs", "analyses", "sarif") and the numbers of the analyses whose SARIF cannot be read.
    """

    def __init__(self, runs=(), analyses=(), sarifs=None, fail=()):
        self.runs, self.sarifs, self.fail, self.calls = list(runs), sarifs or {}, set(fail), []
        # GitHub gives the newest analysis first.
        self.analyses = sorted(analyses, key=lambda item: item["created_at"], reverse=True)

    def __call__(self, command, **options):
        path = command[-1]
        address = urllib.parse.urlsplit(path)
        query = urllib.parse.parse_qs(address.query)
        if "/actions/workflows/" in address.path:
            kind = "runs"
        elif image_scan.SARIF_ACCEPT in command:
            kind = "sarif"
        else:
            kind = "analyses"
        self.calls.append((kind, path))
        if kind in self.fail:
            return completed(1, stderr="gh: API rate limit exceeded (HTTP 403)\n")
        if kind == "sarif":
            number = int(address.path.rsplit("/", 1)[1])
            if number in self.fail or number not in self.sarifs:
                return completed(1, stderr="gh: Not Found (HTTP 404)\n")
            return completed(stdout=json.dumps(self.sarifs[number]))
        size, page = int(query["per_page"][0]), int(query.get("page", ["1"])[0])
        rows = (self.runs if kind == "runs" else self.analyses)[(page - 1) * size : page * size]
        return completed(stdout=json.dumps({"total_count": len(self.runs), "workflow_runs": rows} if kind == "runs" else rows))

    def kinds(self):
        return [kind for kind, _ in self.calls]


class BaselineTest(unittest.TestCase):
    """The baseline of an image is the newest analysis that a scheduled or manual run on the default branch uploaded."""

    # The scheduled run of the day before, and the release run of this day, which uploads two hours before the scheduled run.
    SCHEDULED = scan_run(10)
    RELEASE_RUN = scan_run(20, event="release", start="2026-01-03T06:10:00Z", end="2026-01-03T06:13:00Z", branch="1.2.3", sha="sha-tag")

    def read(self, api, names=("api", "web"), public_output=IDS, **options):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return image_scan.read_code_scanning_baseline("owner/name", MAIN_REF, list(names), public_output, run=api, now=NOW, **options)

    def two_runs(self, **options):
        """Each image has an analysis of the scheduled run and a newer one of the release run, with one more finding."""
        analyses = [
            analysis(1, "api", "2026-01-02T08:31:00Z"),
            analysis(2, "web", "2026-01-02T08:32:00Z"),
            analysis(3, "api", "2026-01-03T06:11:00Z"),
            analysis(4, "web", "2026-01-03T06:12:00Z"),
        ]
        sarifs = {1: sarif_document(("CVE-1", "openssl")), 2: sarif_document(), 3: sarif_document(("CVE-1", "openssl"), ("CVE-2", "zlib")), 4: sarif_document(("CVE-2", "zlib"))}
        return FakeGitHub([self.RELEASE_RUN, self.SCHEDULED], analyses, sarifs, **options)

    def test_the_baseline_is_of_the_scheduled_run_and_not_of_the_newer_release_run(self):
        api = self.two_runs()
        found = self.read(api)
        self.assertEqual(found["images"], {"api": source(10), "web": source(10)})
        # The finding that only the release run saw is not in the baseline: the next scheduled run counts it as new.
        self.assertEqual(found["findings"], ["api CVE-1 openssl"])
        self.assertEqual((found["skipped"], found["problem"], found["hashed"]), (2, "", False))
        # One read of the runs, one page of analyses, and the SARIF of the two analyses that are a baseline.
        self.assertEqual(api.kinds(), ["runs", "analyses", "sarif", "sarif"])
        self.assertEqual(sorted(path.rsplit("/", 1)[1] for kind, path in api.calls if kind == "sarif"), ["1", "2"])
        runs_path, analyses_path = api.calls[0][1], api.calls[1][1]
        self.assertTrue(runs_path.startswith("repos/owner/name/actions/workflows/image-scan.yml/runs?created=%3E%3D2025-12-04&"), runs_path)
        self.assertTrue(analyses_path.startswith("repos/owner/name/code-scanning/analyses?tool_name=Trivy&ref=refs/heads/main&sort=created&direction=desc&"), analyses_path)

    def test_an_output_that_names_no_finding_gives_a_baseline_of_hashes_that_the_report_compares(self):
        for public_output in (COUNTS, NEW_COUNT):
            found = self.read(self.two_runs(), public_output=public_output)
            self.assertTrue(found["hashed"])
            # The value that `scan` writes for the same finding of the same image.
            scanned = image_scan.reduce_scan("api", trivy_result(vulnerability("CVE-1", "openssl", "HIGH")), public_output)
            self.assertEqual(found["findings"], sorted(scanned["alerts"]))
            for word in FINDING_WORDS:
                self.assertNotIn(word, json.dumps(found))

    def test_a_manual_run_on_the_default_branch_moves_the_baseline_and_one_on_another_branch_does_not(self):
        manual = scan_run(30, event="workflow_dispatch", start="2026-01-02T15:00:00Z", end="2026-01-02T15:03:00Z")
        analyses = [analysis(1, "api", "2026-01-02T08:31:00Z"), analysis(5, "api", "2026-01-02T15:01:00Z")]
        sarifs = {1: sarif_document(("CVE-1", "openssl")), 5: sarif_document(("CVE-5", "zlib"))}
        found = self.read(FakeGitHub([manual, self.SCHEDULED], analyses, sarifs), names=["api"])
        self.assertEqual(found["images"], {"api": source(30, "2026-01-02T15:00:00Z", "workflow_dispatch")})
        self.assertEqual(found["findings"], ["api CVE-5 zlib"])
        # The same run from another branch: such a run does not record, so an analysis in its time is not its upload.
        other = {**manual, "head_branch": "a-branch"}
        found = self.read(FakeGitHub([other, self.SCHEDULED], analyses, sarifs), names=["api"])
        self.assertEqual(found["images"], {"api": source(10)})
        self.assertEqual(found["skipped"], 1)

    def test_an_analysis_that_cannot_be_joined_with_one_baseline_run_is_skipped(self):
        newer = "2026-01-02T20:01:00Z"
        late = {"start": "2026-01-02T20:00:00Z", "end": "2026-01-02T20:03:00Z"}
        cases = {
            "in the time of no run": ([], analysis(5, "api", newer)),
            "in the time of a pull request run only": ([scan_run(40, event="pull_request", **late)], analysis(5, "api", newer)),
            "in the time of two runs": ([scan_run(41, **late), scan_run(42, event="pull_request", **late)], analysis(5, "api", newer)),
            "in the time of two scheduled runs": ([scan_run(41, **late), scan_run(42, **late)], analysis(5, "api", newer)),
            # A release run uploads for the default branch. Its event alone makes its analysis no baseline.
            "in the time of a release run with the branch and the commit of a scheduled run": ([scan_run(41, event="release", **late)], analysis(5, "api", newer)),
            "with another commit than its run": ([scan_run(41, **late)], analysis(5, "api", newer, sha="sha-other")),
            "with an error text": ([scan_run(41, **late)], analysis(5, "api", newer, error="the file is not valid")),
            "one second after the end of its run": ([scan_run(41, **late)], analysis(5, "api", "2026-01-02T20:03:01Z")),
        }
        for label, (runs, late_analysis) in cases.items():
            with self.subTest(label):
                api = FakeGitHub([*runs, self.SCHEDULED], [analysis(1, "api", "2026-01-02T08:31:00Z"), late_analysis], {1: sarif_document(("CVE-1", "openssl")), 5: sarif_document(("CVE-5", "zlib"))})
                found = self.read(api, names=["api"])
                # The image takes the older baseline: a finding that came after it counts as new one more time.
                self.assertEqual(found["images"], {"api": source(10)})
                self.assertEqual(found["findings"], ["api CVE-1 openssl"])
                self.assertEqual(found["skipped"], 1)
                self.assertNotIn("5", [path.rsplit("/", 1)[1] for kind, path in api.calls if kind == "sarif"])
        # The same analysis at the last second of its run is a baseline: the limits of the time are part of the run.
        api = FakeGitHub([scan_run(41, **late), self.SCHEDULED], [analysis(5, "api", "2026-01-02T20:03:00Z")], {5: sarif_document()})
        self.assertEqual(self.read(api, names=["api"])["images"], {"api": source(41, "2026-01-02T20:00:00Z")})

    def test_a_run_that_was_started_again_has_the_time_of_its_newest_attempt(self):
        # The scheduled run 11 of this day: its first attempt uploaded at 08:27, and a person started it again at 12:00.
        again = scan_run(11, created="2026-01-03T08:25:00Z", start="2026-01-03T12:00:00Z", end="2026-01-03T12:01:00Z")
        analyses = [analysis(1, "api", "2026-01-02T08:31:00Z"), analysis(5, "api", "2026-01-03T08:27:00Z")]
        sarifs = {1: sarif_document(("CVE-1", "openssl")), 5: sarif_document(("CVE-1", "openssl"), ("CVE-5", "zlib"))}
        found = self.read(FakeGitHub([again, self.SCHEDULED], analyses, sarifs), names=["api"])
        # The second attempt does not compare with the upload of its first attempt: the finding of this day is still new.
        self.assertEqual(found["images"], {"api": source(10)})
        self.assertEqual(found["findings"], ["api CVE-1 openssl"])
        # A pull request run of an earlier day that was started again after the scheduled run: its time is not the days between,
        # so the analysis of the scheduled run is still in the time of one run.
        old = scan_run(40, event="pull_request", created="2025-12-25T10:00:00Z", start="2026-01-02T20:00:00Z", end="2026-01-02T20:05:00Z")
        found = self.read(FakeGitHub([old, self.SCHEDULED], [analysis(1, "api", "2026-01-02T08:31:00Z")], sarifs), names=["api"])
        self.assertEqual((found["images"], found["skipped"]), ({"api": source(10)}, 0))
        # The newest attempt of a scheduled run is a baseline, with the start time of that attempt.
        found = self.read(FakeGitHub([again, self.SCHEDULED], [*analyses, analysis(6, "api", "2026-01-03T12:00:30Z")], {**sarifs, 6: sarif_document()}), names=["api"])
        self.assertEqual(found["images"], {"api": source(11, "2026-01-03T12:00:00Z")})

    def test_a_call_of_the_api_that_gives_no_answer_is_a_read_that_failed(self):
        def hangs(command, **options):
            # Each call of `api_get` has a time limit, and the script takes the end of that time as a failed call.
            self.assertEqual(options["timeout"], image_scan.API_TIMEOUT_SECONDS)
            raise image_scan.subprocess.TimeoutExpired(command, options["timeout"])

        self.assertIsNone(image_scan.api_get(hangs, "repos/owner/name/code-scanning/analyses"))
        found = self.read(hangs)
        self.assertEqual(found["images"], {})
        self.assertIn("the runs of the scan could not be read", found["problem"])

    def test_an_image_that_the_newest_run_did_not_send_takes_an_older_run_and_a_new_image_has_no_baseline(self):
        older = scan_run(9, start="2026-01-01T08:30:00Z", end="2026-01-01T08:33:00Z")
        analyses = [analysis(1, "api", "2026-01-02T08:31:00Z"), analysis(6, "api", "2026-01-01T08:31:00Z"), analysis(7, "web", "2026-01-01T08:32:00Z")]
        sarifs = {1: sarif_document(("CVE-1", "openssl")), 6: sarif_document(), 7: sarif_document(("CVE-7", "zlib"))}
        api = FakeGitHub([self.SCHEDULED, older], analyses, sarifs)
        found = self.read(api, names=["api", "new", "web"])
        self.assertEqual(found["images"], {"api": source(10), "web": source(9, "2026-01-01T08:30:00Z")})
        self.assertEqual(found["findings"], ["api CVE-1 openssl", "web CVE-7 zlib"])
        # The older analysis of an image that has a baseline is not read.
        self.assertEqual(sorted(path.rsplit("/", 1)[1] for kind, path in api.calls if kind == "sarif"), ["1", "7"])

    def test_the_read_goes_on_to_the_next_page_until_each_image_has_a_baseline(self):
        old_run = scan_run(8, start="2025-12-20T08:30:00Z", end="2025-12-20T08:33:00Z")
        # One page of analyses of `api`, each of the scheduled run, and the one analysis of `web` after them.
        many = [analysis(100 + number, "api", f"2026-01-02T08:3{number % 3}:{number % 60:02d}Z") for number in range(image_scan.PAGE_SIZE)]
        api = FakeGitHub([self.SCHEDULED, old_run], [*many, analysis(7, "web", "2025-12-20T08:31:00Z")], {**{item["id"]: sarif_document() for item in many}, 7: sarif_document(("CVE-7", "zlib"))})
        found = self.read(api)
        self.assertEqual(found["images"]["web"], source(8, "2025-12-20T08:30:00Z"))
        self.assertEqual(api.kinds(), ["runs", "analyses", "sarif", "analyses", "sarif"])
        self.assertTrue(api.calls[3][1].endswith("&page=2"))
        # With a baseline for each image on the first page, the second page is not read.
        api = FakeGitHub([self.SCHEDULED], [*many[:-1], analysis(2, "web", "2026-01-02T08:32:59Z")], {**{item["id"]: sarif_document() for item in many}, 2: sarif_document()})
        self.read(api)
        self.assertEqual(api.kinds().count("analyses"), 1)

    def test_an_analysis_that_is_older_than_the_limit_is_no_baseline_and_ends_the_read(self):
        day = datetime.timedelta(days=1)
        inside, outside = NOW - (image_scan.BASELINE_DAYS - 1) * day, NOW - (image_scan.BASELINE_DAYS + 1) * day
        form = "%Y-%m-%dT%H:%M:%SZ"
        minute = day / (24 * 60)
        # Each of the two analyses is in the time of a scheduled run of its day. GitHub gives no run from before the limit; this list has one.
        runs = [scan_run(8, start=(inside - minute).strftime(form), end=(inside + minute).strftime(form)), scan_run(7, start=(outside - minute).strftime(form), end=(outside + minute).strftime(form))]
        newer = [analysis(100 + number, "other", "2026-01-02T08:31:00Z") for number in range(image_scan.PAGE_SIZE)]
        # The second page is full, so only the age of an analysis can end the read there.
        older = [analysis(300 + number, "other", (outside - day).strftime(form)) for number in range(image_scan.PAGE_SIZE - 2)]
        api = FakeGitHub(runs, [*newer, analysis(1, "api", inside.strftime(form)), analysis(2, "web", outside.strftime(form)), *older], {1: sarif_document(), 2: sarif_document()})
        found = self.read(api)
        self.assertEqual(sorted(found["images"]), ["api"])
        self.assertEqual(found["problem"], "")
        # The list has the newest first: after the first analysis that is too old, no page and no analysis is read.
        self.assertEqual(api.kinds(), ["runs", "analyses", "analyses", "sarif"])

    def test_a_list_that_cannot_be_read_gives_no_baseline_and_a_reason(self):
        api = self.two_runs(fail={"runs"})
        found = self.read(api)
        self.assertEqual((found["images"], found["findings"]), ({}, []))
        self.assertIn("the runs of the scan could not be read", found["problem"])
        # With no list of runs, no analysis can be joined: the script reads none.
        self.assertEqual(api.kinds(), ["runs"])
        found = self.read(self.two_runs(fail={"analyses"}))
        self.assertEqual(found["images"], {})
        self.assertIn("the analyses of code scanning could not be read", found["problem"])
        # A list of runs that has more runs than the pages hold is not complete: an analysis could be in the time of a run that is not in it.
        full = [scan_run(1000 + number, event="pull_request", start="2026-01-01T00:00:00Z", end="2026-01-01T00:01:00Z") for number in range(image_scan.PAGE_SIZE * image_scan.RUN_PAGES)]
        api = FakeGitHub([*full, self.SCHEDULED], [analysis(1, "api", "2026-01-02T08:31:00Z")], {1: sarif_document()})
        self.assertEqual(self.read(api)["images"], {})
        self.assertEqual(api.kinds(), ["runs"] * image_scan.RUN_PAGES)

    def test_an_analysis_that_cannot_be_read_gives_the_older_one_and_the_read_stops_after_some_failures(self):
        older = scan_run(9, start="2026-01-01T08:30:00Z", end="2026-01-01T08:33:00Z")
        analyses = [analysis(1, "api", "2026-01-02T08:31:00Z"), analysis(6, "api", "2026-01-01T08:31:00Z")]
        api = FakeGitHub([self.SCHEDULED, older], analyses, {6: sarif_document(("CVE-6", "zlib"))}, fail={1})
        found = self.read(api, names=["api"])
        self.assertEqual(found["images"], {"api": source(9, "2026-01-01T08:30:00Z")})
        # The read did not stop, and the count says why the baseline is older.
        self.assertEqual((found["problem"], found["unread"]), ("", 1))
        # A limit of the API refuses each read: the script stops, and the images have no baseline.
        runs = [scan_run(50 + day, start=f"2026-01-0{day}T08:30:00Z", end=f"2026-01-0{day}T08:33:00Z") for day in (1, 2)]
        analyses = [analysis(10 * day + number, name, f"2026-01-0{day}T08:31:0{number}Z") for day in (1, 2) for number, name in enumerate(("api", "db", "web"))]
        api = FakeGitHub(runs, analyses, fail={"sarif"})
        found = self.read(api, names=["api", "db", "web"])
        self.assertEqual(found["images"], {})
        self.assertEqual(found["problem"], f"{image_scan.ANALYSIS_READ_FAILURES} analyses of code scanning could not be read")
        self.assertEqual(api.kinds().count("sarif"), image_scan.ANALYSIS_READ_FAILURES)

    def test_a_run_of_a_pull_request_has_no_baseline(self):
        api = self.two_runs()
        found = self.read(api, no_baseline=True)
        self.assertEqual((found["images"], found["findings"]), ({}, []))
        self.assertEqual(api.kinds(), ["runs"])
        self.assertIn("reads no baseline", found["problem"])

    def test_the_key_of_a_sarif_result_is_the_key_of_the_same_finding_in_the_result_of_trivy(self):
        pairs = [("CVE-1", "openssl"), ("CVE-2", "a package with spaces"), ("GHSA-x", "@scope/name")]
        scanned = image_scan.findings(trivy_result(*(vulnerability(identifier, package, "HIGH") for identifier, package in pairs)))
        self.assertEqual(image_scan.sarif_keys(sarif_document(*pairs)), set(scanned))
        # One package in two files gives two results with one key, as `findings` gives one finding.
        self.assertEqual(image_scan.sarif_keys(sarif_document(("CVE-1", "openssl"), ("CVE-1", "openssl"))), {"CVE-1 openssl"})
        self.assertEqual(image_scan.sarif_keys({"runs": [{"results": None}, {}]}), set())
        # A document with another form is an analysis that cannot be read: it is never a baseline with no finding.
        for document in (None, [], {"runs": None}, {"runs": [{"results": [{"ruleId": "CVE-1", "message": {"text": "no package line"}}]}]}, {"runs": [{"results": [{"message": {"text": "Package: a"}}]}]}):
            with self.subTest(document=document), self.assertRaises((KeyError, TypeError, ValueError, AttributeError)):
                image_scan.sarif_keys(document)

    def command(self, api, event, names=("api", "web")):
        with tempfile.TemporaryDirectory() as folder:
            images, store = Path(folder) / "images-to-scan.json", Path(folder) / "new" / "baseline.json"
            images.write_text(json.dumps({"include": [row(name) for name in names]}), encoding="utf-8")
            out = io.StringIO()
            arguments = ["baseline", "--images", str(images), "--repository", "owner/name", "--ref", MAIN_REF, "--public-output", IDS, "--event", event, "--out", str(store)]
            with contextlib.redirect_stdout(out), mock.patch.object(image_scan.subprocess, "run", api), mock.patch.object(image_scan.datetime, "datetime", FixedClock):
                code = image_scan.main(arguments)
            return code, out.getvalue(), image_scan.read_baseline(store, IDS), json.loads(store.read_text(encoding="utf-8"))

    def test_the_command_writes_the_baseline_for_the_report_and_names_the_run_in_the_log(self):
        code, out, readable, written = self.command(self.two_runs(), "schedule", names=("api", "new", "web"))
        self.assertEqual(code, 0)
        self.assertEqual(readable, written)
        self.assertEqual(sorted(written["images"]), ["api", "web"])
        self.assertIn("Baseline from code scanning: 2 of 3 images.\n", out)
        self.assertIn("- run 10 (schedule, started 2026-01-02T08:30:00Z): 2 images: api, web\n", out)
        self.assertIn("- no baseline: new\n", out)
        self.assertIn("and so not a baseline: 2\n", out)
        self.assertIn("Analyses that could not be read from code scanning: 0\n", out)
        self.assertNotIn("::warning", out)
        # One analysis that cannot be read: the image takes no baseline here, and the log has the count.
        code, out, _, written = self.command(self.two_runs(fail={2}), "schedule")
        self.assertEqual((code, sorted(written["images"])), (0, ["api"]))
        self.assertIn("Analyses that could not be read from code scanning: 1\n", out)

    def test_the_command_ends_green_when_github_gives_no_answer_and_a_pull_request_run_has_no_baseline(self):
        def no_gh(command, **options):
            raise FileNotFoundError(command[0])

        # GitHub is outside the commit: a warning and a run with no baseline, not a red job.
        code, out, readable, written = self.command(no_gh, "schedule")
        self.assertEqual((code, readable, written["images"]), (0, None, {}))
        self.assertIn("The read of the baseline stopped: the list of the runs of the scan could not be read.", out)
        self.assertIn("::warning title=Image vulnerability scan::The baseline could not be read in full from code scanning", out)
        api = self.two_runs()
        code, out, readable, written = self.command(api, "pull_request")
        self.assertEqual((code, readable), (0, None))
        self.assertEqual(api.kinds(), ["runs"])
        self.assertIn("The list of the runs of the scan: 2 runs since 2025-12-04.", out)
        # The run has no baseline by design, so this is no warning.
        self.assertNotIn("::warning", out)


class FixedClock(datetime.datetime):
    """The `datetime.datetime` of the script with a fixed `now`, so that a test of a command does not read the clock."""

    @classmethod
    def now(cls, tz=None):
        return NOW


class ReadBackTest(WorkFolder):
    """After the upload, the analysis of each image in code scanning has the findings of the scan: it is the next baseline."""

    def read_back(self, api, complete, public_output=IDS):
        return image_scan.read_back(self.work, "owner/name", MAIN_REF, complete, public_output, run=api)

    def test_an_analysis_with_the_findings_of_the_scan_is_equal_with_each_output(self):
        for public_output in (IDS, NEW_COUNT):
            with self.subTest(public_output):
                self.reduced("api", vulnerability("CVE-1", "openssl", "HIGH"), vulnerability("CVE-2", "zlib", "CRITICAL"), vulnerability("CVE-3", "zlib", "LOW"), public_output=public_output)
                self.reduced("web", public_output=public_output)
                api = FakeGitHub(analyses=[analysis(1, "api", "2026-01-03T08:31:00Z"), analysis(2, "web", "2026-01-03T08:32:00Z")], sarifs={1: sarif_document(("CVE-1", "openssl"), ("CVE-2", "zlib")), 2: sarif_document()})
                self.assertEqual(self.read_back(api, {"api": "id-api", "web": "id-web"}, public_output), [])
                self.assertEqual(api.kinds(), ["analyses", "sarif", "sarif"])
                # One page of the newest analyses holds the uploads of a run: a run sends one analysis for each image.
                self.assertTrue(api.calls[0][1].endswith(f"&per_page={image_scan.PAGE_SIZE}"), api.calls[0][1])
                shipped = [image for image in json.loads((REPO / "images.json").read_text(encoding="utf-8"))["images"] if image["origin"] != "build-time"]
                self.assertLessEqual(2 * len(shipped), image_scan.PAGE_SIZE)

    def test_an_analysis_with_other_findings_or_one_that_cannot_be_read_is_named(self):
        self.reduced("api", vulnerability("CVE-1", "openssl", "HIGH"))
        self.reduced("db", vulnerability("CVE-1", "openssl", "HIGH"))
        self.reduced("gone", vulnerability("CVE-1", "openssl", "HIGH"))
        self.reduced("web", vulnerability("CVE-1", "openssl", "HIGH"))
        analyses = [analysis(1, "api", "2026-01-03T08:31:00Z"), analysis(2, "db", "2026-01-03T08:31:01Z"), analysis(4, "web", "2026-01-03T08:31:03Z")]
        # `api`: code scanning has one finding less. `db`: the package has another form. `gone`: no analysis. `web`: the SARIF read fails.
        api = FakeGitHub(analyses=analyses, sarifs={1: sarif_document(), 2: sarif_document(("CVE-1", "openssl 3"))}, fail={4})
        problems = self.read_back(api, {name: f"id-{name}" for name in ("api", "db", "gone", "web")})
        self.assertEqual(
            problems,
            [
                {"name": "api", "reason": image_scan.READ_BACK_DIFFERS},
                {"name": "db", "reason": image_scan.READ_BACK_DIFFERS},
                {"name": "gone", "reason": image_scan.READ_BACK_NOT_READ},
                {"name": "web", "reason": image_scan.READ_BACK_NOT_READ},
            ],
        )
        # A list that cannot be read names each image, and the script reads no analysis.
        api = FakeGitHub(fail={"analyses"})
        self.assertEqual([problem["reason"] for problem in self.read_back(api, {"api": "id-api"})], [image_scan.READ_BACK_NOT_READ])
        self.assertEqual(api.kinds(), ["analyses"])

    def test_the_upload_command_reads_back_and_gives_a_warning_for_an_image_that_differs(self):
        for name in ("api", "web"):
            document = {"version": "2.1.0", "runs": [{"automationDetails": {"id": f"image-scan/{name}/"}, "results": []}]}
            (self.work / "sarif" / f"{name}.sarif").write_text(json.dumps(document), encoding="utf-8")
            self.reduced(name, vulnerability("CVE-1", "openssl", "HIGH"))
        uploads = FakeCodeScanning()
        reads = FakeGitHub(analyses=[analysis(1, "api", "2026-01-03T08:31:00Z"), analysis(2, "web", "2026-01-03T08:32:00Z")], sarifs={1: sarif_document(("CVE-1", "openssl")), 2: sarif_document()})

        def gh(command, **options):
            # The two code scanning addresses of the upload, and the reads of the analyses after it.
            return (uploads if "/code-scanning/sarifs" in command[-1] or "--method" in command else reads)(command, **options)

        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(image_scan.subprocess, "run", gh):
            code = image_scan.main(["upload", "--work", str(self.work), "--repository", "owner/name", "--ref", MAIN_REF, "--sha", "abc123", "--public-output", IDS])
        # Code scanning is outside the commit: an analysis that differs gives a warning that names the image, and the command passes.
        self.assertEqual(code, 0)
        self.assertIn("Read back from code scanning: 1 of 2 analyses are equal to the result of the scan.\n", out.getvalue())
        self.assertIn(f"::warning title=Image vulnerability scan::web: {image_scan.READ_BACK_DIFFERS}\n", out.getvalue())
        self.assertNotIn("::warning title=Image vulnerability scan::api", out.getvalue())
        # The image is still sent to code scanning and is not an image that was not scanned.
        self.assertEqual(image_scan.read_not_uploaded(self.work), [])


class ReportTest(WorkFolder):
    def setUp(self):
        super().setUp()
        self.rows = [row("api"), row("db"), row("web")]

    def build(self, old=None, public_output=IDS):
        return image_scan.build_report(self.rows, self.work, old, RELEASE, public_output)

    def test_the_report_has_the_counts_of_each_image_and_writes_no_baseline(self):
        self.reduced("api", vulnerability("CVE-1", "a", "CRITICAL", fixed="2"), vulnerability("CVE-2", "a", "HIGH"), vulnerability("CVE-4", "a", "MEDIUM"))
        self.reduced("db")
        self.reduced("web")
        report = self.build()
        self.assertEqual(report["images"][0]["counts"], {"CRITICAL": 1, "HIGH": 1, "MEDIUM": 1, "LOW": 0, "UNKNOWN": 0})
        self.assertEqual(report["names"], ["api", "db", "web"])
        # The baseline of the next run is the upload of this run, not a file of the report.
        self.assertNotIn("next_baseline", report)

    def test_names_only_the_alert_findings_that_the_baseline_does_not_have(self):
        self.reduced("api", vulnerability("CVE-1", "a", "HIGH"), vulnerability("CVE-2", "a", "CRITICAL", fixed="2"), vulnerability("CVE-3", "a", "MEDIUM"))
        self.reduced("db", vulnerability("CVE-1", "a", "HIGH"))
        self.reduced("web", vulnerability("CVE-9", "b", "HIGH"))
        # `db` had CVE-2 in the baseline: the finding of another image does not make it old for `api`.
        old = baseline(["api", "db"], ["api CVE-1 a", "api CVE-0 gone", "db CVE-1 a", "db CVE-2 a"])
        report = self.build(old)
        self.assertEqual([(f["name"], f["key"], f["severity"]) for f in report["new_findings"]], [("api", "CVE-2 a", "CRITICAL")])
        self.assertEqual({image["name"]: image["new"] for image in report["images"]}, {"api": 1, "db": 0, "web": None})
        summary = image_scan.render_summary(report)
        self.assertIn("### New Critical and High findings since the baseline: 1", summary)
        self.assertIn("- `api`: `CVE-2` in `a` `1.0` (Critical, fixed in `2`)", summary)
        self.assertIn("| `web` | 0 | 1 | 0 | 0 | 0 | 0 | no baseline |", summary)
        self.assertIn(
            "Baseline: the scan [run 1](https://example.invalid/runs/1) that started at 2026-01-02T08:30:00Z, for 2 of 3 images. "
            "No baseline, and so no new finding, for: `web`.\n",
            summary,
        )

    def test_the_baseline_line_names_each_image_with_an_older_run(self):
        for name in ("api", "db", "web"):
            self.reduced(name, vulnerability("CVE-1", "a", "HIGH"), public_output=NEW_COUNT)
        # The run before did not send `db`: its baseline is of the run of the day before that.
        old = baseline({"api": source(7), "db": source(6, "2026-01-01T08:30:00Z"), "web": source(7)}, hashed=True)
        summary = image_scan.render_summary(self.build(old, NEW_COUNT))
        self.assertIn("Baseline: the scan [run 7](https://example.invalid/runs/7) that started at 2026-01-02T08:30:00Z, for 2 of 3 images. An older run for: `db`.\n", summary)
        # With one run for each image, the line names no image.
        summary = image_scan.render_summary(self.build(baseline(["api", "db", "web"], hashed=True), NEW_COUNT))
        self.assertIn("that started at 2026-01-02T08:30:00Z, for 3 of 3 images.\n", summary)

    def test_ids_with_fix_names_a_new_finding_only_if_it_has_a_fix(self):
        self.reduced("api", vulnerability("CVE-1", "a", "HIGH"), vulnerability("CVE-2", "a", "CRITICAL", fixed="2"), public_output=IDS_WITH_FIX)
        self.reduced("db", public_output=IDS_WITH_FIX)
        self.reduced("web", public_output=IDS_WITH_FIX)
        old = baseline(["api"])
        summary = image_scan.render_summary(self.build(old, IDS_WITH_FIX))
        self.assertIn("### New Critical and High findings since the baseline: 2", summary)
        self.assertIn("- `api`: `CVE-2` in `a`", summary)
        self.assertNotIn("CVE-1", summary)
        self.assertIn("- 1 new findings have no fix yet; this report does not name them", summary)
        # The same data with `ids` names both.
        self.assertIn("CVE-1", image_scan.render_summary(self.build(old, IDS)))

    def second_run(self, public_output):
        first = [vulnerability("CVE-1", "openssl", "HIGH")]
        self.reduced("api", *first, public_output=public_output)
        self.reduced("db", public_output=public_output)
        self.reduced("web", public_output=public_output)
        # The baseline as `baseline` reads it from the upload of the first run. It is not private: the image name
        # is in each hash and the hash has no key, so a person who runs the same scan can still get the count of an image.
        earlier = baseline(["api", "db", "web"], [image_scan.baseline_text("api", "CVE-1 openssl", True)], hashed=True)
        self.reduced("api", *first, vulnerability("CVE-2", "zlib", "CRITICAL", fixed="2"), public_output=public_output)
        report = self.build(earlier, public_output)
        summary = image_scan.render_summary(report)
        for word in FINDING_WORDS:
            self.assertNotIn(word, summary)
        self.assertIn("### New Critical and High findings since the baseline: 1", summary)
        self.assertIn("This report names no finding. Code scanning has each one.", summary)
        return summary

    def test_counts_shows_a_count_for_each_image_and_names_no_finding(self):
        summary = self.second_run(COUNTS)
        self.assertIn("| `api` | 1 | 1 | 0 | 0 | 0 | 1 | 1 |", summary)

    def test_new_count_shows_only_the_count_of_the_new_findings(self):
        summary = self.second_run(NEW_COUNT)
        self.assertNotIn("| Image |", summary)
        self.assertNotIn("`api`", summary)
        self.assertIn("3 images scanned (0 of them with no package list), 0 not scanned.", summary)

    def test_a_text_of_an_image_shows_as_code_in_the_list_of_new_findings(self):
        # A package name, an id and a version come from an image that another party built.
        hostile = {
            "VulnerabilityID": "CVE-3 [id](https://example.invalid)",
            "PkgName": "pkg` [click](https://example.invalid) `",
            "Severity": "HIGH",
            "InstalledVersion": "1.0\n### a heading",
            "FixedVersion": "2 <b>x</b>",
        }
        self.reduced("api", hostile)
        self.reduced("db")
        self.reduced("web")
        summary = image_scan.render_summary(self.build(baseline(["api"])))
        self.assertIn(
            "- `api`: `CVE-3 [id](https://example.invalid)` in `pkg\x27 [click](https://example.invalid) \x27` "
            "`1.0 ### a heading` (High, fixed in `2 <b>x</b>`)",
            summary,
        )
        self.assertNotIn("\n### a heading", summary)

    def test_a_first_run_counts_no_finding_as_new(self):
        for name in ("api", "db", "web"):
            self.reduced(name, vulnerability("CVE-1", "a", "CRITICAL"))
        report = self.build()
        self.assertEqual(report["new_findings"], [])
        self.assertIn("Baseline: none.", image_scan.render_summary(report))

    def test_an_image_with_no_package_list_is_a_state_of_its_own(self):
        self.reduced("api", vulnerability("CVE-1", "a", "HIGH"))
        self.reduced("db", scan={"SchemaVersion": 2, "Results": []})
        self.reduced("web", scan={"Results": [{"Target": "web", "Class": "os-pkgs"}]})
        report = self.build()
        self.assertEqual(report["no_packages"], ["db"])
        self.assertEqual([image["name"] for image in report["images"]], ["api", "web"])
        summary = image_scan.render_summary(report)
        self.assertIn("3 images scanned (1 of them with no package list), 0 not scanned.", summary)
        self.assertIn("### No package list: 1", summary)
        self.assertIn("- `db`", summary)
        self.assertNotIn("| `db` |", summary)
        self.assertIn("| `web` | 0 | 0 | 0 | 0 | 0 | 0 |", summary)
        # It is scanned.
        self.assertEqual(report["not_scanned"], [])

    def test_an_image_with_no_result_is_not_scanned_and_is_not_an_image_with_no_finding(self):
        self.reduced("api")
        self.error("db", "FATAL  unable to find the image\n  UNAUTHORIZED: denied\n")
        (self.work / "reduced" / "web.summary.json").write_text("{ not json", encoding="utf-8")
        old = baseline(["db"], ["db CVE-1 a"])
        report = self.build(old)
        self.assertEqual([image["name"] for image in report["images"]], ["api"])
        reasons = {image["name"]: image["reason"] for image in report["not_scanned"]}
        self.assertEqual(reasons["db"], "FATAL unable to find the image UNAUTHORIZED: denied")
        self.assertIn("cannot be read", reasons["web"])
        summary = image_scan.render_summary(report)
        self.assertIn("1 images scanned (0 of them with no package list), 2 not scanned.", summary)
        self.assertIn("- `db` (`quay.io/example/db:1`): `FATAL unable to find the image UNAUTHORIZED: denied`", summary)
        self.assertNotIn("| `db` |", summary)
        self.assertNotIn("Not sent to code scanning", summary)

    def test_a_text_of_a_registry_shows_as_code_in_the_summary(self):
        self.reduced("api")
        self.reduced("db")
        self.error("web", "denied: see [the fix](https://example.invalid) `now` <b>x</b>\n")
        (self.work / image_scan.NOT_UPLOADED_FILE).write_text(json.dumps([{"name": "api", "reason": "HTTP 503 [retry](https://example.invalid)"}]), encoding="utf-8")
        summary = image_scan.render_summary(self.build())
        self.assertIn("- `web` (`quay.io/example/web:1`): `denied: see [the fix](https://example.invalid) \x27now\x27 <b>x</b>`", summary)
        self.assertIn("### Not sent to code scanning: 1", summary)
        self.assertIn("- `api`: `HTTP 503 [retry](https://example.invalid)`", summary)

    def test_a_run_that_misses_an_image_does_not_make_its_findings_new_in_the_next_run(self):
        for public_output in (IDS, COUNTS):
            with self.subTest(public_output):
                hashed = public_output in image_scan.HASHED_OUTPUTS
                for name in ("api", "db", "web"):
                    self.reduced(name, vulnerability("CVE-1", "openssl", "HIGH"), public_output=public_output)
                # Run 1 sent each image. Run 2 cannot scan `db`: it has no new finding, and it sends nothing for `db`.
                first = baseline(["api", "db", "web"], [image_scan.baseline_text(name, "CVE-1 openssl", hashed) for name in ("api", "db", "web")], hashed)
                (self.work / "reduced" / "db.summary.json").unlink()
                self.error("db", "FATAL no such image")
                second = self.build(first, public_output)
                self.assertEqual(second["new_findings"], [])
                # Run 3 scans it again, with one more finding. Its baseline for `db` is still the analysis of run 1: only that finding is new.
                (self.work / "reduced" / "db.error").unlink()
                self.reduced("db", vulnerability("CVE-1", "openssl", "HIGH"), vulnerability("CVE-2", "zlib", "HIGH"), public_output=public_output)
                after = baseline({"api": source(2, "2026-01-03T08:30:00Z"), "db": source(1), "web": source(2, "2026-01-03T08:30:00Z")}, first["findings"], hashed)
                third = self.build(after, public_output)
                self.assertEqual([finding["name"] for finding in third["new_findings"]], ["db"])
                self.assertEqual({image["name"]: image["new"] for image in third["images"]}, {"api": 0, "db": 1, "web": 0})

    def test_an_image_with_no_file_is_not_scanned(self):
        report = self.build()
        self.assertEqual(len(report["not_scanned"]), 3)
        self.assertIn("gave no result", report["not_scanned"][0]["reason"])
        self.error("api", "\n")
        self.assertIn("gave no message", self.build()["not_scanned"][0]["reason"])

    def test_a_reduced_file_with_another_form_is_not_scanned(self):
        good = image_scan.reduce_scan("api", trivy_result(), IDS)
        cases = ("[]", json.dumps({**good, "counts": {"HIGH": 1}}), json.dumps({key: value for key, value in good.items() if key != "packages"}))
        for text in cases:
            with self.subTest(text=text):
                (self.work / "reduced" / "api.summary.json").write_text(text, encoding="utf-8")
                reduced, reason = image_scan.read_reduced(self.work, "api")
                self.assertIsNone(reduced)
                self.assertIn("cannot be read", reason)

    def test_a_baseline_that_this_run_cannot_compare_with_counts_as_no_baseline(self):
        path = self.work / "baseline.json"
        good = baseline(["api"], ["api CVE-1 a"])
        unreadable = {
            "not JSON": "{ not json",
            "a list": "[]",
            "another schema": {**good, "schema": 99},
            "the schema of the cache baseline": {**good, "schema": 1},
            "images that are a list": {**good, "images": ["api"]},
            "no image": {**good, "images": {}},
            "an image with no run": {**good, "images": {"api": {}}},
            "no findings key": {key: value for key, value in good.items() if key != "findings"},
            "a finding that is not a text": {**good, "findings": [["api CVE-1 a"]]},
            "a run that is not a number": {**good, "images": {"api": {**source(), "run": "1 [x](https://example.invalid)"}}},
            "a time that is not a time": {**good, "images": {"api": {**source(), "start": "2026-01-02 [x](https://example.invalid)"}}},
            "a run address that is not an address": {**good, "images": {"api": {**source(), "url": "javascript:alert(1)"}}},
        }
        for label, content in unreadable.items():
            with self.subTest(label):
                path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
                self.assertIsNone(image_scan.read_baseline(path, IDS))
        self.assertIsNone(image_scan.read_baseline(self.work / "absent.json", IDS))
        self.assertIsNone(image_scan.read_baseline(None, IDS))
        # A baseline of ids and a run of hashes (and the reverse) do not compare: each finding would count as new.
        path.write_text(json.dumps(good), encoding="utf-8")
        self.assertEqual([image_scan.read_baseline(path, mode) is not None for mode in image_scan.PUBLIC_OUTPUTS], [True, True, False, False])
        path.write_text(json.dumps({**good, "hashed": True}), encoding="utf-8")
        self.assertEqual([image_scan.read_baseline(path, mode) is not None for mode in image_scan.PUBLIC_OUTPUTS], [False, False, True, True])

    def test_the_summary_shows_a_bounded_list_of_new_findings(self):
        many = [vulnerability(f"CVE-{number}", "a", "HIGH") for number in range(image_scan.NEW_FINDINGS_SHOWN + 5)]
        self.reduced("api", *many)
        self.reduced("db")
        self.reduced("web")
        summary = image_scan.render_summary(self.build(baseline(["api"])))
        self.assertEqual(summary.count("- `api`: `CVE-"), image_scan.NEW_FINDINGS_SHOWN)
        self.assertIn("- and 5 more", summary)


class LicenseReportTest(WorkFolder):
    def setUp(self):
        super().setUp()
        self.rows = [row("api"), row("db"), row("web")]

    def test_counts_each_image_names_the_forbidden_licenses_and_lists_the_images_with_no_result(self):
        self.licenses("api", package_license("bash", "GPL-3.0-or-later", "restricted"), package_license("lib", "AGPL-3.0-only", "forbidden"))
        self.licenses("db")
        self.license_error("web", "FATAL no such image\n")
        report = image_scan.build_license_report(self.rows, self.work)
        self.assertEqual([image["name"] for image in report["images"]], ["api"])
        # An image with no license found is a state of its own, not a row of zeros.
        self.assertEqual(report["no_license"], ["db"])
        self.assertEqual(report["images"][0]["counts"]["restricted"], 1)
        self.assertEqual(report["forbidden"], [{"name": "api", "package": "lib", "license": "AGPL-3.0-only"}])
        self.assertEqual(report["not_scanned"], [{"name": "web", "ref": "quay.io/example/web:1", "reason": "FATAL no such image"}])
        summary = image_scan.render_license_summary(report, RELEASE)
        self.assertTrue(summary.startswith("## Image license scan: release 1.2.3\n"))
        self.assertIn("2 images scanned (1 of them with no license found), 1 not scanned. This report stops no merge and no release.", summary)
        self.assertNotIn("| `db` |", summary)
        self.assertIn("### No license found: 1\n\nThe scanner found no license in these images", summary)
        self.assertIn("\n- `db`\n", summary)
        self.assertIn("| Image | Forbidden | Restricted | Reciprocal | Notice | Permissive | Unencumbered | Unknown |", summary)
        self.assertIn("| `api` | 1 | 1 | 0 | 0 | 0 | 0 | 0 |", summary)
        self.assertIn("### Packages with a forbidden license: 1\n\n- `api`: `lib` (`AGPL-3.0-only`)", summary)
        self.assertIn("- `web` (`quay.io/example/web:1`): `FATAL no such image`", summary)
        self.assertIn("An image in this list is not an image with no license.", summary)

    def test_an_image_with_no_file_or_a_file_of_another_form_is_not_scanned(self):
        (self.work / "reduced" / "db.licenses.summary.json").write_text(json.dumps({"counts": {}, "forbidden": []}), encoding="utf-8")
        report = image_scan.build_license_report(self.rows[:2], self.work)
        self.assertEqual(report["images"], [])
        reasons = {image["name"]: image["reason"] for image in report["not_scanned"]}
        self.assertIn("the log of the job has the cause", reasons["api"])
        self.assertIn("cannot be read", reasons["db"])

    def test_a_text_of_an_image_shows_as_code_and_the_list_is_bounded(self):
        self.licenses("api", *[package_license(f"p{index:03}", "SSPL-1.0", "forbidden") for index in range(image_scan.FORBIDDEN_SHOWN + 2)])
        self.licenses("db", package_license("x`y", "AGPL **bold**", "forbidden"))
        # db first, so that its entry is inside the bound and shows; api's list runs past it.
        summary = image_scan.render_license_summary(image_scan.build_license_report([row("db"), row("api")], self.work), RELEASE)
        self.assertIn("- `db`: `x'y` (`AGPL **bold**`)", summary)
        self.assertNotIn("x`y", summary)
        self.assertEqual(summary.count("- `api`: "), image_scan.FORBIDDEN_SHOWN - 1)
        self.assertIn("- and 3 more with the same form", summary)

    def test_the_report_command_adds_the_license_part_with_each_output_and_warns_on_a_forbidden_license(self):
        images = self.work / "images-to-scan.json"
        images.write_text(json.dumps({"include": self.rows[:1]}), encoding="utf-8")
        self.reduced("api")
        self.licenses("api", package_license("lib", "AGPL-3.0-only", "forbidden"))
        for public_output in image_scan.PUBLIC_OUTPUTS:
            summary = self.work / f"summary-{public_output}.md"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = image_scan.main([
                    "report", "--images", str(images), "--work", str(self.work), "--release", RELEASE, "--public-output", public_output,
                    "--baseline", str(self.work / "none.json"), "--summary", str(summary),
                ])  # fmt: skip
            self.assertEqual(code, 0)
            text = summary.read_text(encoding="utf-8")
            self.assertIn("## Image vulnerability scan: release 1.2.3", text)
            self.assertIn("\n## Image license scan: release 1.2.3\n", text)
            self.assertIn("- `api`: `lib` (`AGPL-3.0-only`)", text, public_output)
            self.assertEqual(out.getvalue(), "::warning title=Image license scan::1 packages with a forbidden license\n")


class CommandTest(WorkFolder):
    def run_main(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = image_scan.main(list(arguments))
        return code, out.getvalue(), err.getvalue()

    def test_list_and_report_work_together_and_the_report_reads_the_baseline_file(self):
        inventory = self.work / "images.json"
        inventory.write_text(json.dumps({"images": [entry("api", tag="1"), entry("web", tag="1")]}), encoding="utf-8")
        code, out, _ = self.run_main("list", "--inventory", str(inventory), "--release", RELEASE)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("\n"), 1)
        images = self.work / "images-to-scan.json"
        images.write_text(out, encoding="utf-8")
        self.reduced("api", vulnerability("CVE-1", "a", "HIGH"))
        self.error("web", "FATAL no such image\n")
        # A run with no baseline file, for example when a person runs `report` with no `baseline` before it: no finding is new.
        store = self.work / "baseline.json"
        summary = self.work / "summary.md"
        summary.write_text("earlier text\n", encoding="utf-8")
        arguments = (
            "report", "--images", str(images), "--work", str(self.work), "--release", RELEASE, "--public-output", IDS,
            "--baseline", str(store), "--summary", str(summary),
        )  # fmt: skip
        code, out, _ = self.run_main(*arguments)
        self.assertEqual((code, out), (0, ""))
        self.assertTrue(summary.read_text(encoding="utf-8").startswith("earlier text\n## Image vulnerability scan: release 1.2.3\n"))
        self.assertIn("Baseline: none.", summary.read_text(encoding="utf-8"))
        # The report writes no file but the summary: the baseline of the next run is in code scanning.
        self.assertFalse(store.exists())
        # The next run has the baseline of the first one, and one more finding: a warning, and the command still passes.
        store.write_text(json.dumps(baseline(["api"], ["api CVE-1 a"])), encoding="utf-8")
        self.reduced("api", vulnerability("CVE-1", "a", "HIGH"), vulnerability("CVE-2", "a", "CRITICAL"))
        code, out, _ = self.run_main(*arguments)
        self.assertEqual(code, 0)
        self.assertEqual(out, "::warning title=Image vulnerability scan::1 new Critical or High findings since the baseline\n")
        self.assertIn("Baseline: the scan [run 1](https://example.invalid/runs/1) that started at 2026-01-02T08:30:00Z, for 1 of 2 images.", summary.read_text(encoding="utf-8"))

    def test_a_bad_input_fails_with_a_message(self):
        inventory = self.work / "images.json"
        inventory.write_text(json.dumps({"images": [entry("api", tag="1")]}), encoding="utf-8")
        code, out, err = self.run_main("list", "--inventory", str(inventory), "--release", "latest")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("does not have the form", err)
        code, _, err = self.run_main("scan", "--images", str(self.work / "absent.json"), "--work", str(self.work), "--public-output", IDS)
        self.assertEqual(code, 1)
        self.assertIn("image_scan.py:", err)
        # A value of the switch that the script does not know stops the command: it never gives more than the least public output.
        for value in ("", "all", "IDS"):
            with self.assertRaises(SystemExit):
                self.run_main("scan", "--images", str(self.work / "absent.json"), "--work", str(self.work), "--public-output", value)


class WorkflowTest(unittest.TestCase):
    """The claims of PUBLIC_OUTPUT rest on a few lines of the workflow file. Hold them."""

    @classmethod
    def setUpClass(cls):
        import yaml

        cls.workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        cls.steps = {step["name"]: step for step in cls.workflow["jobs"]["scan"]["steps"]}

    def test_the_value_of_public_output_is_one_that_the_script_knows(self):
        self.assertIn(self.workflow["env"]["PUBLIC_OUTPUT"], image_scan.PUBLIC_OUTPUTS)

    def test_the_full_results_are_kept_only_with_an_output_that_names_findings(self):
        uploads = [step for step in self.steps.values() if step.get("uses", "").startswith("actions/upload-artifact@")]
        self.assertEqual([step["name"] for step in uploads], ["Keep the full results", "Keep the license lists"])
        # The license lists name licenses and no finding: that artifact holds the license folder alone.
        self.assertEqual(self.steps["Keep the license lists"]["with"]["path"], "${{ runner.temp }}/image-scan/licenses/")
        self.assertEqual(self.steps["Keep the license lists"]["if"], "steps.images.outputs.ok == 'true'")
        self.assertEqual(image_scan.LICENSE_DIR, "licenses")
        condition = uploads[0]["if"]
        for public_output in image_scan.PUBLIC_OUTPUTS:
            named = f"env.PUBLIC_OUTPUT == '{public_output}'" in condition
            self.assertEqual(named, public_output not in image_scan.HASHED_OUTPUTS, public_output)
        self.assertNotIn("!=", condition)
        self.assertEqual(list(self.workflow["jobs"]), ["scan"], "a second job can get a file only through an artifact")

    def test_only_a_recorded_run_sends_alerts(self):
        recorded = (
            "Send the Critical and High findings to code scanning",
            "File CVE remediation and OpenVEX issues",
        )
        for name, step in self.steps.items():
            self.assertEqual("steps.images.outputs.record == 'true'" in step.get("if", ""), name in recorded, name)
        script = self.steps["List the images of the release"]["run"]
        self.assertIn('[ "${EVENT_NAME}" != "pull_request" ] && [ "${release}" = "${newest}" ]', script)
        self.assertIn('[ "${alerts_ref}" = "refs/heads/${default_branch}" ]', script)

    def test_a_run_with_no_commit_for_its_alerts_says_that_it_is_not_recorded(self):
        script = self.steps["List the images of the release"]["run"]
        # A run that the record rule takes is recorded only with a commit for its alerts ...
        recorded, no_commit = script.split('  if [ -n "${alerts_sha}" ]; then\n', 1)[1].split("\n  else\n", 1)
        self.assertEqual(recorded.strip(), "record=true")
        self.assertEqual(script.count("record=true"), 1)
        # ... and with no commit it gives a warning and a note in the summary, and the scan still runs.
        no_commit = no_commit.split("\n  fi\n", 1)[0]
        self.assertIn("::warning title=Image vulnerability scan::", no_commit)
        self.assertIn('>> "${GITHUB_STEP_SUMMARY}"', no_commit)
        self.assertNotIn("not_run", no_commit)
        self.assertNotIn("exit", no_commit)

    def test_the_baseline_is_read_before_the_upload_of_the_run(self):
        names = list(self.steps)
        read, upload = "Read the baseline from code scanning", "Send the Critical and High findings to code scanning"
        # After the upload, the newest analyses are those of this run: a read after it compares the run with itself, and each count is zero.
        self.assertLess(names.index(read), names.index(upload))
        self.assertLess(names.index(upload), names.index("Write the report"))
        script = self.steps[read]["run"]
        # The baseline is that of the default branch for each event, and the script gets the event: a pull request run has no baseline.
        self.assertIn('--ref "${BASELINE_REF}"', script)
        self.assertEqual(self.steps[read]["env"]["BASELINE_REF"], "${{ steps.images.outputs.baseline_ref }}")
        self.assertIn('echo "baseline_ref=refs/heads/${default_branch}"', self.steps["List the images of the release"]["run"])
        self.assertIn('--event "${EVENT_NAME}"', script)
        self.assertEqual(self.steps[read]["env"]["EVENT_NAME"], "${{ github.event_name }}")
        self.assertIn("pull_request", image_scan.NO_BASELINE_EVENTS)
        # The report reads the file that the read step writes.
        self.assertIn('--out "${RUNNER_TEMP}/image-scan/baseline.json"', script)
        self.assertIn('--baseline "${RUNNER_TEMP}/image-scan/baseline.json"', self.steps["Write the report"]["run"])

    def test_the_baseline_needs_no_cache_and_no_new_permission(self):
        for name, step in self.steps.items():
            self.assertNotIn("actions/cache", step.get("uses", ""), name)
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertEqual(
            self.workflow["jobs"]["scan"]["permissions"],
            {"contents": "read", "security-events": "write", "issues": "write"},
        )
        # The script names the workflow file in the address of the list of runs.
        self.assertEqual(image_scan.SCAN_WORKFLOW, WORKFLOW.name)

    def test_each_step_passes_the_switch(self):
        for name in ("Read the baseline from code scanning", "Scan each image", "Send the Critical and High findings to code scanning", "Write the report"):
            self.assertIn('--public-output "${PUBLIC_OUTPUT}"', self.steps[name]["run"], name)

    def test_the_value_in_the_file_is_the_least_public_one_or_the_one_that_was_chosen(self):
        # Until a way is chosen, the file holds the value that shows the least. Change this line with that choice.
        self.assertEqual(self.workflow["env"]["PUBLIC_OUTPUT"], NEW_COUNT)

    def test_a_failure_outside_the_commit_ends_the_job_green(self):
        names = list(self.steps)
        listing = names.index("List the images of the release")
        # The list step ends with exit 0 and no `ok` when GitHub or the release cannot be read ...
        script = self.steps["List the images of the release"]["run"]
        function = script.split("not_run() {\n", 1)[1].split("\n}\n", 1)[0]
        self.assertTrue(function.rstrip().endswith("exit 0"), function)
        self.assertEqual(script.count('not_run "'), 6)
        self.assertNotIn("exit 1", script)
        # ... and each later step runs only after a good list.
        for name in names[listing + 1 :]:
            self.assertIn("steps.images.outputs.ok == 'true'", self.steps[name]["if"], name)
        # A download of the scanner or an artifact service that fails does not stop the job.
        for name in ("Install trivy", "Keep the full results", "Keep the license lists"):
            self.assertIs(self.steps[name]["continue-on-error"], True, name)
        # No step fails the job for an image that was not scanned.
        self.assertNotIn("check", " ".join(step.get("run", "") for step in self.steps.values()))


if __name__ == "__main__":
    unittest.main()
