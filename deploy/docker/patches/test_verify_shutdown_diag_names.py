"""Unit tests for verify_shutdown_diag_names.py against a fake gateway.shutdown_forensics.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches

The gate reads the child's process summary right after Popen. These tests stand
in for /proc with a child whose command line is empty until its exec is seen,
which is the race that failed image builds at random.
"""

import contextlib
import importlib
import io
import sys
import types
import unittest
from unittest import mock

PROCESS_NAME = "python3"


def _patched_spawn_async_diagnostic():
    """The listings as apply_shutdown_diag_names.py leaves them; the gate reads this source."""
    return "ps -eo user,pid,comm --forest --sort=-pcpu; pstree -plu 1"


class _Child:
    """A child whose command line reads empty until its exec has been observed once."""

    def __init__(self, reads_before_exec: int):
        self.reads_before_exec = reads_before_exec
        self.execed = False

    def read_cmdline(self, pid: int) -> str:
        if self.reads_before_exec > 0:
            self.reads_before_exec -= 1
            return ""
        self.execed = True
        return f"{sys.executable}\0-c\0import time; time.sleep(30)\0{verify.MARKER_ARG}\0"

    def proc_summary(self, pid: int) -> dict:
        summary = {"pid": pid, "name": PROCESS_NAME, "state": "S (sleeping)"}
        if self.execed:
            summary["cmdline"] = PROCESS_NAME
        return summary


def _import_verify_with_fake_gateway() -> tuple[types.ModuleType, types.ModuleType]:
    forensics = types.ModuleType("gateway.shutdown_forensics")
    forensics.spawn_async_diagnostic = _patched_spawn_async_diagnostic
    forensics._proc_summary = lambda pid: {}
    gateway = types.ModuleType("gateway")
    gateway.shutdown_forensics = forensics
    # Scoped so other tests in this directory keep their own gateway modules.
    with mock.patch.dict(sys.modules, {"gateway": gateway, "gateway.shutdown_forensics": forensics}):
        sys.modules.pop("verify_shutdown_diag_names", None)
        return forensics, importlib.import_module("verify_shutdown_diag_names")


forensics, verify = _import_verify_with_fake_gateway()


class VerifyTest(unittest.TestCase):
    def _run(self, child: _Child) -> tuple[int, str]:
        stderr = io.StringIO()
        with (
            mock.patch.object(forensics, "_proc_summary", child.proc_summary),
            mock.patch.object(verify, "_read_cmdline", child.read_cmdline, create=True),
            mock.patch.object(verify, "EXEC_WAIT_SECONDS", 1, create=True),
            contextlib.redirect_stderr(stderr),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return verify.main(), stderr.getvalue()

    def test_waits_for_the_childs_exec_before_reading_its_summary(self):
        code, stderr = self._run(_Child(reads_before_exec=1))
        self.assertEqual(code, 0, stderr)

    def test_passes_when_the_child_has_already_execed(self):
        code, stderr = self._run(_Child(reads_before_exec=0))
        self.assertEqual(code, 0, stderr)

    def test_fails_with_a_clear_message_when_the_exec_never_shows(self):
        code, stderr = self._run(_Child(reads_before_exec=sys.maxsize))
        self.assertEqual(code, 1)
        self.assertIn("never showed", stderr)
        self.assertIn(verify.MARKER_ARG, stderr)


if __name__ == "__main__":
    sys.exit(unittest.main())
