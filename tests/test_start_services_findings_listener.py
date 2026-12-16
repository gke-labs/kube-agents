"""How deploy/shared/start-services.sh starts the findings listener.

Run against the script as it ships: `start_findings_listener` is lifted out of
it and run with the real start program (agents/platform/scripts/findings_key.py)
and a stub in place of the listener. The stub records what its environment
has: the listener must start without SESSION_KV_API_KEY and with the findings
key. With the switch off nothing starts, and with an empty SESSION_KV_API_KEY
there is one ALERT and no listener.
"""

from __future__ import annotations

import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _lift_shell import lift_constant, lift_function  # noqa: E402

_REPO_ROOT = _HERE.parent
_SCRIPT = _REPO_ROOT / "deploy" / "shared" / "start-services.sh"
_SCRIPTS_DIR = _REPO_ROOT / "agents" / "platform" / "scripts"
sys.path.insert(0, str(_SCRIPTS_DIR))

import findings_key  # noqa: E402

_KEY = "the-session-kv-key"
# The stub listener: one record line for each start, with no key in it.
_STUB_LISTENER = """\
import os, sys
sys.path.insert(0, os.environ["STUB_SCRIPTS_DIR"])
import findings_key
with open(os.environ["STUB_RECORD"], "a") as record:
    record.write(
        "session_kv_key_present=%s findings_key_matches=%s subject=%s\\n"
        % (
            findings_key.SESSION_KV_AUTH_ENV in os.environ,
            os.environ.get(findings_key.LISTENER_KEY_ENV) == findings_key.derive(os.environ["STUB_EXPECTED_KEY"]),
            os.environ.get("FINDINGS_LISTENER_ALLOWED_SUBJECT"),
        )
    )
"""
_STARTED_LINE = "session_kv_key_present=False findings_key_matches=True subject=the-broker\n"
# How long the harness polls for the record or for the supervisor's end. Far
# above what a start takes, so only a start that never happens reaches it.
_POLL_COUNT = 1200
_POLL_SECONDS = 0.05
_HARNESS_TIMEOUT_SECONDS = 180


class StartFindingsListener(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _SCRIPT.read_text()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.record = pathlib.Path(self.tmp.name) / "record"
        self.stub = pathlib.Path(self.tmp.name) / "stub_listener.py"
        self.stub.write_text(_STUB_LISTENER)

    def _run(self, *, enabled: str = "1", key: str = _KEY, starts: int = 1) -> tuple[subprocess.CompletedProcess, str]:
        """Run the lifted start until the stub recorded `starts` lines or the supervisor ended."""
        record = shlex.quote(str(self.record))
        script = "\n".join(
            [
                "set -u",
                "FINDINGS_LISTENER_RETRY_MIN_SECONDS=1",
                "FINDINGS_LISTENER_RETRY_MAX_SECONDS=1",
                "FINDINGS_LISTENER_HEALTHY_RUN_SECONDS=60",
                lift_constant("FINDINGS_KEY_EXIT_NO_KEY", self.text, _SCRIPT),
                f"PROXY_PYTHON={shlex.quote(sys.executable)}",
                f"FINDINGS_KEY_SCRIPT={shlex.quote(str(_SCRIPTS_DIR / 'findings_key.py'))}",
                f"FINDINGS_LISTENER_SCRIPT={shlex.quote(str(self.stub))}",
                'findings_pid=""',
                lift_function("start_findings_listener", self.text, _SCRIPT),
                f"export SESSION_KV_API_KEY={shlex.quote(key)} FINDINGS_LISTENER_ENABLED={shlex.quote(enabled)}",
                "export FINDINGS_LISTENER_ALLOWED_SUBJECT=the-broker FINDINGS_LISTENER_ALLOWED_POD_PREFIX=the-broker-",
                f"export STUB_RECORD={record} STUB_SCRIPTS_DIR={shlex.quote(str(_SCRIPTS_DIR))} STUB_EXPECTED_KEY={shlex.quote(_KEY)}",
                "start_findings_listener",
                'echo "supervisor=${findings_pid:+started}"',
                '[ -n "${findings_pid}" ] || exit 0',
                f"for _ in $(seq {_POLL_COUNT}); do",
                f'  [ "$(wc -l < {record} 2>/dev/null || echo 0)" -ge {starts} ] && break',
                '  kill -0 "${findings_pid}" 2>/dev/null || break',
                f"  sleep {_POLL_SECONDS}",
                "done",
                'if kill -0 "${findings_pid}" 2>/dev/null; then echo supervisor=alive; kill -KILL "${findings_pid}"; else echo supervisor=ended; fi',
            ]
        )
        result = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=_HARNESS_TIMEOUT_SECONDS, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result, self.record.read_text() if self.record.exists() else ""

    def test_the_listener_starts_without_the_session_kv_key_and_with_the_findings_key(self) -> None:
        result, record = self._run()
        self.assertEqual(record.splitlines(keepends=True)[0], _STARTED_LINE)
        self.assertNotIn("ALERT", result.stderr)
        self.assertNotIn(_KEY, result.stderr + result.stdout)
        self.assertNotIn(findings_key.derive(_KEY), result.stderr + result.stdout)

    def test_each_restart_is_a_start_without_the_session_kv_key(self) -> None:
        result, record = self._run(starts=2)
        self.assertEqual(record.splitlines(keepends=True)[:2], [_STARTED_LINE, _STARTED_LINE])
        self.assertIn("start-services: findings listener exited after", result.stderr)
        self.assertIn("supervisor=alive", result.stdout)

    def test_with_the_switch_off_nothing_starts_and_nothing_is_said(self) -> None:
        for enabled in ("", "0", "true", "yes"):
            with self.subTest(enabled=enabled):
                result, record = self._run(enabled=enabled)
                self.assertEqual((result.stdout, result.stderr, record), ("supervisor=\n", "", ""))

    def test_an_empty_session_kv_key_is_one_alert_and_no_listener(self) -> None:
        for key in ("", "   "):
            with self.subTest(key=key):
                result, record = self._run(key=key)
                self.assertEqual(record, "")
                self.assertEqual(result.stdout, "supervisor=started\nsupervisor=ended\n")
                alerts = [line for line in result.stderr.splitlines() if "ALERT" in line]
                self.assertEqual(len(alerts), 1, result.stderr)
                self.assertIn("SESSION_KV_API_KEY is empty", alerts[0])
                self.assertNotIn("retrying", result.stderr)

    def test_an_unset_subject_or_prefix_is_an_alert(self) -> None:
        script = "\n".join(
            [
                "set -u",
                'findings_pid=""',
                lift_function("start_findings_listener", self.text, _SCRIPT).replace("\n  (\n", "\n  return 0\n  (\n", 1),
                "FINDINGS_LISTENER_ENABLED=1 FINDINGS_LISTENER_ALLOWED_SUBJECT= start_findings_listener",
            ]
        )
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=_HARNESS_TIMEOUT_SECONDS, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ALERT FINDINGS_LISTENER_ALLOWED_SUBJECT or FINDINGS_LISTENER_ALLOWED_POD_PREFIX is empty", result.stderr)

    def test_the_script_and_the_start_program_agree_on_the_status(self) -> None:
        declared = re.search(r"^readonly FINDINGS_KEY_EXIT_NO_KEY=(\d+)$", self.text, re.M)
        self.assertIsNotNone(declared, "start-services.sh no longer declares FINDINGS_KEY_EXIT_NO_KEY")
        self.assertEqual(int(declared.group(1)), findings_key.EXIT_NO_KEY)

    def test_the_listener_has_no_start_but_through_the_start_program(self) -> None:
        starts = [line for line in self.text.splitlines() if "${FINDINGS_LISTENER_SCRIPT}" in line]
        self.assertEqual(
            [line.strip() for line in starts],
            ['"${PROXY_PYTHON}" "${FINDINGS_KEY_SCRIPT}" "${PROXY_PYTHON}" "${FINDINGS_LISTENER_SCRIPT}" || status=$?'],
        )


if __name__ == "__main__":
    unittest.main()
