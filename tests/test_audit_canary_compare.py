"""Tests for scripts/dev/audit_canary_compare.py.

kubectl is faked: `get` answers with a schedule, and `exec` runs the real
report_query.py from this checkout against a store built in a temp directory,
so the argv the script hands the reader is the one under test.
"""

import contextlib
import hashlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "dev" / "audit_canary_compare.py"
READER = REPO_ROOT / "agents" / "platform" / "skills" / "fleet-audit-reports" / "scripts" / "report_query.py"

WRITER_DIR = REPO_ROOT / "agents" / "platform" / "skills" / "fleet-audit" / "scripts"

spec = importlib.util.spec_from_file_location("audit_canary_compare", SCRIPT)
compare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compare)

def compare_ids_published(finding):
    """The id validation stamps on a finding, from the writer itself."""
    sys.path.insert(0, str(WRITER_DIR))
    try:
        import audit_report
    finally:
        sys.path.remove(str(WRITER_DIR))
    return audit_report.published_id(finding)


CANARY = "compliance-audit-canary"
LIVE = "compliance-audit"
STORE_KEY = "acme/fleet"


def finding(fid, check="netpol-missing", cluster="prod-us-east"):
    return {"id": fid, "severity": "major", "title": fid, "cluster": cluster, "check": check}


def envelope(
    stream, finished_at, findings, *, shadow=False, withheld=None, clusters=("prod-us-east",),
    checks=("netpol-missing", "default-sa-automount"), id_scheme=2,
):
    checks = [{"check": c} for c in checks]
    document = {
        "audit": LIVE,
        "scope": {"clusters": [{"name": c, "checks_run": checks} for c in clusters], "skipped": []},
        "findings": findings,
    }
    if withheld is not None:
        document["postures_withheld"] = {"findings": withheld, "unsearched": [STORE_KEY], "run_record": False}
    body = {
        "audit_id": stream,
        "finished_at": finished_at,
        "status": "UPDATED",
        "partial": bool(withheld),
        "coverage_gaps": [],
        "silent_ok": not findings,
        "id_scheme": id_scheme,
        "repo": STORE_KEY,
        "document": document,
    }
    if shadow:
        body.update(shadow=True, shadow_stream=stream)
    return body


class TestAuditCanaryCompare(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="canary-compare-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.scratch = Path(tempfile.mkdtemp(prefix="canary-scratch-"))
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.schedule = {"status": {"recentRuns": []}}
        self.calls = []

    def write(self, stream, stamp, body, task=None):
        runs = self.root / stream / STORE_KEY / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        data = json.dumps(body, sort_keys=True).encode()
        (runs / f"{stamp}.json").write_bytes(data)
        (self.root / stream / STORE_KEY / "latest.json").write_bytes(data)
        if task:
            sidecar = {"writer": f"builtin-schedule:{stream}:{task}", "sha256": hashlib.sha256(data).hexdigest()}
            (runs / f"{stamp}.writer").write_text(json.dumps(sidecar))

    def add_run(self, task, slot, done=True):
        run = {"taskID": task, "slotTime": slot, "outcome": "Succeeded" if done else "", "delivery": "local"}
        if done:
            run["completionTime"] = slot
        self.schedule["status"]["recentRuns"].append(run)

    def fake(self, argv):
        self.calls.append(argv)
        self.assertEqual(argv[:5], ["kubectl", "--context", "ctx", "-n", compare.DEFAULT_NAMESPACE])
        if argv[5] == "get":
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.schedule), "")
        self.assertEqual(argv[5:10], ["exec", compare.AGENT_TARGET, "-c", compare.AGENT_CONTAINER, "--"])
        reader = argv[10:]
        self.assertEqual(reader[:2], ["python3", compare.READER_PATH])
        local = [sys.executable, str(READER), *[str(self.root) if a == compare.REPORTS_ROOT else a for a in reader[2:]]]
        env = {"FLEET_AUDIT_SCRATCH_DIR": str(self.scratch), "PATH": "/usr/bin:/bin"}
        return subprocess.run(local, capture_output=True, text=True, env=env, check=False)

    def main(self, *extra):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = compare.main(["--context", "ctx", "--json", *extra], run=self.fake)
        return code, json.loads(buffer.getvalue())

    def test_a_matching_run_and_a_died_run_are_told_apart(self):
        self.write(CANARY, "20260826T062000.000000Z", envelope(CANARY, "2026-08-26T06:40:00+00:00", [finding("a")], shadow=True), task="t-26")
        self.write(LIVE, "20260826T062100.000000Z", envelope(LIVE, "2026-08-26T06:45:00+00:00", [finding("a")]))
        self.add_run("t-26", "2026-08-26T06:20:00Z")
        self.add_run("t-27", "2026-08-27T06:20:00Z")
        code, out = self.main()
        self.assertEqual(code, compare.EXIT_SOME_UNREAD)
        rows = [compare.row(item["run"], item["comparison"]) for item in out]
        self.assertEqual([r["verdict"] for r in rows], ["match", "died"])
        self.assertEqual(rows[0]["in_both"], 1)

    def test_withheld_postures_are_not_counted_as_missed(self):
        posture = finding("w", check="default-sa-automount")
        self.write(
            CANARY, "20260826T062000.000000Z",
            envelope(CANARY, "2026-08-26T06:40:00+00:00", [finding("a")], shadow=True, withheld=[posture]), task="t-26",
        )
        self.write(LIVE, "20260826T062100.000000Z", envelope(LIVE, "2026-08-26T06:45:00+00:00", [finding("a"), posture]))
        self.add_run("t-26", "2026-08-26T06:20:00Z")
        code, out = self.main()
        self.assertEqual(code, compare.EXIT_ALL_READ)
        line = compare.row(out[0]["run"], out[0]["comparison"])
        self.assertEqual((line["verdict"], line["canary_missed"], line["withheld_by_canary"]), ("match", 0, 1))

    def test_a_canary_holding_only_withheld_postures_matches(self):
        posture = finding("w", check="default-sa-automount")
        self.write(
            CANARY, "20260826T062000.000000Z",
            envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True, withheld=[posture]), task="t-26",
        )
        self.write(LIVE, "20260826T062100.000000Z", envelope(LIVE, "2026-08-26T06:45:00+00:00", [posture]))
        self.add_run("t-26", "2026-08-26T06:20:00Z")
        _, out = self.main()
        self.assertEqual(compare.row(out[0]["run"], out[0]["comparison"])["verdict"], compare.MATCH)

    def test_a_canary_that_audited_fewer_clusters_is_partial_coverage(self):
        self.write(
            CANARY, "20260826T062000.000000Z",
            envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True, clusters=()), task="t-26",
        )
        self.write(LIVE, "20260826T062100.000000Z", envelope(LIVE, "2026-08-26T06:45:00+00:00", []))
        self.add_run("t-26", "2026-08-26T06:20:00Z")
        _, out = self.main()
        line = compare.row(out[0]["run"], out[0]["comparison"])
        self.assertEqual(line["verdict"], compare.PARTIAL_COVERAGE)
        self.assertEqual(line["canary_clusters_short"], ["prod-us-east"])

    def verdict_of(self, canary, live):
        self.write(CANARY, "20260826T062000.000000Z", canary, task="t-26")
        self.write(LIVE, "20260826T062100.000000Z", live)
        self.add_run("t-26", "2026-08-26T06:20:00Z")
        _, out = self.main()
        return compare.row(out[0]["run"], out[0]["comparison"])["verdict"]

    def test_a_canary_extra_differs(self):
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [finding("c")], shadow=True)
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [])
        self.assertEqual(self.verdict_of(canary, live), compare.DIFFERS)

    def test_an_id_scheme_mismatch_differs(self):
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True, id_scheme=1)
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [])
        self.assertEqual(self.verdict_of(canary, live), compare.DIFFERS)

    def test_fewer_checks_and_no_finding_is_partial_coverage(self):
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True, checks=("netpol-missing",))
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [])
        self.assertEqual(self.verdict_of(canary, live), compare.PARTIAL_COVERAGE)

    def test_a_check_the_canary_called_inapplicable_where_the_live_run_found_something_differs(self):
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True, checks=("default-sa-automount",))
        canary["document"]["scope"]["clusters"][0]["checks_not_applicable"] = [{"check": "netpol-missing", "reason": "x"}]
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [finding("n")])
        self.assertEqual(self.verdict_of(canary, live), compare.DIFFERS)

    def test_a_live_run_that_audited_no_cluster_is_unread(self):
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True, clusters=())
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [], clusters=())
        self.assertEqual(self.verdict_of(canary, live), compare.UNREAD)

    def test_a_declared_finding_still_matches(self):
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True)
        published = dict(finding("x"), namespace="payments", object="Namespace/payments")
        published["id"] = compare_ids_published(published)
        canary["document"]["declared"] = [{k: published[k] for k in ("check", "cluster", "namespace", "object")}]
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [published])
        self.assertEqual(self.verdict_of(canary, live), compare.MATCH)

    def test_a_canary_finding_on_a_check_the_live_run_called_inapplicable_differs(self):
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [finding("n")], shadow=True)
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [], checks=("default-sa-automount",))
        live["document"]["scope"]["clusters"][0]["checks_not_applicable"] = [{"check": "netpol-missing", "reason": "x"}]
        self.assertEqual(self.verdict_of(canary, live), compare.DIFFERS)

    def test_an_unreadable_live_entry_that_may_be_the_pair_is_unread(self):
        runs = self.root / LIVE / STORE_KEY / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / "20260826T062030.000000Z.json").write_text("{torn")
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True)
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [])
        self.assertEqual(self.verdict_of(canary, live), compare.UNREAD)

    def test_a_live_run_that_covered_no_check_is_no_data_not_a_match(self):
        # #10249: clusters audited on both sides, no check covered on either.
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True, checks=())
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [], checks=())
        self.assertEqual(self.verdict_of(canary, live), compare.NO_DATA)

    def test_a_canary_that_covered_checks_beside_a_live_run_that_covered_none_is_no_data(self):
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True)
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [], checks=())
        self.assertEqual(self.verdict_of(canary, live), compare.NO_DATA)

    def test_no_data_is_never_parity_and_exits_one(self):
        self.write(CANARY, "20260826T062000.000000Z", envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True, checks=()), task="t-26")
        self.write(LIVE, "20260826T062100.000000Z", envelope(LIVE, "2026-08-26T06:45:00+00:00", [], checks=()))
        self.add_run("t-26", "2026-08-26T06:20:00Z")
        code, out = self.main()
        self.assertEqual(out[0]["comparison"]["live"]["checks_covered"], 0)
        self.assertIn(compare.NO_DATA, compare.NOT_COMPARED)
        self.assertNotEqual(compare.NO_DATA, compare.MATCH)
        self.assertEqual(code, compare.EXIT_SOME_UNREAD)

    def test_a_reader_that_predates_the_covered_count_is_no_data(self):
        payload = {
            "live": {"clusters_audited": {"total": 1}},
            "live_only": {}, "canary_only": {},
        }
        run = {"taskID": "t-1", "completionTime": "2026-08-26T06:21:00Z"}
        self.assertEqual(compare.verdict(run, payload), compare.NO_DATA)

    def test_a_matching_run_reports_what_each_side_covered(self):
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True)
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [])
        self.write(CANARY, "20260826T062000.000000Z", canary, task="t-26")
        self.write(LIVE, "20260826T062100.000000Z", live)
        self.add_run("t-26", "2026-08-26T06:20:00Z")
        _, out = self.main()
        self.assertEqual(out[0]["comparison"]["live"]["checks_covered"], 2)
        self.assertEqual(out[0]["comparison"]["canary"]["checks_covered"], 2)
        self.assertEqual(compare.row(out[0]["run"], out[0]["comparison"])["verdict"], compare.MATCH)

    def test_a_live_run_whose_only_coverage_is_not_applicable_is_still_compared(self):
        canary = envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True, checks=())
        live = envelope(LIVE, "2026-08-26T06:45:00+00:00", [], checks=())
        for body in (canary, live):
            for cluster in body["document"]["scope"]["clusters"]:
                cluster["checks_not_applicable"] = [{"check": "netpol-missing", "reason": "no workloads"}]
        self.assertEqual(self.verdict_of(canary, live), compare.MATCH)

    def test_an_unreadable_live_entry_outranks_no_data(self):
        payload = {
            "live": {"clusters_audited": {"total": 1}, "checks_covered": 0},
            "unreadable_live_runs": ["20260826T062200.000000Z"],
            "live_only": {}, "canary_only": {},
        }
        run = {"taskID": "t-1", "completionTime": "2026-08-26T06:21:00Z"}
        self.assertEqual(compare.verdict(run, payload), compare.UNREAD)

    def test_the_markdown_row_says_why_a_slot_is_no_data(self):
        table = compare.markdown([{"slot": "s", "task": "t", "outcome": "Succeeded", "verdict": compare.NO_DATA}])
        self.assertIn("covered no check", table)

    def test_a_run_with_no_task_is_not_compared_and_exits_one(self):
        self.schedule["status"]["recentRuns"].append(
            {"slotTime": "2026-08-26T06:20:00Z", "completionTime": "2026-08-26T06:21:00Z", "outcome": "Lost"}
        )
        code, out = self.main()
        self.assertEqual(code, compare.EXIT_SOME_UNREAD)
        self.assertEqual(compare.row(out[0]["run"], out[0]["comparison"])["verdict"], compare.NO_TASK)
        self.assertEqual(len(self.calls), 1)

    def test_run_kubectl_answers_a_timeout_and_a_missing_kubectl_as_failed_runs(self):
        for raised, said in (
            (subprocess.TimeoutExpired(["kubectl"], compare.KUBECTL_TIMEOUT_S), "timed out"),
            (FileNotFoundError(2, "No such file or directory", "kubectl"), "could not run"),
        ):
            with self.subTest(said=said), unittest.mock.patch.object(compare.subprocess, "run", side_effect=raised):
                done = compare.run_kubectl(["kubectl", "get", "x"])
                self.assertEqual(done.returncode, 1)
                self.assertIn(said, done.stderr)

    def test_a_failed_exec_is_unread_and_the_table_goes_on(self):
        self.add_run("t-26", "2026-08-26T06:20:00Z")
        self.add_run("t-27", "2026-08-27T06:20:00Z")

        def flaky(argv):
            if argv[5] == "get":
                return subprocess.CompletedProcess(argv, 0, json.dumps(self.schedule), "")
            return subprocess.CompletedProcess(argv, 1, "", "kubectl timed out after 120s")

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = compare.main(["--context", "ctx", "--json"], run=flaky)
        rows = [compare.row(i["run"], i["comparison"]) for i in json.loads(buffer.getvalue())]
        self.assertEqual(code, compare.EXIT_SOME_UNREAD)
        self.assertEqual([r["verdict"] for r in rows], [compare.UNREAD, compare.UNREAD])
        self.assertIn("timed out", rows[0]["error"])

    def test_repo_reaches_the_reader(self):
        self.write(CANARY, "20260826T062000.000000Z", envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True), task="t-26")
        self.write(LIVE, "20260826T062100.000000Z", envelope(LIVE, "2026-08-26T06:45:00+00:00", []))
        self.add_run("t-26", "2026-08-26T06:20:00Z")
        _, out = self.main("--repo", STORE_KEY)
        self.assertIn(["--repo", STORE_KEY], [self.calls[1][i : i + 2] for i in range(len(self.calls[1]))])
        self.assertEqual(out[0]["comparison"]["canary"]["repo"], STORE_KEY)

    def test_a_run_still_going_is_not_read(self):
        self.add_run("t-28", "2026-08-28T06:20:00Z", done=False)
        code, out = self.main()
        self.assertEqual(code, compare.EXIT_ALL_READ)
        self.assertIsNone(out[0]["comparison"])
        self.assertEqual(compare.row(out[0]["run"], None)["verdict"], "running")
        self.assertEqual(len(self.calls), 1)

    def test_an_unreadable_schedule_exits_two(self):
        def failing(argv):
            return subprocess.CompletedProcess(argv, 1, "", "NotFound")

        self.assertEqual(compare.main(["--context", "ctx"], run=failing), compare.EXIT_NO_SCHEDULE)

    def test_the_markdown_table_names_each_slot(self):
        self.write(CANARY, "20260826T062000.000000Z", envelope(CANARY, "2026-08-26T06:40:00+00:00", [], shadow=True), task="t-26")
        self.write(LIVE, "20260826T062100.000000Z", envelope(LIVE, "2026-08-26T06:45:00+00:00", [finding("m")]))
        self.add_run("t-26", "2026-08-26T06:20:00Z")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            compare.main(["--context", "ctx"], run=self.fake)
        table = buffer.getvalue()
        self.assertIn("| 2026-08-26T06:20:00Z | t-26 | Succeeded | differs | 0 | 1 |", table)


if __name__ == "__main__":
    unittest.main()
