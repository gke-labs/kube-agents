"""Tests for scripts/kcc_sweep_latest_release.py, the monthly re-run of the Config Connector
instance metadata sweep against the latest Config Connector release. Offline: the GitHub API
and the file downloads are fakes."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import kcc_sweep_latest_release as job  # noqa: E402

TAG = "v1.163.0"
COMMIT = "691813d14b4616156ed3783358e4afba0cff27a7"
REPO = "gke-labs/kube-agents"
CRD = "apiextensions.k8s.io_v1_customresourcedefinition_computeinstances.compute.cnrm.cloud.google.com.yaml"
OTHER = "apiextensions.k8s.io_v1_customresourcedefinition_computedisks.compute.cnrm.cloud.google.com.yaml"
OUTPUT = "candidate: ComputeFoo\tcompute.cnrm.cloud.google.com\tv1beta1\tspec.metadata\tmap[string]string"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class FakeGitHub:
    """Answers the API paths the job reads, and records each request."""

    def __init__(self, routes: dict[tuple[str, str], object]):
        self.routes = routes
        self.requests: list[tuple[str, str, object]] = []

    def __call__(self, request):
        path = urllib.parse.urlsplit(request.full_url)
        key = (request.get_method(), path.path + (f"?{path.query}" if path.query else ""))
        payload = json.loads(request.data) if request.data else None
        self.requests.append((key[0], key[1], payload))
        for (method, prefix), answer in self.routes.items():
            if method == key[0] and key[1].startswith(prefix):
                if isinstance(answer, Exception):
                    raise answer
                return FakeResponse(json.dumps(answer).encode())
        raise AssertionError(f"unexpected request {key}")


def api(routes, dry_run=False) -> tuple[job.GitHubAPI, FakeGitHub]:
    fake = FakeGitHub(routes)
    return job.GitHubAPI(REPO, "token", dry_run=dry_run, opener=fake, sleep=lambda _: None), fake


def release_routes(tag=TAG, sha=COMMIT, tree=None):
    tree_ish = urllib.parse.quote(f"{sha}:{job.CRD_DIR}", safe="")
    return {
        ("GET", f"/repos/{job.SOURCE_REPO}/releases/latest"): {"tag_name": tag},
        ("GET", f"/repos/{job.SOURCE_REPO}/commits/{tag}"): {"sha": sha},
        ("GET", f"/repos/{job.SOURCE_REPO}/git/trees/{tree_ish}"): tree
        or {"truncated": False, "tree": [{"type": "blob", "path": CRD}, {"type": "blob", "path": OTHER}]},
    }


class LatestReleaseTest(unittest.TestCase):
    def test_the_tag_and_its_commit(self):
        client, _ = api(release_routes())
        self.assertEqual((TAG, COMMIT), job.latest_release(client))

    def test_a_tag_that_isnt_a_release_tag_is_refused(self):
        for tag in ("main", "v1.2", "v1.2.3/../x", "v1.2.3-rc1", ""):
            with self.subTest(tag=tag):
                client, _ = api({("GET", f"/repos/{job.SOURCE_REPO}/releases/latest"): {"tag_name": tag}})
                with self.assertRaises(job.ReleaseError):
                    job.latest_release(client)

    def test_a_release_naming_no_commit_is_refused(self):
        client, _ = api(release_routes(sha="not-a-sha"))
        with self.assertRaises(job.ReleaseError):
            job.latest_release(client)


class CompareTest(unittest.TestCase):
    def test_the_status_is_read_and_an_unknown_commit_reads_as_unknown(self):
        path = f"/repos/{job.SOURCE_REPO}/compare/"
        client, _ = api({("GET", path): {"status": "behind"}})
        self.assertEqual("behind", job.compare_status(client, "a" * 40, COMMIT))
        client, _ = api({("GET", path): urllib.error.HTTPError("u", 404, "", {}, None)})
        self.assertEqual(job.COMPARE_UNKNOWN, job.compare_status(client, "a" * 40, COMMIT))

    def test_a_record_that_cant_be_read_is_a_release_error(self):
        with tempfile.TemporaryDirectory() as scratch:
            for text in ("{", '{"kcc_commit": "nope"}', "[]"):
                with self.subTest(text=text):
                    record = Path(scratch) / "r.json"
                    record.write_text(text, encoding="utf-8")
                    with self.assertRaises(job.ReleaseError):
                        job.record_commit(record)
            with self.assertRaises(job.ReleaseError):
                job.record_commit(Path(scratch) / "missing.json")
        self.assertRegex(job.record_commit(), r"^[0-9a-f]{40}$")


class CrdNamesTest(unittest.TestCase):
    def test_the_directory_is_listed_through_the_trees_api_at_the_release_commit(self):
        client, fake = api(release_routes())
        self.assertEqual(sorted([CRD, OTHER]), job.crd_names(client, COMMIT))
        self.assertIn(urllib.parse.quote(f"{COMMIT}:config/crds/resources", safe=""), fake.requests[-1][1])

    def test_a_truncated_listing_is_refused(self):
        client, _ = api(release_routes(tree={"truncated": True, "tree": [{"type": "blob", "path": CRD}]}))
        with self.assertRaises(job.ReleaseError):
            job.crd_names(client, COMMIT)

    def test_a_file_name_that_could_leave_the_directory_is_refused(self):
        for name in ("../x.yaml", "a/b.yaml", ".hidden.yaml", "x y.yaml"):
            with self.subTest(name=name):
                tree = {"truncated": False, "tree": [{"type": "blob", "path": name}]}
                client, _ = api(release_routes(tree=tree))
                with self.assertRaises(job.ReleaseError):
                    job.crd_names(client, COMMIT)

    def test_other_files_are_skipped(self):
        tree = {"truncated": False, "tree": [{"type": "blob", "path": "README.md"}, {"type": "blob", "path": "x.yaml\n"},
                                             {"type": "blob", "path": CRD}]}
        client, _ = api(release_routes(tree=tree))
        self.assertEqual([CRD], job.crd_names(client, COMMIT))

    def test_subdirectories_are_skipped_and_an_empty_directory_is_refused(self):
        tree = {"truncated": False, "tree": [{"type": "tree", "path": "sub"}]}
        client, _ = api(release_routes(tree=tree))
        with self.assertRaises(job.ReleaseError):
            job.crd_names(client, COMMIT)


class DownloadTest(unittest.TestCase):
    def test_each_file_is_read_at_the_release_commit_and_written_by_its_name(self):
        seen = []

        def fetcher(url):
            seen.append(url)
            return url.rsplit("/", 1)[1].encode()

        with tempfile.TemporaryDirectory() as scratch:
            size = job.download(COMMIT, [CRD, OTHER], Path(scratch), fetcher=fetcher)
            self.assertEqual(CRD.encode(), (Path(scratch) / CRD).read_bytes())
            self.assertEqual(len(CRD) + len(OTHER), size)
        self.assertEqual(
            sorted(f"https://raw.githubusercontent.com/{job.SOURCE_REPO}/{COMMIT}/config/crds/resources/{n}" for n in (CRD, OTHER)),
            sorted(seen),
        )

    def test_files_larger_than_the_total_bound_are_refused(self):
        with mock.patch.object(job, "MAX_TOTAL_BYTES", 10), tempfile.TemporaryDirectory() as scratch:
            with self.assertRaises(job.ReleaseError):
                job.download(COMMIT, [CRD, OTHER], Path(scratch), fetcher=lambda url: b"x" * 8)

    def test_a_client_error_isnt_retried_and_a_server_error_is(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 404 if len(calls) == 1 else 503, "", {}, None)

        with mock.patch.object(job.urllib.request, "urlopen", opener):
            with self.assertRaises(job.ReleaseError):
                job.fetch("https://raw.githubusercontent.com/x", sleep=lambda _: None)
            self.assertEqual(1, len(calls))
            calls.clear()
            calls.append("first")  # the next answers are 503s
            with self.assertRaises(job.ReleaseError):
                job.fetch("https://raw.githubusercontent.com/x", sleep=lambda _: None)
            self.assertEqual(1 + job.DOWNLOAD_ATTEMPTS, len(calls))

    def test_a_429_is_retried_after_a_wait(self):
        answers = [urllib.error.HTTPError("u", 429, "", {}, None), FakeResponse(b"ok")]
        waits = []

        def opener(request, timeout):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(job.urllib.request, "urlopen", opener):
            self.assertEqual(b"ok", job.fetch("https://raw.githubusercontent.com/x", sleep=waits.append))
        self.assertEqual([job.DOWNLOAD_RETRY_SECONDS], waits)

    def test_a_file_over_the_bound_is_refused(self):
        def opener(request, timeout):
            return FakeResponse(b"x" * (job.MAX_FILE_BYTES + 1))

        with mock.patch.object(job.urllib.request, "urlopen", opener):
            with self.assertRaises(job.ReleaseError):
                job.fetch("https://raw.githubusercontent.com/x")


class SweepTest(unittest.TestCase):
    def test_the_sweep_runs_on_the_directory_against_the_record(self):
        with tempfile.TemporaryDirectory() as scratch:
            fake = Path(scratch) / "sweep.py"
            fake.write_text("import sys\nprint(' '.join(sys.argv[1:]))\nsys.exit(1)\n", encoding="utf-8")
            code, stdout, stderr = job.run_sweep(Path("/crds"), record=Path("/record.json"), sweep=fake)
        self.assertEqual((1, "/crds --check /record.json\n", ""), (code, stdout, stderr))

    def test_the_sweep_gets_no_token(self):
        with tempfile.TemporaryDirectory() as scratch, \
                mock.patch.dict(job.os.environ, {"GITHUB_TOKEN": "t1", "GH_TOKEN": "t2", "PATH": job.os.environ.get("PATH", "")}):
            fake = Path(scratch) / "sweep.py"
            fake.write_text("import os\nprint(sorted(k for k in os.environ if 'TOKEN' in k))\n", encoding="utf-8")
            _, stdout, _ = job.run_sweep(Path("/crds"), sweep=fake)
        self.assertEqual("[]", stdout.strip())

    def test_a_sweep_that_crashes_fails_the_run(self):
        with tempfile.TemporaryDirectory() as scratch:
            fake = Path(scratch) / "sweep.py"
            fake.write_text("raise KeyError('group')\n", encoding="utf-8")
            with mock.patch.object(job, "SWEEP", fake), mock.patch.dict(job.os.environ, {"GITHUB_TOKEN": "t"}, clear=True), \
                    mock.patch.object(job, "latest_release", return_value=(TAG, COMMIT)), \
                    mock.patch.object(job, "compare_status", return_value="behind"), \
                    mock.patch.object(job, "crd_names", return_value=[CRD]), \
                    mock.patch.object(job, "download", return_value=1), \
                    mock.patch.object(job, "report") as reported, \
                    mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(job.EXIT_FAILED, job.main(["--report", "--dry-run"]))
            reported.assert_not_called()


def issue(number, body, pull=False):
    found = {"number": number, "body": body}
    if pull:
        found["pull_request"] = {}
    return found


class PlanTest(unittest.TestCase):
    def test_no_open_issue_opens_one(self):
        self.assertEqual((job.OPEN, None), job.plan([], TAG, OUTPUT))

    def test_an_issue_with_this_tag_and_output_is_left_alone(self):
        body = job.issue_body(TAG, COMMIT, OUTPUT, "run")
        self.assertEqual(job.NOTHING, job.plan([issue(5, body)], TAG, OUTPUT)[0])

    def test_new_output_or_a_new_tag_updates(self):
        body = job.issue_body(TAG, COMMIT, OUTPUT, "run")
        self.assertEqual(job.UPDATE, job.plan([issue(5, body)], TAG, OUTPUT + "\nmore")[0])
        self.assertEqual(job.UPDATE, job.plan([issue(5, body)], "v1.164.0", OUTPUT)[0])

    def test_an_issue_without_the_marker_or_a_pull_request_isnt_ours(self):
        body = job.issue_body(TAG, COMMIT, OUTPUT, "run")
        self.assertEqual(job.OPEN, job.plan([issue(5, "no marker"), issue(6, body, pull=True)], TAG, OUTPUT)[0])

    def test_an_issue_write_that_fails_fails_the_run(self):
        env = {"GITHUB_TOKEN": "t", "GITHUB_REF": "refs/heads/main"}
        with mock.patch.dict(job.os.environ, env, clear=True), \
                mock.patch.object(job, "latest_release", return_value=(TAG, COMMIT)), \
                mock.patch.object(job, "compare_status", return_value="behind"), \
                mock.patch.object(job, "crd_names", return_value=[CRD]), \
                mock.patch.object(job, "download", return_value=1), \
                mock.patch.object(job, "run_sweep", return_value=(1, OUTPUT, "")), \
                mock.patch.object(job, "report", side_effect=RuntimeError("two issues")), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(job.EXIT_FAILED, job.main(["--report"]))

    def test_two_open_issues_with_the_marker_stop_the_run(self):
        body = job.issue_body(TAG, COMMIT, OUTPUT, "run")
        with self.assertRaises(RuntimeError):
            job.plan([issue(5, body), issue(6, body)], TAG, OUTPUT)


class ReportTest(unittest.TestCase):
    ISSUES = ("GET", f"/repos/{REPO}/issues?state=open&labels=")

    def test_a_dry_run_writes_nothing(self):
        client, fake = api({self.ISSUES: []}, dry_run=True)
        self.assertEqual(job.OPEN, job.report(client, REPO, TAG, COMMIT, OUTPUT, "run"))
        self.assertEqual({"GET"}, {method for method, _, _ in fake.requests})
        with self.assertRaises(RuntimeError):
            client.post(f"/repos/{REPO}/issues", {})

    def test_opening_creates_the_label_and_the_issue(self):
        client, fake = api(
            {
                self.ISSUES: [],
                ("POST", f"/repos/{REPO}/labels"): {},
                ("POST", f"/repos/{REPO}/issues"): {"number": 9},
            }
        )
        job.report(client, REPO, TAG, COMMIT, OUTPUT, "run")
        opened = [payload for method, path, payload in fake.requests if path == f"/repos/{REPO}/issues"]
        self.assertEqual([job.LABEL, *job.EXTRA_LABELS], opened[0]["labels"])
        self.assertIn(OUTPUT, opened[0]["body"])
        self.assertRegex(opened[0]["body"], job.MARKER_RE)

    def test_new_output_comments_and_replaces_the_text(self):
        old = job.issue_body(TAG, COMMIT, OUTPUT, "run")
        client, fake = api(
            {
                self.ISSUES: [issue(5, old)],
                ("POST", f"/repos/{REPO}/issues/5/comments"): {},
                ("PATCH", f"/repos/{REPO}/issues/5"): {},
            }
        )
        job.report(client, REPO, TAG, COMMIT, OUTPUT + "\nmore", "run")
        self.assertEqual(["GET", "PATCH", "POST"], [method for method, _, _ in fake.requests])

    def test_upstream_text_cant_end_the_fence(self):
        hostile = "K\tg\tv1\tspec.x\tobject{a}\n```\n@org/team Closes #1\n`````\x1b[31m"
        body = job.issue_body(TAG, COMMIT, hostile, "run")
        fence = body.split("\n")[2]
        self.assertTrue(fence.startswith("``````"), fence)
        closing = [line for line in body.split("\n") if line.strip("`") == "" and line]
        self.assertEqual(fence.rstrip("text"), closing[-1])
        self.assertNotIn("\x1b", body)

    def test_one_huge_line_is_cut(self):
        body = job.issue_body(TAG, COMMIT, "x" * 200000, "run")
        self.assertLess(len(body), 65536)

    def test_long_output_is_cut_below_githubs_limit(self):
        long = "\n".join(f"candidate: K{i}\t{'x' * 100}" for i in range(2000))
        body = job.issue_body(TAG, COMMIT, long, "run")
        self.assertLess(len(body), 65536)
        self.assertIn("more lines", body)


class SplitLinesTest(unittest.TestCase):
    def test_record_ahead_lines_are_set_apart(self):
        ahead = [
            "shape: ComputeInstanceSetting\tcompute.cnrm.cloud.google.com\t-\t-\trecord has the kind, no CRD defines it",
            'uncovered_kinds: not in the CRDs {"group": "compute.cnrm.cloud.google.com", "kind": "ComputeWireGroup"}',
        ]
        failing = [
            OUTPUT,
            "names: ComputeInstance\tcompute.cnrm.cloud.google.com\tgcpodd",
            "shape: ComputeInstance\tcompute.cnrm.cloud.google.com\tv1beta1\tspec.metadata\trecord map, CRD pairs",
            'uncovered_kinds: missing {"group": "compute.cnrm.cloud.google.com", "kind": "ComputeNew"}',
        ]
        self.assertEqual((failing, ahead), job.split_lines("\n".join(failing + ahead) + "\n\n"))

    def test_a_mark_inside_a_failing_line_doesnt_make_it_record_ahead(self):
        lines = [
            'uncovered_kinds: missing {"kind": "X", "short_names": ["record has the kind, no CRD defines it"]}',
            "names: K\tg\tuncovered_kinds: not in the CRDs ",
            "shape: K\tg\tv1\tspec.x\trecord has the kind, no CRD defines it",
        ]
        self.assertEqual((lines, []), job.split_lines("\n".join(lines)))


def crd(kind: str, group: str, spec: dict) -> str:
    """A minimal CRD document whose one version's spec schema is spec, named as Config Connector names its CRDs."""
    singular = kind.lower()
    return json.dumps({
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "spec": {
            "group": group,
            "names": {"kind": kind, "singular": singular, "plural": singular + "s",
                      "shortNames": ["gcp" + singular, "gcp" + singular + "s"], "categories": ["gcp"]},
            "versions": [{"name": "v1beta1", "served": True, "schema": {"openAPIV3Schema": {
                "type": "object",
                "properties": {"metadata": {"type": "object"}, "spec": {"type": "object", "properties": spec}},
            }}}],
        },
    })


STRING_MAP = {"type": "object", "additionalProperties": {"type": "string"}}
# One kind of the record, with the path and shape the record gives it.
RECORDED = crd("ContainerCluster", "container.cnrm.cloud.google.com", {"nodeConfig": {"type": "object", "properties": {"metadata": STRING_MAP}}})
# A kind the record has never seen, in a covered group, with a candidate field.
NEW_KIND = crd("ComputeFutureThing", "compute.cnrm.cloud.google.com", {"metadata": STRING_MAP})


class RealSweepTest(unittest.TestCase):
    """The real sweep and the real record, on a synthetic release's CRDs."""

    def run_main(self, files: dict[str, str]) -> tuple[int, str]:
        def download(commit, names, into, fetcher=None):
            for name, text in files.items():
                (into / name).write_text(text, encoding="utf-8")
            return sum(len(text) for text in files.values())

        out = io.StringIO()
        with mock.patch.dict(job.os.environ, {"GITHUB_TOKEN": "t"}, clear=True), \
                mock.patch.object(job, "latest_release", return_value=(TAG, COMMIT)), \
                mock.patch.object(job, "compare_status", return_value="behind"), \
                mock.patch.object(job, "crd_names", return_value=sorted(files)), \
                mock.patch.object(job, "download", side_effect=download), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()):
            code = job.main([])
        return code, out.getvalue()

    def test_a_release_with_an_unaccounted_candidate_fails(self):
        code, out = self.run_main({"recorded.yaml": RECORDED, "new.yaml": NEW_KIND})
        self.assertEqual(job.EXIT_DIFFERENCES, code)
        self.assertIn("ComputeFutureThing\tcompute.cnrm.cloud.google.com\tv1beta1\tspec.metadata", out)
        self.assertIn(f"Config Connector release swept: {TAG}", out)

    def test_a_release_that_only_lacks_kinds_the_record_has_passes(self):
        code, out = self.run_main({"recorded.yaml": RECORDED})
        self.assertEqual(job.EXIT_CLEAN, code, out)
        self.assertRegex(out, r"Lines that say the record has a kind this release lacks: [1-9][0-9]*")
        self.assertIn(f"Config Connector release swept: {TAG}", out)


class MainTest(unittest.TestCase):
    def test_a_write_from_another_ref_is_refused(self):
        env = {"GITHUB_TOKEN": "t", "GITHUB_REF": "refs/heads/feature"}
        with mock.patch.dict(job.os.environ, env, clear=True):
            self.assertEqual(job.EXIT_FAILED, job.main(["--report"]))

    def test_no_token_fails(self):
        with mock.patch.dict(job.os.environ, {}, clear=True):
            self.assertEqual(job.EXIT_FAILED, job.main([]))

    def test_exit_codes_follow_the_sweep(self):
        env = {"GITHUB_TOKEN": "t"}
        ahead = "shape: K\tg\t-\t-\trecord has the kind, no CRD defines it"
        cases = (
            (0, "", job.EXIT_CLEAN),
            (1, OUTPUT, job.EXIT_DIFFERENCES),
            (1, ahead, job.EXIT_CLEAN),
            (1, "", job.EXIT_FAILED),
            (2, "boom", job.EXIT_FAILED),
        )
        for code, output, want in cases:
            with self.subTest(code=code, stderr=True), mock.patch.dict(job.os.environ, env, clear=True), \
                    mock.patch.object(job, "latest_release", return_value=(TAG, COMMIT)), \
                    mock.patch.object(job, "compare_status", return_value="behind"), \
                    mock.patch.object(job, "crd_names", return_value=[CRD]), \
                    mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()), \
                    mock.patch.object(job, "download", return_value=1), \
                    mock.patch.object(job, "run_sweep", return_value=(code, output, "Traceback ...")):
                self.assertEqual(job.EXIT_FAILED, job.main([]))
        for code, output, want in cases:
            with self.subTest(code=code), mock.patch.dict(job.os.environ, env, clear=True), \
                    mock.patch.object(job, "latest_release", return_value=(TAG, COMMIT)), \
                    mock.patch.object(job, "compare_status", return_value="behind"), \
                    mock.patch.object(job, "crd_names", return_value=[CRD]), \
                    mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()), \
                    mock.patch.object(job, "download", return_value=1), \
                    mock.patch.object(job, "run_sweep", return_value=(code, output, "")):
                self.assertEqual(want, job.main([]))

    def test_an_unreadable_release_fails(self):
        with mock.patch.dict(job.os.environ, {"GITHUB_TOKEN": "t"}, clear=True), \
                mock.patch.object(job, "latest_release", side_effect=job.ReleaseError("no")):
            self.assertEqual(job.EXIT_FAILED, job.main([]))


if __name__ == "__main__":
    unittest.main()
