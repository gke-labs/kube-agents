"""The presubmit's lease-time fixture scan, and where its result reaches the fan-out.

hack/ci-eval-pr.sh runs hack/fleet-fixture-state.py against the leased project
after it writes the fleet kubeconfigs (scan_lease_fixtures), maps the report
onto the matrix with kube_agents_bench.fixture_drift once STATE_DIR exists,
and run_one_unit records a marked case's repetitions as infrastructure before
it takes any other lock. What run_one_unit does with a mark is
test_ci_eval_ledger_mint.py's UnitNotRunTest; what the gate makes of the
record is bench/tests/test_fixture_drift.py's. Here: the scan never fails the
job and never leaves a stale or partial report behind, and the steps run in
the order that makes the mark mean something.
"""

import datetime
import json
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import unittest

from tests.testing.common import get_isolated_test_env

_CI_EVAL_PR = pathlib.Path(__file__).resolve().parents[1] / "hack" / "ci-eval-pr.sh"


def _text():
    return _CI_EVAL_PR.read_text(encoding="utf-8")


def _lift(pattern, what, flags=re.MULTILINE):
    match = re.search(pattern, _text(), flags)
    assert match, f"could not find {what} in hack/ci-eval-pr.sh"
    return match.group(0)


# A stand-in for hack/fleet-fixture-state.py under SCRIPT_DIR: it writes the
# report its --report names, records its arguments and whether a GitHub
# token reached its environment (never the token), then exits with SCAN_RC.
_SCAN_STUB = """\
import json, os, sys
args = sys.argv[1:]
report = args[args.index("--report") + 1]
with open(report, "w") as fh:
    json.dump({"schema_version": 1, "project": "p", "roles": {}, "summary": {}}, fh)
with open(os.environ["SCAN_ARGS"], "w") as fh:
    fh.write(" ".join(args) + " token=" + ("set" if os.environ.get("GH_TOKEN") else "unset"))
sys.exit(int(os.environ.get("SCAN_RC", "0")))
"""
# The note read's token: the grading token the preflight minted, in the
# calling shell's BENCH_GITHUB_TOKEN by the time the scan runs.
_NOTE_TOKEN = "ghs_grading_read"


class ScanLeaseFixturesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        hack = self.tmp / "hack"
        hack.mkdir()
        (hack / "fleet-fixture-state.py").write_text(_SCAN_STUB)
        self.report = self.tmp / "artifacts" / "fixture-state-lease.json"
        self.report.parent.mkdir()
        self.args = self.tmp / "args"
        self.published = self.tmp / "artifacts" / "fixture-state-published.json"
        scripts = self.tmp / "scripts"
        scripts.mkdir()
        # The pool verifier's wait, which the scan reads rather than copies.
        (scripts / "verify_ci_pool_project.py").write_text("FLEET_STATE_WAIT_SECONDS = 271\n")
        # The scan asks kube_agents_bench whether a drift is sustained.
        (self.tmp / "bench").symlink_to(_CI_EVAL_PR.parents[1] / "bench", target_is_directory=True)

    def _scan(self, rc="0", fleet_dir="set", stale=False, gcloud_ok=True, published_doc="published-doc", token=_NOTE_TOKEN, key_file="/etc/ledger-app-key/key.pem", forge_kind="github"):
        if stale:
            self.report.write_text('{"stale": true}')
        script = "\n".join(
            [
                "set -euo pipefail",
                _lift(r"^readonly EVAL_LEASE_FIXTURE_SCAN_TIMEOUT_SECONDS=.*$", "EVAL_LEASE_FIXTURE_SCAN_TIMEOUT_SECONDS"),
                _lift(r"^readonly EVAL_FIXTURE_STATE_PUBLISHED=.*$", "EVAL_FIXTURE_STATE_PUBLISHED"),
                f"gcloud() {{ {'printf %s ' + shlex.quote(published_doc) if gcloud_ok else 'return 1'}; }}",
                _lift(r"^scan_lease_fixtures\(\) \{.*?^\}", "scan_lease_fixtures", re.DOTALL | re.MULTILINE),
                'scan_lease_fixtures "${REPORT}" "${PUBLISHED}"',
                'if [ -n "${GH_TOKEN:-}" ]; then echo "gh-token-after=set"; else echo "gh-token-after=unset"; fi',
                'echo "survived"',
            ]
        )
        env = get_isolated_test_env(
            overrides={
                "SCRIPT_DIR": str(self.tmp / "hack"),
                "PROJECT_ID": "kube-agents-evals-7",
                "REPORT": str(self.report),
                "PUBLISHED": str(self.published),
                "SCAN_ARGS": str(self.args),
                "SCAN_RC": rc,
                "BENCH_FLEET_KUBECONFIG_DIR": str(self.tmp / "fleet") if fleet_dir == "set" else "",
                "BENCH_GITHUB_TOKEN": token,
                "EVAL_LEDGER_APP_KEY_FILE": key_file,
                "EVAL_FORGE_KIND": forge_kind,
            }
        )
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("survived", proc.stdout, "the scan never stops the job")
        return proc

    def _sustained_doc(self):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        return json.dumps({"scanned_at": now, "projects": {"kube-agents-evals-7": {"roles": {"version-laggard": {"state": "drifted"}}}},
                           "previous": {"drifted": {"kube-agents-evals-7": ["version-laggard"]}}})

    def test_a_scan_that_ran_keeps_its_report(self):
        doc = self._sustained_doc()
        self._scan(published_doc=doc)
        self.assertEqual(1, json.loads(self.report.read_text())["schema_version"])
        args = self.args.read_text()
        self.assertIn("--wait 271", args, "a sustained drift waits the verifier's convergence wait, read out of its file")
        self.assertEqual(doc, self.published.read_text())
        self.assertIn(f"--dir {self.tmp / 'fleet'}", args)
        self.assertIn("--project kube-agents-evals-7", args)

    def test_no_sustained_drift_reads_once_without_waiting(self):
        # Nothing can be excused, so the five-minute wait would buy nothing.
        self._scan()
        self.assertIn("--wait 0", self.args.read_text())

    def test_an_unreadable_published_scan_leaves_no_copy(self):
        self._scan(gcloud_ok=False)
        self.assertFalse(self.published.exists(), "no copy means the mapping excuses nothing")

    def test_no_wait_to_read_skips_the_scan(self):
        (self.tmp / "scripts" / "verify_ci_pool_project.py").write_text("# moved\n")
        proc = self._scan()
        self.assertFalse(self.args.exists())
        self.assertFalse(self.report.exists())
        self.assertIn("every case is graded as usual", proc.stderr)

    def test_a_failed_scan_leaves_no_report_and_says_cases_grade_as_usual(self):
        proc = self._scan(rc="1")
        self.assertFalse(self.report.exists(), "a partial report must not mark cases")
        self.assertIn("every case is graded as usual", proc.stderr)

    def test_a_timed_out_scan_leaves_no_report(self):
        self._scan(rc="124")
        self.assertFalse(self.report.exists())

    def test_no_fleet_directory_skips_the_scan_and_any_old_report(self):
        proc = self._scan(fleet_dir="", stale=True)
        self.assertFalse(self.report.exists(), "a report from an earlier run must not be read as this lease's")
        self.assertFalse(self.args.exists(), "the scan did not run")
        self.assertIn("every case is graded as usual", proc.stderr)

    # --- The declared-intent note's read (#5827) ---------------------------

    def test_the_scan_reads_the_note_with_the_grading_token_in_its_own_environment(self):
        # The presubmit and the nightly run this: the grading token the
        # preflight minted (contents: read among its reads) reaches the scan
        # as GH_TOKEN, the name its reader takes it by, inside the subshell
        # alone; the calling shell's GH_TOKEN stays as it was.
        proc = self._scan()
        args = self.args.read_text()
        self.assertIn("token=set", args)
        self.assertNotIn(_NOTE_TOKEN, args, "the token never reaches argv")
        self.assertNotIn(_NOTE_TOKEN, proc.stdout + proc.stderr, "the token is never printed")
        self.assertIn("gh-token-after=unset", proc.stdout, "the export stays in the subshell")

    def test_without_a_grading_token_the_scan_runs_without_one_and_says_so(self):
        # No App key (the mounted PAT stands for grading, with a reach the
        # scan does not assume), the gitlab kind, or a preflight that left
        # none: the cluster fixtures are still scanned, the note is not.
        for kwargs in ({"key_file": ""}, {"forge_kind": "gitlab"}, {"token": ""}):
            with self.subTest(**kwargs):
                self.args.unlink(missing_ok=True)
                proc = self._scan(**kwargs)
                self.assertIn("token=unset", self.args.read_text())
                self.assertIn("declared-intent note is not asserted this lease", proc.stderr)
                self.assertEqual(1, json.loads(self.report.read_text())["schema_version"])


# A stand-in for hack/fleet_reconcile.py under SCRIPT_DIR: fleet_tree names
# one fixed tree and records the rev it was asked for.
_RECONCILE_STUB = """\
import os
def fleet_tree(rev):
    with open(os.environ["TREE_REV"], "w") as fh:
        fh.write(rev)
    return "a" * 64
"""
_LEASED = "kube-agents-evals-7"


class StampLeaseFleetTest(unittest.TestCase):
    """stamp_lease_fleet reads the leased project's applied.json and writes the
    stamp bench-gate reads (kube_agents_bench.fleet_stamp), never failing the job."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        hack = self.tmp / "hack"
        hack.mkdir()
        (hack / "fleet_reconcile.py").write_text(_RECONCILE_STUB)
        (self.tmp / "bench").symlink_to(_CI_EVAL_PR.parents[1] / "bench", target_is_directory=True)
        self.applied = self.tmp / "artifacts" / "fleet-applied-lease.json"
        self.stamp = self.tmp / "artifacts" / "fleet-tree-lease.json"
        self.applied.parent.mkdir()
        self.object_name = self.tmp / "object"
        self.rev = self.tmp / "rev"

    def _stamp(self, marker, grader_dir="", base_sha=""):
        gcloud = (
            f'gcloud() {{ printf %s "$3" > {shlex.quote(str(self.object_name))}; printf %s {shlex.quote(marker)}; }}'
            if marker is not None
            else "gcloud() { return 1; }"
        )
        script = "\n".join(
            [
                "set -euo pipefail",
                _lift(r"^readonly EVAL_LEASE_FLEET_APPLIED_SUFFIX=.*$", "EVAL_LEASE_FLEET_APPLIED_SUFFIX"),
                _lift(r"^readonly EVAL_LEASE_FLEET_READ_TIMEOUT_SECONDS=.*$", "EVAL_LEASE_FLEET_READ_TIMEOUT_SECONDS"),
                gcloud,
                # The bound runs the stubbed gcloud, as the real timeout runs the real one.
                'timeout() { shift; "$@"; }',
                _lift(r"^stamp_lease_fleet\(\) \{.*?^\}", "stamp_lease_fleet", re.DOTALL | re.MULTILINE),
                'stamp_lease_fleet "${APPLIED}" "${STAMP}"',
                'echo "exported=${EVAL_LEASE_FLEET_FILE}"',
                'echo "survived"',
            ]
        )
        env = get_isolated_test_env(
            overrides={
                "SCRIPT_DIR": str(self.tmp / "hack"),
                "PROJECT_ID": _LEASED,
                "APPLIED": str(self.applied),
                "STAMP": str(self.stamp),
                "TREE_REV": str(self.rev),
                "GRADER_BENCH_DIR": grader_dir,
                "PULL_BASE_SHA": base_sha,
            }
        )
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("survived", proc.stdout, "the stamp never stops the job")
        self.assertIn(f"exported={self.stamp}", proc.stdout, "bench-gate is pointed at the stamp whatever happened")
        return proc

    def test_a_marker_on_the_graded_tree_is_stamped_and_logged(self):
        marker = json.dumps({"schema_version": 1, "project": _LEASED, "commit": "c" * 40, "fleet_tree": "a" * 64,
                             "finished_at": "2026-11-11T05:05:00Z", "build": "2120329482173681664"})
        proc = self._stamp(marker)
        self.assertEqual(f"gs://{_LEASED}-tf-state/seeded-fleet/applied.json", self.object_name.read_text())
        self.assertEqual(marker, self.applied.read_text(), "the marker is kept as an artifact")
        stamp = json.loads(self.stamp.read_text())
        self.assertEqual(("applied.json", "a" * 64, True), (stamp["source"], stamp["fleet_tree"], stamp["matches_graded"]))
        self.assertEqual("HEAD", self.rev.read_text(), "outside a pinned grader the run grades against HEAD")
        self.assertIn(f"Leased project {_LEASED}: fleet tree aaaaaaaaaaaa", proc.stdout)

    def test_a_pinned_grader_compares_against_the_base_commit(self):
        marker = json.dumps({"schema_version": 1, "project": _LEASED, "commit": "c" * 40, "fleet_tree": "b" * 64})
        self._stamp(marker, grader_dir=str(self.tmp / "bench"), base_sha="d" * 40)
        self.assertEqual("d" * 40, self.rev.read_text())
        self.assertIs(False, json.loads(self.stamp.read_text())["matches_graded"])

    def test_an_unreadable_marker_is_an_unknown_stamp(self):
        proc = self._stamp(None)
        self.assertFalse(self.applied.exists(), "no partial copy is left behind")
        stamp = json.loads(self.stamp.read_text())
        self.assertEqual("unknown", stamp["source"])
        self.assertIn("fleet tree unknown", proc.stdout)

    def test_the_marker_location_and_schema_are_the_reconcilers(self):
        # Copies of hack/fleet_reconcile.py's constants: a moved or re-versioned
        # marker would otherwise turn every stamp `unknown` with every suite green.
        hack = str(_CI_EVAL_PR.parent)
        sys.path.insert(0, hack)
        self.addCleanup(sys.path.remove, hack)
        import fleet_reconcile

        stamp_module = (_CI_EVAL_PR.parents[1] / "bench" / "kube_agents_bench" / "fleet_stamp.py").read_text(encoding="utf-8")
        stamp_version = int(re.search(r"^APPLIED_SCHEMA_VERSION = ([0-9]+)$", stamp_module, re.M).group(1))
        suffix = re.search(r'^readonly EVAL_LEASE_FLEET_APPLIED_SUFFIX="(.*)"$', _text(), re.M).group(1)
        self.assertEqual(fleet_reconcile.APPLIED_OBJECT_TEMPLATE.format(project=_LEASED), f"gs://{_LEASED}{suffix}")
        self.assertEqual(fleet_reconcile.APPLIED_SCHEMA_VERSION, stamp_version)

    def test_a_stamp_that_cannot_be_written_warns_and_goes_on(self):
        proc = self._stamp("{}", grader_dir=str(self.tmp / "no-bench"))
        self.assertFalse(self.stamp.exists())
        self.assertIn("could not be stamped", proc.stderr)


class MatchStepTest(unittest.TestCase):
    """The top-level step that hands the matrix to kube_agents_bench.fixture_drift,
    lifted out of the script with `uv` and `git` stubbed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        (self.tmp / "state").mkdir()
        self.calls = self.tmp / "uv-args"

    def _step(self, pull_number="", base_sha="", git_ok=True, uv_ok=True, job_type="periodic"):
        script = "\n".join(
            [
                "set -euo pipefail",
                _lift(r"^readonly EVAL_FIXTURE_DRIFT_DIR=.*$", "EVAL_FIXTURE_DRIFT_DIR"),
                _lift(r"^readonly EVAL_FIXTURE_DRIFT_CHANGED_FILES=.*$", "EVAL_FIXTURE_DRIFT_CHANGED_FILES"),
                f'git() {{ {"printf \'bench/tasks/x/task.yaml\\n\'" if git_ok else "return 128"}; }}',
                f'uv() {{ printf "%s\\n" "$*" > "${{UV_ARGS}}"; touch "${{FIXTURE_DRIFT_DIR}}/marked-case"; {"return 0" if uv_ok else "return 1"}; }}',
                "TASKS=(./tasks/a/task.yaml ./tasks/b/task.yaml)",
                _lift(r"^FIXTURE_DRIFT_DIR=.*?^fi\n(?=\n)", "the fixture-drift match step", re.S | re.M),
                'ls "${FIXTURE_DRIFT_DIR}"',
            ]
        )
        env = get_isolated_test_env(
            overrides={
                "STATE_DIR": str(self.tmp / "state"),
                "BENCH_DIR": str(self.tmp),
                "SCRIPT_DIR": str(self.tmp / "hack"),
                "EVAL_LEASE_FIXTURE_REPORT_PATH": str(self.tmp / "report.json"),
                "UV_ARGS": str(self.calls),
                "PULL_NUMBER": pull_number,
                "PULL_BASE_SHA": base_sha,
                "JOB_TYPE": job_type,
            }
        )
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        return proc

    def test_a_periodic_maps_without_a_change_list(self):
        proc = self._step()
        args = self.calls.read_text()
        self.assertIn("kube_agents_bench.fixture_drift", args)
        self.assertNotIn("--changed-files", args)
        self.assertIn("./tasks/a/task.yaml ./tasks/b/task.yaml", args)
        self.assertIn("marked-case", proc.stdout)

    def test_a_tide_batch_hands_over_the_files_its_pulls_change(self):
        # A batch carries PULL_BASE_SHA and JOB_TYPE=batch and no PULL_NUMBER;
        # its pulls are the change under test as much as a presubmit's one.
        self._step(base_sha="abc123", job_type="batch")
        self.assertIn("--changed-files", self.calls.read_text())

    def test_a_tide_batch_with_no_change_list_excuses_nothing(self):
        for base, git_ok in (("", True), ("abc123", False)):
            with self.subTest(base=base, git_ok=git_ok):
                self.calls.unlink(missing_ok=True)
                proc = self._step(base_sha=base, git_ok=git_ok, job_type="batch")
                self.assertFalse(self.calls.exists(), "the mapping did not run")
                self.assertIn("every case is graded as usual", proc.stderr)

    def test_a_pull_request_hands_over_the_files_it_changes(self):
        self._step(pull_number="3990", base_sha="abc123")
        args = self.calls.read_text()
        self.assertIn("--changed-files", args)
        changed = self.tmp / "state" / "fixture-drift-changed-files.txt"
        self.assertEqual("bench/tasks/x/task.yaml\n", changed.read_text())

    def test_a_pull_request_with_no_change_list_excuses_nothing(self):
        for base, git_ok in (("", True), ("abc123", False)):
            with self.subTest(base=base, git_ok=git_ok):
                self.calls.unlink(missing_ok=True)
                proc = self._step(pull_number="3990", base_sha=base, git_ok=git_ok)
                self.assertFalse(self.calls.exists(), "the mapping did not run")
                self.assertIn("every case is graded as usual", proc.stderr)

    def test_a_mapping_that_fails_leaves_no_mark(self):
        proc = self._step(uv_ok=False)
        self.assertNotIn("marked-case", proc.stdout)
        self.assertIn("every case is graded as usual", proc.stderr)


class FleetAgeStepTest(unittest.TestCase):
    """The fleet's createTime list (read_lease_fleet_created) and the step that
    hands it to kube_agents_bench.fixture_age, lifted with gcloud and uv stubbed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        (self.tmp / "state" / "fixture-drift").mkdir(parents=True)
        self.out = self.tmp / "fleet-created.txt"
        self.calls = self.tmp / "uv-args"

    def _run(self, *lines, **overrides):
        script = "\n".join(["set -euo pipefail", *lines])
        env = get_isolated_test_env(overrides={"PROJECT_ID": _LEASED, "OUT": str(self.out), **overrides})
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        return proc

    def _read(self, gcloud):
        return self._run(
            _lift(r"^readonly EVAL_LEASE_FLEET_READ_TIMEOUT_SECONDS=.*$", "EVAL_LEASE_FLEET_READ_TIMEOUT_SECONDS"),
            _lift(r"^readonly EVAL_SEEDED_FLEET_FILTER=.*$", "EVAL_SEEDED_FLEET_FILTER"),
            gcloud,
            'timeout() { shift; "$@"; }',
            _lift(r"^read_lease_fleet_created\(\) \{.*?^\}", "read_lease_fleet_created", re.DOTALL | re.MULTILINE),
            'read_lease_fleet_created "${OUT}"',
        )

    def test_the_seeded_clusters_create_times_are_listed_on_the_leased_project(self):
        self._read('gcloud() { printf "%s\\n" "$*" > "${OUT}.args"; printf "2026-10-09T17:48:12+00:00\\n"; }')
        self.assertEqual("2026-10-09T17:48:12+00:00\n", self.out.read_text())
        args = (self.tmp / "fleet-created.txt.args").read_text()
        self.assertIn(f"--project {_LEASED}", args)
        self.assertIn("resourceLabels.managed-by=kube-agents-seeded-fleet", args)
        self.assertIn("value(createTime)", args)

    def test_a_failed_list_leaves_no_file_and_never_fails_the_job(self):
        proc = self._read('gcloud() { printf "partial"; return 1; }')
        self.assertFalse(self.out.exists())
        self.assertIn("no case is excused for a fixture's age gate", proc.stderr)

    def _step(self, uv_ok=True, match="true"):
        return self._run(
            _lift(r"^readonly EVAL_FLEET_FIXTURE_CATALOG=.*$", "EVAL_FLEET_FIXTURE_CATALOG"),
            f'uv() {{ printf "%s\\n" "$*" > "${{UV_ARGS}}"; {"return 0" if uv_ok else "return 1"}; }}',
            "TASKS=(./tasks/a/task.yaml)",
            'FIXTURE_DRIFT_DIR="${STATE_DIR}/fixture-drift"',
            f'FIXTURE_DRIFT_MATCH="{match}"',
            "FIXTURE_DRIFT_ARGS=(--changed-files /tmp/changed)",
            _lift(r"^# The cases on a fixture the leased fleet is too young to show.*?^fi\n", "the fixture-age step", re.S | re.M),
            STATE_DIR=str(self.tmp / "state"),
            BENCH_DIR=str(self.tmp),
            SCRIPT_DIR=str(self.tmp / "hack"),
            EVAL_LEASE_FLEET_CREATED_PATH=str(self.out),
            UV_ARGS=str(self.calls),
        )

    def test_the_step_hands_over_the_clock_the_catalogue_and_the_change_list(self):
        self._step()
        args = self.calls.read_text()
        self.assertIn("kube_agents_bench.fixture_age", args)
        self.assertIn(f"--fleet-created {self.out}", args)
        self.assertIn("docs/designs/fleet-fixtures.yaml", args)
        self.assertIn(f"--project {_LEASED}", args)
        self.assertIn("--changed-files /tmp/changed", args)

    def test_a_run_whose_change_list_cannot_be_read_does_not_map(self):
        self._step(match="")
        self.assertFalse(self.calls.exists())

    def test_a_mapping_that_fails_only_warns(self):
        proc = self._step(uv_ok=False)
        self.assertIn("no case is excused for a fixture's age gate", proc.stderr)

    def test_the_clock_is_read_before_the_mapping(self):
        text = _text()
        read = text.index('read_lease_fleet_created "${EVAL_LEASE_FLEET_CREATED_PATH}"')
        mapping = text.index("uv run python -m kube_agents_bench.fixture_age")
        self.assertLess(text.index("uv run python -m kube_agents_bench.fixture_drift"), mapping)
        self.assertLess(read, mapping)
        self.assertLess(mapping, text.index('launch_units "${UNIT_QUEUE}"'))


class OrderTest(unittest.TestCase):
    """The mark is computed from this lease's scan, before the fan-out, and
    read before a unit takes anything it would hold while running."""

    def test_the_scan_follows_the_fleet_kubeconfigs_and_precedes_the_mapping(self):
        text = _text()
        kubeconfigs = text.index("write_fleet_kubeconfigs || {")
        scan = text.index('scan_lease_fixtures "${EVAL_LEASE_FIXTURE_REPORT_PATH}"')
        state = text.index('STATE_DIR="$(mktemp -d)"')
        mapping = text.index("uv run python -m kube_agents_bench.fixture_drift")
        fan_out = text.index('launch_units "${UNIT_QUEUE}"')
        self.assertLess(kubeconfigs, scan)
        self.assertLess(scan, state)
        self.assertLess(state, mapping)
        self.assertLess(mapping, fan_out)

    def test_the_fleet_stamp_follows_the_scan_and_precedes_the_fan_out(self):
        text = _text()
        scan = text.index('scan_lease_fixtures "${EVAL_LEASE_FIXTURE_REPORT_PATH}"')
        stamp = text.index('stamp_lease_fleet "${EVAL_LEASE_FLEET_APPLIED_PATH}"')
        self.assertLess(scan, stamp)
        self.assertLess(stamp, text.index('launch_units "${UNIT_QUEUE}"'))

    def test_the_scan_runs_once_the_preflight_has_minted_the_grading_token(self):
        # The note read uses the grading token the preflight mints, far below
        # the fleet kubeconfigs, so the scan's call site sits after that mint.
        text = _text()
        scan = text.index('scan_lease_fixtures "${EVAL_LEASE_FIXTURE_REPORT_PATH}"')
        self.assertLess(text.index('mint_ledger_token "preflight"'), scan)
        self.assertIn('"contents":"read"', _lift(r"^LEDGER_GRADING_MINT_BODY=.*$", "LEDGER_GRADING_MINT_BODY"), "the note read rides on the grading token's contents: read")

    def test_the_verifiers_wait_is_still_where_the_scan_reads_it(self):
        verifier = _CI_EVAL_PR.parents[1] / "scripts" / "verify_ci_pool_project.py"
        self.assertRegex(verifier.read_text(encoding="utf-8"), re.compile(r"^FLEET_STATE_WAIT_SECONDS = [0-9]+$", re.M))

    def test_the_published_scans_max_age_matches_health_pys(self):
        # fixture_drift.PUBLISHED_MAX_AGE mirrors health.FIXTURE_STATE_MAX_AGE
        # (the bench module cannot import the health bot); keep them together.
        root = _CI_EVAL_PR.parents[1]
        health = (root / "scripts" / "eval_dashboard" / "health.py").read_text(encoding="utf-8")
        bench = (root / "bench" / "kube_agents_bench" / "fixture_drift.py").read_text(encoding="utf-8")
        hours = re.compile(r"= timedelta\(hours=([0-9]+)\)")
        self.assertEqual(hours.search(health[health.index("FIXTURE_STATE_MAX_AGE = "):]).group(1), hours.search(bench[bench.index("PUBLISHED_MAX_AGE = "):]).group(1))

    def test_run_one_unit_reads_the_mark_before_the_stream_locks_and_the_launch(self):
        unit = _lift(r"^run_one_unit\(\) \{.*?^\}", "run_one_unit", re.DOTALL | re.MULTILINE)
        mark = unit.index('[ -s "${drift_file}" ]')
        self.assertLess(unit.index('lock_acquire "${STATE_DIR}/lock-task-${name}"'), mark)
        self.assertLess(mark, unit.index('lock_acquire "${STATE_DIR}/lock-stream-${s}"'))
        self.assertLess(mark, unit.index("wait_platform_runs"))


if __name__ == "__main__":
    unittest.main()
