"""The per-repetition forge rate-limit extract (#8277).

hack/ci-env.sh's extract_rep_forge_rate_limits writes into one repetition's
run directory the credential proxy's own record of the forge refusing the
GitHub App installation on its rate limit inside that repetition's window, and
nothing else from the broker's log. run_one_unit in hack/ci-eval-pr.sh calls
it as each repetition with a run directory finishes, before the grading pass
can see it. The function
runs here as lifted from the shipped file, under bash, against a stand-in
kubectl.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _lift_shell import lift_function  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_ENV = _ROOT / "hack" / "ci-env.sh"
_CI_EVAL = _ROOT / "hack" / "ci-eval-pr.sh"
_WAIT_SECONDS = 30
# 2026-12-04T20:37:00Z and 20:38:00Z, in milliseconds.
_START_MS = 1796416620000
_END_MS = 1796416680000
_MARKER = "API rate limit exceeded for installation"
# A stand-in kubectl: appends its argv to FAKE_KUBECTL_CALLS, prints
# FAKE_KUBECTL_LOGS and exits FAKE_KUBECTL_EXIT.
_FAKE_KUBECTL = textwrap.dedent("""\
    #!/usr/bin/env bash
    printf '%s\\n' "$*" >> "${FAKE_KUBECTL_CALLS}"
    [ -z "${FAKE_KUBECTL_LOGS:-}" ] || cat "${FAKE_KUBECTL_LOGS}"
    exit "${FAKE_KUBECTL_EXIT:-0}"
""")


def _refusal(stamp, repo="kube-agents-evals-43-infra", detail="installation-detail", action="credential refresh",
             logger="credential-proxy", severity="WARNING"):
    message = (f"github {action} exited 1: [x] [SRE-AUTH] Requesting scoped installation token from Minty "
               f"for organization gke-agentic (repositories: ['{repo}'], scope: platform-agent-scope)...\n"
               f"[x] FATAL: {detail}: error validating token: HTTP 403: {_MARKER}")
    return json.dumps({"severity": severity, "timestamp": stamp, "logger": logger, "message": message})


def _profile_write(stamp, task="t_0123456789ab"):
    """The broker's line for a profile task's write through version control
    (JsonLineFormatter and _log_profile_write in credential_proxy.py)."""
    record = {"verb": "proposal-create", "task": task, "jti": "c0ffee", "repository": "evals-a", "number": 7,
              "url": "https://github.com/gke-agentic/evals-a/pull/7"}
    message = "profile vcs write " + " ".join(f"{key}={value}" for key, value in record.items())
    return json.dumps({"severity": "INFO", "timestamp": stamp, "logger": "credential-proxy", "message": message,
                       "event_type": "profile_vcs_write", **record}, separators=(",", ":"))


# A broker line from before the window, so the read covers its start.
_EARLY = json.dumps({"severity": "INFO", "timestamp": "2026-12-04T20:35:00.000Z", "logger": "credential-proxy",
                     "message": "listening"})


def _lifted():
    text = _CI_ENV.read_text()
    consts = re.findall(r"^readonly CREDENTIAL_PROXY_[A-Z_]*=.*$", text, re.MULTILINE)
    # The extract hands its read to the job's event-line artifact as well.
    return "\n".join(consts) + "\n" + "".join(
        lift_function(name, text, _CI_ENV) for name in ("keep_credential_proxy_event_lines", "extract_rep_forge_rate_limits"))


class ExtractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        kubectl = bindir / "kubectl"
        kubectl.write_text(_FAKE_KUBECTL)
        kubectl.chmod(0o755)
        self.bindir = bindir
        self.calls = self.tmp / "calls"
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir()
        self.out = self.run_dir / "credential-proxy-rate-limits.json"
        self.artifacts = self.tmp / "artifacts"
        self.event_lines = self.artifacts / "credential-proxy-event-lines.jsonl"

    def _run(self, lines=None, exit_code=0, start=_START_MS, end=_END_MS, run_dir=None, **env):
        logs = self.tmp / "logs"
        logs.write_text("".join(line + "\n" for line in (lines or [])))
        script = "set -euo pipefail\n" + _lifted() + 'extract_rep_forge_rate_limits "$@"\necho "rc=$?"\n'
        environ = {"PATH": f"{self.bindir}:/usr/bin:/bin", "FAKE_KUBECTL_CALLS": str(self.calls),
                   "FAKE_KUBECTL_LOGS": str(logs), "FAKE_KUBECTL_EXIT": str(exit_code),
                   "ARTIFACTS": str(self.artifacts), **env}
        proc = subprocess.run([shutil.which("bash"), "-c", script, "extract",
                               str(self.run_dir if run_dir is None else run_dir), str(start), str(end)],
                              env=environ, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=_WAIT_SECONDS)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("rc=0", proc.stdout)
        return proc

    def _record(self):
        return json.loads(self.out.read_text())

    def test_only_refusals_inside_the_window_are_kept(self):
        self._run([_refusal("2026-12-04T20:36:59.999Z"), _refusal("2026-12-04T20:37:00.000Z", repo="evals-a"),
                   _refusal("2026-12-04T20:37:34.109Z", repo="evals-b"), _refusal("2026-12-04T20:38:00.001Z")])
        record = self._record()
        self.assertEqual(record["version"], 1)
        self.assertTrue(record["collected"])
        self.assertEqual(record["window_ms"], [_START_MS, _END_MS])
        self.assertEqual(record["refusals"], [
            {"timestamp": "2026-12-04T20:37:00.000Z", "action": "credential refresh", "repositories": ["evals-a"]},
            {"timestamp": "2026-12-04T20:37:34.109Z", "action": "credential refresh", "repositories": ["evals-b"]},
        ])
        self.assertFalse(record["truncated"])
        self.assertFalse(record["log_truncated"])

    def test_each_extract_says_in_one_line_that_it_ran_and_nothing_more(self):
        proc = self._run([_EARLY, _refusal("2026-12-04T20:37:10.000Z", detail="SENTINEL-DETAIL")])
        self.assertEqual(proc.stdout.splitlines()[0],
                         "credential-proxy rate-limit extract: collected=true refusals=1 covered=true")
        self.assertNotIn("SENTINEL-DETAIL", proc.stdout)
        proc = self._run([], exit_code=1)
        self.assertIn("collected=false refusals=0 covered=false", proc.stdout)

    def test_every_helper_mint_counts_and_names_its_action(self):
        self._run([_refusal("2026-12-04T20:37:10.000Z", action="write credential mint"),
                   _refusal("2026-12-04T20:37:11.000Z", action="read-only credential mint")])
        self.assertEqual([r["action"] for r in self._record()["refusals"]],
                         ["write credential mint", "read-only credential mint"])

    def test_a_marker_echoed_in_another_line_does_not_count(self):
        echoed = json.dumps({"severity": "WARNING", "timestamp": "2026-12-04T20:37:10.000Z", "logger": "credential-proxy",
                             "message": "command gh verb=api: github credential refresh exited 1: " + _MARKER})
        self._run([echoed, _refusal("2026-12-04T20:37:11.000Z", logger="other"),
                   _refusal("2026-12-04T20:37:12.000Z", severity="INFO")])
        self.assertEqual(self._record()["refusals"], [])

    def test_coverage_says_whether_the_log_reaches_back_past_the_window(self):
        self._run([_EARLY, _refusal("2026-12-04T20:37:10.000Z")])
        self.assertTrue(self._record()["covered"])
        self._run([_refusal("2026-12-04T20:37:10.000Z")])
        self.assertFalse(self._record()["covered"])
        self._run([])
        self.assertFalse(self._record()["covered"])

    def test_a_timeout_stops_later_reads_when_the_caller_names_the_marker(self):
        skip = self.tmp / "unreachable"
        self._run([_refusal("2026-12-04T20:37:10.000Z")], exit_code=124, CREDENTIAL_PROXY_RATE_LIMIT_SKIP_FILE=str(skip))
        self.assertTrue(skip.exists())
        self.assertFalse(self._record()["collected"])
        self.calls.unlink()
        self._run([_refusal("2026-12-04T20:37:10.000Z")], CREDENTIAL_PROXY_RATE_LIMIT_SKIP_FILE=str(skip))
        self.assertFalse(self.calls.exists())
        self.assertFalse(self._record()["collected"])

    def test_another_failure_does_not_stop_later_reads(self):
        skip = self.tmp / "unreachable"
        self._run([], exit_code=1, CREDENTIAL_PROXY_RATE_LIMIT_SKIP_FILE=str(skip))
        self.assertFalse(skip.exists())

    def test_a_stale_file_is_removed_and_a_link_is_never_written_through(self):
        target = self.tmp / "elsewhere"
        target.write_text("untouched")
        self.out.symlink_to(target)
        self._run([_refusal("2026-12-04T20:37:10.000Z")])
        self.assertEqual(target.read_text(), "untouched")
        self.assertFalse(self.out.is_symlink())
        self.assertTrue(self._record()["collected"])

    def test_a_filter_that_fails_leaves_no_file_and_says_so_on_stderr(self):
        self.out.write_text("stale")
        broken = self.tmp / "broken"
        broken.mkdir()
        python = broken / "python3"
        python.write_text("#!/bin/sh\nexit 1\n")
        python.chmod(0o755)
        proc = self._run([_refusal("2026-12-04T20:37:10.000Z")], PATH=f"{broken}:{self.bindir}:/usr/bin:/bin")
        self.assertFalse(self.out.exists())
        self.assertFalse((self.run_dir / (self.out.name + ".tmp")).exists())
        self.assertNotIn("note:", proc.stdout)
        self.assertIn("note: no credential-proxy rate-limit extract", proc.stderr)

    def test_no_message_text_or_other_lines_reach_the_file(self):
        other = json.dumps({"severity": "INFO", "timestamp": "2026-12-04T20:37:10.000Z", "logger": "credential-proxy",
                            "message": "admitted gh api call for token-holder"})
        self._run([other, _refusal("2026-12-04T20:37:20.000Z", detail="SENTINEL-DETAIL"), "not json " + _MARKER])
        text = self.out.read_text()
        for leaked in ("SENTINEL-DETAIL", "token-holder", "Minty", "gke-agentic", "SRE-AUTH", _MARKER):
            self.assertNotIn(leaked, text)
        self.assertEqual(len(self._record()["refusals"]), 1)

    def test_the_marker_outside_the_message_does_not_count(self):
        line = json.dumps({"severity": "WARNING", "timestamp": "2026-12-04T20:37:10.000Z",
                           "logger": _MARKER, "message": "something else"})
        self._run([line, json.dumps({"timestamp": 5, "message": _MARKER}),
                   json.dumps({"timestamp": "2026-12-04T20:37:10", "message": _MARKER})])
        self.assertEqual(self._record()["refusals"], [])

    def test_a_window_without_refusals_is_collected_and_empty(self):
        self._run([])
        record = self._record()
        self.assertTrue(record["collected"])
        self.assertEqual(record["refusals"], [])

    def test_a_failed_read_is_not_collected_and_says_only_the_status(self):
        self._run([_refusal("2026-12-04T20:37:20.000Z")], exit_code=1)
        record = self._record()
        self.assertFalse(record["collected"])
        self.assertEqual(record["kubectl_exit"], 1)
        self.assertNotIn("refusals", record)

    def test_the_read_is_pinned_to_the_broker_the_context_and_the_window_start(self):
        self._run([], AGENT_CLUSTER_CONTEXT="gke_p_r_c", TARGET_NAMESPACE="ns-x")
        argv = self.calls.read_text().split()
        self.assertEqual(argv[:4], ["--context", "gke_p_r_c", "logs", "deployment/platform-agent-credential-proxy"])
        self.assertTrue(any(a.startswith("--limit-bytes=") for a in argv))
        self.assertIn("envoy-credential-proxy", argv)
        self.assertIn("ns-x", argv)
        # Five minutes before the window, so coverage can be told.
        self.assertIn("--since-time=2026-12-04T20:32:00Z", argv)
        self.assertTrue(any(a.startswith("--request-timeout=") for a in argv))

    def test_entries_are_capped(self):
        text = _CI_ENV.read_text()
        cap = int(re.search(r"^readonly CREDENTIAL_PROXY_RATE_LIMIT_MAX=(\d+)$", text, re.M).group(1))
        self._run([_refusal("2026-12-04T20:37:20.000Z")] * (cap + 5))
        record = self._record()
        self.assertEqual(len(record["refusals"]), cap)
        self.assertTrue(record["truncated"])

    def test_nothing_is_read_or_written_without_a_usable_window(self):
        for start, end in ((0, _END_MS), (_START_MS, _START_MS), (_END_MS, _START_MS), ("x", _END_MS)):
            with self.subTest(start=start, end=end):
                self._run([_refusal("2026-12-04T20:37:20.000Z")], start=start, end=end)
                self.assertFalse(self.out.exists())
                self.assertFalse(self.calls.exists())

    def test_nothing_is_read_without_a_run_directory(self):
        self._run([_refusal("2026-12-04T20:37:20.000Z")], run_dir=self.tmp / "missing")
        self.assertFalse(self.calls.exists())

    def test_the_read_feeds_the_event_line_artifact_whole_and_outside_the_run_directory(self):
        """The kept event's lines go to the job's artifact as the broker wrote
        them, whatever the window, and never into the repetition's own file."""
        before = _profile_write("2026-12-04T20:33:10.000Z", task="t_before_the_window")
        inside = _profile_write("2026-12-04T20:37:10.000Z", task="t_inside_the_window")
        proc = self._run([_EARLY, before, inside, _refusal("2026-12-04T20:37:20.000Z")])
        self.assertEqual(self.event_lines.read_text().splitlines(), [before, inside])
        self.assertEqual(proc.stdout.splitlines()[:2],
                         ["credential-proxy rate-limit extract: collected=true refusals=1 covered=true",
                          "credential-proxy event lines: added=2 left_out_of_this_read=0"])
        self.assertNotIn("t_inside_the_window", proc.stdout)
        self.assertNotIn("profile_vcs_write", self.out.read_text())
        self.assertEqual([path.name for path in self.run_dir.iterdir()], [self.out.name])

    def test_a_read_without_the_event_writes_no_event_line_artifact(self):
        self._run([_EARLY, _refusal("2026-12-04T20:37:20.000Z")])
        self.assertFalse(self.artifacts.exists())

    def test_a_read_that_failed_part_way_feeds_its_whole_lines_and_a_skipped_read_feeds_none(self):
        """kubectl can return lines and then fail; the whole ones are still
        the broker's. A read the job skips returns nothing to feed."""
        whole = _profile_write("2026-12-04T20:37:10.000Z")
        self._run([whole, whole[:40]], exit_code=1)
        self.assertEqual(self.event_lines.read_text().splitlines(), [whole])
        self.assertFalse(self._record()["collected"])
        self.event_lines.unlink()
        self.calls.unlink()
        skip = self.tmp / "unreachable"
        skip.write_text("")
        self._run([whole], CREDENTIAL_PROXY_RATE_LIMIT_SKIP_FILE=str(skip))
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.event_lines.exists())


class RunOneUnitWiringTest(unittest.TestCase):
    def test_each_finished_repetition_gets_the_extract_before_its_state_files(self):
        text = _CI_EVAL.read_text()
        start = text.index("\nrun_one_unit() {")
        body = text[start:text.index("\n}\n", start)]
        call = 'extract_rep_forge_rate_limits "${dir}" "${start}" "${end}"'
        self.assertIn(call, body)
        self.assertLess(body.index('end="$(_now_ms)"'), body.index(call))
        self.assertLess(body.index(call), body.index('> "${STATE_DIR}/${name}.rep${rep}.dir"'))
        self.assertIn('CREDENTIAL_PROXY_RATE_LIMIT_SKIP_FILE="${STATE_DIR}/', body)
        grade = text.index("\ngrade_case() {")
        self.assertNotIn("extract_rep_forge_rate_limits", text[grade:text.index("\n}\n", grade)])
        # ci-eval-pr.sh sources ci-env.sh, which defines it.
        self.assertIn('source "${SCRIPT_DIR}/ci-env.sh"', text)


if __name__ == "__main__":
    unittest.main()
