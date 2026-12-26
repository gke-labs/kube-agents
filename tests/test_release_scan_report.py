"""Tests for scripts/release/release_scan_report.py.

The report is read by someone deciding what to patch, so the cases that matter
are a count that is wrong (a finding counted once per platform, a page dropped,
an attestation manifest read as an image, a filter nobody can see), an image
with no scan shown as an image with zero findings, and a fault that prints an
empty report and exits 0.

No test reads a registry or the API: `run` stands in for `crane`, `gcloud` and
`git`, and `fetch` for the HTTP GET. Every digest, package and id is made up.
"""

import contextlib
import csv
import http.client
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest import mock

from tests.testing.common import get_isolated_test_env
from tests.testing.release import parse_required_release_images

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "release" / "release_scan_report.py"
_COMMON_SH = _REPO_ROOT / "scripts" / "release" / "common.sh"

_spec = importlib.util.spec_from_file_location("release_scan_report", _SCRIPT)
report = importlib.util.module_from_spec(_spec)
sys.modules["release_scan_report"] = report
_spec.loader.exec_module(report)

VERSION = "1.2.3"
PROJECT = "mock-release-project"
LOCATION = "us"
REPOSITORY = "mock-release"
REGISTRY = f"us-docker.pkg.dev/{PROJECT}/{REPOSITORY}"
AMD64 = "sha256:" + "a" * 64
ARM64 = "sha256:" + "b" * 64
ATTESTATION = "sha256:" + "c" * 64
SINGLE = "sha256:" + "d" * 64
BASE_ARGS = [
    "--version",
    VERSION,
    "--project",
    PROJECT,
    "--location",
    LOCATION,
    "--repository",
    REPOSITORY,
]
API_URL = (
    "https://containeranalysis.googleapis.com/v1/projects/p/locations/us/occurrences"
)
FILTERS_LINE = "Filters (the counts are of the findings they keep): "


def index(*entries):
    return json.dumps(
        {
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": list(entries),
        }
    )


def platform_entry(digest, architecture):
    return {
        "digest": digest,
        "platform": {"os": "linux", "architecture": architecture},
    }


TWO_PLATFORM_INDEX = index(
    platform_entry(AMD64, "amd64"),
    platform_entry(ARM64, "arm64"),
    {
        "digest": ATTESTATION,
        "platform": {"os": "unknown", "architecture": "unknown"},
        "annotations": {
            "vnd.docker.reference.type": "attestation-manifest",
            "vnd.docker.reference.digest": AMD64,
        },
    },
)


def vulnerability(
    cve,
    package,
    version,
    severity="HIGH",
    fixed=None,
    note_severity=None,
    package_type="OS",
):
    fixed_version = (
        {"kind": "NORMAL", "fullName": fixed} if fixed else {"kind": "MAXIMUM"}
    )
    return {
        "noteName": f"projects/mock-notes/locations/us/notes/{cve}",
        "kind": "VULNERABILITY",
        "vulnerability": {
            "severity": note_severity or severity,
            "effectiveSeverity": severity,
            "cvssScore": 7.5,
            "fixAvailable": bool(fixed),
            "packageIssue": [
                {
                    "affectedPackage": package,
                    "affectedVersion": {"fullName": version},
                    "fixedVersion": fixed_version,
                    "packageType": package_type,
                    "effectiveSeverity": severity,
                }
            ],
        },
    }


def discovery(
    status="FINISHED_SUCCESS", continuous="ACTIVE", update="2026-01-02T00:00:00Z"
):
    return {
        "kind": "DISCOVERY",
        "updateTime": update,
        "discovery": {
            "analysisStatus": status,
            "continuousAnalysis": continuous,
            "lastScanTime": update,
        },
    }


def findings_of(image, platform, occurrence):
    return report.occurrence_findings(image, platform, occurrence)


class FakeWorld:
    """A registry and an API: `manifests` by image, occurrences by (kind, image, digest)."""

    def __init__(self, manifests, occurrences=None, page_size=None):
        self.manifests = manifests
        self.occurrences = occurrences or {}
        self.page_size = page_size
        self.urls = []
        self.commands = []
        self.commit_list = 'REQUIRED_RELEASE_IMAGES=(\n  "alpha"\n  "absent"\n)\n'

    def run(self, command):
        self.commands.append(command)
        if command[0] == "gcloud":
            return 0, "mock-token\n", ""
        if command[0] == "git":
            return 0, self.commit_list, ""
        image = command[-1].rsplit("/", 1)[-1].split(":")[0]
        answer = self.manifests.get(image)
        if answer is None:
            return (
                1,
                "",
                f"Error: fetching manifest: MANIFEST_UNKNOWN: Failed to fetch {VERSION!r}",
            )
        if isinstance(answer, tuple):
            return answer
        if command[1] == "digest":
            return 0, SINGLE + "\n", ""
        if command[1] == "config":
            return 0, json.dumps({"os": "linux", "architecture": "amd64"}), ""
        return 0, answer, ""

    def fetch(self, url):
        self.urls.append(url)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        kind, resource = query["filter"][0].split(" AND ")
        kind = kind.split('"')[1]
        image, digest = resource.split('"')[1].rsplit("/", 1)[-1].split("@")
        found = self.occurrences.get((kind, image, digest), [])
        if isinstance(found, Exception):
            raise found
        if self.page_size is None:
            return {"occurrences": found}
        start = int(query.get("pageToken", ["0"])[0])
        page = {"occurrences": found[start : start + self.page_size]}
        if start + self.page_size < len(found):
            page["nextPageToken"] = str(start + self.page_size)
        return page


def scanned(image, digests, findings_by_digest=None):
    """Occurrences for an image whose platforms all finished their scan."""
    occurrences = {}
    for digest in digests:
        occurrences[("DISCOVERY", image, digest)] = [discovery()]
        occurrences[("VULNERABILITY", image, digest)] = (findings_by_digest or {}).get(
            digest, []
        )
    return occurrences


def call_main(argv, run=None, fetch=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = report.main(argv, run=run, fetch=fetch)
    return code, out.getvalue(), err.getvalue()


def run_main(world, *extra, images=("alpha",)):
    argv = [*BASE_ARGS, "--image", ",".join(images), *extra]
    return call_main(argv, world.run, world.fetch)


def table_rows(out):
    """The table's rows by their first word: one per image, and TOTAL."""
    rows = {}
    for line in out.splitlines():
        words = line.split()
        if words and (line[0].islower() or words[0] == "TOTAL"):
            rows[words[0]] = words
    return rows


def csv_rows(out):
    return list(csv.DictReader(io.StringIO(out)))


def cves(out):
    return [row["cve"] for row in csv_rows(out)]


# One table for every reader of the list: this script's, the one the wiring
# test uses, and the release gate's in common.sh. A shape one accepts and
# another refuses is how the report and the release would come to disagree
# about which images a release has.
IMAGE_LIST_SHAPES = {
    "two names": 'export REQUIRED_RELEASE_IMAGES=(\n  "a"\n  "b-c"\n)\n',
    "no export": 'REQUIRED_RELEASE_IMAGES=(\n  "a"\n)\n',
    "names beside the parens": 'export REQUIRED_RELEASE_IMAGES=("a"\n  "b")\n',
    "blank lines inside": 'export REQUIRED_RELEASE_IMAGES=(\n\n  "a"\n\n)\n',
    "a name with a dot and capitals": 'export REQUIRED_RELEASE_IMAGES=(\n  "A.b_c"\n)\n',
    "a comment inside": 'export REQUIRED_RELEASE_IMAGES=(\n  # the operator\n  "a"\n)\n',
    "two on one line": 'export REQUIRED_RELEASE_IMAGES=(\n  "a" "b"\n)\n',
    "unquoted": "export REQUIRED_RELEASE_IMAGES=(\n  a\n)\n",
    "a duplicate": 'export REQUIRED_RELEASE_IMAGES=(\n  "a"\n  "a"\n)\n',
    "empty": "export REQUIRED_RELEASE_IMAGES=()\n",
    "absent": "echo nothing\n",
}
ACCEPTED_IMAGE_LIST_SHAPES = 5


class ImageListTest(unittest.TestCase):
    def _bash_parse(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as handle:
            handle.write(text)
        self.addCleanup(os.unlink, handle.name)
        proc = subprocess.run(
            [
                "bash",
                "-c",
                f'source "{_COMMON_SH}"\nrequired_release_images_in_text < "{handle.name}"',
            ],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(),
            cwd=str(_REPO_ROOT),
        )
        return proc.stdout.split() if proc.returncode == 0 else None

    def test_the_three_readers_of_the_list_agree(self):
        shapes = dict(IMAGE_LIST_SHAPES)
        shapes["this checkout's common.sh"] = _COMMON_SH.read_text(encoding="utf-8")
        accepted = 0
        for label, text in shapes.items():
            with self.subTest(shape=label):
                try:
                    expected = parse_required_release_images(text)
                except ValueError:
                    expected = None
                try:
                    got = report.parse_image_list(text)
                except report.ScanReportError:
                    got = None
                self.assertEqual(got, expected)
                self.assertEqual(self._bash_parse(text), expected)
                accepted += expected is not None
        self.assertEqual(accepted, ACCEPTED_IMAGE_LIST_SHAPES + 1)

    def test_default_list_is_the_checkouts(self):
        expected = parse_required_release_images(_COMMON_SH.read_text(encoding="utf-8"))
        self.assertEqual(report.release_images(None, run=None), expected)

    def test_release_commit_list_is_read_in_this_repository_as_a_revision(self):
        calls = []

        def run(command):
            calls.append(command)
            return 0, 'export REQUIRED_RELEASE_IMAGES=(\n  "alpha"\n  "beta"\n)\n', ""

        self.assertEqual(report.release_images("--output=x", run), ["alpha", "beta"])
        self.assertEqual(
            calls,
            [
                (
                    "git",
                    "-C",
                    str(_REPO_ROOT),
                    "show",
                    "--end-of-options",
                    "--output=x:scripts/release/common.sh",
                )
            ],
        )

    def test_real_git_reads_head_from_another_directory(self):
        shown = subprocess.run(
            ["git", "-C", str(_REPO_ROOT), "show", "HEAD:scripts/release/common.sh"],
            capture_output=True,
            text=True,
            check=False,
        )
        if shown.returncode != 0:
            self.skipTest("this tree is not a git checkout with a HEAD")
        expected = parse_required_release_images(shown.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(os.chdir, os.getcwd())
            os.chdir(tmp)
            self.assertEqual(
                report.release_images("HEAD", report.run_command), expected
            )
            with self.assertRaisesRegex(report.ScanReportError, "git .* failed"):
                report.release_images("--output=leak", report.run_command)
            self.assertEqual(os.listdir(tmp), [])
            os.chdir(_REPO_ROOT)


class RunCommandTest(unittest.TestCase):
    def test_returns_code_and_both_streams(self):
        program = "import sys; print('o'); print('e', file=sys.stderr); sys.exit(3)"
        code, out, err = report.run_command((sys.executable, "-c", program))
        self.assertEqual((code, out, err), (3, "o\n", "e\n"))

    def test_missing_binary_is_an_error(self):
        with self.assertRaisesRegex(
            report.ScanReportError, "cannot run no-such-binary-here"
        ):
            report.run_command(("no-such-binary-here", "x"))

    def test_timeout_is_an_error(self):
        expired = subprocess.TimeoutExpired(cmd="crane", timeout=1)
        with mock.patch.object(report.subprocess, "run", side_effect=expired) as run:
            with self.assertRaisesRegex(report.ScanReportError, "cannot run crane"):
                report.run_command(("crane", "manifest", "x"))
        self.assertEqual(
            run.call_args.kwargs["timeout"], report.COMMAND_TIMEOUT_SECONDS
        )


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


class HttpTest(unittest.TestCase):
    def test_sends_the_token_and_returns_the_json(self):
        with mock.patch.object(
            report.urllib.request,
            "urlopen",
            return_value=FakeResponse(b'{"occurrences": []}'),
        ) as urlopen:
            self.assertEqual(
                report.http_get_json(API_URL, "mock-token"), {"occurrences": []}
            )
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, API_URL)
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer mock-token")
        self.assertEqual(
            urlopen.call_args.kwargs["timeout"], report.HTTP_TIMEOUT_SECONDS
        )

    def test_refused_request_is_an_error_with_the_status_and_the_body(self):
        for status in (401, 403, 500):
            with self.subTest(status=status):
                error = urllib.error.HTTPError(
                    API_URL,
                    status,
                    "refused",
                    {},
                    io.BytesIO(b'{"error": "mock denial"}'),
                )
                with mock.patch.object(
                    report.urllib.request, "urlopen", side_effect=error
                ):
                    with self.assertRaisesRegex(
                        report.ScanReportError, f"answered {status}: .*mock denial"
                    ):
                        report.http_get_json(API_URL, "mock-token")

    def test_unreachable_api_is_an_error(self):
        for error in (urllib.error.URLError("no route"), TimeoutError("timed out")):
            with self.subTest(error=error):
                with mock.patch.object(
                    report.urllib.request, "urlopen", side_effect=error
                ):
                    with self.assertRaisesRegex(report.ScanReportError, "cannot reach"):
                        report.http_get_json(API_URL, "mock-token")

    def test_body_that_is_not_json_is_an_error(self):
        with mock.patch.object(
            report.urllib.request, "urlopen", return_value=FakeResponse(b"<html>")
        ):
            with self.assertRaisesRegex(report.ScanReportError, "not JSON"):
                report.http_get_json(API_URL, "mock-token")

    def test_main_reads_the_api_with_the_token_gcloud_prints(self):
        world = FakeWorld({"alpha": index(platform_entry(AMD64, "amd64"))})
        answers = {
            "DISCOVERY": [discovery()],
            "VULNERABILITY": [vulnerability("CVE-2000-1", "libmock", "1.0")],
        }
        requests = []

        def urlopen(request, timeout):
            requests.append(request)
            query = urllib.parse.parse_qs(urllib.parse.urlparse(request.full_url).query)
            kind = query["filter"][0].split('"')[1]
            return FakeResponse(json.dumps({"occurrences": answers[kind]}).encode())

        with mock.patch.object(report.urllib.request, "urlopen", side_effect=urlopen):
            code, out, _ = call_main([*BASE_ARGS, "--image", "alpha"], world.run)
        self.assertEqual(code, 0)
        self.assertEqual(table_rows(out)["alpha"][-2:], ["1", "0"])
        self.assertEqual(
            world.commands.count(("gcloud", "auth", "print-access-token")), 1
        )
        self.assertEqual(
            {request.get_header("Authorization") for request in requests},
            {"Bearer mock-token"},
        )


class ResolvePlatformsTest(unittest.TestCase):
    def test_index_gives_each_platform_and_skips_the_attestation(self):
        world = FakeWorld({"alpha": TWO_PLATFORM_INDEX})
        platforms = report.resolve_platforms(f"{REGISTRY}/alpha", VERSION, world.run)
        self.assertEqual(platforms, [("linux/amd64", AMD64), ("linux/arm64", ARM64)])
        self.assertEqual(
            world.commands, [("crane", "manifest", f"{REGISTRY}/alpha:{VERSION}")]
        )

    def test_attestation_is_skipped_by_its_annotation_alone(self):
        entry = platform_entry(ATTESTATION, "amd64")
        entry["annotations"] = {"vnd.docker.reference.type": "attestation-manifest"}
        world = FakeWorld({"alpha": index(platform_entry(AMD64, "amd64"), entry)})
        platforms = report.resolve_platforms(f"{REGISTRY}/alpha", VERSION, world.run)
        self.assertEqual(platforms, [("linux/amd64", AMD64)])

    def test_single_manifest_is_named_by_its_config(self):
        cases = [
            (
                {"os": "linux", "architecture": "arm64", "variant": "v8"},
                "linux/arm64/v8",
            ),
            ({"os": "linux", "architecture": "s390x"}, "linux/s390x"),
            ({}, "unknown"),
        ]
        for config, name in cases:
            with self.subTest(config=config):

                def run(command, config=config):
                    if command[1] == "manifest":
                        return 0, json.dumps({"config": {}, "layers": []}), ""
                    if command[1] == "digest":
                        return 0, SINGLE + "\n", ""
                    return 0, json.dumps(config), ""

                platforms = report.resolve_platforms(f"{REGISTRY}/alpha", VERSION, run)
                self.assertEqual(platforms, [(name, SINGLE)])

    def test_missing_tag_or_repository_is_none(self):
        for marker in ("MANIFEST_UNKNOWN", "NAME_UNKNOWN"):
            with self.subTest(marker=marker):
                world = FakeWorld(
                    {
                        "alpha": (
                            1,
                            "",
                            f"Error: GET https://registry: {marker}: not here",
                        )
                    }
                )
                self.assertIsNone(
                    report.resolve_platforms(f"{REGISTRY}/alpha", VERSION, world.run)
                )

    def test_another_registry_failure_is_an_error(self):
        for stderr in ("DENIED: Unauthenticated request", "UNKNOWN: try again", ""):
            with self.subTest(stderr=stderr):
                world = FakeWorld({"alpha": (1, "", stderr)})
                with self.assertRaisesRegex(
                    report.ScanReportError, "cannot read the manifest"
                ):
                    report.resolve_platforms(f"{REGISTRY}/alpha", VERSION, world.run)

    def test_index_with_only_attestations_is_an_error(self):
        entry = {
            "digest": ATTESTATION,
            "platform": {"os": "unknown", "architecture": "unknown"},
        }
        world = FakeWorld({"alpha": index(entry)})
        with self.assertRaises(report.ScanReportError):
            report.resolve_platforms(f"{REGISTRY}/alpha", VERSION, world.run)


class OccurrencesTest(unittest.TestCase):
    def test_follows_every_page(self):
        found = [
            vulnerability(f"CVE-2000-{number}", "pkg", "1.0") for number in range(5)
        ]
        world = FakeWorld({}, {("VULNERABILITY", "alpha", AMD64): found}, page_size=2)
        resource = f"https://{REGISTRY}/alpha@{AMD64}"
        got = report.list_occurrences(
            PROJECT, LOCATION, "VULNERABILITY", resource, world.fetch
        )
        self.assertEqual(got, found)
        self.assertEqual(len(world.urls), 3)

    def test_request_names_the_location_the_kind_and_the_resource(self):
        world = FakeWorld({})
        resource = f"https://{REGISTRY}/alpha@{AMD64}"
        report.list_occurrences(PROJECT, LOCATION, "DISCOVERY", resource, world.fetch)
        parsed = urllib.parse.urlparse(world.urls[0])
        self.assertEqual(
            (parsed.scheme, parsed.netloc),
            ("https", "containeranalysis.googleapis.com"),
        )
        self.assertEqual(
            parsed.path, f"/v1/projects/{PROJECT}/locations/{LOCATION}/occurrences"
        )
        query = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(
            query["filter"], [f'kind="DISCOVERY" AND resourceUrl="{resource}"']
        )
        self.assertEqual(query["pageSize"], ["1000"])

    def test_response_that_is_not_an_object_is_an_error(self):
        with self.assertRaises(report.ScanReportError):
            report.list_occurrences(PROJECT, LOCATION, "DISCOVERY", "r", lambda url: [])

    def test_report_asks_for_each_platform_by_its_https_resource(self):
        world = FakeWorld(
            {"alpha": TWO_PLATFORM_INDEX}, scanned("alpha", [AMD64, ARM64])
        )
        run_main(world)
        asked = sorted(
            urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["filter"][0]
            for url in world.urls
        )
        expected = sorted(
            f'kind="{kind}" AND resourceUrl="https://{REGISTRY}/alpha@{digest}"'
            for kind in ("DISCOVERY", "VULNERABILITY")
            for digest in (AMD64, ARM64)
        )
        self.assertEqual(asked, expected)


class PlatformStateTest(unittest.TestCase):
    def test_states(self):
        cases = {
            "FINISHED_SUCCESS": "scanned",
            "COMPLETE": "scanned",
            "PENDING": "pending",
            "SCANNING": "pending",
            "FINISHED_FAILED": "failed",
            "FINISHED_UNSUPPORTED": "unsupported",
            "ANALYSIS_STATUS_UNSPECIFIED": "not scanned",
            "A_STATUS_NOBODY_KNOWS": "not scanned",
            "": "not scanned",
        }
        for status, state in cases.items():
            with self.subTest(status=status):
                got = report.platform_state([discovery(status)])
                self.assertEqual(got["state"], state)
        means_scanned = sorted(
            status
            for status, state in report.ANALYSIS_STATUS_STATES.items()
            if state == "scanned"
        )
        self.assertEqual(means_scanned, ["COMPLETE", "FINISHED_SUCCESS"])

    def test_no_discovery_is_not_scanned(self):
        expected = {
            "state": "not scanned",
            "last_scan": "",
            "stale": False,
            "analysis_error": False,
        }
        self.assertEqual(report.platform_state([]), expected)
        self.assertEqual(report.platform_state([{"kind": "DISCOVERY"}]), expected)

    def test_newest_discovery_wins_and_inactive_is_stale(self):
        old = discovery("PENDING", update="2026-01-01T00:00:00Z")
        new = discovery(
            "FINISHED_SUCCESS", continuous="INACTIVE", update="2026-01-03T00:00:00Z"
        )
        for order in ([old, new], [new, old]):
            self.assertEqual(
                report.platform_state(order),
                {
                    "state": "scanned",
                    "last_scan": "2026-01-03T00:00:00Z",
                    "stale": True,
                    "analysis_error": False,
                },
            )
        self.assertFalse(report.platform_state([discovery()])["stale"])

    def test_analysis_errors_of_a_finished_scan_are_marked(self):
        with_errors = discovery()
        with_errors["discovery"]["analysisError"] = [{"code": 13, "message": "mock"}]
        self.assertTrue(report.platform_state([with_errors])["analysis_error"])
        self.assertEqual(report.platform_state([with_errors])["state"], "scanned")
        empty = discovery()
        empty["discovery"]["analysisError"] = []
        self.assertFalse(report.platform_state([empty])["analysis_error"])
        failed = discovery("FINISHED_FAILED")
        failed["discovery"]["analysisError"] = [{"code": 13}]
        self.assertFalse(report.platform_state([failed])["analysis_error"])


class FindingsTest(unittest.TestCase):
    def test_fields_of_a_finding(self):
        occurrence = vulnerability(
            "CVE-2000-1",
            "libmock",
            "1.0-1",
            "MEDIUM",
            fixed="1.0-2",
            note_severity="CRITICAL",
        )
        self.assertEqual(
            findings_of("alpha", "linux/amd64", occurrence),
            [
                {
                    "image": "alpha",
                    "cve": "CVE-2000-1",
                    "severity": "MEDIUM",
                    "note_severity": "CRITICAL",
                    "cvss": 7.5,
                    "fix": "yes",
                    "package": "libmock",
                    "version": "1.0-1",
                    "fixed_version": "1.0-2",
                    "package_type": "OS",
                    "platforms": ["linux/amd64"],
                }
            ],
        )

    def test_severity_is_the_issues_then_the_occurrences_then_the_notes(self):
        unspecified = "SEVERITY_UNSPECIFIED"
        cases = [
            ("LOW", "HIGH", "CRITICAL", "LOW"),
            (None, "HIGH", "CRITICAL", "HIGH"),
            (unspecified, "HIGH", "CRITICAL", "HIGH"),
            (None, None, "CRITICAL", "CRITICAL"),
            (None, unspecified, "MEDIUM", "MEDIUM"),
            (None, None, None, "UNSPECIFIED"),
            (unspecified, unspecified, unspecified, "UNSPECIFIED"),
            ("A_WORD_NOBODY_KNOWS", None, None, "UNSPECIFIED"),
        ]
        for case in cases:
            issue_severity, occurrence_severity, note_severity, expected = case
            with self.subTest(case=case):
                occurrence = vulnerability("CVE-2000-1", "libmock", "1.0-1")
                body = occurrence["vulnerability"]
                for holder, key, value in (
                    (body["packageIssue"][0], "effectiveSeverity", issue_severity),
                    (body, "effectiveSeverity", occurrence_severity),
                    (body, "severity", note_severity),
                ):
                    if value is None:
                        del holder[key]
                    else:
                        holder[key] = value
                (finding,) = findings_of("alpha", "linux/amd64", occurrence)
                self.assertEqual(finding["severity"], expected)
                rated = (
                    note_severity
                    if note_severity in report.RATED_SEVERITIES
                    else "UNSPECIFIED"
                )
                self.assertEqual(finding["note_severity"], rated)

    def test_a_score_that_is_not_a_number_is_no_score(self):
        for sent in ("NaN", "7.5", [7.5], True, {"score": 7.5}):
            with self.subTest(sent=sent):
                occurrence = vulnerability("CVE-2000-1", "libmock", "1.0-1")
                occurrence["vulnerability"]["cvssScore"] = sent
                (finding,) = findings_of("alpha", "linux/amd64", occurrence)
                self.assertIsNone(finding["cvss"])
        occurrence = vulnerability("CVE-2000-1", "libmock", "1.0-1")
        occurrence["vulnerability"]["cvssScore"] = 9
        (finding,) = findings_of("alpha", "linux/amd64", occurrence)
        self.assertEqual(finding["cvss"], 9)

    def test_no_fixed_version_and_no_score(self):
        occurrence = vulnerability("CVE-2000-1", "libmock", "1.0-1")
        del occurrence["vulnerability"]["cvssScore"]
        (finding,) = findings_of("alpha", "linux/amd64", occurrence)
        self.assertEqual((finding["fix"], finding["fixed_version"]), ("no", ""))
        self.assertIsNone(finding["cvss"])
        named = vulnerability("CVE-2000-1", "libmock", "1.0-1")
        named["vulnerability"]["packageIssue"][0]["fixedVersion"] = {
            "kind": "MAXIMUM",
            "fullName": "9",
        }
        self.assertEqual(findings_of("alpha", "linux/amd64", named)[0]["fix"], "no")

    def test_one_finding_per_package_of_an_occurrence(self):
        occurrence = vulnerability("CVE-2000-1", "libmock", "1.0-1")
        second = dict(
            occurrence["vulnerability"]["packageIssue"][0],
            affectedPackage="libmock-dev",
        )
        occurrence["vulnerability"]["packageIssue"].append(second)
        packages = [
            finding["package"]
            for finding in findings_of("alpha", "linux/amd64", occurrence)
        ]
        self.assertEqual(packages, ["libmock", "libmock-dev"])

    def test_same_finding_on_two_platforms_is_one_finding(self):
        on_amd64 = findings_of(
            "alpha", "linux/amd64", vulnerability("CVE-2000-1", "libmock", "1.0")
        )
        on_arm64 = findings_of(
            "alpha", "linux/arm64", vulnerability("CVE-2000-1", "libmock", "1.0")
        )
        only_arm64 = findings_of(
            "alpha", "linux/arm64", vulnerability("CVE-2000-2", "libmock", "1.0")
        )
        other_image = findings_of(
            "beta", "linux/amd64", vulnerability("CVE-2000-1", "libmock", "1.0")
        )
        merged = report.merge_findings(on_amd64 + on_arm64 + only_arm64 + other_image)
        self.assertEqual(
            [
                (finding["image"], finding["cve"], finding["platforms"])
                for finding in merged
            ],
            [
                ("alpha", "CVE-2000-1", ["linux/amd64", "linux/arm64"]),
                ("alpha", "CVE-2000-2", ["linux/arm64"]),
                ("beta", "CVE-2000-1", ["linux/amd64"]),
            ],
        )

    def test_each_part_of_the_identity_makes_another_finding(self):
        base = {
            "cve": "CVE-2000-1",
            "package": "libmock",
            "version": "1.0",
            "package_type": "OS",
        }
        variants = [
            {"cve": "CVE-2000-2"},
            {"package": "libmock-dev"},
            {"version": "2.0"},
            {"package_type": "GO"},
        ]

        def finding(image="alpha", **changed):
            fields = {**base, **changed}
            occurrence = vulnerability(
                fields["cve"],
                fields["package"],
                fields["version"],
                package_type=fields["package_type"],
            )
            return findings_of(image, "linux/amd64", occurrence)

        for changed in variants:
            with self.subTest(changed=changed):
                self.assertEqual(
                    len(report.merge_findings(finding() + finding(**changed))), 2
                )
        self.assertEqual(
            len(report.merge_findings(finding() + finding(image="beta"))), 2
        )
        self.assertEqual(len(report.merge_findings(finding() + finding())), 1)

    def test_merge_keeps_the_worst_note_severity_and_the_highest_score(self):
        low = vulnerability("CVE-2000-1", "libmock", "1.0", "LOW", note_severity="LOW")
        high = vulnerability(
            "CVE-2000-1", "libmock", "1.0", "LOW", note_severity="HIGH"
        )
        high["vulnerability"]["cvssScore"] = 9.1
        unscored = vulnerability("CVE-2000-1", "libmock", "1.0", "LOW")
        del unscored["vulnerability"]["cvssScore"]
        copies = [
            findings_of("alpha", f"linux/{number}", occurrence)
            for number, occurrence in enumerate((low, high, unscored))
        ]
        for order in (copies, copies[::-1]):
            (finding,) = report.merge_findings(sum(order, []))
            self.assertEqual((finding["note_severity"], finding["cvss"]), ("HIGH", 9.1))
        (finding,) = report.merge_findings(copies[2] + copies[2])
        self.assertIsNone(finding["cvss"])

    def test_merge_keeps_the_worst_severity_and_a_fix(self):
        low = findings_of(
            "alpha", "linux/amd64", vulnerability("CVE-2000-1", "libmock", "1.0", "LOW")
        )
        high = findings_of(
            "alpha",
            "linux/arm64",
            vulnerability("CVE-2000-1", "libmock", "1.0", "HIGH", fixed="1.1"),
        )
        for order in (low + high, high + low):
            (finding,) = report.merge_findings(order)
            self.assertEqual(
                (finding["severity"], finding["fix"], finding["fixed_version"]),
                ("HIGH", "yes", "1.1"),
            )


class ReportTest(unittest.TestCase):
    """alpha: four findings over two platforms, one of them unrated. clean:
    scanned, none. unscanned: no discovery record. waiting: a pending scan that
    still has an old occurrence. absent: not in the registry."""

    IMAGES = ("alpha", "clean", "unscanned", "waiting", "absent")

    def world(self):
        manifests = {
            "alpha": TWO_PLATFORM_INDEX,
            "clean": index(platform_entry(AMD64, "amd64")),
            "unscanned": index(platform_entry(AMD64, "amd64")),
            "waiting": index(platform_entry(AMD64, "amd64")),
        }
        shared = vulnerability(
            "CVE-2000-1", "libmock", "1.0-1", "CRITICAL", fixed="1.0-2"
        )
        unrated = vulnerability(
            "CVE-2000-4", "libmock", "1.0-1", "SEVERITY_UNSPECIFIED", fixed="1.0-3"
        )
        occurrences = scanned(
            "alpha",
            [AMD64, ARM64],
            {
                AMD64: [shared, vulnerability("CVE-2000-2", "mocktool", "3.1", "LOW")],
                ARM64: [
                    shared,
                    unrated,
                    vulnerability("CVE-2000-3", "mocktool", "3.1", "HIGH", fixed="3.2"),
                ],
            },
        )
        occurrences.update(scanned("clean", [AMD64]))
        occurrences[("DISCOVERY", "waiting", AMD64)] = [discovery("PENDING")]
        occurrences[("VULNERABILITY", "waiting", AMD64)] = [
            vulnerability("CVE-2000-9", "old", "0.1")
        ]
        return FakeWorld(manifests, occurrences)

    def test_table_counts_and_states(self):
        code, out, err = run_main(self.world(), images=self.IMAGES)
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(lines[0], f"Release {VERSION} in {REGISTRY}")
        self.assertEqual(lines[1], FILTERS_LINE + "image=" + ",".join(self.IMAGES))
        self.assertEqual(lines[2], "")
        self.assertEqual(
            lines[3].split(),
            "IMAGE STATE CRITICAL HIGH MEDIUM LOW MINIMAL UNSPECIFIED TOTAL FIX AVAILABLE".split(),
        )
        rows = table_rows(out)
        self.assertEqual(
            rows["alpha"], ["alpha", "scanned", "1", "1", "0", "1", "0", "1", "4", "3"]
        )
        self.assertEqual(
            rows["clean"], ["clean", "scanned", "0", "0", "0", "0", "0", "0", "0", "0"]
        )
        self.assertEqual(rows["unscanned"], ["unscanned", "not", "scanned", *["-"] * 8])
        self.assertEqual(rows["waiting"], ["waiting", "pending", *["-"] * 8])
        self.assertEqual(rows["absent"], ["absent", "not", "published", *["-"] * 8])
        self.assertEqual(
            rows["TOTAL"], ["TOTAL", "1", "1", "0", "1", "0", "1", "4", "3"]
        )
        self.assertIn(
            "No scan result (not zero findings): absent, unscanned, waiting", out
        )
        self.assertNotIn("Partly scanned", out)
        self.assertEqual(
            err.splitlines(),
            [
                "release_scan_report: absent has no scan result: not published",
                "release_scan_report: unscanned has no scan result: not scanned",
                "release_scan_report: waiting has no scan result: pending",
            ],
        )

    def test_total_row_adds_the_images(self):
        world = self.world()
        world.manifests["beta"] = index(platform_entry(AMD64, "amd64"))
        extra = vulnerability("CVE-2000-5", "libmock", "1.0", "HIGH", fixed="1.1")
        world.occurrences.update(scanned("beta", [AMD64], {AMD64: [extra]}))
        _, out, _ = run_main(world, images=("alpha", "beta", "waiting"))
        self.assertEqual(
            table_rows(out)["TOTAL"], ["TOTAL", "1", "2", "0", "1", "0", "1", "5", "4"]
        )

    def test_findings_of_a_platform_with_no_finished_scan_are_not_counted(self):
        code, out, _ = run_main(self.world(), "--format", "csv", images=self.IMAGES)
        self.assertEqual(code, 0)
        self.assertNotIn("CVE-2000-9", out)
        self.assertEqual({row["image"] for row in csv_rows(out)}, {"alpha"})

    def test_partly_scanned_image_is_marked_and_counts_its_scanned_platforms(self):
        for status, state in (("PENDING", "pending"), ("FINISHED_FAILED", "failed")):
            with self.subTest(status=status):
                world = self.world()
                world.occurrences[("DISCOVERY", "alpha", ARM64)] = [discovery(status)]
                code, out, err = run_main(world)
                self.assertEqual(code, 0)
                self.assertIn(
                    f"partial: linux/amd64: scanned, linux/arm64: {state}", out
                )
                row = [line for line in out.splitlines() if line.startswith("alpha")][0]
                self.assertEqual(
                    row.split()[-8:], ["1", "0", "0", "1", "0", "0", "2", "1"]
                )
                warning = f"alpha (linux/arm64: {state})"
                self.assertIn(
                    f"Partly scanned (the counts cover the scanned platforms only): {warning}",
                    out,
                )
                self.assertNotIn("No scan result", out)
                self.assertEqual(
                    err, f"release_scan_report: partly scanned: {warning}\n"
                )
                _, rows, _ = run_main(world, "--format", "csv")
                self.assertEqual(
                    [(row["cve"], row["platforms"]) for row in csv_rows(rows)],
                    [
                        ("CVE-2000-1", "linux/amd64"),
                        ("CVE-2000-2", "linux/amd64"),
                    ],
                )

    def test_platforms_with_different_unfinished_states_are_not_partial(self):
        world = self.world()
        world.occurrences[("DISCOVERY", "alpha", AMD64)] = [
            discovery("FINISHED_FAILED")
        ]
        world.occurrences[("DISCOVERY", "alpha", ARM64)] = [discovery("PENDING")]
        _, out, err = run_main(world)
        self.assertNotIn("partial", out)
        self.assertIn("linux/amd64: failed, linux/arm64: pending", out)
        self.assertIn("alpha has no scan result", err)

    def test_stale_scan_is_marked_and_still_counted(self):
        world = self.world()
        for digest in (AMD64, ARM64):
            world.occurrences[("DISCOVERY", "alpha", digest)] = [
                discovery(continuous="INACTIVE")
            ]
        _, out, err = run_main(world)
        self.assertEqual(
            table_rows(out)["alpha"],
            ["alpha", "scanned", "(stale)", "1", "1", "0", "1", "0", "1", "4", "3"],
        )
        self.assertEqual(err, "")

    def test_filters(self):
        cases = [
            (["--fix", "yes"], ["CVE-2000-1", "CVE-2000-3", "CVE-2000-4"]),
            (["--fix", "no"], ["CVE-2000-2"]),
            (["--severity", "LOW,CRITICAL"], ["CVE-2000-1", "CVE-2000-2"]),
            (["--severity", "low,Critical"], ["CVE-2000-1", "CVE-2000-2"]),
            (["--severity", "UNSPECIFIED"], ["CVE-2000-4"]),
            (["--package", "mocktool"], ["CVE-2000-3", "CVE-2000-2"]),
            (["--cve", "CVE-2000-2"], ["CVE-2000-2"]),
            (["--fix", "yes", "--package", "mocktool"], ["CVE-2000-3"]),
        ]
        for extra, expected in cases:
            with self.subTest(extra=extra):
                _, out, _ = run_main(self.world(), "--format", "csv", *extra)
                self.assertEqual(cves(out), expected)

    def test_min_severity_keeps_the_findings_with_no_severity(self):
        cases = [
            ("CRITICAL", ["CVE-2000-1", "CVE-2000-4"]),
            ("high", ["CVE-2000-1", "CVE-2000-3", "CVE-2000-4"]),
            ("MINIMAL", ["CVE-2000-1", "CVE-2000-3", "CVE-2000-2", "CVE-2000-4"]),
        ]
        for minimum, expected in cases:
            with self.subTest(minimum=minimum):
                _, out, _ = run_main(
                    self.world(), "--format", "csv", "--min-severity", minimum
                )
                self.assertEqual(cves(out), expected)
        both = ["--min-severity", "HIGH", "--severity", "HIGH,LOW"]
        _, out, _ = run_main(self.world(), "--format", "csv", *both)
        self.assertEqual(cves(out), ["CVE-2000-3"])

    def test_table_names_the_active_filters(self):
        filters = [
            "--fix",
            "yes",
            "--min-severity",
            "HIGH",
            "--package",
            "libmock,mocktool",
        ]
        _, out, _ = run_main(self.world(), *filters)
        self.assertEqual(
            out.splitlines()[1],
            FILTERS_LINE
            + "image=alpha  min-severity=HIGH (findings with no severity are kept)"
            "  fix=yes  package=libmock,mocktool",
        )
        self.assertEqual(
            table_rows(out)["alpha"],
            ["alpha", "scanned", "1", "1", "0", "0", "0", "1", "3", "3"],
        )

    def test_json_holds_every_finding_and_the_filters(self):
        filters = ["--fix", "no", "--cve", "CVE-2000-2"]
        _, out, _ = run_main(
            self.world(), "--format", "json", *filters, images=self.IMAGES
        )
        data = json.loads(out)
        self.assertEqual(
            [finding["cve"] for finding in data["findings"]],
            ["CVE-2000-1", "CVE-2000-3", "CVE-2000-2", "CVE-2000-4", "CVE-2000-9"],
        )
        self.assertEqual(
            data["filters"],
            {
                "image": list(self.IMAGES),
                "severity": None,
                "min_severity": None,
                "fix": "no",
                "package": None,
                "cve": ["CVE-2000-2"],
            },
        )
        self.assertEqual(
            [record["image"] for record in data["images"]], list(self.IMAGES)
        )
        self.assertEqual((data["version"], data["registry"]), (VERSION, REGISTRY))
        self.assertEqual(
            data["images"][0]["platforms"][0],
            {
                "platform": "linux/amd64",
                "digest": AMD64,
                "state": "scanned",
                "last_scan": "2026-01-02T00:00:00Z",
                "stale": False,
                "analysis_error": False,
            },
        )
        self.assertEqual(data["image_list"], "image-argument")
        self.assertEqual(
            data["images"][-1],
            {"image": "absent", "published": False, "platforms": []},
        )

    def test_filtered_json_reads_back_as_the_whole_report(self):
        _, saved, _ = run_main(
            self.world(), "--format", "json", "--fix", "no", images=self.IMAGES
        )
        _, live, live_errors = run_main(
            self.world(), "--group-by", "fix,image", images=self.IMAGES
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "report.json"
            path.write_text(saved, encoding="utf-8")
            code, again, again_errors = call_main(
                ["--from-json", str(path), "--group-by", "fix,image"]
            )
            shown = ["--from-json", str(path), "--image", "clean,alpha"]
            _, narrowed, narrowed_errors = call_main(shown)
            _, narrowed_json, _ = call_main([*shown, "--format", "json"])
        self.assertEqual(code, 0)
        self.assertNotIn("Filters", again)
        self.assertEqual(again.splitlines()[2:], live.splitlines()[3:])
        self.assertEqual(again_errors, live_errors)
        self.assertEqual(sorted(table_rows(narrowed)), ["TOTAL", "alpha", "clean"])
        self.assertEqual(narrowed_errors, "")
        self.assertEqual(len(json.loads(narrowed_json)["images"]), len(self.IMAGES))
        self.assertEqual(
            json.loads(narrowed_json)["filters"]["image"], ["clean", "alpha"]
        )

    def test_groups_by_severity_then_cve_worst_first(self):
        _, out, _ = run_main(self.world(), "--fix", "yes", "--group-by", "severity,cve")
        headings = [line for line in out.splitlines() if line.startswith("severity=")]
        self.assertEqual(
            headings,
            [
                "severity=CRITICAL  cve=CVE-2000-1  (1 findings in 1 images)",
                "severity=HIGH  cve=CVE-2000-3  (1 findings in 1 images)",
                "severity=UNSPECIFIED  cve=CVE-2000-4  (1 findings in 1 images)",
            ],
        )
        self.assertIn("linux/amd64 linux/arm64", out)

    def test_group_lists_the_other_fields(self):
        _, out, _ = run_main(self.world(), "--group-by", "image")
        lines = out.splitlines()
        at = lines.index("image=alpha  (4 findings in 1 images)")
        self.assertEqual(
            lines[at + 1].split(),
            "CVE SEVERITY NOTE_SEVERITY CVSS FIX PACKAGE VERSION FIXED_VERSION PACKAGE_TYPE PLATFORMS".split(),
        )
        self.assertEqual(
            lines[at + 2].split(),
            [
                "CVE-2000-1",
                "CRITICAL",
                "CRITICAL",
                "7.5",
                "yes",
                "libmock",
                "1.0-1",
                "1.0-2",
                "OS",
                "linux/amd64",
                "linux/arm64",
            ],
        )

    def test_arguments_the_parser_refuses_exit_2(self):
        world = self.world()
        refused = [
            ["--group-by", "colour"],
            ["--group-by", "cve", "--format", "json"],
            ["--group-by", "cve", "--format", "csv"],
            ["--severity", "HIGH,SEVERE"],
            ["--min-severity", "SEVERE"],
            ["--fix", "maybe"],
            ["--format", "yaml"],
            ["--severity", ""],
            ["--package", ","],
            ["--cve", " , "],
        ]
        for extra in refused:
            with self.subTest(extra=extra), self.assertRaises(SystemExit) as raised:
                call_main([*BASE_ARGS, *extra], world.run, world.fetch)
            self.assertEqual(raised.exception.code, 2)
        self.assertEqual(world.commands, [])

    def test_an_empty_image_list_is_refused_before_any_read(self):
        world = self.world()
        argv = [*BASE_ARGS, "--image", ","]
        with self.assertRaises(SystemExit) as raised:
            call_main(argv, world.run, world.fetch)
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(world.commands, [])

    def test_an_image_named_twice_is_read_and_counted_once(self):
        _, once, _ = run_main(self.world())
        _, twice, _ = run_main(self.world(), images=("alpha", "alpha"))
        self.assertEqual(twice, once)
        self.assertEqual(table_rows(twice)["TOTAL"], table_rows(once)["TOTAL"])

    def test_csv_has_one_row_per_finding_and_an_empty_cell_for_no_score(self):
        _, out, _ = run_main(self.world(), "--format", "csv")
        lines = out.splitlines()
        self.assertEqual(lines[0], ",".join(report.FINDING_FIELDS))
        self.assertEqual(len(lines), 5)
        self.assertIn(
            "alpha,CVE-2000-1,CRITICAL,CRITICAL,7.5,yes,libmock,1.0-1,1.0-2,OS,linux/amd64 linux/arm64",
            lines,
        )
        occurrence = vulnerability(
            "CVE-2000-1", "libmock", "1.0-1", "CRITICAL", fixed="1.0-2"
        )
        del occurrence["vulnerability"]["cvssScore"]
        world = FakeWorld(
            {"alpha": TWO_PLATFORM_INDEX},
            scanned("alpha", [AMD64, ARM64], {AMD64: [occurrence]}),
        )
        _, out, _ = run_main(world, "--format", "csv")
        self.assertEqual(
            out.splitlines()[1],
            "alpha,CVE-2000-1,CRITICAL,CRITICAL,,yes,libmock,1.0-1,1.0-2,OS,linux/amd64",
        )
        _, out, _ = run_main(world, "--group-by", "cve")
        self.assertEqual(
            out.splitlines()[-1].split(),
            [
                "alpha",
                "CRITICAL",
                "CRITICAL",
                "yes",
                "libmock",
                "1.0-1",
                "1.0-2",
                "OS",
                "linux/amd64",
            ],
        )
        _, out, _ = run_main(world, "--format", "json")
        self.assertIsNone(json.loads(out)["findings"][0]["cvss"])

    def test_default_image_list_is_the_release_list(self):
        names = parse_required_release_images(_COMMON_SH.read_text(encoding="utf-8"))
        world = FakeWorld(
            {name: index(platform_entry(AMD64, "amd64")) for name in names}
        )
        code, out, _ = call_main(
            [*BASE_ARGS, "--format", "json"], world.run, world.fetch
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            [record["image"] for record in json.loads(out)["images"]], names
        )
        self.assertIsNone(json.loads(out)["filters"]["image"])
        _, out, _ = call_main(BASE_ARGS, world.run, world.fetch)
        self.assertEqual(out.splitlines()[1], "")


class FailureTest(unittest.TestCase):
    def assert_fails(self, world_run, fetch, *extra, argv=None):
        argv = argv or [*BASE_ARGS, "--image", "alpha,beta", *extra]
        code, out, err = call_main(argv, world_run, fetch)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertTrue(err.startswith("release_scan_report: "), err)
        return err

    def two_images(self):
        manifests = {
            "alpha": TWO_PLATFORM_INDEX,
            "beta": index(platform_entry(AMD64, "amd64")),
        }
        occurrences = scanned("alpha", [AMD64, ARM64])
        occurrences.update(scanned("beta", [AMD64]))
        return FakeWorld(manifests, occurrences)

    def test_api_error_prints_no_report(self):
        world = self.two_images()

        def fetch(url):
            raise report.ScanReportError(
                "the Container Analysis API answered 403: denied"
            )

        self.assertIn("403", self.assert_fails(world.run, fetch))

    def test_one_failed_read_among_many_prints_no_report(self):
        refusal = report.ScanReportError(
            "the Container Analysis API answered 503: mock outage"
        )
        keys = (
            ("VULNERABILITY", "alpha", ARM64),
            ("DISCOVERY", "beta", AMD64),
            ("VULNERABILITY", "beta", AMD64),
        )
        for key in keys:
            for form in ("table", "json", "csv"):
                with self.subTest(key=key, form=form):
                    world = self.two_images()
                    world.occurrences[key] = refusal
                    err = self.assert_fails(world.run, world.fetch, "--format", form)
                    self.assertIn("503", err)

    def test_failed_later_page_prints_no_report(self):
        world = self.two_images()
        world.page_size = 2
        world.occurrences[("VULNERABILITY", "alpha", AMD64)] = [
            vulnerability(f"CVE-2000-{number}", "libmock", "1.0") for number in range(5)
        ]
        served = world.fetch

        def fetch(url):
            if "pageToken=2" in url:
                raise report.ScanReportError(
                    "the Container Analysis API answered 500: mock page"
                )
            return served(url)

        self.assertIn("mock page", self.assert_fails(world.run, fetch))

    def test_registry_error_on_one_image_prints_no_report(self):
        world = self.two_images()
        world.manifests["beta"] = (1, "", "DENIED: Unauthenticated request")
        self.assertIn("DENIED", self.assert_fails(world.run, world.fetch))

    def test_no_image_at_the_tag_prints_no_report(self):
        world = FakeWorld({})
        self.assertIn(
            f"{REGISTRY} holds none of the 2 images at {VERSION}",
            self.assert_fails(world.run, world.fetch),
        )

    def test_no_access_token_prints_no_report(self):
        world = self.two_images()
        answers = {
            "active account": (
                1,
                "",
                "ERROR: you do not currently have an active account selected",
            ),
            "gcloud printed no access token": (0, " \n", ""),
        }
        for message, answer in answers.items():
            with self.subTest(message=message):

                def run(command, answer=answer):
                    return answer if command[0] == "gcloud" else world.run(command)

                with mock.patch.object(report.urllib.request, "urlopen") as urlopen:
                    self.assertIn(message, self.assert_fails(run, None))
                urlopen.assert_not_called()

    def test_missing_arguments_print_no_report(self):
        err = self.assert_fails(None, None, argv=["--version", VERSION])
        self.assertIn("missing --project, --location, --repository\n", err)
        self.assertNotIn("--version", err)

    def test_unreadable_image_list_prints_no_report(self):
        def run(command):
            return 128, "", "fatal: invalid object name 'nowhere'"

        err = self.assert_fails(
            run, None, argv=[*BASE_ARGS, "--release-commit", "nowhere"]
        )
        self.assertIn("invalid object name", err)

    def test_unreadable_from_json_prints_no_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "report.json"
            for text in (
                '{"unrelated": true}',
                '{"images": [], "findings": 3}',
                "[]",
                "not json",
            ):
                with self.subTest(text=text):
                    path.write_text(text, encoding="utf-8")
                    self.assert_fails(None, None, argv=["--from-json", str(path)])
            self.assert_fails(
                None, None, argv=["--from-json", str(path.with_name("absent.json"))]
            )


class ReviewedEdgesTest(unittest.TestCase):
    """Two images with findings, and the edges a final review named."""

    def world(self):
        manifests = {
            "alpha": TWO_PLATFORM_INDEX,
            "beta": index(platform_entry(AMD64, "amd64")),
        }
        occurrences = scanned(
            "alpha",
            [AMD64, ARM64],
            {
                AMD64: [vulnerability("CVE-2000-1", "libmock", "1.0", "LOW")],
                ARM64: [
                    vulnerability("CVE-2000-1", "libmock", "1.0", "HIGH", fixed="1.1"),
                    vulnerability("CVE-2000-6", "mocktool", "2.0", "MEDIUM"),
                ],
            },
        )
        occurrences.update(
            scanned(
                "beta",
                [AMD64],
                {AMD64: [vulnerability("CVE-2000-7", "libmock", "1.0", "LOW")]},
            )
        )
        return FakeWorld(manifests, occurrences)

    BOTH = ("alpha", "beta")

    def saved(self, world, images=BOTH):
        _, out, _ = run_main(world, "--format", "json", images=images)
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False, encoding="utf-8"
        )
        with handle:
            handle.write(out)
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_stale_and_fresh_platforms_are_not_partial(self):
        world = self.world()
        world.occurrences[("DISCOVERY", "alpha", ARM64)] = [
            discovery(continuous="INACTIVE")
        ]
        _, out, err = run_main(world)
        self.assertIn("linux/amd64: scanned, linux/arm64: scanned (stale)", out)
        self.assertNotIn("partial", out)
        self.assertNotIn("Partly scanned", out)
        self.assertEqual(table_rows(out)["TOTAL"][-2:], ["2", "1"])
        self.assertEqual(err, "")

    def test_image_filter_keeps_only_that_images_findings(self):
        path = self.saved(self.world())
        _, out, _ = call_main(["--from-json", path, "--format", "csv"])
        self.assertEqual(
            [(row["image"], row["cve"]) for row in csv_rows(out)],
            [
                ("alpha", "CVE-2000-1"),
                ("alpha", "CVE-2000-6"),
                ("beta", "CVE-2000-7"),
            ],
        )
        _, out, _ = call_main(
            ["--from-json", path, "--format", "csv", "--image", "beta"]
        )
        self.assertEqual(
            [(row["image"], row["cve"]) for row in csv_rows(out)],
            [("beta", "CVE-2000-7")],
        )
        _, out, _ = call_main(["--from-json", path, "--image", "beta"])
        self.assertEqual(sorted(table_rows(out)), ["TOTAL", "beta"])
        self.assertEqual(table_rows(out)["TOTAL"][-2:], ["1", "0"])

    def test_image_the_report_does_not_hold_is_an_error(self):
        path = self.saved(self.world())
        for form in ("table", "csv", "json"):
            with self.subTest(form=form):
                code, out, err = call_main(
                    [
                        "--from-json",
                        path,
                        "--image",
                        "beta,gamma,delta",
                        "--format",
                        form,
                    ]
                )
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(
                    err,
                    "release_scan_report: the report holds no image named gamma, delta\n",
                )

    def test_total_row_has_no_count_when_no_shown_image_is_scanned(self):
        world = self.world()
        world.occurrences[("DISCOVERY", "beta", AMD64)] = [discovery("PENDING")]
        _, out, _ = run_main(world, images=("beta", "absent"))
        self.assertEqual(table_rows(out)["TOTAL"], ["TOTAL", *["-"] * 8])
        _, out, _ = run_main(world, images=self.BOTH)
        self.assertEqual(
            table_rows(out)["TOTAL"], ["TOTAL", "0", "1", "1", "0", "0", "0", "2", "1"]
        )

    def test_partial_image_takes_severity_and_fix_from_scanned_platforms_only(self):
        world = self.world()
        world.occurrences[("DISCOVERY", "alpha", ARM64)] = [discovery("PENDING")]
        _, out, _ = run_main(world, "--format", "csv")
        self.assertEqual(
            out.splitlines()[1:],
            ["alpha,CVE-2000-1,LOW,LOW,7.5,no,libmock,1.0,,OS,linux/amd64"],
        )
        _, out, _ = run_main(world)
        row = [line for line in out.splitlines() if line.startswith("alpha")][0]
        self.assertEqual(row.split()[-8:], ["0", "0", "0", "1", "0", "0", "1", "0"])
        _, out, _ = run_main(world, "--format", "json")
        kept = [
            (finding["cve"], finding["severity"], finding["fix"], finding["platforms"])
            for finding in json.loads(out)["findings"]
        ]
        self.assertEqual(
            kept,
            [
                ("CVE-2000-1", "HIGH", "yes", ["linux/arm64"]),
                ("CVE-2000-6", "MEDIUM", "no", ["linux/arm64"]),
                ("CVE-2000-1", "LOW", "no", ["linux/amd64"]),
            ],
        )
        path = self.saved(world, images=("alpha",))
        _, again, _ = call_main(["--from-json", path, "--format", "csv"])
        self.assertEqual(cves(again), ["CVE-2000-1"])

    def test_fully_scanned_image_merges_over_both_platforms(self):
        _, out, _ = run_main(self.world(), "--format", "csv")
        self.assertEqual(
            out.splitlines()[1],
            "alpha,CVE-2000-1,HIGH,HIGH,7.5,yes,libmock,1.0,1.1,OS,linux/amd64 linux/arm64",
        )

    def test_groups_are_ordered_by_severity_rank_not_by_name(self):
        _, out, _ = run_main(
            self.world(),
            "--group-by",
            "severity",
            "--severity",
            "medium,low,high",
            images=self.BOTH,
        )
        headings = [
            line.split()[0] for line in out.splitlines() if "findings in" in line
        ]
        self.assertEqual(headings, ["severity=HIGH", "severity=MEDIUM", "severity=LOW"])
        _, out, _ = run_main(self.world(), "--format", "csv", images=("beta", "alpha"))
        self.assertEqual(
            [(row["image"], row["severity"]) for row in csv_rows(out)],
            [("alpha", "HIGH"), ("alpha", "MEDIUM"), ("beta", "LOW")],
        )

    def test_filters_line_says_unrated_are_kept_only_when_they_are(self):
        world = self.world()
        world.occurrences[("VULNERABILITY", "beta", AMD64)] = [
            vulnerability("CVE-2000-8", "libmock", "1.0", "SEVERITY_UNSPECIFIED")
        ]
        note = "(findings with no severity are kept)"
        cases = [
            (["--min-severity", "HIGH"], True, ["CVE-2000-1", "CVE-2000-8"]),
            (
                ["--min-severity", "HIGH", "--severity", "HIGH,LOW"],
                False,
                ["CVE-2000-1"],
            ),
            (
                ["--min-severity", "HIGH", "--severity", "HIGH,UNSPECIFIED"],
                False,
                ["CVE-2000-1", "CVE-2000-8"],
            ),
        ]
        for extra, noted, expected in cases:
            with self.subTest(extra=extra):
                _, out, _ = run_main(world, *extra, images=self.BOTH)
                self.assertEqual(note in out.splitlines()[1], noted)
                _, out, _ = run_main(world, "--format", "csv", *extra, images=self.BOTH)
                self.assertEqual(cves(out), expected)

    def test_analysis_errors_are_marked_and_warned(self):
        world = self.world()
        with_errors = discovery()
        with_errors["discovery"]["analysisError"] = [{"code": 13, "message": "mock"}]
        world.occurrences[("DISCOVERY", "beta", AMD64)] = [with_errors]
        _, out, err = run_main(world, images=self.BOTH)
        self.assertEqual(
            table_rows(out)["beta"][:6],
            ["beta", "scanned", "(analysis", "errors)", "0", "0"],
        )
        self.assertEqual(
            err,
            "release_scan_report: beta: the scan finished with analysis errors;"
            " its findings may be incomplete\n",
        )

    def test_unpublished_image_of_the_checkouts_list_gets_a_hint(self):
        names = parse_required_release_images(_COMMON_SH.read_text(encoding="utf-8"))
        occurrences = {}
        for name in names[1:]:
            occurrences.update(scanned(name, [AMD64]))
        world = FakeWorld(
            {name: index(platform_entry(AMD64, "amd64")) for name in names[1:]},
            occurrences,
        )
        hint = (
            "release_scan_report: the image list is this checkout's; --release-commit"
            " with the release's tag or commit reads the list the release had"
        )
        _, out, err = call_main(BASE_ARGS, world.run, world.fetch)
        self.assertEqual(err.splitlines()[-1], hint)
        self.assertEqual(err.count(hint), 1)
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "r.json"
        _, saved, _ = call_main(
            [*BASE_ARGS, "--format", "json"], world.run, world.fetch
        )
        path.write_text(saved, encoding="utf-8")
        self.assertEqual(json.loads(saved)["image_list"], "checkout")
        _, _, err = call_main(["--from-json", str(path)])
        self.assertEqual(err.splitlines()[-1], hint)
        _, _, err = call_main(["--from-json", str(path), "--image", names[1]])
        self.assertEqual(err, "")

        world = self.world()
        _, _, err = run_main(world, images=("alpha", "absent"))
        self.assertNotIn("--release-commit", err)
        argv = [*BASE_ARGS, "--release-commit", "1.2.3", "--format", "json"]
        code, saved, err = call_main(argv, world.run, world.fetch)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(saved)["image_list"], "release-commit")
        self.assertEqual(
            [record["image"] for record in json.loads(saved)["images"]],
            ["alpha", "absent"],
        )
        self.assertIn("absent has no scan result: not published", err)
        self.assertNotIn("this checkout's", err)

    def test_release_commit_with_image_or_from_json_is_refused(self):
        world = self.world()
        for extra in (["--image", "alpha"], ["--from-json", "report.json"]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit) as raised:
                call_main(
                    [*BASE_ARGS, "--release-commit", "1.2.3", *extra],
                    world.run,
                    world.fetch,
                )
            self.assertEqual(raised.exception.code, 2)
        self.assertEqual(world.commands, [])


class MalformedInputTest(unittest.TestCase):
    """Input the script did not write or expect ends in its own one-line error."""

    def assert_one_line_error(self, argv, run=None, fetch=None):
        code, out, err = call_main(argv, run, fetch)
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err.startswith("release_scan_report: "), err)
        self.assertEqual(err.count("\n"), 1, err)
        return err

    def good_report(self):
        world = FakeWorld(
            {"alpha": index(platform_entry(AMD64, "amd64"))},
            scanned(
                "alpha",
                [AMD64],
                {AMD64: [vulnerability("CVE-2000-1", "libmock", "1.0")]},
            ),
        )
        _, out, _ = run_main(world, "--format", "json")
        return json.loads(out)

    def test_report_files_that_are_not_reports(self):
        def without(key):
            def change(data):
                del data[key]

            return change

        def platform_without_state(data):
            del data["images"][0]["platforms"][0]["state"]

        def unknown_state(data):
            data["images"][0]["platforms"][0]["state"] = "finished"

        def unknown_severity(data):
            data["findings"][0]["severity"] = "SEVERE"

        def unknown_fix(data):
            data["findings"][0]["fix"] = "maybe"

        def finding_without_image(data):
            del data["findings"][0]["image"]

        def finding_without_score(data):
            del data["findings"][0]["cvss"]

        def score_as_list(data):
            data["findings"][0]["cvss"] = [7.5]

        def score_as_text(data):
            data["findings"][0]["cvss"] = "7.5"

        def score_as_truth(data):
            data["findings"][0]["cvss"] = True

        def platforms_as_text(data):
            data["findings"][0]["platforms"] = "linux/amd64"

        def image_as_text(data):
            data["images"][0] = "alpha"

        def images_as_object(data):
            data["images"] = {"alpha": {}}

        changes = {
            "'version'": without("version"),
            "'registry'": without("registry"),
            "'findings'": without("findings"),
            "'state'": platform_without_state,
            "'finished' of alpha is not a state": unknown_state,
            "'SEVERE' is not a severity": unknown_severity,
            "'maybe' is not yes or no": unknown_fix,
            "'image'": finding_without_image,
            "platforms of a finding are not names": platforms_as_text,
            "'cvss'": finding_without_score,
            # Three wrong types with one message; each key is a part of it.
            "the cvss of a finding is not a number": score_as_list,
            "cvss of a finding is not a number": score_as_text,
            "of a finding is not a number": score_as_truth,
            "is not a report this script wrote": image_as_text,
            "images is not a list": images_as_object,
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "report.json"
            for message, change in changes.items():
                data = self.good_report()
                change(data)
                path.write_text(json.dumps(data), encoding="utf-8")
                for form in ("table", "csv", "json"):
                    with self.subTest(message=message, form=form):
                        argv = ["--from-json", str(path), "--format", form]
                        err = self.assert_one_line_error(argv)
                        self.assertIn(message, err)
                        self.assertIn("is not a report this script wrote", err)
            path.write_text(json.dumps(self.good_report()), encoding="utf-8")
            code, _, _ = call_main(["--from-json", str(path)])
            self.assertEqual(code, 0)

    def test_report_file_that_is_not_utf8_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "report.json"
            path.write_bytes(b"\xff\xfe not utf-8")
            self.assert_one_line_error(["--from-json", str(path)])

    def test_broken_http_bodies_are_errors(self):
        class Truncated(FakeResponse):
            def read(self):
                raise http.client.IncompleteRead(b"{")

        cases = {
            "cannot reach": Truncated(b""),
            "not JSON": FakeResponse(b'{"occurrences": "\xff"}'),
        }
        for message, response in cases.items():
            with self.subTest(message=message):
                with mock.patch.object(
                    report.urllib.request, "urlopen", return_value=response
                ):
                    with self.assertRaisesRegex(report.ScanReportError, message):
                        report.http_get_json(API_URL, "mock-token")
                world = FakeWorld({"alpha": index(platform_entry(AMD64, "amd64"))})
                with mock.patch.object(
                    report.urllib.request, "urlopen", return_value=response
                ):
                    err = self.assert_one_line_error(
                        [*BASE_ARGS, "--image", "alpha"], world.run
                    )
                self.assertIn(message, err)

    def test_api_responses_of_another_shape_are_errors(self):
        broken_issue = vulnerability("CVE-2000-1", "libmock", "1.0")
        broken_issue["vulnerability"]["packageIssue"] = ["libmock"]
        broken_body = vulnerability("CVE-2000-1", "libmock", "1.0")
        broken_body["vulnerability"] = ["HIGH"]
        pages = {
            "occurrences as text": {"occurrences": "none"},
            "occurrences of text": {"occurrences": ["CVE-2000-1"]},
            "a package issue as text": {"occurrences": [broken_issue]},
            "a vulnerability as a list": {"occurrences": [broken_body]},
            "a discovery as text": {"occurrences": [{"discovery": "FINISHED_SUCCESS"}]},
        }
        world = FakeWorld({"alpha": index(platform_entry(AMD64, "amd64"))})
        for label, page in pages.items():
            with self.subTest(page=label):
                self.assert_one_line_error(
                    [*BASE_ARGS, "--image", "alpha"],
                    world.run,
                    lambda url, page=page: page,
                )

    def single_manifest_run(self, failing):
        def run(command):
            if command[1] == failing:
                return 1, "", f"Error: mock {failing} failure"
            if command[1] == "manifest":
                return 0, json.dumps({"config": {}, "layers": []}), ""
            if command[1] == "digest":
                return 0, SINGLE + "\n", ""
            return 0, json.dumps({"os": "linux", "architecture": "amd64"}), ""

        return run

    def test_failed_crane_digest_or_config_is_an_error(self):
        world = FakeWorld({}, scanned("alpha", [SINGLE]))
        for failing in ("digest", "config"):
            with self.subTest(failing=failing):
                err = self.assert_one_line_error(
                    [*BASE_ARGS, "--image", "alpha"],
                    self.single_manifest_run(failing),
                    world.fetch,
                )
                self.assertIn(f"crane {failing} {REGISTRY}/alpha:{VERSION} failed", err)
                self.assertIn(f"mock {failing} failure", err)
        code, out, _ = call_main(
            [*BASE_ARGS, "--image", "alpha"],
            self.single_manifest_run(None),
            world.fetch,
        )
        self.assertEqual(code, 0)
        self.assertEqual(table_rows(out)["alpha"][:2], ["alpha", "scanned"])

    def test_manifests_of_another_shape_are_errors(self):
        shapes = {
            "an index of text": json.dumps({"manifests": ["sha256:abc"]}),
            "an entry with no digest": index(
                {"platform": {"os": "linux", "architecture": "amd64"}}
            ),
            "a list": "[]",
            "not JSON": "<html>",
        }
        for label, manifest in shapes.items():
            with self.subTest(shape=label):
                world = FakeWorld({"alpha": manifest})
                if label == "a list":
                    world.manifests["alpha"] = (0, "[]", "")
                self.assert_one_line_error(
                    [*BASE_ARGS, "--image", "alpha"], world.run, world.fetch
                )


if __name__ == "__main__":
    unittest.main()
