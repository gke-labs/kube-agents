"""Unit tests for apply_shutdown_diag_names.py against a miniature shutdown_forensics.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches

The real file is checked in the shipped image by verify_shutdown_diag_names.py;
these tests cover the applier's contract: each of the four anchors replaced
once, the process summary reporting the process name and none of its arguments, and a
refusal when an anchor is missing, repeated or already patched.
"""

import importlib.util
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from apply_shutdown_diag_names import FORENSICS_RELATIVE, MARKER, apply

# The shape of gateway/shutdown_forensics.py at v2026.9.14, cut to the two
# functions the patch edits. The anchored lines are upstream's, verbatim.
FORENSICS_STUB = '''import contextlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional


def _read_proc_field(pid: int, key: str) -> Optional[str]:
    with contextlib.suppress(OSError), open(f"/proc/{pid}/status", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith(key + ":"):
                return line.split(":", 1)[1].strip()
    return None


def _proc_summary(pid: int) -> Dict[str, Any]:
    summary: Dict[str, Any] = {"pid": pid}
    if pid <= 0:
        return summary
    for out_key, proc_key in (("name", "Name"), ("state", "State")):
        if (value := _read_proc_field(pid, proc_key)) is not None:
            summary[out_key] = value
    try:
        data = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        data = b""
    if data:  # truncate aggressively — these can be 4KB
        summary["cmdline"] = data.replace(b"\\x00", b" ").decode("utf-8", errors="replace").strip()[:300]
    return summary


def diagnostic_script(signal_name: str) -> str:
    return (
        f"echo '=== shutdown diagnostic @ {signal_name} ==='; "
        "echo '--- date ---'; date -u +%Y-%m-%dT%H:%M:%SZ; "
        "echo '--- ps auxf (top 60 by cpu) ---'; ps auxf --sort=-pcpu 2>/dev/null | head -60; "
        f"echo '--- pstree of self ---'; pstree -plau {os.getpid()} 2>/dev/null | head -40 || true; "
        "echo '=== end ==='"
    )
'''

ARGUMENT = "kube-agents-test-argument"
EXEC_WAIT_SECONDS = 5


def _write(root: Path, source: str) -> Path:
    path = root / FORENSICS_RELATIVE
    path.parent.mkdir(parents=True)
    path.write_text(source)
    return path


def _load(path: Path):
    spec = importlib.util.spec_from_file_location("shutdown_forensics_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ApplyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    @unittest.skipUnless(Path("/proc/self/cmdline").exists(), "needs /proc")
    def test_the_process_summary_reports_the_process_name_and_no_arguments(self):
        path = _write(self.root, FORENSICS_STUB)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", ARGUMENT])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        # Popen can return before the child's exec, while its command line is
        # still empty or the parent's, so wait until it carries the argument.
        deadline = time.monotonic() + EXEC_WAIT_SECONDS
        while ARGUMENT not in Path(f"/proc/{child.pid}/cmdline").read_bytes().decode(errors="replace"):
            if time.monotonic() > deadline:
                self.fail("the child's command line never showed its argument")
            time.sleep(0.01)
        self.assertIn(ARGUMENT, _load(path)._proc_summary(child.pid)["cmdline"])
        apply(self.root)
        summary = _load(path)._proc_summary(child.pid)
        self.assertEqual(summary["cmdline"], summary["name"])
        self.assertNotIn(ARGUMENT, summary["cmdline"])
        self.assertNotIn("/", summary["cmdline"])
        self.assertEqual(summary["pid"], child.pid)
        self.assertIn("name", summary)

    def test_the_listings_print_names_only(self):
        path = _write(self.root, FORENSICS_STUB)
        apply(self.root)
        script = _load(path).diagnostic_script("SIGTERM")
        self.assertNotIn("ps auxf", script)
        self.assertIn("ps -eo user,pid,ppid,pcpu,pmem,rss,stat,start,time,comm --forest --sort=-pcpu", script)
        self.assertNotIn("pstree -plau", script)
        self.assertIn("pstree -plu ", script)
        self.assertEqual(path.read_text().count(MARKER), 1)

    def test_refuses_a_second_run(self):
        _write(self.root, FORENSICS_STUB)
        apply(self.root)
        with self.assertRaises(SystemExit):
            apply(self.root)

    def test_refuses_when_an_anchor_is_gone_and_writes_nothing(self):
        for anchor in ("ps auxf --sort=-pcpu", "pstree -plau", "--- ps auxf (top 60 by cpu) ---", 'data.replace(b"\\x00", b" ")'):
            with self.subTest(anchor=anchor):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    source = FORENSICS_STUB.replace(anchor, "moved-upstream")
                    self.assertNotEqual(source, FORENSICS_STUB, anchor)
                    path = _write(root, source)
                    with self.assertRaises(SystemExit):
                        apply(root)
                    self.assertEqual(path.read_text(), source)

    def test_refuses_when_an_anchor_repeats(self):
        twice = FORENSICS_STUB.replace(
            "        \"echo '=== end ==='\"",
            "        \"pstree -plau {os.getpid()} 2>/dev/null; \"\n        \"echo '=== end ==='\"",
        )
        self.assertNotEqual(twice, FORENSICS_STUB)
        _write(self.root, twice)
        with self.assertRaises(SystemExit):
            apply(self.root)


if __name__ == "__main__":
    sys.exit(unittest.main())
