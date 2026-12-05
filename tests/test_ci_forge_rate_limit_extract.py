"""The per-repetition forge rate-limit extract (#8277).

hack/ci-env.sh's extract_rep_forge_rate_limits writes into one repetition's
run directory the credential proxy's own record of the forge refusing the
GitHub App installation on its rate limit inside that repetition's window, and
nothing else from the broker's log. grade_case in hack/ci-eval-pr.sh calls it
for every repetition with a run directory, before the verdict. The function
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


def _refusal(stamp, repo="kube-agents-evals-43-infra", secret="installation-detail"):
    message = (f"github credential refresh exited 1: [x] [SRE-AUTH] Requesting scoped installation token from Minty "
               f"for organization gke-agentic (repositories: ['{repo}'], scope: platform-agent-scope)...\n"
               f"[x] FATAL: {secret}: error validating token: HTTP 403: {_MARKER}")
    return json.dumps({"severity": "WARNING", "timestamp": stamp, "logger": "credential-proxy", "message": message})


def _lifted():
    text = _CI_ENV.read_text()
    consts = re.findall(r"^readonly CREDENTIAL_PROXY_[A-Z_]*=.*$", text, re.MULTILINE)
    return "\n".join(consts) + "\n" + lift_function("extract_rep_forge_rate_limits", text, _CI_ENV)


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

    def _run(self, lines=None, exit_code=0, start=_START_MS, end=_END_MS, run_dir=None, **env):
        logs = self.tmp / "logs"
        logs.write_text("".join(line + "\n" for line in (lines or [])))
        script = "set -euo pipefail\n" + _lifted() + 'extract_rep_forge_rate_limits "$@"\necho "rc=$?"\n'
        environ = {"PATH": f"{self.bindir}:/usr/bin:/bin", "FAKE_KUBECTL_CALLS": str(self.calls),
                   "FAKE_KUBECTL_LOGS": str(logs), "FAKE_KUBECTL_EXIT": str(exit_code), **env}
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
            {"timestamp": "2026-12-04T20:37:00.000Z", "repositories": ["evals-a"]},
            {"timestamp": "2026-12-04T20:37:34.109Z", "repositories": ["evals-b"]},
        ])
        self.assertFalse(record["truncated"])

    def test_no_message_text_or_other_lines_reach_the_file(self):
        other = json.dumps({"severity": "INFO", "timestamp": "2026-12-04T20:37:10.000Z", "logger": "credential-proxy",
                            "message": "admitted gh api call for token-holder"})
        self._run([other, _refusal("2026-12-04T20:37:20.000Z", secret="SENTINEL-DETAIL"), "not json " + _MARKER])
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
        self.assertIn("envoy-credential-proxy", argv)
        self.assertIn("ns-x", argv)
        self.assertIn("--since-time=2026-12-04T20:37:00Z", argv)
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


class GradeCaseWiringTest(unittest.TestCase):
    def test_every_repetition_with_a_run_directory_gets_the_extract_before_the_verdict(self):
        text = _CI_EVAL.read_text()
        start = text.index("\ngrade_case() {")
        body = text[start:text.index("\n}\n", start)]
        call = 'extract_rep_forge_rate_limits "${run_dir}" "${start_ms}" "${end_ms}"'
        self.assertIn(call, body)
        guarded = body.index('if [ -n "${run_dir}" ]; then')
        self.assertLess(guarded, body.index(call))
        self.assertLess(body.index(call), body.index("bench-gate case"))
        # ci-eval-pr.sh sources ci-env.sh, which defines it.
        self.assertIn('source "${SCRIPT_DIR}/ci-env.sh"', text)


if __name__ == "__main__":
    unittest.main()
